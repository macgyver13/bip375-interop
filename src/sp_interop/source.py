"""The ``source`` object of ``providers --json``: where a provider's code comes from.

``path``, ``revision`` and ``dirty`` describe the checkout the provider is built from.
``revision`` is git HEAD, and ``jj_working_copy`` is the jj working-copy commit when it
differs from HEAD (jj-colocated checkouts). ``runs`` and ``runs_revision`` are what the
provider's hello reports, and are filled only when the caller ran hello.

``stale`` compares content, not times: each harness build writes a stamp beside its artifact
(see sp_interop.core.stamp), and the artifact is stale when its sources no longer match the
stamp. Without a stamp the artifact is untracked and ``stale`` is null. Libraries that run
straight from their checkout are never stale.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from sp_interop.adapters.sparrow import sparrow_coordinator_jar
from sp_interop.core.checkouts import KNOWN_BYPRODUCTS, inspect_checkout
from sp_interop.core.errors import CheckoutError
from sp_interop.core.models import Checkout
from sp_interop.core.stamp import Source, judge, read_stamp, stamp_has_source

from .manifest import ProviderEntry, Registry, rust_target
from .providers.spdk import built_revisions

REPO = Path(__file__).resolve().parents[2]
# Libraries and headless runners that import straight from their checkout: nothing is built.
FROM_SOURCE = frozenset({"btclib", "embit", "seedsigner", "bip375-reference", "krux"})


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


def stamp_targets(entry: ProviderEntry, checkout: Checkout | None) -> list[tuple[str, Path, dict[str, Source]]]:
    """The artifacts a harness build stamps for a provider: (build name, artifact, its stamp's sources).

    Empty when nothing is built for the provider here: libraries that run from their checkout,
    and a local spdk build whose checkout is not configured.
    """

    provider_id = entry.manifest.id
    if provider_id in FROM_SOURCE:
        return []
    if provider_id == "spdk":
        spdk_cli_bin = rust_target() / "release" / "spdk-cli"
        local = built_revisions().get("spdk") == "local" or stamp_has_source(spdk_cli_bin, "checkout")
        if local and checkout is None:
            return []
        extra: dict[str, Source] = {}
        if local and checkout is not None:
            extra["checkout"] = Source(checkout.path, (), " in the spdk checkout",
                                       " (spdk is a local development build)")
        stored = read_stamp(spdk_cli_bin)
        if stored and isinstance(stored.get("rust_psbt"), dict) and stored["rust_psbt"].get("repo"):
            rust_psbt_repo = Path(stored["rust_psbt"]["repo"])
            if rust_psbt_repo.is_dir():
                extra["rust_psbt"] = Source(rust_psbt_repo, (), " in the rust-psbt checkout",
                                            " (rust-psbt is a local development build)")
        return [("spdk", rust_target() / "release" / crate, {"crate": Source(REPO, (crate,)), **extra})
                for crate in ("spdk-cli", "spdk-coordinator")]
    if provider_id == "tx-verify":
        return [("tx-verify", rust_target() / "release" / "tx-verify", {"crate": Source(REPO, ("tx-verify",))})]
    if checkout is None:
        return []
    if provider_id == "coldcard":
        return [("coldcard", checkout.path / "unix" / "coldcard-mpy", {"checkout": Source(checkout.path)})]
    if provider_id == "jade":
        return [("jade", checkout.path / "build" / "flash_image.bin", {"checkout": Source(checkout.path)})]
    if provider_id == "caravan":
        return [("caravan", checkout.path / "packages" / "caravan-psbt" / "dist" / "index.js",
                 {"checkout": Source(checkout.path, ("packages/caravan-psbt",))})]
    if provider_id == "sparrow":
        return [("sparrow", sparrow_coordinator_jar(),
                 {"crate": Source(REPO, ("sparrow-coordinator",)),
                  "checkout": Source(checkout.path, ("drongo",))})]
    if provider_id == "psbt-spec":
        return [("psbt-spec", checkout.path / "rust" / "target" / "release" / "psbt-spec",
                 {"checkout": Source(checkout.path)})]
    return []


def _staleness(entry: ProviderEntry, checkout: Checkout | None) -> tuple[bool | None, str | None]:
    """Whether the provider's artifacts were built from what their sources contain now.

    spdk runs spdk-cli and spdk-coordinator. A pinned build is judged by each crate in this
    repo; a local development build (which the lock records as "local") also by the whole spdk
    checkout. tx-verify is judged by its crate. The device emulators are judged by their checkout.
    """

    if not entry.installed:
        return None, None
    if entry.manifest.id in FROM_SOURCE:
        return False, None
    targets = stamp_targets(entry, checkout)
    if not targets:
        return None, None
    return _combine([judge(artifact, build_name, sources) for build_name, artifact, sources in targets])


def _combine(verdicts: list[tuple[bool | None, str | None]]) -> tuple[bool | None, str | None]:
    """Stale if any artifact is stale, unknown if any is unknown, fresh only if all are."""

    for stale, reason in verdicts:
        if stale:
            return stale, reason
    for stale, reason in verdicts:
        if stale is None:
            return stale, reason
    return False, None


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
