"""Canonical ``sp-interop projects`` workflow engine (``sp-interop.projects/1``).

Implements the six project lifecycle operations defined in ``docs/contract.md``
Section 2.3:

- ``status``: installed state, roles, checkout vs tested revision truthfulness, stale builds
- ``build``: compile/install buildable providers, stream ``build_log`` NDJSON, update stamps
- ``revisions``: discover selectable branches, bookmarks, tags, PR refs, and commits (git + jj)
- ``switch``: switch a checkout to a target revision (with dirty guard and optional ``--build``)
- ``check``: Level 0 provider verification (manifest, hello, truthful revision, vector smoke)
- ``init``: fetch and build baseline kit checkouts
- ``internal-test``: run a project's own test suite (Coldcard's simulator pytest modules)
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import shutil
import subprocess
import tempfile
from collections import deque
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from sp_interop.core.build import BUILDABLE, BuildError, build as run_build
from sp_interop.core.checkouts import KNOWN_BYPRODUCTS, inspect_checkout
from sp_interop.core.comparison import _uncommitted_git_files
from sp_interop.core.config import load_config
from sp_interop.core.errors import CheckoutError, ConfigurationError, InteropError
from sp_interop.core.fetch import fetch, plan_fetch
from sp_interop.core.models import Checkout
from sp_interop.core.stamp import (
    StampError,
    changed_files as stamp_changed_files,
    judge as judge_stamp,
    read_revisions,
    stamp_path,
)

from . import vectors as vector_tier
from .adapters.base import Runner
from .adapters.coldcard import parse_junit
from .contract import ProviderClient
from .internal_tests import INTERNAL_TESTS
from .manifest import ProviderEntry, ProviderManifest, Registry, missing_roles, rust_target
from .providers import file_digest, git as git_query
from .providers.spdk import compiled_revisions as spdk_compiled_revisions
from .provenance import provenance_block, render_provenance_lines
from .report import write_vector_matrix
from .revisions import RevisionError, is_jj_repo, resolve_revision
from .source import FROM_SOURCE, _git_text, _staleness, _state, stamp_targets

PROJECTS_SCHEMA = "sp-interop.projects/1"

CHECKOUT_ALIASES: Mapping[str, str] = {
    "bips": "bip375-reference",
    "generator": "bip375-test-generator",
}

_CHECKOUT_KINDS: Mapping[str, str] = {
    "bip375-test-generator": "vectors",
}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_id(registry: Registry, raw_id: str) -> str:
    if raw_id in registry.providers or raw_id in registry.config.checkouts:
        return raw_id
    aliased = CHECKOUT_ALIASES.get(raw_id)
    if aliased is not None and (aliased in registry.providers or aliased in registry.config.checkouts):
        return aliased
    raise ConfigurationError(f"unknown project {raw_id!r}")


def _resolve_target(registry: Registry, raw_id: str) -> tuple[str, ProviderEntry | None, str | None, Checkout | None]:
    """Return ``(canonical_id, provider_entry_or_none, checkout_name_or_none, checkout_or_none)``."""

    pid = _canonical_id(registry, raw_id)
    entry = registry.providers.get(pid)
    if entry is not None:
        checkout_name = entry.manifest.checkout
        checkout = registry.config.checkouts.get(checkout_name) if checkout_name is not None else None
        return pid, entry, checkout_name, checkout
    checkout = registry.config.checkouts[pid]
    return pid, None, pid, checkout


def probe_hello(registry: Registry, entry: ProviderEntry) -> dict[str, Any]:
    """Start a provider, run ``hello``, and stop it."""

    argv, cwd, env = registry.launch_argv_env(entry.manifest)
    client = ProviderClient(argv, cwd, env)
    try:
        result = client.start()
    finally:
        client.stop()
    if not result.ok:
        return {
            "status": result.status,
            "error": dict(result.error or {}),
            "operations": [],
            "missing_roles": [role.value for role in entry.manifest.roles],
            "implementation": None,
            "capabilities": None,
        }
    caps = dict(client.capabilities or {})
    ops = caps.get("operations", [])
    return {
        "status": "ok",
        "operations": list(ops) if isinstance(ops, list) else [],
        "missing_roles": [role.value for role in missing_roles(entry.manifest, caps)],
        "implementation": dict(result.implementation) if isinstance(result.implementation, dict) else None,
        "capabilities": caps,
    }


def _hello_summary(raw_hello: dict[str, Any] | None) -> dict[str, Any] | None:
    if raw_hello is None:
        return None
    out: dict[str, Any] = {
        "status": raw_hello["status"],
        "operations": list(raw_hello.get("operations") or []),
        "missing_roles": list(raw_hello.get("missing_roles") or []),
    }
    if raw_hello.get("status") != "ok" and raw_hello.get("error"):
        out["error"] = raw_hello["error"]
    return out


def _detect_vcs(path: Path) -> str | None:
    if not path.is_dir():
        return None
    if (path / ".jj").is_dir():
        return "jj"
    if not (path / ".git").exists():
        return None
    ref = _git_text(path, "symbolic-ref", "--quiet", "--short", "HEAD")
    if ref and ref.startswith("gitbutler/"):
        return "gitbutler"
    return "git"


def _jj_text(path: Path, *args: str, ignore_working_copy: bool = True) -> str | None:
    cmd = ["jj"]
    if ignore_working_copy:
        cmd.append("--ignore-working-copy")
    cmd.extend(["-R", str(path), *args])
    try:
        done = subprocess.run(
            cmd,
            cwd=str(path),
            capture_output=True, text=True, check=False, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    return done.stdout.strip()


def _first_bookmark(text: str | None) -> str | None:
    if not text:
        return None
    for token in text.split():
        cleaned = token.rstrip("*")
        if cleaned and not cleaned.endswith("@git"):
            return cleaned
    return None


def _current_branch(path: Path, vcs: str | None) -> str | None:
    if vcs is None or not path.is_dir():
        return None
    if vcs == "jj":
        for revset in ("@", "@-"):
            bm = _first_bookmark(_jj_text(path, "log", "-r", revset, "--no-graph", "-T", "bookmarks"))
            if bm:
                return bm
    return _git_text(path, "symbolic-ref", "--quiet", "--short", "HEAD")


def _uncommitted_files(checkout: Checkout, vcs: str | None, *, allow_snapshot: bool = False) -> list[str]:
    if not checkout.path.is_dir():
        return []
    excluded = set(KNOWN_BYPRODUCTS.get(checkout.name, ()))
    has_git_head = (
        (checkout.path / ".git").exists()
        and _git_text(checkout.path, "rev-parse", "--verify", "HEAD") is not None
    )
    if has_git_head:
        try:
            return _uncommitted_git_files(checkout)
        except CheckoutError:
            return []
    if vcs == "jj":
        raw = _jj_text(
            checkout.path, "diff", "-r", "@", "--name-only",
            ignore_working_copy=not allow_snapshot,
        )
        if raw is None:
            return []
        return sorted(line.strip() for line in raw.splitlines() if line.strip() and line.strip() not in excluded)
    return []


def _checkout_block(checkout_name: str | None, checkout: Checkout | None) -> dict[str, Any] | None:
    if checkout_name is None:
        return None
    if checkout is None:
        return {
            "name": checkout_name,
            "path": None,
            "vcs": None,
            "branch": None,
            "head_revision": None,
            "jj_working_copy": None,
            "dirty": None,
            "uncommitted_files": [],
        }
    path = checkout.path
    if not path.is_dir():
        return {
            "name": checkout_name,
            "path": str(path),
            "vcs": None,
            "branch": None,
            "head_revision": None,
            "jj_working_copy": None,
            "dirty": None,
            "uncommitted_files": [],
        }
    vcs = _detect_vcs(path)
    head_rev, dirty, jj_wc = _state(checkout)
    if head_rev is None and vcs == "jj" and jj_wc is not None:
        head_rev = jj_wc
    uncommitted = _uncommitted_files(checkout, vcs)
    if dirty is None and vcs is not None:
        dirty = bool(uncommitted)
    elif vcs == "jj" and _git_text(path, "rev-parse", "--verify", "HEAD") is None:
        dirty = bool(uncommitted)
    return {
        "name": checkout_name,
        "path": str(path),
        "vcs": vcs,
        "branch": _current_branch(path, vcs),
        "head_revision": head_rev,
        "jj_working_copy": jj_wc,
        "dirty": dirty,
        "uncommitted_files": uncommitted,
    }


@dataclass(frozen=True)
class _VenvEmbitInfo:
    module_file: Path | None
    repo_root: Path | None
    revision: str | None
    version: str | None
    digest: str | None


def _probe_venv_embit() -> _VenvEmbitInfo:
    """Locate the ``embit`` package installed in the harness Python environment."""

    spec = importlib.util.find_spec("embit")
    if spec is None or not spec.origin:
        return _VenvEmbitInfo(None, None, None, None, None)
    origin = Path(spec.origin).resolve()
    repo_root: Path | None = None
    for parent in origin.parents:
        if (parent / ".git").exists() or (parent / ".jj").is_dir():
            repo_root = parent
            break
    rev = git_query(repo_root, "rev-parse", "HEAD") if repo_root is not None else None
    try:
        ver = importlib.metadata.version("embit")
    except importlib.metadata.PackageNotFoundError:
        ver = None
    return _VenvEmbitInfo(origin, repo_root, rev, ver, file_digest(origin))


def _checkout_embit_init(checkout_path: Path) -> Path | None:
    for candidate in (checkout_path / "src" / "embit" / "__init__.py", checkout_path / "embit" / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _build_block(
    registry: Registry,
    pid: str,
    entry: ProviderEntry | None,
    checkout: Checkout | None,
) -> dict[str, Any]:
    buildable = pid in BUILDABLE
    if entry is None:
        return {
            "buildable": buildable,
            "stale": False,
            "stale_reason": None,
            "changed_since_build": [],
        }
    stale, stale_reason = _staleness(entry, checkout)
    changed: list[dict[str, str]] = []
    if entry.installed and pid not in FROM_SOURCE:
        targets = stamp_targets(entry, checkout)
        for _build_name, artifact, sources in targets:
            if not stamp_path(artifact).is_file():
                continue
            try:
                for item in stamp_changed_files(artifact, sources):
                    changed.append({"artifact": artifact.name, **item})
            except StampError:
                pass
    return {
        "buildable": buildable,
        "stale": stale,
        "stale_reason": stale_reason,
        "changed_since_build": changed,
    }


def _short(rev: str | None) -> str:
    return rev[:8] if rev else "unknown"


def _tested_block(
    registry: Registry,
    pid: str,
    entry: ProviderEntry | None,
    checkout: Checkout | None,
    checkout_info: dict[str, Any] | None,
    build_info: dict[str, Any],
    raw_hello: dict[str, Any] | None,
) -> dict[str, Any]:
    head_rev: str | None = checkout_info.get("head_revision") if checkout_info else None
    impl: dict[str, Any] | None = (
        raw_hello.get("implementation")
        if raw_hello and raw_hello.get("status") == "ok"
        else None
    )

    if entry is None:
        return {
            "runs_version": None,
            "runs_revision": head_rev,
            "artifact_digest": None,
            "revision_matches_checkout": True if head_rev else None,
            "mismatch_reason": None,
        }

    # spdk (Cargo workspace binaries)
    if pid == "spdk":
        binary = rust_target() / "release" / "spdk-cli"
        revs, origin = spdk_compiled_revisions(binary, registry.repo / "spdk-cli" / "Cargo.lock")
        spdk_rev = revs.get("spdk")
        if spdk_rev == "local" and head_rev is not None:
            resolved_spdk_rev = head_rev
        else:
            resolved_spdk_rev = spdk_rev
        if impl is not None:
            runs_version = impl.get("version")
            runs_revision = impl.get("sourceRevision") or resolved_spdk_rev
            artifact_digest = impl.get("artifactDigest")
        else:
            parts = []
            for label in ("rust-psbt", "spdk"):
                val = revs.get(label)
                if val:
                    parts.append(f"{label}@{val if val == 'local' else val[:8]}")
            runs_version = " ".join(parts) or None
            runs_revision = resolved_spdk_rev
            artifact_digest = file_digest(binary) if binary.is_file() else None

        matches: bool | None
        mismatch: str | None
        if not binary.is_file():
            matches = None
            mismatch = "spdk-cli binary is not built; run 'sp-interop projects build spdk'"
        elif checkout is None or not checkout.path.is_dir() or head_rev is None:
            matches = False if runs_revision else None
            mismatch = "spdk checkout is missing or not a git repository"
        elif runs_revision and runs_revision != "local" and runs_revision != head_rev:
            where = "build stamp" if origin == "stamp" else "spdk-cli/Cargo.toml pin"
            matches = False
            mismatch = (
                f"spdk binaries run spdk@{_short(runs_revision)} ({where}), "
                f"but checkout HEAD is {_short(head_rev)}; run 'sp-interop projects build spdk'"
            )
        elif origin != "stamp" and spdk_rev == "local":
            matches = None
            mismatch = "spdk binary has no build stamp; run 'sp-interop projects build spdk' to track compiled revision"
        else:
            # Also check optional rust-psbt checkout if configured in interop.yaml.
            rust_psbt_mismatch = _check_rust_psbt_mismatch(registry, revs, origin)
            if rust_psbt_mismatch is not None:
                matches = False
                mismatch = rust_psbt_mismatch
            elif build_info.get("stale") is True:
                matches = False
                mismatch = build_info.get("stale_reason")
            elif origin != "stamp":
                matches = None
                mismatch = "spdk binary has no build stamp; run 'sp-interop projects build spdk' to track compiled revision"
            else:
                matches = True
                mismatch = None
        return {
            "runs_version": runs_version,
            "runs_revision": runs_revision,
            "artifact_digest": artifact_digest,
            "revision_matches_checkout": matches,
            "mismatch_reason": mismatch,
        }

    # embit (Python library loaded from SP_INTEROP_CHECKOUT or harness venv)
    if pid == "embit":
        venv = _probe_venv_embit()
        uses_checkout_env = "SP_INTEROP_CHECKOUT" in entry.manifest.launch.env
        checkout_init = (
            _checkout_embit_init(checkout.path)
            if checkout is not None and checkout.path.is_dir()
            else None
        )
        if impl is not None:
            runs_version = impl.get("version")
            runs_revision = impl.get("sourceRevision")
            artifact_digest = impl.get("artifactDigest")
            if head_rev is None:
                matches = False if runs_revision else None
                mismatch = f"configured embit checkout is missing ({checkout.path if checkout else 'unconfigured'})"
            elif runs_revision != head_rev:
                matches = False
                mismatch = (
                    f"embit ran revision {_short(runs_revision)}, "
                    f"but configured checkout HEAD is {_short(head_rev)}"
                )
            else:
                matches = True
                mismatch = None
        elif uses_checkout_env and checkout_init is not None:
            runs_version = venv.version
            runs_revision = head_rev
            artifact_digest = file_digest(checkout_init)
            matches = True if head_rev else None
            mismatch = None
        else:
            runs_version = venv.version
            runs_revision = venv.revision
            artifact_digest = venv.digest
            venv_loc = str(venv.repo_root or venv.module_file or "harness venv")
            if checkout is None or not checkout.path.is_dir():
                matches = False
                cfg_path = str(checkout.path) if checkout is not None else "unconfigured"
                mismatch = (
                    f"configured embit checkout is missing ({cfg_path}); "
                    f"harness venv has embit at {venv_loc} ({_short(venv.revision)})"
                )
            elif venv.revision is not None and head_rev is not None and venv.revision != head_rev:
                matches = False
                mismatch = (
                    f"embit imports from {venv_loc} ({_short(venv.revision)}) "
                    f"outside configured checkout {checkout.path} ({_short(head_rev)})"
                )
            elif venv.repo_root is not None and venv.repo_root.resolve() != checkout.path.resolve():
                matches = False
                mismatch = (
                    f"embit imports from {venv_loc} outside configured checkout {checkout.path}"
                )
            else:
                matches = True if head_rev else None
                mismatch = None
        return {
            "runs_version": runs_version,
            "runs_revision": runs_revision,
            "artifact_digest": artifact_digest,
            "revision_matches_checkout": matches,
            "mismatch_reason": mismatch,
        }

    # tx-verify (in-repo Rust binary, no external checkout)
    if pid == "tx-verify":
        binary = rust_target() / "release" / "tx-verify"
        stamped = read_revisions(binary) or {}
        runs_version = impl.get("version") if impl else (stamped.get("repo", "")[:8] or None)
        runs_revision = (impl.get("sourceRevision") if impl else None) or stamped.get("repo")
        artifact_digest = (impl.get("artifactDigest") if impl else None) or (
            file_digest(binary) if binary.is_file() else None
        )
        stale = build_info.get("stale")
        if stale is False:
            matches, mismatch = True, None
        elif stale is True:
            matches, mismatch = False, build_info.get("stale_reason")
        else:
            matches, mismatch = None, build_info.get("stale_reason")
        return {
            "runs_version": runs_version,
            "runs_revision": runs_revision,
            "artifact_digest": artifact_digest,
            "revision_matches_checkout": matches,
            "mismatch_reason": mismatch,
        }

    # Built external projects (coldcard, jade, caravan, sparrow)
    targets = stamp_targets(entry, checkout)
    if targets:
        _build_name, artifact, _sources = targets[0]
        stamped = read_revisions(artifact)
        stamped_rev = stamped.get("checkout") if stamped else None
        has_stamp = stamp_path(artifact).is_file()
        runs_version = impl.get("version") if impl else (stamped_rev[:8] if stamped_rev else None)
        runs_revision = stamped_rev or (impl.get("sourceRevision") if impl else None)
        artifact_digest = (impl.get("artifactDigest") if impl else None) or (
            file_digest(artifact) if artifact.is_file() else None
        )
        if not entry.installed:
            matches, mismatch = None, entry.reason
        elif not has_stamp:
            matches = None
            mismatch = f"{artifact.name} has no build stamp; run 'sp-interop projects build {pid}' to track built revision"
        elif stamped_rev and head_rev and stamped_rev != head_rev:
            matches = False
            mismatch = (
                f"{artifact.name} was built from {_short(stamped_rev)}, "
                f"but checkout HEAD is {_short(head_rev)}; run 'sp-interop projects build {pid}'"
            )
        elif build_info.get("stale") is True:
            matches = False
            mismatch = build_info.get("stale_reason")
        else:
            matches, mismatch = True, None
        return {
            "runs_version": runs_version,
            "runs_revision": runs_revision,
            "artifact_digest": artifact_digest,
            "revision_matches_checkout": matches,
            "mismatch_reason": mismatch,
        }

    # Source-executed providers (btclib, krux, bip375-reference, custom shims)
    if impl is not None:
        runs_version = impl.get("version")
        runs_revision = impl.get("sourceRevision")
        artifact_digest = impl.get("artifactDigest")
        if checkout_info is None:
            matches, mismatch = True, None
        elif head_rev and runs_revision and runs_revision != head_rev:
            matches = False
            mismatch = f"{pid} ran revision {_short(runs_revision)}, but checkout HEAD is {_short(head_rev)}"
        elif head_rev and runs_revision == head_rev:
            matches, mismatch = True, None
        else:
            matches, mismatch = None, None
        return {
            "runs_version": runs_version,
            "runs_revision": runs_revision,
            "artifact_digest": artifact_digest,
            "revision_matches_checkout": matches,
            "mismatch_reason": mismatch,
        }
    if not entry.installed:
        return {
            "runs_version": None,
            "runs_revision": None,
            "artifact_digest": None,
            "revision_matches_checkout": None,
            "mismatch_reason": entry.reason,
        }
    return {
        "runs_version": None,
        "runs_revision": head_rev,
        "artifact_digest": None,
        "revision_matches_checkout": True if (head_rev or checkout_info is None) else None,
        "mismatch_reason": None,
    }


def _check_rust_psbt_mismatch(registry: Registry, revs: Mapping[str, str], origin: str) -> str | None:
    rust_psbt = registry.config.checkouts.get("rust-psbt")
    if rust_psbt is None or not rust_psbt.path.is_dir():
        return None
    rust_psbt_head = _git_text(rust_psbt.path, "rev-parse", "HEAD")
    compiled_rp = revs.get("rust-psbt")
    if not rust_psbt_head or not compiled_rp or compiled_rp == "local":
        return None
    if compiled_rp != rust_psbt_head:
        where = "build stamp" if origin == "stamp" else "spdk-cli/Cargo.toml pin"
        return (
            f"spdk binaries run rust-psbt@{_short(compiled_rp)} ({where}), "
            f"but rust-psbt checkout HEAD is {_short(rust_psbt_head)}; run 'sp-interop projects build spdk'"
        )
    return None


def project_status(
    registry: Registry,
    raw_id: str,
    *,
    run_hello: bool = False,
    hello_result: dict[str, Any] | None = None,
    remote: bool = False,
) -> dict[str, Any]:
    """Compute the canonical status object for one project or checkout."""

    pid, entry, checkout_name, checkout = _resolve_target(registry, raw_id)
    checkout_info = _checkout_block(checkout_name, checkout)
    provenance = (
        provenance_block(checkout, checkout_info) if remote else None
    )
    build_info = _build_block(registry, pid, entry, checkout)

    raw_hello = hello_result
    if raw_hello is None and run_hello and entry is not None and entry.installed:
        raw_hello = probe_hello(registry, entry)

    tested_info = _tested_block(registry, pid, entry, checkout, checkout_info, build_info, raw_hello)

    if entry is not None:
        manifest = entry.manifest
        return {
            "id": manifest.id,
            "name": manifest.name,
            "kind": manifest.kind,
            "kit": manifest.kit,
            "installed": entry.installed,
            "missing_reason": entry.reason,
            "roles": [role.value for role in manifest.roles],
            "features": list(manifest.features),
            "checkout": checkout_info,
            "tested": tested_info,
            "build": build_info,
            "internal_test": pid in INTERNAL_TESTS,
            "hello": _hello_summary(raw_hello),
            "provenance": provenance,
        }

    installed = checkout is not None and checkout.path.is_dir()
    missing_reason = None if installed else f"checkout missing: {checkout.path if checkout else pid}"
    return {
        "id": pid,
        "name": pid,
        "kind": _CHECKOUT_KINDS.get(pid, "checkout"),
        "kit": False,
        "installed": installed,
        "missing_reason": missing_reason,
        "roles": [],
        "features": [],
        "checkout": checkout_info,
        "tested": tested_info,
        "build": build_info,
        "internal_test": pid in INTERNAL_TESTS,
        "hello": None,
        "provenance": provenance,
    }


def projects_status(
    registry: Registry,
    ids: Sequence[str] = (),
    *,
    run_hello: bool = False,
    remote: bool = False,
) -> dict[str, Any]:
    """Return the ``sp-interop.projects/1`` status envelope for requested projects (or all providers)."""

    targets = list(ids) if ids else list(registry.providers.keys())
    projects: dict[str, dict[str, Any]] = {}
    for raw_id in targets:
        item = project_status(registry, raw_id, run_hello=run_hello, remote=remote)
        projects[item["id"]] = item
    return {
        "schema": PROJECTS_SCHEMA,
        "action": "status",
        "projects": projects,
    }


# build


def projects_build(
    registry: Registry,
    ids: Sequence[str] = (),
    *,
    build_all: bool = False,
    runner: Runner = subprocess.run,
    progress: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[dict[str, Any], int]:
    """Build the specified buildable project(s), update build stamps, and return updated status."""

    if build_all and ids:
        raise ConfigurationError("cannot pass both project IDs and --all")
    if not build_all and not ids:
        raise ConfigurationError("specify at least one project ID or --all")

    if build_all:
        targets: list[str] = []
        for pid in registry.providers:
            if pid not in BUILDABLE:
                continue
            if pid == "tx-verify":
                targets.append(pid)
                continue
            checkout_name = registry.providers[pid].manifest.checkout
            checkout = registry.config.checkouts.get(checkout_name) if checkout_name else None
            if checkout is not None and checkout.path.is_dir():
                targets.append(pid)
    else:
        targets = []
        for raw_id in ids:
            pid = _canonical_id(registry, raw_id)
            if pid not in BUILDABLE:
                raise ConfigurationError(f"project {pid!r} does not require a build")
            if pid != "tx-verify":
                checkout = registry.config.checkouts.get(pid)
                if checkout is None:
                    raise ConfigurationError(f"project {pid!r} has no configured checkout in interop.yaml")
                if not checkout.path.is_dir():
                    raise ConfigurationError(f"project {pid!r} checkout is missing: {checkout.path}")
            if pid not in targets:
                targets.append(pid)

    if progress is not None:
        progress({
            "event": "run_start",
            "ts": _now(),
            "workflow": "projects-build",
            "total": len(targets),
        })

    def _on_line(project_name: str, step_name: str, line: str) -> None:
        if progress is not None:
            progress({
                "event": "build_log",
                "ts": _now(),
                "project": project_name,
                "step": step_name,
                "line": line,
            })

    results: dict[str, dict[str, Any]] = {}
    failed = False
    for pid in targets:
        try:
            steps = run_build(
                registry.config,
                only=(pid,),
                runner=runner,
                on_line=_on_line if progress is not None else None,
                quiet=progress is not None,
            )
            results[pid] = {"ok": True, "steps": steps, "error": None}
        except BuildError as exc:
            failed = True
            results[pid] = {"ok": False, "steps": [], "error": str(exc)}

    # Reload registry install state since building may have created missing artifacts.
    refreshed = Registry.load(registry.repo, registry.config)
    updated_projects: dict[str, dict[str, Any]] = {}
    for pid in targets:
        if pid in refreshed.providers or pid in refreshed.config.checkouts:
            updated_projects[pid] = project_status(refreshed, pid, run_hello=False)
        else:
            updated_projects[pid] = project_status(registry, pid, run_hello=False)

    code = 1 if failed else 0
    if progress is not None:
        progress({
            "event": "run_done",
            "ts": _now(),
            "workflow": "projects-build",
            "exit_code": code,
        })

    payload = {
        "schema": PROJECTS_SCHEMA,
        "action": "build",
        "results": results,
        "projects": updated_projects,
    }
    return payload, code


# revisions


def _normalize_iso_utc(raw: str) -> str:
    text = raw.strip()
    if not text:
        return ""
    if text.endswith("Z"):
        return text
    try:
        dt = datetime.fromisoformat(text)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return text


def _jj_revisions(repo: Path, limit: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Discover selectable revisions in a jj (or jj-colocated) repository."""

    if shutil.which("jj") is None:
        raise ConfigurationError(f"jj not found on PATH; {repo} is a jj checkout")
    cur_raw = _jj_text(
        repo, "log", "-r", "@", "--no-graph", "-T",
        r'commit_id ++ "\t" ++ change_id.short() ++ "\t" ++ bookmarks ++ "\t" ++ '
        r'description.first_line() ++ "\t" ++ committer.timestamp().utc().format("%Y-%m-%dT%H:%M:%SZ") ++ "\n"',
    )
    if not cur_raw:
        raise ConfigurationError(f"failed to inspect jj working copy in {repo}")
    cur_parts = (cur_raw.splitlines()[0] + "\t\t\t\t").split("\t")
    cur_commit, cur_change, cur_bms, cur_subj, cur_date = cur_parts[:5]
    cur_label = _first_bookmark(cur_bms) or cur_change

    current = {
        "commit": cur_commit,
        "change_id": cur_change,
        "label": cur_label,
    }

    # Collect bookmarks (local, @pr, @origin, other remotes, skipping @git).
    bm_raw = _jj_text(
        repo, "bookmark", "list", "-a", "-T",
        r'if(normal_target, '
        r'if(remote, name ++ "@" ++ remote, name) ++ "\t" ++ '
        r'normal_target.commit_id() ++ "\t" ++ normal_target.change_id().short() ++ "\t" ++ '
        r'normal_target.description().first_line() ++ "\t" ++ '
        r'normal_target.committer().timestamp().utc().format("%Y-%m-%dT%H:%M:%SZ") ++ "\n", "")',
    ) or ""

    local_bms: list[dict[str, Any]] = []
    pr_bms: list[dict[str, Any]] = []
    remote_bms: list[dict[str, Any]] = []
    local_bm_commits: dict[str, str] = {}

    for line in bm_raw.splitlines():
        if not line.strip():
            continue
        parts = (line + "\t\t\t\t").split("\t")
        ref, commit, change_id, subject, date_str = parts[:5]
        if not ref or not commit:
            continue
        if ref.endswith("@git"):
            continue
        entry = {
            "ref": ref,
            "kind": "pr" if ref.endswith("@pr") else "bookmark",
            "commit": commit,
            "change_id": change_id or None,
            "subject": subject,
            "date": _normalize_iso_utc(date_str),
        }
        if "@" not in ref:
            local_bms.append(entry)
            local_bm_commits[ref] = commit
        elif ref.endswith("@pr"):
            pr_bms.append(entry)
        else:
            remote_bms.append(entry)

    # Filter out remote bookmarks identical to a local bookmark with the same short name.
    filtered_remotes: list[dict[str, Any]] = []
    for item in remote_bms:
        base_name = item["ref"].split("@", 1)[0]
        if local_bm_commits.get(base_name) == item["commit"]:
            continue
        filtered_remotes.append(item)

    local_bms.sort(key=lambda r: r["date"], reverse=True)
    pr_bms.sort(key=lambda r: r["date"], reverse=True)
    filtered_remotes.sort(key=lambda r: r["date"], reverse=True)

    # Collect git tags if colocated.
    tags: list[dict[str, Any]] = []
    if (repo / ".git").exists():
        tags = _git_tags(repo)

    # Collect recent commits via jj log.
    log_raw = _jj_text(
        repo, "log", "-n", str(max(limit * 2, 30)), "--no-graph", "-T",
        r'commit_id ++ "\t" ++ change_id.short() ++ "\t" ++ bookmarks ++ "\t" ++ '
        r'description.first_line() ++ "\t" ++ committer.timestamp().utc().format("%Y-%m-%dT%H:%M:%SZ") ++ "\n"',
    ) or ""
    recent_commits: list[dict[str, Any]] = []
    for line in log_raw.splitlines():
        if not line.strip():
            continue
        parts = (line + "\t\t\t\t").split("\t")
        commit, change_id, _bms, subject, date_str = parts[:5]
        if not commit:
            continue
        recent_commits.append({
            "ref": change_id or commit[:8],
            "kind": "commit",
            "commit": commit,
            "change_id": change_id or None,
            "subject": subject,
            "date": _normalize_iso_utc(date_str),
        })

    # Assemble in priority order: current, local bookmarks, PR refs, recent commits,
    # origin/remote bookmarks, tags.
    ordered: list[dict[str, Any]] = []
    seen_refs: set[str] = set()
    seen_commits: set[str] = set()

    def _add(item: dict[str, Any], *, dedupe_commit: bool = False) -> None:
        if item["ref"] in seen_refs:
            return
        if dedupe_commit and item["commit"] in seen_commits:
            return
        seen_refs.add(item["ref"])
        seen_commits.add(item["commit"])
        ordered.append(item)

    # Put current first (as its bookmark if it has one, else as commit/change_id).
    cur_bm = _first_bookmark(cur_bms)
    if cur_bm:
        _add({
            "ref": cur_bm,
            "kind": "bookmark",
            "commit": cur_commit,
            "change_id": cur_change or None,
            "subject": cur_subj,
            "date": _normalize_iso_utc(cur_date),
        })
    else:
        _add({
            "ref": cur_change or cur_commit[:8],
            "kind": "commit",
            "commit": cur_commit,
            "change_id": cur_change or None,
            "subject": cur_subj,
            "date": _normalize_iso_utc(cur_date),
        })

    for item in local_bms:
        _add(item)
    for item in pr_bms:
        _add(item)
    # Prioritize @origin bookmarks ahead of arbitrary third-party remotes.
    origin_remotes = [r for r in filtered_remotes if r["ref"].endswith("@origin")]
    other_remotes = [r for r in filtered_remotes if not r["ref"].endswith("@origin")]
    for item in origin_remotes:
        _add(item)
    for item in tags:
        _add(item)
    for item in recent_commits:
        _add(item, dedupe_commit=True)
    for item in other_remotes:
        _add(item)

    return current, ordered[:limit]


