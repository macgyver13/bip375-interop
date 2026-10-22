"""The ``source`` object of ``providers --json``: where a provider's code comes from.

``path``, ``revision`` and ``dirty`` describe the checkout the provider is built from.
``revision`` is git HEAD, and ``jj_working_copy`` is the jj working-copy commit when it
differs from HEAD (jj-colocated checkouts). ``runs`` and ``runs_revision`` are what the
provider's hello reports, and are filled only when the caller ran hello. ``stale`` says
whether the artifact that runs is older than the code it was built from. Anything the
rules below cannot see is null.

Mtimes are not trusted for "when the code changed": checkouts and worktrees rewrite them.
The source changed at the newest of the last commit touching the relevant paths and the
mtime of each tracked file with an uncommitted change. Only uncommitted files need their
mtime, because a commit's own timestamp is what the history records.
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
LOCAL_SPDK = " (spdk is a local development build, so the whole spdk checkout counts)"


def source_of(registry: Registry, entry: ProviderEntry, implementation: dict | None) -> dict:
    """The provider's source object; ``implementation`` is hello's, or None when hello did not run."""

    name = entry.manifest.checkout
    checkout = registry.config.checkouts.get(name) if name is not None else None
    path = revision = dirty = working_copy = None
    if checkout is not None:
        path = str(checkout.path)
        revision, dirty, working_copy = _state(checkout)
    stale, reason = _staleness(entry, checkout)
    implementation = implementation or {}
    return {
        "path": path,
        "revision": revision,
        "dirty": dirty,
        "jj_working_copy": working_copy,
        "runs": implementation.get("version"),
        "runs_revision": implementation.get("sourceRevision"),
        "stale": stale,
        "stale_reason": reason,
    }


def _state(checkout: Checkout) -> tuple[str | None, bool | None, str | None]:
    """Git HEAD, whether the checkout has uncommitted changes, and the jj working copy if it differs."""

    if not (checkout.path / ".jj").is_dir():
        try:
            state = inspect_checkout(checkout, allow_dirty=True)
        except CheckoutError:
            return None, None, None
        return state.revision, state.dirty, None
    head = _git_text(checkout.path, "rev-parse", "HEAD")
    try:
        working_copy = inspect_checkout(checkout, allow_dirty=True).revision
    except CheckoutError:
        working_copy = None
    changed = _uncommitted(checkout.path, KNOWN_BYPRODUCTS.get(checkout.name, ()), ())
    dirty = None if changed is None else bool(changed)
    differs = working_copy is not None and working_copy != head
    return head, dirty, working_copy if differs else None


def _staleness(entry: ProviderEntry, checkout: Checkout | None) -> tuple[bool | None, str | None]:
    """Whether the provider's artifact predates the code it is built from, by the provider's rule.

    spdk runs spdk-cli, built from the pinned revisions in its Cargo.lock. A pinned build is
    judged by spdk-cli/ in this repo; a local development build (which the lock records as
    "local") is judged by the whole spdk checkout. tx-verify is judged by tx-verify/ in this
    repo. The device emulators are judged by their whole checkout.
    """

    if not entry.installed:
        return None, None
    provider_id = entry.manifest.id
    if provider_id in FROM_SOURCE:
        return False, None
    if provider_id == "spdk" and built_revisions().get("spdk") != "local":
        return _judge(rust_target() / "release" / "spdk-cli", REPO, ("spdk-cli",), ())
    if provider_id == "tx-verify":
        return _judge(rust_target() / "release" / "tx-verify", REPO, ("tx-verify",), ())
    if checkout is None:
        return None, None
    excluded = KNOWN_BYPRODUCTS.get(checkout.name, ())
    if provider_id == "spdk":
        return _judge(rust_target() / "release" / "spdk-cli", checkout.path, (), excluded, LOCAL_SPDK)
    if provider_id == "coldcard":
        return _judge(checkout.path / "unix" / "coldcard-mpy", checkout.path, (), excluded)
    if provider_id == "jade":
        return _judge(checkout.path / "build" / "flash_image.bin", checkout.path, (), excluded)
    return None, None


def _judge(artifact: Path, repo: Path, scope: tuple[str, ...], excluded: tuple[str, ...],
           note: str = "") -> tuple[bool | None, str | None]:
    built = _mtime(artifact)
    found = _last_change(repo, scope, excluded)
    if built is None or found is None:
        return None, None
    changed_at, why = found
    if built >= changed_at:
        return False, None
    return True, f"{why} after {artifact.name} was built{note}; rebuild it"


def _last_change(repo: Path, scope: tuple[str, ...], excluded: tuple[str, ...]) -> tuple[float, str] | None:
    """When the scoped code last changed, and a plain phrase naming what changed.

    The newest of the last commit touching ``scope`` (empty scope means the whole repo) and the
    mtime of each tracked file with an uncommitted change. Build byproducts in ``excluded`` are
    skipped for uncommitted changes only.
    """

    paths = ["--", *scope] if scope else []
    log = _git_text(repo, "log", "-1", "--format=%ct %h", "HEAD", *paths)
    if log is None:
        return None
    found = None
    if log.strip():
        seconds, short = log.split()
        names = (_git_text(repo, "log", "-1", "--format=", "--name-only", "HEAD", *paths) or "").splitlines()
        where = names[0] if names else "the source"
        found = (float(seconds), f"{where} changed in commit {short}")
    for name in _uncommitted(repo, excluded, scope) or []:
        mtime = _mtime(repo / name)
        if mtime is not None and (found is None or mtime > found[0]):
            found = (mtime, f"{name} has uncommitted changes")
    return found


def _uncommitted(repo: Path, excluded: tuple[str, ...], scope: tuple[str, ...]) -> list[str] | None:
    """Tracked files that differ from HEAD, minus build byproducts; None when git cannot say."""

    paths = ["--", *scope] if scope else []
    listing = _git_text(repo, "diff", "--name-only", "-z", "HEAD", *paths)
    if listing is None:
        return None
    return [name for name in listing.split("\0") if name and name not in excluded]


def _git_text(path: Path, *args: str) -> str | None:
    try:
        done = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True,
                              check=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip()


def _mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None
