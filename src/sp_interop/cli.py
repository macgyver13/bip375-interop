"""``sp-interop`` entry point."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from bip375_interop.config import load_config
from bip375_interop.errors import InteropError

from .contract import ProviderClient
from .manifest import ProviderEntry, Registry, missing_roles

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


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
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
