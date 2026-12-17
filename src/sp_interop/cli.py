"""``sp-interop`` entry point."""

from __future__ import annotations

import argparse
import base64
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
from .case import (
    CONTRIBUTION_MODES,
    INPUT_TYPES,
    SIGHASHES,
    CaseSpec,
    build_adhoc_case_spec,
)
from .compare import compare as compare_reports, render_text
from .contract import ProviderClient
from .delta import delta
from .findings import Finding, exit_code, load_rules, match
from .fuzz import OFFLINE, REGTEST, Backends, shrink, signatures, stream, write_pinned
from .generate import Catalog, coverage_gaps, pairwise
from .hops import TX_VERIFY, judge_ids, run_case
from .manifest import ProviderEntry, ProviderManifest, Registry, missing_roles
from .pool import Pool
from .prevouts import backend_for
from .projects import (
    projects_build,
    projects_check,
    projects_check_all,
    projects_init,
    projects_internal_test,
    projects_internal_test_all,
    projects_revisions,
    projects_status,
    projects_switch,
    render_build_text,
    render_check_text,
    render_internal_test_text,
    render_init_text,
    render_revisions_text,
    render_status_text,
    render_switch_text,
)
from .source import source_of
from .report import build_report, validate_report, write_report, write_vector_matrix

REPO_ROOT = Path(__file__).resolve().parents[2]


def _add_interop_gate_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--project", required=True)
    parser.add_argument("--budget", default="10m",
                        help="stop starting cases after this, e.g. 90s, 10m")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--chain", choices=(OFFLINE, REGTEST))
    parser.add_argument("--spend", action="store_true",
                        help="restrict gate cases to BIP-376 spend scenarios")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the cases and gaps; run nothing")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--progress-json", action="store_true")


def _add_interop_run_args(parser: argparse.ArgumentParser, *, require_spec: bool = False) -> None:
    if require_spec:
        parser.add_argument("spec", type=Path)
    else:
        parser.add_argument("spec", nargs="?", type=Path, help="optional declarative CASE_SPEC.yaml")
        parser.add_argument("--coordinator", metavar="ID", help="coordinator provider id for ad-hoc chain")
        parser.add_argument("--signer", action="extend", nargs="+", metavar="ID",
                            help="signer provider id(s) for ad-hoc chain (repeatable or comma-separated)")
        parser.add_argument("--resolver", metavar="TARGET",
                            help="'coordinator' or participant name (e.g. alice, bob)")
        parser.add_argument("--finalizer", metavar="ID", help="finalizer provider id")
        parser.add_argument("--extractor", metavar="ID", help="extractor provider id")
        parser.add_argument("--receiver", action="extend", nargs="+", metavar="ID",
                            help="receiver provider id(s) (repeatable or comma-separated)")
        parser.add_argument("--spend", metavar="ID", help="BIP-376 spender provider id")
        parser.add_argument("--input-type", choices=INPUT_TYPES, default="p2wpkh",
                            help="input script type for ad-hoc chain")
        parser.add_argument("--sighash", choices=SIGHASHES, default="all",
                            help="input sighash for ad-hoc chain")
        parser.add_argument("--mode", choices=CONTRIBUTION_MODES, default="per-input",
                            help="contribution mode for ad-hoc chain")
        parser.add_argument("--seed", type=int, default=0, help="seed for ad-hoc chain")
    parser.add_argument("--chain", choices=(OFFLINE, REGTEST))
    parser.add_argument("--judges", help="comma list of judge provider ids (default: the case's)")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--progress-json", action="store_true")


def _add_interop_fuzz_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--budget", required=True,
                        help="stop starting cases after this, e.g. 90s, 10m")
    parser.add_argument("--chain", choices=(OFFLINE, REGTEST),
                        help="run every case on the named chain backend")
    parser.add_argument("--regtest-sample", type=float, default=0.0, metavar="F",
                        help="fraction of offline cases run on regtest instead (0 to 1)")
    parser.add_argument("--max-cases", type=int, help="stop after this many cases")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--progress-json", action="store_true")