def _git_tags(repo: Path) -> list[dict[str, Any]]:
    raw = _git_text(
        repo, "for-each-ref", "--sort=-creatordate",
        "--format=%(refname:short)\t%(objectname)\t%(*objectname)\t%(contents:subject)\t%(creatordate:iso-strict)",
        "refs/tags",
    ) or ""
    tags: list[dict[str, Any]] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        parts = (line + "\t\t\t\t").split("\t")
        ref, obj, deref, subject, date_str = parts[:5]
        commit = deref or obj
        if not ref or not commit:
            continue
        tags.append({
            "ref": ref,
            "kind": "tag",
            "commit": commit,
            "change_id": None,
            "subject": subject,
            "date": _normalize_iso_utc(date_str),
        })
    return tags


def _git_revisions(repo: Path, limit: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Discover selectable revisions in a git repository."""

    head = _git_text(repo, "rev-parse", "--verify", "HEAD")
    if not head:
        raise ConfigurationError(f"failed to resolve HEAD in {repo}")
    branch = _git_text(repo, "symbolic-ref", "--quiet", "--short", "HEAD")
    head_meta = _git_text(repo, "log", "-n1", "--format=%s\t%cI", head) or "\t"
    head_subj, head_date = (head_meta + "\t").split("\t")[:2]

    current = {
        "commit": head,
        "change_id": None,
        "label": branch or head[:8],
    }

    refs_raw = _git_text(
        repo, "for-each-ref", "--sort=-committerdate",
        "--format=%(refname)\t%(refname:short)\t%(objectname)\t%(*objectname)\t%(contents:subject)\t%(committerdate:iso-strict)",
        "refs/heads", "refs/pull", "refs/remotes/pr", "refs/tags", "refs/remotes/origin",
    ) or ""

    branches: list[dict[str, Any]] = []
    prs: list[dict[str, Any]] = []
    tags: list[dict[str, Any]] = []
    remotes: list[dict[str, Any]] = []
    local_branch_commits: dict[str, str] = {}

    for line in refs_raw.splitlines():
        if not line.strip():
            continue
        parts = (line + "\t\t\t\t\t").split("\t")
        full_ref, short_ref, obj, deref, subject, date_str = parts[:6]
        commit = deref or obj
        if not short_ref or not commit or short_ref == "origin/HEAD" or full_ref.endswith("/HEAD"):
            continue
        item = {
            "ref": short_ref,
            "commit": commit,
            "change_id": None,
            "subject": subject,
            "date": _normalize_iso_utc(date_str),
        }
        if full_ref.startswith("refs/heads/"):
            item["kind"] = "branch"
            branches.append(item)
            local_branch_commits[short_ref] = commit
        elif full_ref.startswith(("refs/pull/", "refs/remotes/pr/")):
            item["kind"] = "pr"
            prs.append(item)
        elif full_ref.startswith("refs/tags/"):
            item["kind"] = "tag"
            tags.append(item)
        elif full_ref.startswith("refs/remotes/origin/"):
            base = short_ref.removeprefix("origin/")
            if local_branch_commits.get(base) == commit:
                continue
            item["kind"] = "branch"
            remotes.append(item)

    log_raw = _git_text(
        repo, "log", f"-n{max(limit * 2, 30)}", "--format=%H\t%s\t%cI",
    ) or ""
    commits: list[dict[str, Any]] = []
    for line in log_raw.splitlines():
        if not line.strip():
            continue
        parts = (line + "\t\t").split("\t")
        commit, subject, date_str = parts[:3]
        if not commit:
            continue
        commits.append({
            "ref": commit[:8],
            "kind": "commit",
            "commit": commit,
            "change_id": None,
            "subject": subject,
            "date": _normalize_iso_utc(date_str),
        })

    ordered: list[dict[str, Any]] = []
    seen_refs: set[str] = set()
    seen_commits: set[str] = set()

    def _add(item: dict[str, Any], *, dedupe_commit: bool = False) -> None:
        if item["ref"] in seen_refs:
            return
        if dedupe_commit and item["commit"] in seen_commits:
            return
        seen_refs.add(item["ref"])
        seen_commits.add(item["commit"])
        ordered.append(item)

    _add({
        "ref": branch or head[:8],
        "kind": "branch" if branch else "commit",
        "commit": head,
        "change_id": None,
        "subject": head_subj,
        "date": _normalize_iso_utc(head_date),
    })
    for item in branches:
        _add(item)
    for item in prs:
        _add(item)
    for item in remotes:
        _add(item)
    for item in tags:
        _add(item)
    for item in commits:
        _add(item, dedupe_commit=True)

    return current, ordered[:limit]


def projects_revisions(
    registry: Registry,
    raw_id: str,
    *,
    limit: int = 25,
) -> dict[str, Any]:
    """List selectable revisions for a provider or checkout across git and jj repos."""

    if limit < 1:
        raise ConfigurationError("--limit must be at least 1")
    pid, _entry, checkout_name, checkout = _resolve_target(registry, raw_id)
    if checkout is None:
        raise ConfigurationError(f"project {pid!r} has no configured repository checkout")
    repo = checkout.path
    if not repo.is_dir():
        raise ConfigurationError(f"project {pid!r} checkout is missing: {repo}")
    vcs = _detect_vcs(repo)
    if vcs is None:
        raise ConfigurationError(f"project {pid!r} checkout {repo} has no .git or .jj")

    if vcs == "jj":
        current, revs = _jj_revisions(repo, limit)
    else:
        current, revs = _git_revisions(repo, limit)

    return {
        "schema": PROJECTS_SCHEMA,
        "action": "revisions",
        "project": raw_id,
        "checkout": checkout_name,
        "path": str(repo),
        "vcs": vcs,
        "current": current,
        "revisions": revs,
    }


# switch


def _is_local_git_branch(repo: Path, ref: str) -> bool:
    done = subprocess.run(
        ["git", "-C", str(repo), "show-ref", "--verify", "--quiet", f"refs/heads/{ref}"],
        capture_output=True, check=False,
    )
    return done.returncode == 0


def projects_switch(
    registry: Registry,
    raw_id: str,
    rev: str,
    *,
    do_build: bool = False,
    force: bool = False,
    runner: Runner = subprocess.run,
    progress: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[dict[str, Any], int]:
    """Safely switch a project's checkout to ``rev`` (and optionally rebuild it)."""

    pid, _entry, checkout_name, checkout = _resolve_target(registry, raw_id)
    if checkout is None:
        raise ConfigurationError(f"project {pid!r} has no configured checkout")
    repo = checkout.path
    if not repo.is_dir():
        raise ConfigurationError(f"project {pid!r} checkout is missing: {repo}")
    vcs = _detect_vcs(repo)
    if vcs is None:
        raise ConfigurationError(f"project {pid!r} checkout {repo} has no .git or .jj")

    # Resolve target revision before making any changes.
    resolved = resolve_revision(repo, rev, checkout_name or pid)

    # Check dirty state and abort with exit code 2 (ConfigurationError) unless --force.
    uncommitted = _uncommitted_files(checkout, vcs, allow_snapshot=True)
    if uncommitted and not force:
        sample = ", ".join(uncommitted[:5])
        more = f" (+{len(uncommitted) - 5} more)" if len(uncommitted) > 5 else ""
        raise ConfigurationError(
            f"{pid}: working tree has {len(uncommitted)} uncommitted file(s) "
            f"({sample}{more}); commit/stash or pass --force to switch"
        )

    prev_head, _, _ = _state(checkout)

    if vcs == "jj":
        cmd = ["jj", "-R", str(repo), "new", resolved.commit_id]
        done = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if done.returncode != 0:
            detail = (done.stderr or done.stdout).strip()
            raise RevisionError(f"{pid}: jj new {rev!r} failed: {detail}")
    else:
        if _is_local_git_branch(repo, rev):
            cmd = ["git", "-C", str(repo), "checkout"]
            if force:
                cmd.append("--force")
            cmd.append(rev)
        else:
            cmd = ["git", "-C", str(repo), "checkout"]
            if force:
                cmd.append("--force")
            cmd.extend(["--detach", resolved.commit_id])
        done = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if done.returncode != 0:
            detail = (done.stderr or done.stdout).strip()
            raise RevisionError(f"{pid}: git checkout {rev!r} failed: {detail}")

    build_result: dict[str, Any] | None = None
    exit_code = 0
    if do_build:
        if pid in BUILDABLE:
            build_payload, exit_code = projects_build(
                registry, [pid], runner=runner, progress=progress,
            )
            build_result = build_payload["results"].get(pid)
        else:
            build_result = {"ok": True, "skipped": True, "reason": f"{pid} does not require a build"}

    refreshed = Registry.load(registry.repo, registry.config)
    updated = project_status(refreshed, pid, run_hello=False)
    payload = {
        "schema": PROJECTS_SCHEMA,
        "action": "switch",
        "project": pid,
        "previous_revision": prev_head,
        "target": rev,
        "resolved_revision": resolved.commit_id,
        "build": build_result,
        "status": updated,
    }
    return payload, exit_code


# check


_CHECK_FINDING_ORDER = {"error": 0, "fail": 1, "differs": 2}


def _extract_check_findings(report: Mapping[str, Any], project_id: str) -> list[dict[str, Any]]:
    """Return itemized non-pass, non-unsupported cells for ``project_id`` sorted by severity."""

    findings: list[tuple[int, int, dict[str, Any]]] = []
    for idx, row in enumerate(report.get("vectors") or ()):
        cells = row.get("cells") or {}
        cell = cells.get(project_id)
        if not isinstance(cell, Mapping):
            continue
        status = cell.get("status")
        if status not in _CHECK_FINDING_ORDER:
            continue
        findings.append((
            _CHECK_FINDING_ORDER[status],
            idx,
            {
                "id": row.get("id"),
                "section": row.get("section"),
                "task": row.get("task"),
                "role": cell.get("role"),
                "status": status,
                "description": row.get("description") or "",
                "reason": cell.get("reason") or "",
                "rule_ids": list(cell.get("rule_ids") or ()),
                "differences": list(cell.get("differences") or ()),
                "artifact": cell.get("artifact"),
                "finding_rule": cell.get("finding_rule"),
            },
        ))
    findings.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in findings]


