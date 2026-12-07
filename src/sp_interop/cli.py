"""``sp-interop`` entry point."""

from __future__ import annotations

import argparse
import json
import re
import secrets
import sys
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from sp_interop.core.build import build
from sp_interop.core.checkouts import inspect_checkout
from sp_interop.core.config import load_config
from sp_interop.core.errors import ConfigurationError, InteropError
from sp_interop.core.fetch import fetch, plan_fetch

from . import vectors as vector_tier
from .impact import (
    diff_matrices,
    load_vector_report,
    render as render_impact,
    run_vectors,
    vector_impact,
)
from .markdown import render_comparison_markdown, render_markdown
from .case import CaseSpec
from .compare import compare as compare_reports, render_text
from .contract import ProviderClient
from .delta import delta
from .findings import Finding, exit_code, load_rules, match
from .fuzz import OFFLINE, REGTEST, Backends, shrink, signatures, stream, write_pinned
from .generate import coverage_gaps, pairwise
from .hops import TX_VERIFY, judge_ids, run_case
from .manifest import ProviderEntry, ProviderManifest, Registry, missing_roles
from .pool import Pool
from .prevouts import backend_for
from .source import source_of
from .report import build_report, validate_report, write_report, write_vector_matrix

REPO_ROOT = Path(__file__).resolve().parents[2]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sp-interop")
    parser.add_argument("--config", type=Path, default=Path("interop.yaml"))
    parser.add_argument("--allow-dirty", action="store_true")
    parser.add_argument("--psbtlab", action="store_true",
                        help="also load the opt-in psbt-lab bridge providers")
    commands = parser.add_subparsers(dest="command", required=True)
    providers = commands.add_parser("providers", help="list providers and their installed state")
    providers.add_argument("--json", action="store_true")
    providers.add_argument("--hello", action="store_true",
                           help="start each installed provider and show its capabilities")
    providers.add_argument("--delta", metavar="ID",
                           help="compare one provider's checkout with its build stamp and the baseline lock")
    providers.add_argument("--baseline-lock", type=Path,
                           help="lock that --delta compares against (default baseline/interop.lock)")
    case = commands.add_parser("case", help="run one case spec")
    case_commands = case.add_subparsers(dest="case_command", required=True)
    run = case_commands.add_parser("run")
    run.add_argument("spec", type=Path)
    run.add_argument("--chain", choices=("regtest",))
    run.add_argument("--progress-json", action="store_true")
    run.add_argument("--judges", help="comma list of judge provider ids (default: the case's)")
    vectors = commands.add_parser("vectors", help="evaluate, diff, or export BIP-375 vector matrices")
    vectors_commands = vectors.add_subparsers(dest="vectors_command", required=True)
    v_run = vectors_commands.add_parser("run", help="evaluate a BIP-375 vector set across projects")
    v_run.add_argument("--vectors", metavar="PATH_OR_TARGET",
                       help="vectors file, or checkout@rev (e.g. bips@2324@pr, bip375-test-generator@lptwtpov)")
    v_run.add_argument("--provider", action="extend", nargs="+", metavar="ID",
                       help="filter projects (repeatable or comma-separated)")
    v_run.add_argument("--role", action="extend", nargs="+", metavar="ROLE",
                       help="filter roles (e.g. judge, sign, resolve; repeatable or comma-separated)")
    v_run.add_argument("--spec", metavar="BIPS_TARGET",
                       help="bips revision the reference judge runs (default for a target: the same bips "
                            "commit, or bips@master@origin for generator vectors)")
    v_run.add_argument("--compare", metavar="PATH_OR_TARGET_OR_REPORT",
                       help="baseline vector file, checkout@rev target, or saved report.json to compare against")
    v_run.add_argument("--baseline", dest="compare", metavar="REPORT",
                       help="alias for --compare")
    v_run.add_argument("--compare-provider", metavar="ID@REV",
                       help="compare two revisions of one project on the same vector set (Phase 3)")
    v_run.add_argument("--section", action="extend", nargs="+", metavar="SECTION",
                       help="filter sections: valid, invalid, workflow (repeatable or comma-separated)")
    v_run.add_argument("--task", action="extend", nargs="+", metavar="TASK",
                       help="filter vector tasks (repeatable or comma-separated)")
    v_run.add_argument("--judges-only", action="store_true",
                       help="alias for --role judge")
    v_run.add_argument("--markdown", action="store_true",
                       help="print a Markdown assessment to stdout")
    v_run.add_argument("--markdown-out", type=Path, metavar="PATH",
                       help="write a Markdown assessment to PATH")
    v_run.add_argument("--json", action="store_true",
                       help="print compact JSON metadata to stdout")
    v_run.add_argument("--full-json", action="store_true",
                       help="print the full VectorMatrix JSON report to stdout")
    v_run.add_argument("--progress-json", action="store_true",
                       help="emit NDJSON progress events on stderr")
    v_diff = vectors_commands.add_parser("diff", help="compare two saved vector reports")
    v_diff.add_argument("before", type=Path, help="baseline vector report.json")
    v_diff.add_argument("after", type=Path, help="vector report.json to compare")
    v_diff.add_argument("--markdown", action="store_true",
                        help="print Markdown comparison to stdout")
    v_diff.add_argument("--markdown-out", type=Path, metavar="PATH",
                        help="write Markdown comparison to PATH")
    v_diff.add_argument("--json", action="store_true",
                        help="output the unified comparison block as JSON")
    v_export = vectors_commands.add_parser("export", help="export a saved VectorMatrix report")
    v_export.add_argument("report", type=Path, help="path to a VectorMatrix report.json")
    v_export.add_argument("--format", required=True, choices=("markdown", "bip-vector", "silentwitness"),
                          help="export format")
    v_export.add_argument("--vector", metavar="VECTOR_ID",
                          help="optional vector id or key for single-vector export")
    v_export.add_argument("--out", type=Path, metavar="PATH",
                          help="write exported content to PATH instead of stdout")
    check = commands.add_parser("provider-check", help="Level 0 for one provider")
    check.add_argument("manifest", type=Path)
    gate = commands.add_parser("gate", help="pairwise rows for one provider")
    gate.add_argument("--project", required=True)
    gate.add_argument("--budget", default="10m",
                      help="stop starting cases after this, e.g. 90s, 10m")
    gate.add_argument("--chain", choices=("regtest",))
    gate.add_argument("--progress-json", action="store_true")
    gate.add_argument("--seed", type=int, default=0)
    gate.add_argument("--dry-run", action="store_true",
                      help="print the cases and gaps; run nothing")
    init = commands.add_parser("init", help="fetch and build kit checkouts")
    init.add_argument("--kit", action="store_true", required=True)
    init.add_argument("--dry-run", action="store_true",
                      help="print the fetch and build steps without running them")
    init.add_argument("--in-place", action="store_true",
                      help="clone into the paths the config names instead of .checkouts/")
    compare = commands.add_parser("compare", help="diff against a published matrix")
    compare.add_argument("report", type=Path)
    compare.add_argument("--published", type=Path, required=True)
    compare.add_argument("--json", action="store_true")
    fuzz = commands.add_parser("fuzz", help="seeded random cases")
    fuzz.add_argument("--seed", type=int, required=True)
    fuzz.add_argument("--budget", required=True,
                      help="stop starting cases after this, e.g. 90s, 10m")
    fuzz.add_argument("--chain", choices=("regtest",), help="run every case on regtest")
    fuzz.add_argument("--regtest-sample", type=float, default=0.0, metavar="F",
                      help="fraction of offline cases run on regtest instead (0 to 1)")
    fuzz.add_argument("--max-cases", type=int, help="stop after this many cases")
    fuzz.add_argument("--progress-json", action="store_true")
    replay = commands.add_parser("replay", help="re-run one case from a report, alone")
    replay.add_argument("report", type=Path)
    replay.add_argument("case")
    replay.add_argument("--chain", choices=("regtest",),
                        help="backend (default: the one the case ran on)")
    promote = commands.add_parser("promote", help="write a report's case to cases/pinned/")
    promote.add_argument("report", type=Path)
    promote.add_argument("case")
    promote.add_argument("--name", help="pinned case name (default: the case id)")
    consumer_test = commands.add_parser("consumer-test", help="evaluate consumer test runner against test vector revisions")
    consumer_test.add_argument("runners", nargs="+", help="runner revisions (e.g. bips@uukqmpnx- bips@uukqmpnx)")
    consumer_test.add_argument("--vectors", nargs="+", required=True, help="vector revisions (e.g. bip375-test-generator@tvknsxnx)")
    consumer_test.add_argument("--json", action="store_true", help="output structured JSON")
    consumer_test.add_argument("--nested-task", action="store_true",
                               help="also copy `task` into `supplementary` for runners that still read it there")
    vectors_diff = commands.add_parser("vectors-diff", help="compatibility alias for `vectors diff`")
    vectors_diff.add_argument("before", type=Path, help="baseline vectors report.json")
    vectors_diff.add_argument("after", type=Path, help="vectors report.json to compare")
    vectors_diff.add_argument("--markdown", action="store_true", help="print Markdown comparison to stdout")
    vectors_diff.add_argument("--markdown-out", type=Path, metavar="PATH", help="write Markdown comparison to PATH")
    vectors_diff.add_argument("--json", action="store_true", help="output the comparison block as JSON")
    impact = commands.add_parser("vector-impact", help="compatibility alias for `vectors --compare`")
    impact.add_argument("before", help="baseline vectors target (e.g. bips@master@origin)")
    impact.add_argument("after", help="vectors target to compare (e.g. bip375-test-generator@lptwtpov)")
    impact.add_argument("--spec", metavar="TARGET", help="bips revision for the reference judge on both runs")
    impact.add_argument("--judges", help="comma list of judge provider ids (default: every installed judge)")
    impact.add_argument("--judges-only", action="store_true", help="skip the workflow role tier")
    impact.add_argument("--runner", help="also run this bips runner revision on both sets (e.g. bips@txzqrlmx)")
    impact.add_argument("--nested-task", action="store_true",
                        help="for --runner: also copy `task` into `supplementary` for runners that read it there")
    impact.add_argument("--markdown", action="store_true", help="print Markdown assessment to stdout")
    impact.add_argument("--markdown-out", type=Path, metavar="PATH", help="write Markdown assessment to PATH")
    impact.add_argument("--json", action="store_true", help="output structured JSON")
    return parser