def _add_interop_replay_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("report", type=Path)
    parser.add_argument("case")
    parser.add_argument("--chain", choices=(OFFLINE, REGTEST),
                        help="backend (default: the one the case ran on)")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--progress-json", action="store_true")


def _add_interop_promote_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("report", type=Path)
    parser.add_argument("case")
    parser.add_argument("--name", help="pinned case name (default: the case id)")
    parser.add_argument("--json", action="store_true")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sp-interop")
    parser.add_argument("--config", type=Path, default=Path("interop.yaml"))
    parser.add_argument("--allow-dirty", action="store_true")
    parser.add_argument("--psbtlab", action="store_true",
                        help="also load the opt-in psbt-lab bridge providers")
    commands = parser.add_subparsers(dest="command", required=True)
    projects = commands.add_parser("projects", help="inspect, build, switch, and check projects")
    projects_commands = projects.add_subparsers(dest="projects_command", required=True)
    p_status = projects_commands.add_parser(
        "status", help="show installed state, checkout vs tested revision, and stale builds")
    p_status.add_argument("ids", nargs="*", metavar="ID",
                          help="optional project or checkout IDs (default: all providers)")
    p_status.add_argument("--hello", action="store_true",
                          help="start each installed provider and verify hello capabilities")
    p_status.add_argument("--remote", action="store_true",
                          help="compare each checkout with its tracked branch and PR (network, no fetch)")
    p_status.add_argument("--json", action="store_true")
    p_build = projects_commands.add_parser(
        "build", help="build project artifacts and refresh content-addressed build stamps")
    p_build.add_argument("ids", nargs="*", metavar="ID", help="buildable project ID(s)")
    p_build.add_argument("--all", dest="build_all", action="store_true",
                         help="build all buildable projects with present checkouts")
    p_build.add_argument("--json", action="store_true")
    p_build.add_argument("--progress-json", action="store_true",
                         help="stream build_log NDJSON events on stderr")
    p_revs = projects_commands.add_parser(
        "revisions", help="list selectable branches, bookmarks, tags, PR refs, and commits")
    p_revs.add_argument("id", metavar="ID", help="project or checkout ID (or alias like bips, generator)")
    p_revs.add_argument("--limit", type=int, default=25, metavar="N",
                        help="maximum number of revisions to return (default: 25)")
    p_revs.add_argument("--json", action="store_true")
    p_switch = projects_commands.add_parser(
        "switch", help="switch a project checkout to a revision and optionally rebuild")
    p_switch.add_argument("id", metavar="ID", help="project or checkout ID")
    p_switch.add_argument("rev", metavar="REV", help="branch, bookmark, tag, change ID, or commit SHA")
    p_switch.add_argument("--build", dest="do_build", action="store_true",
                          help="rebuild the project after switching")
    p_switch.add_argument("--force", action="store_true",
                          help="switch even if the working tree has uncommitted changes")
    p_switch.add_argument("--json", action="store_true")
    p_switch.add_argument("--progress-json", action="store_true",
                          help="stream build_log NDJSON events on stderr when --build is set")
    p_check = projects_commands.add_parser(
        "check", help="Level 0 provider verification (manifest, hello, revision, vector smoke)")
    p_check.add_argument("target", metavar="ID_OR_MANIFEST", nargs="?",
                         help="provider ID or path to a provider manifest YAML")
    p_check.add_argument("--all", action="store_true",
                         help="check every installed project that plays a scored role, in one vector run")
    p_check.add_argument("--json", action="store_true")
    p_check.add_argument("--progress-json", action="store_true",
                         help="stream vector progress NDJSON events on stderr")
    p_internal = projects_commands.add_parser(
        "internal-test", help="run a project's own silent payment tests")
    p_internal.add_argument("id", metavar="ID", nargs="?",
                            help="project ID: coldcard, embit, jade, krux or seedsigner")
    p_internal.add_argument("--all", action="store_true", help="run every project's internal test in turn")
    p_internal.add_argument("--json", action="store_true")
    p_internal.add_argument("--progress-json", action="store_true",
                            help="stream test output lines as NDJSON events on stderr")
    p_init = projects_commands.add_parser("init", help="fetch and build baseline kit checkouts")
    p_init.add_argument("--kit", action="store_true",
                        help="initialize baseline kit checkouts (default behavior)")
    p_init.add_argument("--dry-run", action="store_true",
                        help="print the fetch and build plan without running it")
    p_init.add_argument("--in-place", action="store_true",
                        help="clone into the configured checkout paths instead of .checkouts/")
    p_init.add_argument("--json", action="store_true")
    providers = commands.add_parser("providers", help="compatibility alias for `projects status`")
    providers.add_argument("--json", action="store_true")
    providers.add_argument("--hello", action="store_true",
                           help="start each installed provider and show its capabilities")
    providers.add_argument("--delta", metavar="ID",
                           help="compare one provider's checkout with its build stamp and the baseline lock")
    providers.add_argument("--baseline-lock", type=Path,
                           help="lock that --delta compares against (default baseline/interop.lock)")
    interop = commands.add_parser("interop", help="end-to-end multi-party interoperability workflows")
    interop_commands = interop.add_subparsers(dest="interop_command", required=True)
    _add_interop_gate_args(interop_commands.add_parser("gate", help="pairwise rows for one provider"))
    _add_interop_run_args(interop_commands.add_parser("run", help="run a case YAML or ad-hoc role chain"))
    _add_interop_replay_args(interop_commands.add_parser("replay", help="re-run one case from a report"))
    _add_interop_promote_args(interop_commands.add_parser("promote", help="write a report's case to cases/pinned/"))
    _add_interop_fuzz_args(interop_commands.add_parser("fuzz", help="seeded random multi-party cases"))
    i_export = interop_commands.add_parser(
        "export-finding", help="export a case's finding as a candidate BIP-375 vector")
    i_export.add_argument("report", type=Path)
    i_export.add_argument("case")
    i_export.add_argument("--format", required=True, choices=("bip-vector", "silentwitness"))
    i_export.add_argument("--out", type=Path, metavar="PATH")
    case = commands.add_parser("case", help="compatibility alias for `interop run`")
    case_commands = case.add_subparsers(dest="case_command", required=True)
    _add_interop_run_args(case_commands.add_parser("run"), require_spec=True)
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
                       help="compare the current project revision against baseline ID@REV on the same vector set")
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
    _add_interop_gate_args(commands.add_parser("gate", help="compatibility alias for `interop gate`"))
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
    _add_interop_fuzz_args(commands.add_parser("fuzz", help="compatibility alias for `interop fuzz`"))
    _add_interop_replay_args(commands.add_parser("replay", help="compatibility alias for `interop replay`"))
    _add_interop_promote_args(commands.add_parser("promote", help="compatibility alias for `interop promote`"))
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
    ui = commands.add_parser("ui", help="launch the desktop UI or local HTTP+SSE backend")
    ui.add_argument("--browser", action="store_true",
                    help="start local server and open in the default web browser")
    ui.add_argument("--serve-only", action="store_true",
                    help="run local HTTP+SSE server without launching a desktop window")
    ui.add_argument("--port", type=int, default=0,
                    help="TCP port on 127.0.0.1 (default: 0 for ephemeral port)")
    ui.add_argument("--print-url", action="store_true",
                    help="print http://127.0.0.1:<port> to stdout when ready")
    ui.add_argument("--build-app", action="store_true",
                    help="build desktop/BIP375 Interop.app without launching it")
    ui.add_argument("--install-app", action="store_true",
                    help="build and install ~/Applications/BIP375 Interop.app")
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


