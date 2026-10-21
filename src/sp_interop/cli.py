"""``sp-interop`` entry point."""

from __future__ import annotations

import argparse
import json
import secrets
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from bip375_interop.checkouts import inspect_checkout
from bip375_interop.config import load_config
from bip375_interop.errors import InteropError

from .case import CaseSpec
from .contract import ProviderClient
from .findings import Finding, exit_code, load_rules, match
from .hops import TX_VERIFY, judge_ids, run_case
from .manifest import ProviderEntry, Registry, missing_roles
from .pool import Pool
from .prevouts import backend_for
from .report import build_report, write_report

REPO_ROOT = Path(__file__).resolve().parents[2]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sp-interop")
    parser.add_argument("--config", type=Path, default=Path("interop.yaml"))
    parser.add_argument("--allow-dirty", action="store_true")
    commands = parser.add_subparsers(dest="command", required=True)
    providers = commands.add_parser("providers", help="list providers and their installed state")
    providers.add_argument("--json", action="store_true")
    providers.add_argument("--hello", action="store_true",
                           help="start each installed provider and show its capabilities")
    case = commands.add_parser("case", help="run one case spec")
    case_commands = case.add_subparsers(dest="case_command", required=True)
    run = case_commands.add_parser("run")
    run.add_argument("spec", type=Path)
    run.add_argument("--chain", choices=("regtest",))
    run.add_argument("--progress-json", action="store_true")
    run.add_argument("--judges", help="comma list of judge provider ids (default: the case's)")
    vectors = commands.add_parser("vectors", help="BIP-375 vector tier")
    vectors.add_argument("--provider")
    vectors.add_argument("--vectors", type=Path)
    check = commands.add_parser("provider-check", help="Level 0 for one provider")
    check.add_argument("manifest", type=Path)
    gate = commands.add_parser("gate", help="pairwise rows for one provider")
    gate.add_argument("--project", required=True)
    gate.add_argument("--budget", default="10m")
    gate.add_argument("--chain", choices=("regtest",))
    init = commands.add_parser("init", help="fetch and build kit checkouts")
    init.add_argument("--kit", action="store_true")
    compare = commands.add_parser("compare", help="diff against a published matrix")
    compare.add_argument("report", type=Path)
    compare.add_argument("--published", type=Path, required=True)
    fuzz = commands.add_parser("fuzz", help="seeded random cases")
    fuzz.add_argument("--seed", required=True)
    fuzz.add_argument("--budget", required=True)
    for name in ("replay", "promote"):
        sub = commands.add_parser(name)
        sub.add_argument("report", type=Path)
        sub.add_argument("case")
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
        if hello and entry.installed:
            summary[provider_id]["hello"] = _hello(registry, entry)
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
             spec.finalizer, spec.extractor, *spec.receivers]
    if TX_VERIFY in registry.providers:
        named.append(TX_VERIFY)
    return list(dict.fromkeys(named))


def _case_run(args) -> int:
    config = load_config(args.config)
    if args.allow_dirty:
        config = replace(config, allow_dirty=True)
    registry = Registry.load(REPO_ROOT, config)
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
                          providers=providers, cases=[case], exit_code=code)
    json_path, html_path = write_report(run_dir, report)
    print(json.dumps({"run_id": run_id, "report": str(json_path), "html": str(html_path),
                      "case": case["id"], "status": case["status"],
                      "summary": report["summary"], "exit_code": code}, indent=2))
    return code


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command not in ("providers", "case"):
        # Filled in by later milestones (see docs/interop-v2-design.md).
        print(f"sp-interop: {args.command}: not implemented in this milestone", file=sys.stderr)
        return 2
    try:
        if args.command == "case":
            return _case_run(args)
        registry = Registry.load(REPO_ROOT, load_config(args.config))
        return _providers(registry, args.json, args.hello)
    except InteropError as exc:
        print(f"sp-interop: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