def _provider_summary(entry: ProviderEntry) -> dict:
    manifest = entry.manifest
    return {"name": manifest.name, "kind": manifest.kind, "kit": manifest.kit,
            "installed": entry.installed, "reason": entry.reason,
            "roles": [role.value for role in manifest.roles], "features": list(manifest.features)}


def _hello(registry: Registry, entry: ProviderEntry) -> dict:
    argv, cwd, env = registry.launch_argv_env(entry.manifest)
    client = ProviderClient(argv, cwd, env)
    try:
        result = client.start()
    finally:
        client.stop()
    if not result.ok:
        return {"status": result.status, "error": dict(result.error or {})}
    return {"status": "ok", "implementation": result.implementation,
            "capabilities": client.capabilities,
            "missing_roles": [role.value for role in missing_roles(entry.manifest, client.capabilities)]}


def _providers(registry: Registry, as_json: bool, hello: bool) -> int:
    summary = {}
    for provider_id, entry in registry.providers.items():
        summary[provider_id] = _provider_summary(entry)
        hello_result = _hello(registry, entry) if hello and entry.installed else None
        if hello_result is not None:
            summary[provider_id]["hello"] = hello_result
        implementation = hello_result.get("implementation") if hello_result else None
        summary[provider_id]["source"] = source_of(registry, entry, implementation)
    if as_json:
        print(json.dumps({"providers": summary}, indent=2))
        return 0
    for provider_id, item in summary.items():
        state = "installed" if item["installed"] else f"not installed ({item['reason']})"
        kit = " kit" if item["kit"] else ""
        print(f"{provider_id:<18} {item['kind']:<9}{kit:<4} {state}")
        print(f"{'':<18} roles: {', '.join(item['roles'])}")
        if "hello" in item:
            hello_result = item["hello"]
            if hello_result["status"] != "ok":
                print(f"{'':<18} hello: {hello_result['status']}: {hello_result['error'].get('message')}")
            else:
                operations = hello_result["capabilities"].get("operations", [])
                print(f"{'':<18} hello: ok, operations: {', '.join(operations)}")
                if hello_result["missing_roles"]:
                    print(f"{'':<18} missing roles: {', '.join(hello_result['missing_roles'])}")
    return 0


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _case_providers(spec: CaseSpec, registry: Registry, judges: tuple[str, ...]) -> list[str]:
    """Every provider the case calls, in first-use order."""

    named = [spec.coordinator, *(p.provider for p in spec.participants), *judges,
             spec.finalizer, spec.extractor, *spec.receivers,
             *([spec.spend.provider] if spec.spend is not None else [])]
    if TX_VERIFY in registry.providers:
        named.append(TX_VERIFY)
    return list(dict.fromkeys(named))