def _build_run_spec(args, registry: Registry) -> CaseSpec:
    spec_path = getattr(args, "spec", None)
    coordinator = getattr(args, "coordinator", None)
    signers = _split_csv(getattr(args, "signer", None))
    resolver = getattr(args, "resolver", None)
    finalizer = getattr(args, "finalizer", None)
    extractor = getattr(args, "extractor", None)
    receivers = _split_csv(getattr(args, "receiver", None))
    spend = getattr(args, "spend", None)
    adhoc_flags = any(x is not None for x in (
        coordinator, signers, resolver, finalizer, extractor, receivers, spend,
    ))
    if spec_path is not None and adhoc_flags:
        raise ConfigurationError("cannot combine a case YAML file with ad-hoc role-chain flags")
    if spec_path is not None:
        return CaseSpec.from_yaml(spec_path)
    if not adhoc_flags:
        raise ConfigurationError("provide either a CASE_SPEC.yaml file or --coordinator and --signer flags")
    if not coordinator:
        raise ConfigurationError("ad-hoc interop run requires --coordinator")
    if not signers:
        raise ConfigurationError("ad-hoc interop run requires at least one --signer")
    return build_adhoc_case_spec(
        coordinator=coordinator,
        signers=signers,
        resolver=resolver,
        finalizer=finalizer,
        extractor=extractor,
        receivers=receivers,
        spend=spend,
        judges=tuple(args.judges.split(",")) if args.judges else "all",
        input_type=getattr(args, "input_type", "p2wpkh"),
        sighash=getattr(args, "sighash", "all"),
        mode=getattr(args, "mode", "per-input"),
        seed=getattr(args, "seed", 0),
        registry=registry,
    )


