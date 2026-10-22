"""The ``source`` object of ``providers --json``: where a provider's code comes from.

``path``, ``revision`` and ``dirty`` describe the checkout the provider is built from.
``runs`` and ``runs_revision`` are what its hello reports, and are filled only when the
caller ran hello. ``stale`` says whether the artifact that runs is older than the code it
was built from. Anything the rules below cannot see is null.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from bip375_interop.checkouts import KNOWN_BYPRODUCTS, inspect_checkout
from bip375_interop.errors import CheckoutError
from bip375_interop.models import Checkout

from .manifest import ProviderEntry, Registry, rust_target
from .providers.spdk import built_revisions

REPO = Path(__file__).resolve().parents[2]
# Libraries that import straight from their checkout: nothing is built, so nothing can lag.
FROM_SOURCE = frozenset({"btclib", "embit", "seedsigner", "bip375-reference"})


def source_of(registry: Registry, entry: ProviderEntry, implementation: dict | None) -> dict:
    """The provider's source object; ``implementation`` is hello's, or None when hello did not run."""

    name = entry.manifest.checkout
    checkout = registry.config.checkouts.get(name) if name is not None else None
    revision = dirty = None
    if checkout is not None:
        try:
            state = inspect_checkout(checkout, allow_dirty=True)
        except CheckoutError:
            pass
        else:
            revision, dirty = state.revision, state.dirty
    stale, reason = _staleness(entry, checkout)
    implementation = implementation or {}
    return {
        "path": str(checkout.path) if checkout is not None else None,
        "revision": revision,
        "dirty": dirty,
        "runs": implementation.get("version"),
        "runs_revision": implementation.get("sourceRevision"),
        "stale": stale,
        "stale_reason": reason,
    }


def _staleness(entry: ProviderEntry, checkout: Checkout | None) -> tuple[bool | None, str | None]:
    """Whether the provider's artifact predates its source, by the provider's rule.

    spdk runs spdk-cli, built from the pinned revisions in its Cargo.lock. A local development
    build (a patched checkout, which the lock records as "local") is judged by the checkout;
    a pinned build is judged by spdk-cli's Cargo.toml and Cargo.lock in this repo.
    tx-verify is judged by its own crate. The device emulators are judged by their checkout.
    """

    if not entry.installed:
        return None, None
    provider_id = entry.manifest.id
    if provider_id in FROM_SOURCE:
        return False, None
    if provider_id == "spdk" and built_revisions().get("spdk") != "local":
        return _crate_staleness(rust_target() / "release" / "spdk-cli",
                                ("spdk-cli/Cargo.toml", "spdk-cli/Cargo.lock"))
    if provider_id == "tx-verify":
        return _crate_staleness(rust_target() / "release" / "tx-verify",
                                ("tx-verify/Cargo.toml", "tx-verify/Cargo.lock"))
    if checkout is None:
        return None, None
    if provider_id == "spdk":
        return _checkout_staleness(rust_target() / "release" / "spdk-cli", checkout)
    if provider_id == "coldcard":
        return _checkout_staleness(checkout.path / "unix" / "coldcard-mpy", checkout)
    if provider_id == "jade":
        return _checkout_staleness(checkout.path / "build" / "flash_image.bin", checkout)
    return None, None


def _checkout_staleness(artifact: Path, checkout: Checkout) -> tuple[bool | None, str | None]:
    newest = _newest_source_time(checkout)
    built = _mtime(artifact)
    if newest is None or built is None:
        return None, None
    if built >= newest:
        return False, None
    return True, f"{artifact.name} was built before the latest change in {_tilde(checkout.path)}; rebuild it"


def _crate_staleness(artifact: Path, sources: tuple[str, ...]) -> tuple[bool | None, str | None]:
    times = {name: _mtime(REPO / name) for name in sources}
    present = {name: mtime for name, mtime in times.items() if mtime is not None}
    built = _mtime(artifact)
    if not present or built is None:
        return None, None
    newest = max(present, key=present.get)
    if built >= present[newest]:
        return False, None
    return True, f"{artifact.name} was built before the latest change to {newest}; rebuild it"


def _newest_source_time(checkout: Checkout) -> float | None:
    """The newest of the HEAD commit time and the mtime of every tracked file.

    An uncommitted edit to a tracked file moves its mtime, so this covers commits and
    uncommitted changes alike. Build byproducts (KNOWN_BYPRODUCTS) are left out, since the
    build itself rewrites them. Deleted files have no mtime and are skipped.
    """

    commit = _git(checkout.path, "log", "-1", "--format=%ct", "HEAD")
    files = _git(checkout.path, "ls-files", "-z")
    if not commit or files is None:
        return None
    excluded = KNOWN_BYPRODUCTS.get(checkout.name, ())
    times = [float(commit.strip())]
    for name in files.split("\0"):
        if not name or name in excluded:
            continue
        mtime = _mtime(checkout.path / name)
        if mtime is not None:
            times.append(mtime)
    return max(times)


def _git(path: Path, *args: str) -> str | None:
    try:
        done = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True,
                              check=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout


def _mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _tilde(path: Path) -> str:
    home = Path.home()
    return f"~/{path.relative_to(home)}" if path.is_relative_to(home) else str(path)