def _case_run(args) -> int:
    config = load_config(args.config)
    if args.allow_dirty:
        config = replace(config, allow_dirty=True)
    registry = Registry.load(REPO_ROOT, config, include_psbtlab=args.psbtlab)
    spec = CaseSpec.from_yaml(args.spec)
    override = tuple(args.judges.split(",")) if args.judges else None
    judges = judge_ids(spec, registry, override)
    used = _case_providers(spec, registry, judges)
    missing = [f"{provider_id} ({registry.providers[provider_id].reason})"
               if provider_id in registry.providers else f"{provider_id} (no manifest)"
               for provider_id in used
               if provider_id != TX_VERIFY and not (
                   provider_id in registry.providers and registry.providers[provider_id].installed)]
    if missing:
        print(f"sp-interop: case {spec.case_id} needs providers that are not installed: "
              + ", ".join(missing), file=sys.stderr)
        return 2
    rules_path = REPO_ROOT / "findings.yaml"
    rules = load_rules(rules_path) if rules_path.exists() else ()
    checkouts = {}
    for provider_id in used:
        entry = registry.providers.get(provider_id)
        name = entry.manifest.checkout if entry is not None and entry.installed else None
        if name is not None and name not in checkouts:
            state = inspect_checkout(config.checkouts[name], config.allow_dirty)
            checkouts[name] = {"revision": state.revision, "dirty": state.dirty}
    started = _now()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)
    run_dir = config.artifact_root / "v2" / run_id

    def progress(event: dict) -> None:
        print(json.dumps(event, separators=(",", ":")), file=sys.stderr, flush=True)

    backend = backend_for(args.chain or "offline", args.config)
    pool = Pool(registry, log_dir=run_dir / "logs")
    try:
        case = run_case(spec, registry, backend, run_dir, pool,
                        progress if args.progress_json else None, judges=override)
    finally:
        pool.close_all()
        backend.close()
    matches = match([Finding(f["class"], f["provider"], f["role"], f["hop"], f["reason"], case["id"])
                     for f in case["findings"]], rules)
    for item, matched in zip(case["findings"], matches):
        item["rule"] = matched.rule.id if matched.rule is not None else None
    code = exit_code(matches, rules, full_run=False)
    providers = {
        provider_id: {"installed": registry.providers[provider_id].installed,
                      "implementation": pool.implementations.get(provider_id),
                      "capabilities": pool.capabilities.get(provider_id),
                      "kit": registry.providers[provider_id].manifest.kit,
                      "missing_roles": list(pool.missing_roles.get(provider_id, ()))}
        for provider_id in used if provider_id in registry.providers
    }
    report = build_report(run_id=run_id, mode="case", started=started, finished=_now(),
                          backend=backend.name, profile=None, checkouts=checkouts,
                          providers=providers, cases=[case], exit_code=code, rules=rules)
    json_path, html_path = write_report(run_dir, report)
    print(json.dumps({"run_id": run_id, "report": str(json_path), "html": str(html_path),
                      "case": case["id"], "status": case["status"],
                      "summary": report["summary"], "exit_code": code}, indent=2))
    return code