def projects_check(
    registry: Registry,
    target: str,
    *,
    rules: Sequence = (),
    artifacts_dir: Path | None = None,
    progress: Progress | None = None,
) -> tuple[dict[str, Any], int]:
    """Level 0 check for one provider ID or MANIFEST.yaml path."""

    candidate = Path(target)
    if candidate.is_file() or target.endswith((".yaml", ".yml")):
        manifest = ProviderManifest.load(candidate)
        reason = registry._missing(manifest)
        entry = ProviderEntry(manifest, reason is None, reason)
        registry = Registry(registry.repo, registry.config, {**registry.providers, manifest.id: entry})
    else:
        pid = _canonical_id(registry, target)
        if pid not in registry.providers:
            raise ConfigurationError(f"project {pid!r} has no provider manifest to check")
        entry = registry.providers[pid]
        manifest = entry.manifest

    if not entry.installed:
        status_entry = project_status(registry, manifest.id, run_hello=False)
        return {
            "schema": PROJECTS_SCHEMA,
            "action": "check",
            "project": manifest.id,
            "installed": False,
            "missing_reason": entry.reason,
            "hello": None,
            "revision_check": None,
            "roles": {},
            "judges": [],
            "vectors": None,
            "status": status_entry,
            "ok": False,
        }, 2

    raw_hello = probe_hello(registry, entry)
    status_entry = project_status(registry, manifest.id, run_hello=False, hello_result=raw_hello)
    if raw_hello["status"] != "ok":
        return _hello_failed_check(manifest, raw_hello, status_entry), 2

    kit = [e.manifest.id for e in registry.installed() if e.manifest.kit]
    judges = vector_tier.judges_of(registry, [*kit, manifest.id])
    out_dir = artifacts_dir or (registry.config.artifact_root / "runs")
    report = vector_tier.run(
        registry,
        vector_tier.default_path(registry),
        subjects=[manifest.id],
        judges=judges,
        judges_only=not set(manifest.roles) & set(vector_tier.WORKFLOW_ROLES),
        rules=rules,
        artifacts_dir=out_dir,
        progress=progress,
    )
    json_path = write_vector_matrix(out_dir / report["run_id"], report)
    return _check_payload(entry, raw_hello, status_entry, judges, report, json_path)


