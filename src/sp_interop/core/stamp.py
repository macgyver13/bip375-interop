"""Build stamps: what a built binary or device image was built from, recorded beside it.

The harness writes ``<artifact>.source`` after a successful build. It holds the content of
every tracked file the artifact is built from, as git sees the working tree at that moment
(a blob id per file, a checked-out commit for a submodule). Staleness is then a content
comparison: a commit of the same content, a fresh checkout or a worktree never changes the
stamp, and any edit after the build does. Mtimes are not consulted.

Manual builds (cargo run by hand, a device image built outside the harness) write no
stamp, so they are reported as untracked rather than judged.

Stamps live next to the artifact. Rust binaries sit in the Cargo target directory and
device images in their checkout's gitignored build directories, so they never dirty a
checkout.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Mapping, NamedTuple

from .errors import InteropError

STAMP_SUFFIX = ".source"
SUBMODULE_MODE = "160000"


class StampError(InteropError):
    pass


class Source(NamedTuple):
    """Tracked files under ``scope`` (paths relative to ``repo``; empty means all of it)."""

    repo: Path
    scope: tuple[str, ...] = ()
    # Words placed before "changed" in a stale reason, e.g. " in the spdk checkout".
    where: str = ""
    # Extra words after the reason's artifact name, e.g. a local-build note.
    note: str = ""


def stamp_path(artifact: Path) -> Path:
    return artifact.with_name(artifact.name + STAMP_SUFFIX)


def snapshot(repo: Path, scope: tuple[str, ...] = ()) -> dict[str, str] | None:
    """Path -> "<mode> <blob id>" for the tracked files under ``scope``; None if git cannot say.

    Blob ids are hashed from the working tree contents, never taken from git's stat cache,
    so an edit that keeps the size and mtime is still seen. A file deleted from the working
    tree is absent. A submodule's entry is its checked-out commit.
    """

    try:
        listing = _git(repo, "ls-files", "-s", "-z", "--", *(list(scope) or ["."]))
        entries = []
        for entry in listing.split("\0"):
            if not entry:
                continue
            meta, path = entry.split("\t", 1)
            mode, oid, _stage = meta.split()
            if os.path.lexists(repo / path):
                entries.append((mode, oid, path))
        blobs = [path for mode, _oid, path in entries
                 if mode != SUBMODULE_MODE and not os.path.islink(repo / path)]
        hashed = dict(zip(blobs, _hash_files(repo, blobs)))
        files = {}
        for mode, oid, path in entries:
            if mode == SUBMODULE_MODE:
                oid = _checked_out_commit(repo / path, oid)
            elif os.path.islink(repo / path):
                oid = _hash_link(repo, path)
            else:
                oid = hashed[path]
            files[path] = f"{mode} {oid}"
    except (OSError, subprocess.CalledProcessError):
        return None
    return files


def _hash_files(repo: Path, paths: list[str]) -> list[str]:
    """Blob ids of the regular files at ``paths``, hashed as ``git add`` would (filters included)."""

    if not paths:
        return []
    done = subprocess.run(["git", "-C", str(repo), "hash-object", "--stdin-paths"],
                          input="\n".join(paths) + "\n", capture_output=True, text=True,
                          check=True, timeout=600)
    return done.stdout.split()


def _hash_link(repo: Path, path: str) -> str:
    """Blob id of a symlink: its target text, not the file it points to."""

    done = subprocess.run(["git", "-C", str(repo), "hash-object", "-t", "blob", "--no-filters", "--stdin"],
                          input=os.fsencode(os.readlink(repo / path)), capture_output=True,
                          check=True, timeout=600)
    return done.stdout.decode().strip()


def _checked_out_commit(sub: Path, index_oid: str) -> str:
    """The commit a submodule has checked out, or its recorded commit if it is not checked out."""

    if not (sub / ".git").exists():
        return index_oid
    return _git(sub, "rev-parse", "HEAD").strip()


def record(artifact: Path, sources: Mapping[str, Source], revisions: Mapping[str, str] | None = None) -> Path:
    """Write the stamp for ``artifact`` after a successful build."""

    data: dict = {}
    for key, source in sources.items():
        files = snapshot(source.repo, source.scope)
        if files is None:
            raise StampError(f"cannot read the source of {artifact.name} ({key}) in {source.repo}")
        data[key] = {"repo": str(source.repo), "files": files}
    if revisions is not None:
        data["revisions"] = dict(revisions)
    path = stamp_path(artifact)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    return path


def read_stamp(artifact: Path) -> dict | None:
    """Return the parsed stamp JSON for ``artifact``, or None when absent or unreadable."""

    path = stamp_path(artifact)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def read_revisions(artifact: Path) -> dict[str, str] | None:
    """Return the ``revisions`` mapping stored in ``artifact``'s build stamp, if present."""

    stored = read_stamp(artifact)
    if stored is None:
        return None
    revs = stored.get("revisions")
    if not isinstance(revs, dict):
        return None
    return {str(k): str(v) for k, v in revs.items()}