def _budget_seconds(text: str) -> int:
    found = re.fullmatch(r"(\d+)([smh]?)", text)
    if found is None:
        raise ConfigurationError(f"budget {text!r} must look like 90s, 10m or 1h")
    return int(found.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[found.group(2)]


def _gate(args) -> int:
    config = load_config(args.config)
    if args.allow_dirty:
        config = replace(config, allow_dirty=True)
    registry = Registry.load(REPO_ROOT, config, include_psbtlab=args.psbtlab)
    entry = registry.get(args.project)
    if not entry.installed:
        raise ConfigurationError(f"project {args.project} is not installed: {entry.reason}")
    cases = pairwise(registry, args.project, args.seed)
    gaps = coverage_gaps(registry, args.project, args.seed)
    if args.dry_run:
        print(json.dumps({"project": args.project, "seed": args.seed,
                          "cases": [case.to_dict() for case in cases], "gaps": gaps}, indent=2))
        return 0
    budget = _budget_seconds(args.budget)
    rules_path = REPO_ROOT / "findings.yaml"
    rules = load_rules(rules_path) if rules_path.exists() else ()
    used = []
    for case in cases:
        used += _case_providers(case, registry, judge_ids(case, registry))
    used = list(dict.fromkeys(used))
    checkouts = {}
    for provider_id in used:
        provider = registry.providers.get(provider_id)
        name = provider.manifest.checkout if provider is not None and provider.installed else None
        if name is not None and name not in checkouts:
            state = inspect_checkout(config.checkouts[name], config.allow_dirty)
            checkouts[name] = {"revision": state.revision, "dirty": state.dirty}
    started = _now()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)
    run_dir = config.artifact_root / "v2" / run_id

    def progress(event: dict) -> None:
        print(json.dumps(event, separators=(",", ":")), file=sys.stderr, flush=True)

    emit = progress if args.progress_json else None
    backend = backend_for(args.chain or "offline", args.config)
    pool = Pool(registry, log_dir=run_dir / "logs")
    began = time.monotonic()
    done = []
    try:
        for case in cases:
            if time.monotonic() - began >= budget:
                break
            done.append(run_case(case, registry, backend, run_dir, pool, emit))
    finally:
        pool.close_all()
        backend.close()
    not_run = [case.case_id for case in cases[len(done):]]
    items = [item for case in done for item in case["findings"]]
    findings = [Finding(item["class"], item["provider"], item["role"], item["hop"], item["reason"],
                        case["id"]) for case in done for item in case["findings"]]
    matches = match(findings, rules)
    for item, matched in zip(items, matches):
        item["rule"] = matched.rule.id if matched.rule is not None else None
    code = exit_code(matches, rules, full_run=False)
    providers = {
        provider_id: {"installed": registry.providers[provider_id].installed,
                      "implementation": pool.implementations.get(provider_id),
                      "capabilities": pool.capabilities.get(provider_id),
                      "kit": registry.providers[provider_id].manifest.kit,
                      "missing_roles": list(pool.missing_roles.get(provider_id, ()))}
        for provider_id in used
    }
    report = build_report(run_id=run_id, mode="gate", started=started, finished=_now(),
                          backend=backend.name, profile=None, checkouts=checkouts,
                          providers=providers, cases=done, gaps=gaps, exit_code=code, rules=rules)
    report["summary"]["not_run"] = not_run
    json_path, html_path = write_report(run_dir, report)
    if emit is not None:
        emit({"event": "run", "cases": len(done), "not_run": len(not_run)})
    print(json.dumps({"run_id": run_id, "report": str(json_path), "html": str(html_path),
                      "summary": report["summary"], "exit_code": code}, indent=2))
    return code


def _progress(event: dict) -> None:
    print(json.dumps(event, separators=(",", ":")), file=sys.stderr, flush=True)


def _checkout_states(config, names) -> dict:
    """The revision and dirty state of each named checkout; None entries are skipped."""

    states = {}
    for name in names:
        if name is not None and name not in states:
            state = inspect_checkout(config.checkouts[name], config.allow_dirty)
            states[name] = {"revision": state.revision, "dirty": state.dirty}
    return states


def _providers_section(registry: Registry, pool: Pool, used) -> dict:
    return {
        provider_id: {"installed": registry.providers[provider_id].installed,
                      "implementation": pool.implementations.get(provider_id),
                      "capabilities": pool.capabilities.get(provider_id),
                      "kit": registry.providers[provider_id].manifest.kit,
                      "missing_roles": list(pool.missing_roles.get(provider_id, ()))}
        for provider_id in used if provider_id in registry.providers
    }