def projects_check_all(
    registry: Registry,
    *,
    rules: Sequence = (),
    artifacts_dir: Path | None = None,
    progress: Progress | None = None,
) -> tuple[dict[str, Any], int]:
    """External test of every installed project that plays a scored role, in one shared vector run."""

    scored = set(vector_tier.WORKFLOW_ROLES)
    results: dict[str, dict[str, Any]] = {}
    tested: list[tuple[ProviderEntry, dict[str, Any], dict[str, Any]]] = []
    for entry in registry.installed():
        manifest = entry.manifest
        if not set(manifest.roles) & scored:
            continue
        raw_hello = probe_hello(registry, entry)
        status_entry = project_status(registry, manifest.id, run_hello=False, hello_result=raw_hello)
        if raw_hello["status"] != "ok":
            results[manifest.id] = {"code": 2, "result": _hello_failed_check(manifest, raw_hello, status_entry)}
        else:
            tested.append((entry, raw_hello, status_entry))

    run_id = None
    if tested:
        pids = [entry.manifest.id for entry, _, _ in tested]
        kit = [e.manifest.id for e in registry.installed() if e.manifest.kit]
        judges = vector_tier.judges_of(registry, [*kit, *pids])
        out_dir = artifacts_dir or (registry.config.artifact_root / "runs")
        report = vector_tier.run(
            registry,
            vector_tier.default_path(registry),
            subjects=pids,
            judges=judges,
            rules=rules,
            artifacts_dir=out_dir,
            progress=progress,
        )
        run_id = report["run_id"]
        json_path = write_vector_matrix(out_dir / run_id, report)
        for entry, raw_hello, status_entry in tested:
            payload, code = _check_payload(entry, raw_hello, status_entry, judges, report, json_path)
            results[entry.manifest.id] = {"code": code, "result": payload}

    code = max((r["code"] for r in results.values()), default=0)
    return {"schema": PROJECTS_SCHEMA, "action": "check-all", "run_id": run_id,
            "projects": results, "ok": code == 0}, code