def stamp_has_source(artifact: Path, key: str) -> bool:
    """True when ``artifact`` has a build stamp tracking source ``key``."""

    stored = read_stamp(artifact)
    return stored is not None and key in stored and key != "revisions"


def judge(artifact: Path, build_name: str, sources: Mapping[str, Source]) -> tuple[bool | None, str | None]:
    """Whether ``artifact`` was built from what its sources contain now, and why not.

    Returns (None, reason) when there is no stamp or git cannot read a source, so
    the caller reports the artifact as unknown rather than guessing.
    """

    path = stamp_path(artifact)
    if not path.is_file():
        return None, f"built outside the harness; run `sp-interop projects build {build_name}` to track it"
    stored = json.loads(path.read_text())
    recorded = {key for key in stored if key != "revisions"}
    if recorded != set(sources):
        return True, f"{artifact.name} was built from a different source layout; rebuild it"
    for key in sorted(sources):
        source = sources[key]
        current = snapshot(source.repo, source.scope)
        if current is None:
            return None, None
        change = _first_change(stored[key]["files"], current)
        if change is not None:
            path_text = f"submodule {change}" if _is_submodule(stored[key]["files"], current, change) else change
            return True, (f"{path_text}{source.where} changed after {artifact.name} was built"
                          f"{source.note}; rebuild it")
    return False, None


def changed_files(artifact: Path, sources: Mapping[str, Source]) -> list[dict[str, str]]:
    """The tracked files whose blob differs from the stamp: {"source", "path", "change"} each.

    ``change`` is "added", "removed" or "changed". The stamp must exist (see ``judge``).
    """

    stored = json.loads(stamp_path(artifact).read_text())
    changes = []
    for key in sorted((set(stored) - {"revisions"}) | set(sources)):
        recorded = stored.get(key, {}).get("files", {})
        if key in sources:
            current = snapshot(sources[key].repo, sources[key].scope)
            if current is None:
                raise StampError(f"cannot read the source of {artifact.name} ({key}) in {sources[key].repo}")
        else:
            current = {}
        for path in sorted(set(recorded) | set(current)):
            before, after = recorded.get(path), current.get(path)
            if before != after:
                change = "added" if before is None else "removed" if after is None else "changed"
                changes.append({"source": key, "path": path, "change": change})
    return changes


def _first_change(stored: Mapping[str, str], current: Mapping[str, str]) -> str | None:
    for path in sorted(set(stored) | set(current)):
        if stored.get(path) != current.get(path):
            return path
    return None


def _is_submodule(stored: Mapping[str, str], current: Mapping[str, str], path: str) -> bool:
    entry = current.get(path) or stored.get(path) or ""
    return entry.startswith(SUBMODULE_MODE + " ")


def spdk_locked_revisions(cargo_lock: Path) -> dict[str, str]:
    """The spdk and rust-psbt revisions spdk-cli's Cargo.lock resolves to.

    A dependency patched to a local checkout records no source, and is reported as "local".
    """

    revisions = {}
    for block in cargo_lock.read_text().split("[[package]]"):
        name = re.search(r'^name = "([^"]+)"', block, re.M)
        if not name or name.group(1) not in ("psbt", "psbt-v2"):
            continue
        label = "spdk" if name.group(1) == "psbt" else "rust-psbt"
        source = re.search(r'^source = "[^"]*#([0-9a-f]+)"', block, re.M)
        revisions[label] = source.group(1) if source else "local"
    return revisions


def _git(repo: Path, *args: str, env: Mapping[str, str] | None = None) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          check=True, timeout=600, env=dict(env) if env is not None else None)
    return done.stdout