def _match_case(case: dict, rules) -> list:
    """Pair each finding of ``case`` with its rule and record the rule id on the finding."""

    matches = match([Finding(f["class"], f["provider"], f["role"], f["hop"], f["reason"],
                             case["id"]) for f in case["findings"]], rules)
    for item, matched in zip(case["findings"], matches):
        item["rule"] = matched.rule.id if matched.rule is not None else None
    return matches


def _shrink_case(spec, case: dict, registry: Registry, backend, run_dir, pool: Pool, emit):
    """Shrink ``spec`` against the case's first unmatched finding; returns the spec and the
    number of runs the shrink spent."""

    item = next(f for f in case["findings"] if f["rule"] is None)
    runs = []

    def runner(trial):
        runs.append(trial)
        return run_case(trial, registry, backend, run_dir, pool, emit)

    shrunk = shrink(spec, (item["class"], item["provider"], item["role"]), runner)
    return shrunk, len(runs)


def _backend_label(cases: list) -> str:
    names = sorted({case["backend"] for case in cases})
    return names[0] if len(names) == 1 else "mixed" if names else OFFLINE


def _fuzz(args) -> int:
    config = load_config(args.config)
    if args.allow_dirty:
        config = replace(config, allow_dirty=True)
    if args.seed < 0:
        raise ConfigurationError("seed must be a non-negative integer")
    budget = _budget_seconds(args.budget)
    sample = args.regtest_sample
    if not 0.0 <= sample <= 1.0:
        raise ConfigurationError("--regtest-sample must be between 0 and 1")
    if args.chain is not None:
        if sample:
            raise ConfigurationError("--chain regtest already runs every case on regtest")
        sample = 1.0
    registry = Registry.load(REPO_ROOT, config, include_psbtlab=args.psbtlab)
    rules = _rules()
    checkouts = _checkout_states(config,
                                 [entry.manifest.checkout for entry in registry.installed()])
    started = _now()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)
    run_dir = config.artifact_root / "v2" / run_id
    emit = _progress if args.progress_json else None
    backends = Backends(args.config)
    pool = Pool(registry, log_dir=run_dir / "logs")
    began = time.monotonic()
    done, matches_all, used = [], [], []
    stopped = "budget"
    try:
        for n, drawn in enumerate(stream(registry, args.seed, sample), 1):
            if args.max_cases is not None and n > args.max_cases:
                stopped = "max-cases"
                break
            if time.monotonic() - began >= budget:
                break
            backend = backends.get(REGTEST if drawn.regtest else OFFLINE)
            case = run_case(drawn.spec, registry, backend, run_dir, pool, emit)
            case["backend"] = backend.name
            matches_all += _match_case(case, rules)
            if any(item["rule"] is None for item in case["findings"]):
                shrunk, attempts = _shrink_case(drawn.spec, case, registry, backend, run_dir,
                                                pool, emit)
                case["shrunk"] = {"spec": shrunk.to_dict(), "attempts": attempts}
            used += _case_providers(drawn.spec, registry, judge_ids(drawn.spec, registry))
            done.append(case)
    finally:
        pool.close_all()
        backends.close()
    code = exit_code(matches_all, rules, full_run=False)
    report = build_report(run_id=run_id, mode="fuzz", started=started, finished=_now(),
                          backend=_backend_label(done), profile=None, checkouts=checkouts,
                          providers=_providers_section(registry, pool, dict.fromkeys(used)),
                          cases=done, exit_code=code, rules=rules)
    report["fuzz"] = {"seed": args.seed, "budget": args.budget, "max_cases": args.max_cases,
                      "regtest_sample": sample, "stopped": stopped}
    json_path, html_path = write_report(run_dir, report)
    if emit is not None:
        emit({"event": "run", "cases": len(done), "stopped": stopped})
    print(json.dumps({"run_id": run_id, "report": str(json_path), "html": str(html_path),
                      "summary": report["summary"], "exit_code": code}, indent=2))
    return code


def _report_case(report: dict, case_id: str) -> dict:
    for case in report["cases"]:
        if case["id"] == case_id:
            return case
    raise ConfigurationError(f"case {case_id} is not in report {report['run_id']}")