def _projects_section(registry: Registry, pool: Pool, used) -> dict:
    result = {}
    for provider_id in used:
        entry = registry.providers.get(provider_id)
        if entry is None:
            continue
        raw_impl = pool.implementations.get(provider_id)
        src = source_of(registry, entry, raw_impl)
        impl = None
        if isinstance(raw_impl, dict):
            impl = {
                "name": raw_impl.get("name"),
                "version": raw_impl.get("version"),
                "source_revision": raw_impl.get("sourceRevision") or raw_impl.get("source_revision"),
                "artifact_digest": raw_impl.get("artifactDigest") or raw_impl.get("artifact_digest"),
            }
        checkout = None
        if entry.manifest.checkout is not None:
            checkout = {
                "name": entry.manifest.checkout,
                "head_revision": src.get("revision"),
                "dirty": src.get("dirty"),
                "stale": src.get("stale"),
            }
        result[provider_id] = {
            "installed": entry.installed,
            "kit": entry.manifest.kit,
            "implementation": impl,
            "checkout": checkout,
            "capabilities": pool.capabilities.get(provider_id),
            "missing_roles": list(pool.missing_roles.get(provider_id, ())),
        }
    return result


def _emit_run_done(emit, run_id: str, code: int, json_path: Path) -> None:
    if emit is not None:
        emit({
            "event": "run_done",
            "ts": _now(),
            "run_id": run_id,
            "exit_code": code,
            "report": str(json_path),
        })


