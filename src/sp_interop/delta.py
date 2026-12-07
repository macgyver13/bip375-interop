"""``providers --delta ID``: what differs for one provider's checkout, read without changing anything.

Four keys. ``uncommitted`` lists the staged, unstaged and untracked files with their line counts.
``since_build`` lists the tracked files that changed since the provider's build stamp. ``baseline``
is the comparison with the lock, the same rows the Regression checks view shows. ``note`` tells
spdk readers which revisions the tested code is pinned to. A section that cannot be read is null,
and ``unavailable`` says why.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

from sp_interop.core.checkouts import _git
from sp_interop.core.comparison import _uncommitted_git_files, compare_checkouts
from sp_interop.core.errors import CheckoutError
from sp_interop.core.models import Checkout, HarnessConfig
from sp_interop.core.stamp import StampError, changed_files, stamp_path

from .manifest import ProviderEntry, Registry
from .providers.spdk import built_revisions
from .source import stamp_targets

BASELINE_KEYS = ("baseline_revision", "revision", "status", "ahead", "behind", "commits",
                 "changed_files", "error")


def delta(registry: Registry, provider_id: str, baseline_lock: Path) -> dict:
    entry = registry.get(provider_id)
    name = entry.manifest.checkout
    checkout = registry.config.checkouts.get(name) if name is not None else None
    views: dict[str, tuple[dict | None, str | None]] = {}
    if checkout is None:
        reason = "provider has no checkout" if name is None else f"checkout {name} is not configured"
        views["uncommitted"] = views["baseline"] = (None, reason)
    elif not checkout.path.is_dir():
        views["uncommitted"] = views["baseline"] = (None, f"checkout is missing: {checkout.path}")
    else:
        views["uncommitted"] = _uncommitted(checkout)
        views["baseline"] = _baseline(registry.config, checkout, baseline_lock)
    views["since_build"] = _since_build(entry, checkout)
    return {
        "id": provider_id,
        "path": str(checkout.path) if checkout is not None else None,
        "uncommitted": views["uncommitted"][0],
        "since_build": views["since_build"][0],
        "baseline": views["baseline"][0],
        "note": _spdk_note(registry) if provider_id == "spdk" else None,
        "unavailable": {key: reason for key, (_, reason) in views.items() if reason is not None},
    }


def _uncommitted(checkout: Checkout) -> tuple[dict | None, str | None]:
    # A jj-colocated checkout's git HEAD is the working copy's parent, so git diff shows the same changes.
    if not (checkout.path / ".git").exists():
        return None, f"{checkout.path} is not a git checkout"
    try:
        paths = _uncommitted_git_files(checkout)
        counts = _numstat(checkout)
    except CheckoutError as exc:
        return None, str(exc)
    files = []
    for path in paths:
        added, removed = counts[path] if path in counts else _untracked_counts(checkout.path / path)
        files.append({"path": path, "added": added, "removed": removed})
    return {"files": files}, None


def _numstat(checkout: Checkout) -> dict[str, tuple[int | None, int | None]]:
    """Added and removed lines per file that differs from HEAD; None for a binary file."""

    # With -z a rename is "added<TAB>removed<TAB>" followed by its old and new paths as records.
    records = iter(_git(checkout, "diff", "--numstat", "-z", "HEAD").split(b"\0"))
    counts = {}
    for record in records:
        if not record:
            continue
        added, removed, path = record.decode(errors="replace").split("\t", 2)
        values = (_count(added), _count(removed))
        if path:
            counts[path] = values
            continue
        # The old path is gone from disk, so it takes the rename's counts too, as the file list names both.
        old, new = next(records).decode(errors="replace"), next(records).decode(errors="replace")
        counts[old] = counts[new] = values
    return counts


def _count(text: str) -> int | None:
    return None if text == "-" else int(text)


def _untracked_counts(path: Path) -> tuple[int | None, int | None]:
    """An untracked file counts as all added; a file with a NUL byte is binary and has no count."""

    content = os.fsencode(os.readlink(path)) if path.is_symlink() else path.read_bytes()
    if b"\0" in content:
        return None, None
    lines = content.count(b"\n") + (0 if not content or content.endswith(b"\n") else 1)
    return lines, 0


def _baseline(config: HarnessConfig, checkout: Checkout, lock: Path) -> tuple[dict | None, str | None]:
    result = compare_checkouts(HarnessConfig(config.artifact_root, {checkout.name: checkout}), lock)
    row = next(row for row in result["checkouts"] if row["name"] == checkout.name)
    if row["baseline_revision"] is None:
        return None, f"no baseline pin for {checkout.name} in {result['baseline_lock']}"
    return {"lock": result["baseline_lock"], **{key: row[key] for key in BASELINE_KEYS}}, None


def _since_build(entry: ProviderEntry, checkout: Checkout | None) -> tuple[dict | None, str | None]:
    targets = stamp_targets(entry, checkout)
    if not targets:
        return None, "not a built provider"
    unstamped = [artifact.name for _, artifact, _ in targets if not stamp_path(artifact).is_file()]
    if unstamped:
        return None, f"no build stamp for {', '.join(unstamped)}"
    try:
        files = [{"artifact": artifact.name, **change}
                 for _, artifact, sources in targets for change in changed_files(artifact, sources)]
    except StampError as exc:
        return None, str(exc)
    return {"stale": bool(files), "files": files}, None


def _spdk_note(registry: Registry) -> str | None:
    """spdk runs the revisions pinned in spdk-cli/Cargo.toml, so the checkout is not necessarily what ran."""

    if built_revisions().get("spdk") == "local":
        return None
    with (registry.repo / "spdk-cli" / "Cargo.toml").open("rb") as manifest:
        dependencies = tomllib.load(manifest)["dependencies"]
    return (f"The tested spdk code is pinned separately in spdk-cli/Cargo.toml: "
            f"spdk {dependencies['psbt']['rev']}, rust-psbt {dependencies['psbt-v2']['rev']}. "
            "Baseline ahead and behind describe the spdk checkout, not the code that ran.")