def _replay(args) -> int:
    config = load_config(args.config)
    if args.allow_dirty:
        config = replace(config, allow_dirty=True)
    registry = Registry.load(REPO_ROOT, config, include_psbtlab=args.psbtlab)
    source = _load_report(args.report)
    original = _report_case(source, args.case)
    spec = CaseSpec.from_dict(original["spec"])
    chain = args.chain or original.get("backend", source["backend"])
    rules = _rules()
    used = _case_providers(spec, registry, judge_ids(spec, registry))
    checkouts = _checkout_states(config, [registry.providers[provider_id].manifest.checkout
                                          for provider_id in used
                                          if provider_id in registry.providers
                                          and registry.providers[provider_id].installed])
    started = _now()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)
    run_dir = config.artifact_root / "v2" / run_id
    backends = Backends(args.config)
    pool = Pool(registry, log_dir=run_dir / "logs")
    try:
        case = run_case(spec, registry, backends.get(chain), run_dir, pool)
    finally:
        pool.close_all()
        backends.close()
    case["backend"] = chain
    code = exit_code(_match_case(case, rules), rules, full_run=False)
    report = build_report(run_id=run_id, mode="replay", started=started, finished=_now(),
                          backend=chain, profile=None, checkouts=checkouts,
                          providers=_providers_section(registry, pool, used), cases=[case],
                          exit_code=code, rules=rules)
    report["replay_of"] = {"run_id": source["run_id"], "case": args.case}
    json_path, html_path = write_report(run_dir, report)
    print(json.dumps({"run_id": run_id, "report": str(json_path), "html": str(html_path),
                      "case": case["id"], "status": case["status"],
                      "original_status": original["status"],
                      "reproduced": (case["status"], signatures(case))
                      == (original["status"], signatures(original)),
                      "summary": report["summary"], "exit_code": code}, indent=2))
    return code


def _promote(args) -> int:
    source = _load_report(args.report)
    case = _report_case(source, args.case)
    shrunk = case.get("shrunk")
    name = args.name or case["id"]
    spec = CaseSpec.from_dict({**(shrunk["spec"] if shrunk else case["spec"]), "id": name})
    source_text = f"fuzz run {source['run_id']}, case {case['id']}"
    path = write_pinned(REPO_ROOT / "cases" / "pinned" / f"{name}.yaml", spec, source_text)
    print(json.dumps({"case": name, "path": str(path),
                      "spec": "shrunk" if shrunk else "original"}, indent=2))
    return 0


def _split_csv(values: list[str] | None) -> list[str] | None:
    if not values:
        return None
    items: list[str] = []
    for value in values:
        for part in value.split(","):
            part = part.strip()
            if part:
                items.append(part)
    return items or None


def _normalize_vectors_argv(argv: list[str] | None) -> list[str]:
    """Allow ``sp-interop vectors [flags]`` as a shorthand for ``sp-interop vectors run [flags]``."""

    tokens = list(sys.argv[1:] if argv is None else argv)
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--config":
            idx += 2
            continue
        if tok.startswith("--config=") or tok in ("--allow-dirty", "--psbtlab"):
            idx += 1
            continue
        if tok.startswith("-"):
            return tokens
        if tok == "vectors":
            nxt = tokens[idx + 1] if idx + 1 < len(tokens) else None
            if nxt not in ("run", "diff", "export", "-h", "--help"):
                tokens.insert(idx + 1, "run")
        return tokens
    return tokens


def _vectors_metadata(report: dict, json_path: Path) -> dict:
    comparison = report.get("comparison")
    return {
        "run_id": report["run_id"],
        "report": str(json_path),
        "summary": report["summary"],
        "comparison": {"totals": comparison["totals"]} if comparison else None,
        "exit_code": report["exit_code"],
    }