def _case_run(args) -> int:
    config = load_config(args.config)
    if args.allow_dirty:
        config = replace(config, allow_dirty=True)
    registry = Registry.load(REPO_ROOT, config, include_psbtlab=args.psbtlab)
    spec = _build_run_spec(args, registry)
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
    rules = _rules()
    checkouts = _checkout_states(config, [
        registry.providers[provider_id].manifest.checkout
        for provider_id in used
        if provider_id in registry.providers and registry.providers[provider_id].installed
    ])
    started = _now()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)
    run_dir = config.artifact_root / "runs" / run_id
    emit = _progress if args.progress_json else None
    backend = backend_for(args.chain or OFFLINE, args.config)
    pool = Pool(registry, log_dir=run_dir / "logs")
    try:
        case = run_case(spec, registry, backend, run_dir, pool, emit, judges=override)
    finally:
        pool.close_all()
        backend.close()
    matches = _match_case(case, rules)
    code = exit_code(matches, rules, full_run=False)
    mode = "run" if args.command == "interop" else "case"
    report = build_report(
        run_id=run_id, mode=mode, started=started, finished=_now(),
        backend=backend.name, profile=None, checkouts=checkouts,
        providers=_providers_section(registry, pool, used),
        projects=_projects_section(registry, pool, used),
        cases=[case], exit_code=code, rules=rules,
    )
    json_path, html_path = write_report(run_dir, report)
    if args.command == "interop":
        _emit_run_done(emit, run_id, code, json_path)
    print(json.dumps({
        "run_id": run_id, "report": str(json_path), "html": str(html_path),
        "case": case["id"], "status": case["status"],
        "overview": {"verdict": report["overview"]["verdict"]},
        "summary": report["summary"], "exit_code": code,
    }, indent=2))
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
    if getattr(args, "spend", False):
        spenders = Catalog.of(registry).spenders
        if not spenders:
            raise ConfigurationError("--spend requested, but no installed provider claims spend with bip376")
        cases = [case for case in cases if case.spend is not None]
    gaps = coverage_gaps(registry, args.project, args.seed)
    if args.dry_run:
        print(json.dumps({"project": args.project, "seed": args.seed,
                          "cases": [case.to_dict() for case in cases], "gaps": gaps}, indent=2))
        return 0
    budget = _budget_seconds(args.budget)
    rules = _rules()
    used = []
    for case in cases:
        used += _case_providers(case, registry, judge_ids(case, registry))
    used = list(dict.fromkeys(used))
    checkouts = _checkout_states(config, [
        registry.providers[provider_id].manifest.checkout
        for provider_id in used
        if provider_id in registry.providers and registry.providers[provider_id].installed
    ])
    started = _now()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)
    run_dir = config.artifact_root / "runs" / run_id
    emit = _progress if args.progress_json else None
    backend = backend_for(args.chain or OFFLINE, args.config)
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
    report = build_report(
        run_id=run_id, mode="gate", started=started, finished=_now(),
        backend=backend.name, profile=None, checkouts=checkouts,
        providers=_providers_section(registry, pool, used),
        projects=_projects_section(registry, pool, used),
        cases=done, gaps=gaps, not_run=not_run, exit_code=code, rules=rules,
    )
    json_path, html_path = write_report(run_dir, report)
    if emit is not None:
        emit({"event": "run", "cases": len(done), "not_run": len(not_run)})
        if args.command == "interop":
            _emit_run_done(emit, run_id, code, json_path)
    print(json.dumps({
        "run_id": run_id, "report": str(json_path), "html": str(html_path),
        "overview": {"verdict": report["overview"]["verdict"]},
        "summary": report["summary"], "exit_code": code,
    }, indent=2))
    return code