def _revision_check(status_entry: Mapping[str, Any]) -> dict[str, Any]:
    tested = status_entry["tested"]
    return {
        "matches_checkout": tested["revision_matches_checkout"],
        "runs_revision": tested["runs_revision"],
        "checkout_revision": (status_entry["checkout"] or {}).get("head_revision"),
        "mismatch_reason": tested["mismatch_reason"],
    }


def _hello_failed_check(
    manifest: ProviderManifest, raw_hello: dict[str, Any], status_entry: dict[str, Any]
) -> dict[str, Any]:
    return {
        "schema": PROJECTS_SCHEMA,
        "action": "check",
        "project": manifest.id,
        "installed": True,
        "missing_reason": None,
        "hello": _hello_summary(raw_hello),
        "revision_check": _revision_check(status_entry),
        "roles": {},
        "judges": [],
        "vectors": None,
        "status": status_entry,
        "ok": False,
    }


def _check_payload(
    entry: ProviderEntry,
    raw_hello: dict[str, Any],
    status_entry: dict[str, Any],
    judges: list[str],
    report: Mapping[str, Any],
    json_path: Path,
) -> tuple[dict[str, Any], int]:
    """One project's check result, from a vector run it took part in."""

    manifest = entry.manifest
    roles = vector_tier.role_verdicts(report, entry)
    for role in raw_hello["missing_roles"]:
        roles[role] = "missing from hello"
    revision_check = _revision_check(status_entry)
    failed = (
        bool(raw_hello["missing_roles"])
        or any(verdict == "fails" for verdict in roles.values())
        or revision_check["matches_checkout"] is False
    )
    payload = {
        "schema": PROJECTS_SCHEMA,
        "action": "check",
        "project": manifest.id,
        "installed": True,
        "missing_reason": None,
        "hello": _hello_summary(raw_hello),
        "revision_check": revision_check,
        "roles": roles,
        "judges": judges,
        "vectors": {
            "run_id": report["run_id"],
            "report": str(json_path),
            "summary": report["summary"],
            "exit_code": report["exit_code"],
            "findings": _extract_check_findings(report, manifest.id),
        },
        "status": status_entry,
        "ok": not failed,
    }
    return payload, (1 if failed else 0)