def _write_text_out(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _rules() -> tuple:
    path = REPO_ROOT / "findings.yaml"
    return load_rules(path) if path.is_file() else ()


def _vectors(registry: Registry, args: argparse.Namespace) -> int:
    if args.compare_provider:
        raise ConfigurationError("--compare-provider is planned for Phase 3 and not yet implemented")
    providers = _split_csv(args.provider)
    roles = _split_csv(args.role)
    sections = _split_csv(args.section)
    tasks = _split_csv(args.task)
    for provider_id in providers or ():
        registry.get(provider_id)
    emit = _progress if args.progress_json else None
    artifacts_dir = registry.config.artifact_root / "v2"
    report = run_vectors(
        registry,
        args.vectors,
        providers=providers,
        roles=roles,
        sections=sections,
        tasks=tasks,
        spec=args.spec,
        compare=args.compare,
        judges_only=args.judges_only,
        rules=_rules(),
        artifacts_dir=artifacts_dir,
        progress=emit,
    )
    json_path = write_vector_matrix(artifacts_dir / report["run_id"], report)
    if args.markdown_out:
        _write_text_out(args.markdown_out, render_markdown(report))
    if emit is not None:
        emit({
            "event": "run_done",
            "ts": _now(),
            "run_id": report["run_id"],
            "exit_code": report["exit_code"],
            "report": str(json_path),
        })
    if args.full_json:
        print(json.dumps(report, indent=2))
    elif args.markdown:
        print(render_markdown(report), end="")
    else:
        print(json.dumps(_vectors_metadata(report, json_path), indent=2))
    return report["exit_code"]


def _provider_check(registry: Registry, manifest_path: Path) -> int:
    """Level 0 for one provider: hello, declared roles, then the vector tier with the kit's judges."""

    manifest = ProviderManifest.load(manifest_path)
    reason = registry._missing(manifest)
    entry = ProviderEntry(manifest, reason is None, reason)
    registry = Registry(registry.repo, registry.config, {**registry.providers, manifest.id: entry})
    if not entry.installed:
        print(json.dumps({"provider": manifest.id, "installed": False, "reason": reason}, indent=2))
        return 2
    hello = _hello(registry, entry)
    if hello["status"] != "ok":
        print(json.dumps({"provider": manifest.id, "hello": hello}, indent=2))
        return 2
    kit = [e.manifest.id for e in registry.installed() if e.manifest.kit]
    judges = vector_tier.judges_of(registry, [*kit, manifest.id])
    report = vector_tier.run(
        registry,
        vector_tier.default_path(registry),
        subjects=[manifest.id],
        judges=judges,
        judges_only=not set(manifest.roles) & set(vector_tier.WORKFLOW_ROLES),
        rules=_rules(),
        artifacts_dir=registry.config.artifact_root / "v2",
    )
    json_path = write_vector_matrix(registry.config.artifact_root / "v2" / report["run_id"], report)
    roles = vector_tier.role_verdicts(report, entry)
    for role in hello["missing_roles"]:
        roles[role] = "missing from hello"
    summary = {
        "provider": manifest.id,
        "hello": "ok",
        "missing_roles": hello["missing_roles"],
        "roles": roles,
        "judges": judges,
        **_vectors_metadata(report, json_path),
    }
    print(json.dumps(summary, indent=2))
    failed = hello["missing_roles"] or any(v == "fails" for v in roles.values())
    return 1 if failed else 0


def _kit_checkouts(registry: Registry) -> tuple[str, ...]:
    """The baseline kit's checkouts: each kit provider's. tx-verify has no checkout of its own,
    and spdk's build plan builds it, so it comes along with the spdk checkout."""

    return tuple(dict.fromkeys(
        entry.manifest.checkout for entry in registry.providers.values()
        if entry.manifest.kit and entry.manifest.checkout is not None
    ))


def _init(args: argparse.Namespace) -> int:
    """Fetch and build the kit's checkouts; with --dry-run, print the steps instead."""

    config = load_config(args.config)
    names = _kit_checkouts(Registry.load(REPO_ROOT, config))
    sources = REPO_ROOT / "sources.yaml"
    checkouts_dir = REPO_ROOT / ".checkouts"
    if args.dry_run:
        steps = plan_fetch(config, sources, checkouts_dir, args.in_place, names)
        print(json.dumps({
            "fetch": [{"checkout": step.name, "url": step.source["url"],
                       "revision": step.revision, "path": str(step.dest)} for step in steps],
            "build": list(names),
        }, indent=2))
        return 0
    out, fetched = fetch(args.config, sources, checkouts_dir, args.in_place, names)
    built = build(load_config(out), names)
    print(json.dumps({"config": str(out), "fetched": fetched, "built": built}, indent=2))
    return 0


def _load_report(path: Path) -> dict:
    try:
        report = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigurationError(f"failed to read {path}: {exc}") from exc
    validate_report(report)
    return report


def _vector_impact(registry: Registry, args: argparse.Namespace) -> int:
    judges = args.judges.split(",") if args.judges else None
    for judge_id in judges or ():
        registry.get(judge_id)
    artifacts = registry.config.artifact_root / "v2"
    before, after, runner = vector_impact(
        registry,
        args.before,
        args.after,
        spec=args.spec,
        judges=judges,
        judges_only=args.judges_only,
        runner=args.runner,
        nest_task=args.nested_task,
        rules=_rules(),
        artifacts_dir=artifacts,
    )
    paths = [write_vector_matrix(artifacts / report["run_id"], report) for report in (before, after)]
    if args.markdown_out:
        _write_text_out(args.markdown_out, render_markdown(after))
    if args.json:
        print(json.dumps({
            "before": str(paths[0]),
            "after": str(paths[1]),
            "comparison": after["comparison"],
            "runner": runner,
        }, indent=2))
    elif args.markdown:
        print(render_markdown(after), end="")
    else:
        print(render_impact(before, after, runner))
        print(f"\nReports: {paths[0]}\n         {paths[1]}")
    regressions = (after.get("comparison") or {}).get("totals", {}).get("regressions", 0)
    return 1 if regressions > 0 else 0


def _vectors_diff(args: argparse.Namespace) -> int:
    """Diff two vector reports already on disk, paired by stable vector key."""

    try:
        before, after = load_vector_report(args.before), load_vector_report(args.after)
    except InteropError as exc:
        print(f"sp-interop: {exc}", file=sys.stderr)
        return 2
    comparison = diff_matrices(before, after)
    if args.markdown_out:
        _write_text_out(args.markdown_out, render_comparison_markdown(comparison))
    if args.json:
        print(json.dumps(comparison, indent=2))
    elif args.markdown:
        print(render_comparison_markdown(comparison), end="")
    else:
        print(render_impact(before, {**after, "comparison": comparison}))
    return 1 if comparison["totals"]["regressions"] > 0 else 0


def _vectors_export(args: argparse.Namespace) -> int:
    """Export a saved ``sp-interop.vector-matrix/1`` report to Markdown (or future formats)."""

    try:
        report = load_vector_report(args.report)
    except InteropError as exc:
        print(f"sp-interop: {exc}", file=sys.stderr)
        return 2
    if args.format == "markdown":
        try:
            rendered = render_markdown(report, vector_id=args.vector)
        except InteropError as exc:
            print(f"sp-interop: {exc}", file=sys.stderr)
            return 2
        if args.out:
            _write_text_out(args.out, rendered)
        else:
            print(rendered, end="")
        return 0
    print(f"sp-interop: vectors export --format {args.format} is planned for Phase 5", file=sys.stderr)
    return 2


def _compare(args: argparse.Namespace) -> int:
    """Exit 0 when every shared case matches the published run, 1 otherwise."""

    result = compare_reports(_load_report(args.report), _load_report(args.published))
    print(json.dumps(result, indent=2) if args.json else render_text(result))
    return 1 if result["different"] or not result["shared"] else 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(_normalize_vectors_argv(argv))
    if args.command == "vectors":
        if args.vectors_command == "diff":
            return _vectors_diff(args)
        if args.vectors_command == "export":
            return _vectors_export(args)
        try:
            config = load_config(args.config)
            if args.allow_dirty:
                config = replace(config, allow_dirty=True)
            registry = Registry.load(REPO_ROOT, config, include_psbtlab=args.psbtlab)
            return _vectors(registry, args)
        except InteropError as exc:
            print(f"sp-interop: {exc}", file=sys.stderr)
            return 2
    if args.command in ("provider-check", "vector-impact"):
        try:
            config = load_config(args.config)
            if args.allow_dirty:
                config = replace(config, allow_dirty=True)
            registry = Registry.load(REPO_ROOT, config, include_psbtlab=args.psbtlab)
            if args.command == "vector-impact":
                return _vector_impact(registry, args)
            return _provider_check(registry, args.manifest)
        except InteropError as exc:
            print(f"sp-interop: {exc}", file=sys.stderr)
            return 2
    if args.command == "consumer-test":
        return _consumer_test(args)
    if args.command == "vectors-diff":
        return _vectors_diff(args)
    if args.command not in ("providers", "case", "gate", "init", "compare", "fuzz", "replay",
                            "promote"):
        # Filled in by later milestones (see docs/interop-v2-design.md).
        print(f"sp-interop: {args.command}: not implemented in this milestone", file=sys.stderr)
        return 2
    try:
        if args.command == "case":
            return _case_run(args)
        if args.command == "gate":
            return _gate(args)
        if args.command == "init":
            return _init(args)
        if args.command == "compare":
            return _compare(args)
        if args.command == "fuzz":
            return _fuzz(args)
        if args.command == "replay":
            return _replay(args)
        if args.command == "promote":
            return _promote(args)
        registry = Registry.load(REPO_ROOT, load_config(args.config),
                                         include_psbtlab=args.psbtlab)
        if args.delta:
            lock = args.baseline_lock or REPO_ROOT / "baseline" / "interop.lock"
            print(json.dumps(delta(registry, args.delta, lock), indent=2))
            return 0
        return _providers(registry, args.json, args.hello)
    except InteropError as exc:
        print(f"sp-interop: {exc}", file=sys.stderr)
        return 2


def _consumer_test(args: argparse.Namespace) -> int:
    from .consumer import run_evaluation
    try:
        outcomes, flips_list = run_evaluation(
            runner_targets=args.runners,
            vector_targets=args.vectors,
            config_path=args.config,
            nest_task=args.nested_task,
        )
    except InteropError as exc:
        print(f"sp-interop consumer-test: {exc}", file=sys.stderr)
        return 2

    if args.json:
        data = {
            "outcomes": {
                f"{r}|{v}": {
                    "runner": o.runner_target,
                    "vectors": o.vectors_target,
                    "total": o.total,
                    "passed": o.passed,
                    "failed": o.failed,
                    "results": {
                        k: {"kind": vr.kind, "status": vr.status, "error": vr.error}
                        for k, vr in o.results.items()
                    },
                }
                for (r, v), o in outcomes.items()
            },
            "flips": [
                {
                    "dimension": dim,
                    "transition": trans,
                    "flips": [
                        {
                            "description": f.description,
                            "kind": f.kind,
                            "before": f.before_status,
                            "after": f.after_status,
                            "before_error": f.before_error,
                            "after_error": f.after_error,
                        }
                        for f in flist
                    ],
                }
                for dim, trans, _, flist in flips_list
            ],
        }
        print(json.dumps(data, indent=2))
        return 0

    print("")
    col_width = max(len(v) for v in args.vectors)
    col_width = max(col_width, 10)
    row_label_width = max(len(r) for r in args.runners)
    row_label_width = max(row_label_width, 12)

    header = "Runner".ljust(row_label_width) + " | " + " | ".join(v.center(col_width) for v in args.vectors)
    print(header)
    print("-" * len(header))
    for r in args.runners:
        row_str = r.ljust(row_label_width) + " | "
        cells = []
        for v in args.vectors:
            outcome = outcomes.get((r, v))
            if outcome:
                cells.append(f"{outcome.passed}/{outcome.total} passed".center(col_width))
            else:
                cells.append("-".center(col_width))
        row_str += " | ".join(cells)
        print(row_str)
    print("")

    for dim, trans, _, flist in flips_list:
        if not flist:
            continue
        print(f"Flips for {trans}:")
        for f in flist:
            print(f"  * [{f.kind}] {f.description}")
            print(f"      {f.before_status} -> {f.after_status}")
            if f.after_error:
                print(f"      Error (after): {f.after_error}")
            elif f.before_error:
                print(f"      Error (before): {f.before_error}")
        print("")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