def _progress(event: dict) -> None:
    payload = event if "ts" in event else {"ts": _now(), **event}
    print(json.dumps(payload, separators=(",", ":")), file=sys.stderr, flush=True)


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
    if args.chain == REGTEST:
        if sample:
            raise ConfigurationError("--chain regtest already runs every case on regtest")
        sample = 1.0
    elif args.chain == OFFLINE and sample:
        raise ConfigurationError("--chain offline cannot be combined with --regtest-sample")
    registry = Registry.load(REPO_ROOT, config, include_psbtlab=args.psbtlab)
    rules = _rules()
    checkouts = _checkout_states(config,
                                 [entry.manifest.checkout for entry in registry.installed()])
    started = _now()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)
    run_dir = config.artifact_root / "runs" / run_id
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
    used_unique = list(dict.fromkeys(used))
    fuzz_meta = {"seed": args.seed, "budget": args.budget, "max_cases": args.max_cases,
                 "regtest_sample": sample, "stopped": stopped}
    report = build_report(
        run_id=run_id, mode="fuzz", started=started, finished=_now(),
        backend=_backend_label(done), profile=None, checkouts=checkouts,
        providers=_providers_section(registry, pool, used_unique),
        projects=_projects_section(registry, pool, used_unique),
        cases=done, fuzz=fuzz_meta, exit_code=code, rules=rules,
    )
    json_path, html_path = write_report(run_dir, report)
    if emit is not None:
        emit({"event": "run", "cases": len(done), "stopped": stopped})
        if args.command == "interop":
            _emit_run_done(emit, run_id, code, json_path)
    print(json.dumps({
        "run_id": run_id, "report": str(json_path), "html": str(html_path),
        "overview": {"verdict": report["overview"]["verdict"]},
        "summary": report["summary"], "exit_code": code,
    }, indent=2))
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
    run_dir = config.artifact_root / "runs" / run_id
    emit = _progress if getattr(args, "progress_json", False) else None
    backends = Backends(args.config)
    pool = Pool(registry, log_dir=run_dir / "logs")
    try:
        case = run_case(spec, registry, backends.get(chain), run_dir, pool, emit)
    finally:
        pool.close_all()
        backends.close()
    case["backend"] = chain
    code = exit_code(_match_case(case, rules), rules, full_run=False)
    report = build_report(
        run_id=run_id, mode="replay", started=started, finished=_now(),
        backend=chain, profile=None, checkouts=checkouts,
        providers=_providers_section(registry, pool, used),
        projects=_projects_section(registry, pool, used),
        cases=[case], replay_of={"run_id": source["run_id"], "case": args.case},
        exit_code=code, rules=rules,
    )
    json_path, html_path = write_report(run_dir, report)
    if args.command == "interop":
        _emit_run_done(emit, run_id, code, json_path)
    print(json.dumps({
        "run_id": run_id, "report": str(json_path), "html": str(html_path),
        "case": case["id"], "status": case["status"],
        "original_status": original["status"],
        "reproduced": (case["status"], signatures(case))
        == (original["status"], signatures(original)),
        "overview": {"verdict": report["overview"]["verdict"]},
        "summary": report["summary"], "exit_code": code,
    }, indent=2))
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


_VECTOR_TASKS = {"contribute": "sign", "resolve": "sign", "sign": "sign",
                  "finalize": "finalize", "extract": "extract"}


def bip_vector_entry(report: dict, case: dict, case_dir: Path) -> dict:
    """A candidate BIP-375 vector entry from a case's first finding that has a PSBT.

    A judge finding exports the PSBT the judges voted on, as a (fail_)deserialize vector.
    A provider error exports the PSBT the provider was given, as a vector for its role.
    The section follows bip375-reference's vote on that PSBT; without one it is left to
    the author ("task": null).
    """

    hops = {hop["n"]: hop for hop in case["hops"]}
    for finding in case.get("findings") or []:
        hop = hops.get(finding.get("hop"))
        if hop is None:
            continue
        if finding["class"] == "provider-error":
            source_hop = hops.get(hop["n"] - 1)
            task = _VECTOR_TASKS.get(hop["role"], "deserialize")
        else:
            source_hop = hop
            task = "deserialize"
        if source_hop is None or not source_hop.get("artifact"):
            continue
        votes = source_hop.get("votes") or []
        reference = next((v["verdict"] for v in votes if v["judge"] == "bip375-reference"), None)
        if reference == "reject":
            task = "fail_" + task
        elif reference != "accept":
            task = None
        psbt = (case_dir / source_hop["artifact"]).read_bytes()
        reference_impl = ((report.get("providers") or {}).get("bip375-reference") or {}).get("implementation") or {}
        return {
            "description": f"{finding['class']}: {finding['reason']}",
            "task": task,
            "psbt": base64.b64encode(psbt).decode(),
            "supplementary": {"interop": {
                "run_id": report["run_id"], "case": case["id"], "hop": hop["n"],
                "role": hop["role"], "provider": hop["provider"], "class": finding["class"],
                "votes": votes,
                # The task's fail_ prefix rests on this reference revision's vote.
                "reference_revision": reference_impl.get("sourceRevision"),
            }},
        }
    raise ConfigurationError(f"case {case['id']} has no finding with a PSBT to export")


