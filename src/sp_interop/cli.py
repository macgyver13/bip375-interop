"""``sp-interop`` entry point."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from bip375_interop.config import load_config
from bip375_interop.errors import InteropError

from . import vectors as vector_tier
from .contract import ProviderClient
from .findings import load_rules
from .manifest import ProviderEntry, ProviderManifest, Registry, missing_roles
from .report import write_report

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
    vectors = commands.add_parser("vectors", help="BIP-375 vector tier")
    vectors.add_argument("--provider", action="extend", nargs="+", metavar="ID",
                         help="replay the workflow steps against these providers only")
    vectors.add_argument("--vectors", type=Path)
    vectors.add_argument("--judges-only", action="store_true",
                         help="judge the valid and invalid vectors; skip the workflow steps")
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


def _vectors_summary(report: dict, paths: tuple[Path, Path]) -> dict:
    return {"report": str(paths[0]), "html": str(paths[1]), "summary": report["summary"],
            "vectors": report["vectors"], "exit_code": report["exit_code"]}


def _rules() -> tuple:
    path = REPO_ROOT / "findings.yaml"
    return load_rules(path) if path.is_file() else ()


def _vectors(registry: Registry, args: argparse.Namespace) -> int:
    for provider_id in args.provider or ():
        registry.get(provider_id)
    path = args.vectors or vector_tier.default_path(registry)
    report = vector_tier.run(registry, path, subjects=args.provider, judges_only=args.judges_only,
                         rules=_rules(), artifacts_dir=registry.config.artifact_root / "v2")
    paths = write_report(registry.config.artifact_root / "v2" / report["run_id"], report)
    print(json.dumps(_vectors_summary(report, paths), indent=2))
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
    report = vector_tier.run(registry, vector_tier.default_path(registry), subjects=[manifest.id],
                         judges=judges,
                         judges_only=not set(manifest.roles) & set(vector_tier.WORKFLOW_ROLES),
                         rules=_rules(), artifacts_dir=registry.config.artifact_root / "v2")
    paths = write_report(registry.config.artifact_root / "v2" / report["run_id"], report)
    roles = vector_tier.role_verdicts(report["vectors"], entry)
    for role in hello["missing_roles"]:
        roles[role] = "missing from hello"
    summary = {"provider": manifest.id, "hello": "ok", "missing_roles": hello["missing_roles"],
               "roles": roles, "judges": judges, **_vectors_summary(report, paths)}
    print(json.dumps(summary, indent=2))
    failed = hello["missing_roles"] or any(v == "fails" for v in roles.values())
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command in ("vectors", "provider-check"):
        try:
            registry = Registry.load(REPO_ROOT, load_config(args.config))
            if args.command == "vectors":
                return _vectors(registry, args)
            return _provider_check(registry, args.manifest)
        except InteropError as exc:
            print(f"sp-interop: {exc}", file=sys.stderr)
            return 2
    if args.command != "providers":
        # Filled in by later milestones (see docs/interop-v2-design.md).
        name = "case run" if args.command == "case" else args.command
        print(f"sp-interop: {name}: not implemented in this milestone", file=sys.stderr)
        return 2
    try:
        registry = Registry.load(REPO_ROOT, load_config(args.config))
        return _providers(registry, args.json, args.hello)
    except InteropError as exc:
        print(f"sp-interop: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