# internal-test

_PYTEST_ERRORS: Mapping[int, str] = {
    4: "pytest usage error (exit 4); conftest.py may have failed to import",
    5: "pytest collected no tests (exit 5)",
}


def projects_internal_test(
    registry: Registry,
    raw_id: str,
    *,
    progress: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[dict[str, Any], int]:
    """Run a project's own silent payment tests (see internal_tests.py).

    Exit code: pytest's 0 or 1; 2 for anything else.
    """

    pid, _entry, checkout_name, checkout = _resolve_target(registry, raw_id)
    internal_test = INTERNAL_TESTS.get(pid)
    if internal_test is None:
        raise ConfigurationError(f"project {pid!r} has no internal test")
    if checkout is None:
        raise ConfigurationError(f"project {pid!r} has no configured checkout in interop.yaml")
    if not checkout.path.is_dir():
        raise ConfigurationError(f"project {pid!r} checkout is missing: {checkout.path}")
    checkout_info = _checkout_block(checkout_name, checkout)

    if progress is not None:
        progress({"event": "run_start", "ts": _now(), "workflow": "projects-internal-test"})
    # Without --progress-json the output is not shown, so its tail explains a run that could not test.
    tail: deque[str] = deque(maxlen=20)

    def on_line(line: str) -> None:
        tail.append(line)
        if progress is not None:
            progress({"event": "build_log", "ts": _now(), "project": pid, "step": "pytest", "line": line})

    with tempfile.TemporaryDirectory(prefix="sp-interop-internal-test-") as tmp:
        junit = Path(tmp) / "junit.xml"
        try:
            pytest_code = internal_test.run(checkout.path, junit, on_line)
        except ValueError as exc:
            raise ConfigurationError(str(exc)) from None
        results = parse_junit(junit) if junit.is_file() else {"counts": None, "failures": []}

    code = pytest_code if pytest_code in (0, 1) else 2
    if progress is not None:
        progress({"event": "run_done", "ts": _now(), "workflow": "projects-internal-test", "exit_code": code})
    payload = {
        "schema": PROJECTS_SCHEMA,
        "action": "internal-test",
        "project": pid,
        "ok": code == 0,
        "pytest_exit_code": pytest_code,
        "error": None if code != 2 else "\n".join(
            [_PYTEST_ERRORS.get(pytest_code, f"pytest exited with code {pytest_code}"), *tail]
        ),
        "modules": list(internal_test.modules),
        "counts": results["counts"],
        "failures": results["failures"],
        "checkout": checkout_info,
    }
    return payload, code


def projects_internal_test_all(
    registry: Registry,
    *,
    progress: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[dict[str, Any], int]:
    """Every project's internal test in turn; one that cannot start is reported, not raised."""

    results: dict[str, dict[str, Any]] = {}
    for pid, internal_test in INTERNAL_TESTS.items():
        try:
            payload, code = projects_internal_test(registry, pid, progress=progress)
        except InteropError as exc:
            payload, code = {
                "schema": PROJECTS_SCHEMA, "action": "internal-test", "project": pid, "ok": False,
                "pytest_exit_code": None, "error": str(exc), "modules": list(internal_test.modules),
                "counts": None, "failures": [], "checkout": None,
            }, 2
        results[pid] = {"code": code, "result": payload}
    code = max((r["code"] for r in results.values()), default=0)
    return {"schema": PROJECTS_SCHEMA, "action": "internal-test-all", "projects": results, "ok": code == 0}, code


# init


def _kit_checkouts(registry: Registry) -> tuple[str, ...]:
    return tuple(dict.fromkeys(
        entry.manifest.checkout for entry in registry.providers.values()
        if entry.manifest.kit and entry.manifest.checkout is not None
    ))


def projects_init(
    repo_root: Path,
    config_path: Path,
    *,
    dry_run: bool = False,
    in_place: bool = False,
    runner: Runner = subprocess.run,
) -> tuple[dict[str, Any], int]:
    """Fetch and build baseline kit checkouts (or return the plan with ``dry_run``)."""

    config = load_config(config_path)
    names = _kit_checkouts(Registry.load(repo_root, config))
    sources = repo_root / "sources.yaml"
    checkouts_dir = repo_root / ".checkouts"
    if dry_run:
        steps = plan_fetch(config, sources, checkouts_dir, in_place, names)
        return {
            "schema": PROJECTS_SCHEMA,
            "action": "init",
            "dry_run": True,
            "fetch": [
                {
                    "checkout": step.name,
                    "url": step.source["url"],
                    "revision": step.revision,
                    "path": str(step.dest),
                }
                for step in steps
            ],
            "build": list(names),
        }, 0
    out, fetched = fetch(config_path, sources, checkouts_dir, in_place, names)
    built = run_build(load_config(out), names, runner=runner)
    return {
        "schema": PROJECTS_SCHEMA,
        "action": "init",
        "dry_run": False,
        "config": str(out),
        "fetched": fetched,
        "built": built,
    }, 0


# Human-readable rendering


def render_status_text(payload: Mapping[str, Any]) -> str:
    lines: list[str] = []
    for pid, item in payload["projects"].items():
        state = "installed" if item["installed"] else f"not installed ({item['missing_reason']})"
        kit = " kit" if item["kit"] else ""
        lines.append(f"{pid:<22} {item['kind']:<9}{kit:<4} {state}")
        if item["roles"]:
            lines.append(f"{'':<22} roles: {', '.join(item['roles'])}")
        checkout = item.get("checkout")
        if checkout:
            rev = _short(checkout.get("head_revision"))
            branch = checkout.get("branch") or "detached"
            dirty = " dirty" if checkout.get("dirty") else ""
            vcs = checkout.get("vcs") or "missing"
            lines.append(f"{'':<22} checkout: {vcs} {branch} @ {rev}{dirty} ({checkout.get('path')})")
        lines.extend(render_provenance_lines(item.get("provenance"), f"{'':<23}"))
        tested = item.get("tested") or {}
        match = tested.get("revision_matches_checkout")
        if match is False:
            lines.append(f"{'':<22} MISMATCH: {tested.get('mismatch_reason')}")
        elif tested.get("mismatch_reason"):
            lines.append(f"{'':<22} note: {tested.get('mismatch_reason')}")
        build_info = item.get("build") or {}
        if build_info.get("stale") is True:
            lines.append(f"{'':<22} STALE: {build_info.get('stale_reason')}")
        hello_info = item.get("hello")
        if hello_info:
            if hello_info["status"] != "ok":
                err = (hello_info.get("error") or {}).get("message", "")
                lines.append(f"{'':<22} hello: {hello_info['status']}: {err}")
            else:
                lines.append(f"{'':<22} hello: ok, operations: {', '.join(hello_info['operations'])}")
                if hello_info.get("missing_roles"):
                    lines.append(f"{'':<22} missing roles: {', '.join(hello_info['missing_roles'])}")
    return "\n".join(lines)


def render_revisions_text(payload: Mapping[str, Any]) -> str:
    cur = payload["current"]
    lines = [
        f"Project: {payload['project']} ({payload['vcs']}, {payload['path']})",
        f"Current: {cur['label']} ({_short(cur['commit'])})",
        "",
    ]
    for rev in payload["revisions"]:
        change = f" [{rev['change_id']}]" if rev.get("change_id") else ""
        date = rev.get("date") or ""
        lines.append(
            f"  {rev['kind']:<8} {rev['ref']:<32} {_short(rev['commit'])}{change}  {date}  {rev['subject']}"
        )
    return "\n".join(lines)


def render_build_text(payload: Mapping[str, Any]) -> str:
    lines: list[str] = []
    for pid, res in payload["results"].items():
        if res["ok"]:
            steps = ", ".join(res["steps"]) or "up to date"
            lines.append(f"{pid}: ok ({steps})")
        else:
            lines.append(f"{pid}: FAILED: {res['error']}")
    return "\n".join(lines)


def render_switch_text(payload: Mapping[str, Any]) -> str:
    prev = _short(payload.get("previous_revision"))
    now = _short(payload.get("resolved_revision"))
    lines = [f"{payload['project']}: switched {prev} -> {now} ({payload['target']})"]
    if payload.get("build") is not None:
        b = payload["build"]
        if b.get("skipped"):
            lines.append(f"  build: skipped ({b.get('reason')})")
        elif b.get("ok"):
            lines.append(f"  build: ok ({', '.join(b.get('steps') or [])})")
        else:
            lines.append(f"  build: FAILED ({b.get('error')})")
    return "\n".join(lines)


def render_check_text(payload: Mapping[str, Any]) -> str:
    verdict = "PASS" if payload["ok"] else "FAIL"
    lines = [f"{payload['project']}: {verdict}"]
    if not payload["installed"]:
        lines.append(f"  not installed: {payload['missing_reason']}")
        return "\n".join(lines)
    hello_info = payload.get("hello") or {}
    lines.append(f"  hello: {hello_info.get('status')}")
    if hello_info.get("missing_roles"):
        lines.append(f"  missing roles: {', '.join(hello_info['missing_roles'])}")
    rc = payload.get("revision_check") or {}
    if rc.get("matches_checkout") is False:
        lines.append(f"  revision mismatch: {rc.get('mismatch_reason')}")
    if payload.get("roles"):
        roles_str = ", ".join(f"{k}={v}" for k, v in payload["roles"].items())
        lines.append(f"  roles: {roles_str}")
    vec = payload.get("vectors")
    if vec:
        counts = ((vec.get("summary") or {}).get("by_project") or {}).get(payload["project"])
        if isinstance(counts, Mapping):
            score = (
                f"P:{counts.get('pass', 0)} F:{counts.get('fail', 0)} "
                f"D:{counts.get('differs', 0)} U:{counts.get('unsupported', 0)}"
            )
            if counts.get("error", 0):
                score += f" E:{counts['error']}"
            lines.append(f"  score: {score}")
        for item in vec.get("findings") or ():
            reason = item.get("reason") or item.get("description") or ""
            lines.append(f"  [{item['status']}] {item['id']} ({item.get('task') or item.get('role') or ''}): {reason}")
        lines.append(f"  report: {vec['report']}")
    return "\n".join(lines)


def render_internal_test_text(payload: Mapping[str, Any]) -> str:
    verdict = "PASS" if payload["ok"] else "FAIL"
    ck = payload.get("checkout") or {}
    dirty = f", dirty ({len(ck.get('uncommitted_files') or [])} files)" if ck.get("dirty") else ""
    lines = [
        f"{payload['project']} internal test: {verdict}",
        f"  revision: {_short(ck.get('head_revision'))}{dirty}",
    ]
    if payload.get("error"):
        lines.append(f"  error: {payload['error']}")
    counts = payload.get("counts")
    if counts is not None:
        lines.append(
            f"  passed {counts['pass']}, failed {counts['fail']}, errors {counts['error']}, skipped {counts['skip']}"
        )
    for item in payload.get("failures") or ():
        lines.append(f"  [{item['outcome']}] {item['test']}: {item['reason']}")
    return "\n".join(lines)


def render_init_text(payload: Mapping[str, Any]) -> str:
    if payload.get("dry_run"):
        lines = ["Kit init plan (dry run):"]
        for step in payload.get("fetch", []):
            lines.append(f"  fetch {step['checkout']} @ {_short(step['revision'])} -> {step['path']}")
        if payload.get("build"):
            lines.append(f"  build: {', '.join(payload['build'])}")
        return "\n".join(lines)
    lines = [
        f"Config: {payload.get('config')}",
        f"Fetched: {', '.join(payload.get('fetched') or []) or 'none'}",
        f"Built: {', '.join(payload.get('built') or []) or 'none'}",
    ]
    return "\n".join(lines)