def _export_finding(args) -> int:
    source = _load_report(args.report)
    case = _report_case(source, args.case)
    if args.format == "silentwitness":
        # TODO: silentwitness defines cases as Python Case objects in code and has no
        # case file to import, so there is no stable format to emit yet.
        print("sp-interop: interop export-finding --format silentwitness is not implemented",
              file=sys.stderr)
        return 2
    entry = bip_vector_entry(source, case, args.report.parent / case["id"])
    rendered = json.dumps(entry, indent=2) + "\n"
    if args.out:
        _write_text_out(args.out, rendered)
    else:
        print(rendered, end="")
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
    providers = _split_csv(args.provider)
    roles = _split_csv(args.role)
    sections = _split_csv(args.section)
    tasks = _split_csv(args.task)
    for provider_id in providers or ():
        registry.get(provider_id)
    emit = _progress if args.progress_json else None
    artifacts_dir = registry.config.artifact_root / "runs"
    report = run_vectors(
        registry,
        args.vectors,
        providers=providers,
        roles=roles,
        sections=sections,
        tasks=tasks,
        spec=args.spec,
        compare=args.compare,
        compare_provider=args.compare_provider,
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
        artifacts_dir=registry.config.artifact_root / "runs",
    )
    json_path = write_vector_matrix(registry.config.artifact_root / "runs" / report["run_id"], report)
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
    artifacts = registry.config.artifact_root / "runs"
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
    # TODO: a vector row is already a BIP vector, and silentwitness has no case file
    # format; decide what these formats should emit for a vector report.
    print(f"sp-interop: vectors export --format {args.format} is not implemented", file=sys.stderr)
    return 2


def _compare(args: argparse.Namespace) -> int:
    """Exit 0 when every shared case matches the published run, 1 otherwise."""

    result = compare_reports(_load_report(args.report), _load_report(args.published))
    print(json.dumps(result, indent=2) if args.json else render_text(result))
    return 1 if result["different"] or not result["shared"] else 0


def _projects(args: argparse.Namespace) -> int:
    sub = args.projects_command
    if sub == "init":
        payload, code = projects_init(
            REPO_ROOT,
            args.config,
            dry_run=args.dry_run,
            in_place=args.in_place,
        )
        print(json.dumps(payload, indent=2) if args.json else render_init_text(payload))
        return code

    config = load_config(args.config)
    if args.allow_dirty:
        config = replace(config, allow_dirty=True)
    registry = Registry.load(REPO_ROOT, config, include_psbtlab=args.psbtlab)

    if sub == "status":
        payload = projects_status(registry, args.ids, run_hello=args.hello, remote=args.remote)
        print(json.dumps(payload, indent=2) if args.json else render_status_text(payload))
        return 0
    if sub == "build":
        emit = _progress if args.progress_json else None
        payload, code = projects_build(
            registry,
            args.ids,
            build_all=args.build_all,
            progress=emit,
        )
        print(json.dumps(payload, indent=2) if args.json else render_build_text(payload))
        return code
    if sub == "revisions":
        payload = projects_revisions(registry, args.id, limit=args.limit)
        print(json.dumps(payload, indent=2) if args.json else render_revisions_text(payload))
        return 0
    if sub == "switch":
        emit = _progress if args.progress_json else None
        payload, code = projects_switch(
            registry,
            args.id,
            args.rev,
            do_build=args.do_build,
            force=args.force,
            progress=emit,
        )
        print(json.dumps(payload, indent=2) if args.json else render_switch_text(payload))
        return code
    if sub == "check":
        emit = _progress if args.progress_json else None
        if args.all == bool(args.target):
            raise ConfigurationError("give one project to check, or --all")
        if args.all:
            payload, code = projects_check_all(
                registry, rules=_rules(), artifacts_dir=registry.config.artifact_root / "runs", progress=emit)
            print(json.dumps(payload, indent=2) if args.json else "\n\n".join(
                render_check_text(item["result"]) for item in payload["projects"].values()))
            return code
        payload, code = projects_check(
            registry,
            args.target,
            rules=_rules(),
            artifacts_dir=registry.config.artifact_root / "runs",
            progress=emit,
        )
        print(json.dumps(payload, indent=2) if args.json else render_check_text(payload))
        return code
    if sub == "internal-test":
        emit = _progress if args.progress_json else None
        if args.all == bool(args.id):
            raise ConfigurationError("give one project to test, or --all")
        if args.all:
            payload, code = projects_internal_test_all(registry, progress=emit)
            print(json.dumps(payload, indent=2) if args.json else "\n\n".join(
                render_internal_test_text(item["result"]) for item in payload["projects"].values()))
            return code
        payload, code = projects_internal_test(registry, args.id, progress=emit)
        print(json.dumps(payload, indent=2) if args.json else render_internal_test_text(payload))
        return code
    raise ConfigurationError(f"unknown projects subcommand {sub!r}")


