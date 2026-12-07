"""Provider manifests (``providers/*.yaml``) and the registry of installed providers."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

import yaml

from sp_interop.core.errors import ConfigurationError
from sp_interop.core.models import HarnessConfig

from .contract import FEATURES
from .roles import Role, roles_from_operations

KINDS = ("device", "library", "app", "validator", "node")
PYTHONS = ("harness", "btclib")
_ID = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_FIELDS = {"id", "name", "kind", "kit", "checkout", "launch", "roles", "features", "requires",
           "requires_command"}


@dataclass(frozen=True)
class Launch:
    """Either a Python module run with ``python -m`` or a literal argv."""

    python: str | None = None
    module: str | None = None
    argv: tuple[str, ...] | None = None
    env: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ProviderManifest:
    id: str
    name: str
    kind: str
    kit: bool
    checkout: str | None
    launch: Launch
    roles: tuple[Role, ...]
    features: tuple[str, ...]
    requires: tuple[str, ...] = ()
    requires_command: tuple[str, ...] = ()
    path: Path | None = None

    @classmethod
    def from_dict(cls, value: Any, path: Path | None = None) -> "ProviderManifest":
        where = f"{path}: " if path else ""

        def fail(name: str, message: str) -> ConfigurationError:
            return ConfigurationError(f"{where}provider {name}: {message}")

        if not isinstance(value, dict):
            raise ConfigurationError(f"{where}provider manifest must be a mapping")
        unknown = sorted(set(value) - _FIELDS)
        if unknown:
            raise fail(unknown[0], "unknown field")
        missing = sorted({"id", "name", "kind", "launch", "roles"} - set(value))
        if missing:
            raise fail(missing[0], "missing field")
        provider_id = value["id"]
        if not isinstance(provider_id, str) or not _ID.match(provider_id):
            raise fail("id", "must be lowercase kebab case")
        if not isinstance(value["name"], str) or not value["name"]:
            raise fail("name", "must be a non-empty string")
        if value["kind"] not in KINDS:
            raise fail("kind", f"must be one of {', '.join(KINDS)}")
        kit = value.get("kit", False)
        if not isinstance(kit, bool):
            raise fail("kit", "must be true or false")
        checkout = value.get("checkout")
        if checkout is not None and (not isinstance(checkout, str) or not checkout):
            raise fail("checkout", "must be a checkout name or null")
        roles = value["roles"]
        if not isinstance(roles, list) or not roles:
            raise fail("roles", "must be a non-empty list")
        try:
            parsed_roles = tuple(Role(item) for item in roles)
        except ValueError as exc:
            raise fail("roles", str(exc)) from exc
        if len(set(parsed_roles)) != len(parsed_roles):
            raise fail("roles", "lists a role twice")
        features = value.get("features", [])
        if not isinstance(features, list) or not set(features) <= set(FEATURES):
            raise fail("features", f"must be a list drawn from {', '.join(FEATURES)}")
        requires = value.get("requires", [])
        if not isinstance(requires, list) or not all(isinstance(item, str) and item for item in requires):
            raise fail("requires", "must be a list of paths inside the checkout or {repo}/ paths")
        # A probe argv that must exit 0 before the provider counts as installed, e.g. [docker, info].
        requires_command = value.get("requires_command", [])
        if not isinstance(requires_command, list) or not all(
                isinstance(item, str) and item for item in requires_command):
            raise fail("requires_command", "must be an argv list of strings (empty for none)")
        return cls(
            id=provider_id, name=value["name"], kind=value["kind"], kit=kit,
            checkout=checkout, launch=_parse_launch(value["launch"], fail),
            roles=parsed_roles, features=tuple(features), requires=tuple(requires),
            requires_command=tuple(requires_command), path=path,
        )

    @classmethod
    def load(cls, path: Path) -> "ProviderManifest":
        try:
            value = yaml.safe_load(path.read_text())
        except (OSError, yaml.YAMLError) as exc:
            raise ConfigurationError(f"failed to read {path}: {exc}") from exc
        return cls.from_dict(value, path)


def _parse_launch(value: Any, fail) -> Launch:
    if not isinstance(value, dict):
        raise fail("launch", "must be a mapping")
    unknown = sorted(set(value) - {"python", "module", "argv", "env"})
    if unknown:
        raise fail(f"launch.{unknown[0]}", "unknown field")
    env = value.get("env", {}) or {}
    if not isinstance(env, dict) or not all(isinstance(v, str) for v in env.values()):
        raise fail("launch.env", "must map names to strings")
    module, argv = value.get("module"), value.get("argv")
    if (module is None) == (argv is None):
        raise fail("launch", "needs exactly one of module or argv")
    if module is not None:
        if not isinstance(module, str) or not module:
            raise fail("launch.module", "must be a dotted module name")
        python = value.get("python", "harness")
        if python not in PYTHONS:
            raise fail("launch.python", f"must be one of {', '.join(PYTHONS)}")
        return Launch(python=python, module=module, env=dict(env))
    if "python" in value:
        raise fail("launch.python", "only applies to a module launch")
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        raise fail("launch.argv", "must be a non-empty list of strings")
    return Launch(argv=tuple(argv), env=dict(env))


def rust_target() -> Path:
    target = os.environ.get("CARGO_TARGET_DIR")
    return Path(target) if target else Path.home() / "work/rust-target"


@dataclass(frozen=True)
class ProviderEntry:
    manifest: ProviderManifest
    installed: bool
    reason: str | None = None


@dataclass(frozen=True)
class Registry:
    repo: Path
    config: HarnessConfig
    providers: Mapping[str, ProviderEntry]

    @classmethod
    def load(cls, repo_root: Path, harness_config: HarnessConfig,
             include_psbtlab: bool = False) -> "Registry":
        entries: dict[str, ProviderEntry] = {}
        registry = cls(repo_root, harness_config, entries)
        paths = sorted((repo_root / "providers").glob("*.yaml"))
        if include_psbtlab:
            # Opt-in psbt-lab bridge manifests, generated beside their adapters.json.
            paths += sorted((repo_root / "providers" / "psbtlab").glob("*.yaml"))
        for path in paths:
            manifest = ProviderManifest.load(path)
            if manifest.id in entries:
                raise ConfigurationError(f"{path}: provider id {manifest.id!r} is declared twice")
            reason = registry._missing(manifest)
            entries[manifest.id] = ProviderEntry(manifest, reason is None, reason)
        return registry

    def get(self, provider_id: str) -> ProviderEntry:
        try:
            return self.providers[provider_id]
        except KeyError:
            raise ConfigurationError(f"unknown provider {provider_id!r}") from None

    def installed(self) -> tuple[ProviderEntry, ...]:
        return tuple(entry for entry in self.providers.values() if entry.installed)

    def launch_argv_env(self, manifest: ProviderManifest) -> tuple[list[str], Path, dict[str, str]]:
        """argv, cwd and extra environment for starting ``manifest``'s provider."""

        values = {"repo": str(self.repo), "rust_target": str(rust_target())}
        if manifest.checkout is not None:
            values["checkout"] = str(self._checkout_path(manifest.checkout))

        def resolve(text: str) -> str:
            try:
                return text.format_map(values)
            except (KeyError, ValueError) as exc:
                raise ConfigurationError(
                    f"provider {manifest.id}: cannot resolve placeholder in {text!r}: {exc}"
                ) from None

        launch = manifest.launch
        env = {name: resolve(value) for name, value in launch.env.items()}
        if launch.module is None:
            return [resolve(arg) for arg in launch.argv], self.repo, env
        env["PYTHONPATH"] = str(self.repo / "src")
        return [str(self._python(launch.python)), "-m", launch.module], self.repo, env

    def _checkout_path(self, name: str) -> Path:
        checkout = self.config.checkouts.get(name)
        if checkout is None:
            raise ConfigurationError(f"checkout {name!r} is not configured in interop.yaml")
        return checkout.path

    def _python(self, which: str) -> Path:
        if which == "btclib":
            return self._checkout_path("btclib") / ".venv/bin/python"
        return Path(sys.executable)

    def _missing(self, manifest: ProviderManifest) -> str | None:
        """Why a provider is not installed, or None when it is."""

        if manifest.checkout is not None:
            if manifest.checkout not in self.config.checkouts:
                return f"checkout {manifest.checkout} not configured"
            path = self.config.checkouts[manifest.checkout].path
            if not path.is_dir():
                return f"checkout missing: {path}"
            for relative in manifest.requires:
                # "{repo}/" names a file in this repo (sparrow-coordinator's jar); the rest sit in the checkout.
                if relative.startswith("{repo}/"):
                    target = self.repo / relative.removeprefix("{repo}/")
                else:
                    target = path / relative
                if not target.exists():
                    return f"not built: {target} is missing"
        if manifest.requires_command and not _probe_succeeds(manifest.requires_command):
            return f"{manifest.requires_command[0]} unavailable"
        launch = manifest.launch
        if launch.module is not None:
            if launch.python == "btclib":
                if "btclib" not in self.config.checkouts:
                    return "checkout btclib not configured"
                if not self._python("btclib").exists():
                    return f"btclib python missing: {self._python('btclib')}"
            if not _module_exists(self.repo / "src", launch.module):
                return "launch target missing"
            return None
        argv, _, _ = self.launch_argv_env(manifest)
        program = argv[0]
        exists = Path(program).exists() if os.sep in program else shutil.which(program) is not None
        return None if exists else "launch target missing"


def _probe_succeeds(argv: tuple[str, ...]) -> bool:
    try:
        done = subprocess.run(list(argv), capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


def _module_exists(root: Path, module: str) -> bool:
    base = root.joinpath(*module.split("."))
    return base.with_suffix(".py").is_file() or (base / "__init__.py").is_file()


def missing_roles(manifest: ProviderManifest, capabilities: Mapping[str, Any]) -> tuple[Role, ...]:
    """Declared roles the provider's ``hello`` does not back with an operation."""

    operations = capabilities.get("operations", [])
    played = set(roles_from_operations(operations if isinstance(operations, list) else []))
    return tuple(role for role in manifest.roles if role not in played)