def _load_desktop_builder():
    import importlib.util
    builder_path = REPO_ROOT / "desktop" / "build_app.py"
    if not builder_path.is_file():
        raise ConfigurationError(f"missing desktop app builder: {builder_path}")
    spec = importlib.util.spec_from_file_location("sp_interop_desktop_build", builder_path)
    if spec is None or spec.loader is None:
        raise ConfigurationError(f"cannot load desktop app builder: {builder_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ui(args: argparse.Namespace) -> int:
    import os
    import subprocess
    from .server import ServerContext, serve_forever

    if args.build_app:
        builder = _load_desktop_builder()
        app_path = builder.build_app(REPO_ROOT, force=True)
        print(str(app_path))
        return 0

    if args.install_app:
        builder = _load_desktop_builder()
        dest = builder.install_app(REPO_ROOT, force=True)
        print(str(dest))
        return 0

    config_path = args.config if args.config.is_absolute() else (REPO_ROOT / args.config)
    context = ServerContext(
        repo_root=REPO_ROOT,
        config_path=config_path,
        include_psbtlab=args.psbtlab,
    )

    if args.serve_only:
        return serve_forever(
            port=args.port,
            print_url=args.print_url,
            open_browser=False,
            context=context,
        )

    if args.browser or sys.platform != "darwin":
        return serve_forever(
            port=args.port,
            print_url=args.print_url,
            open_browser=True,
            context=context,
        )

    builder = _load_desktop_builder()
    app_path = builder.build_app(REPO_ROOT, force=False)
    env = dict(os.environ)
    env["SP_INTEROP_REPO"] = str(REPO_ROOT)
    subprocess.run(["open", "-a", str(app_path)], env=env, check=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(_normalize_vectors_argv(argv))
    if args.command == "ui":
        try:
            return _ui(args)
        except (InteropError, RuntimeError, FileNotFoundError, OSError) as exc:
            print(f"sp-interop: {exc}", file=sys.stderr)
            return 2
    if args.command == "projects":
        try:
            return _projects(args)
        except InteropError as exc:
            print(f"sp-interop: {exc}", file=sys.stderr)
            return 2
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
    if args.command not in ("interop", "providers", "case", "gate", "init", "compare", "fuzz",
                            "replay", "promote"):
        print(f"sp-interop: {args.command}: not implemented", file=sys.stderr)
        return 2
    try:
        if args.command == "interop":
            handlers = {
                "gate": _gate,
                "run": _case_run,
                "replay": _replay,
                "promote": _promote,
                "fuzz": _fuzz,
                "export-finding": _export_finding,
            }
            return handlers[args.interop_command](args)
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
