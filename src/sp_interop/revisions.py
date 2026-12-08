"""Revision resolution and ephemeral tree export across jj and git repositories."""

from __future__ import annotations

import io
import subprocess
import sys
import tarfile
from dataclasses import dataclass
from pathlib import Path

from sp_interop.core.errors import InteropError


class RevisionError(InteropError):
    """Failed to resolve a revision or export a repository snapshot."""


@dataclass(frozen=True)
class ResolvedRev:
    checkout_name: str
    repo_path: Path
    revision_spec: str
    commit_id: str
    vcs: str  # "jj" or "git"


def is_jj_repo(path: Path) -> bool:
    return (path / ".jj").is_dir()


def _jj_resolve(repo_path: Path, rev_spec: str, name: str) -> tuple[str, bool]:
    """Resolve rev_spec to exactly one jj commit; return (commit_id, is_conflicted)."""
    res = subprocess.run(
        ["jj", "-R", str(repo_path), "log", "-r", rev_spec, "--no-graph",
         "-T", 'commit_id ++ " " ++ conflict ++ "\n"'],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        err = res.stderr.strip() or res.stdout.strip()
        raise RevisionError(f"{name}: failed to resolve jj revision '{rev_spec}': {err}")
    rows = [line.split() for line in res.stdout.splitlines() if line.strip()]
    if not rows:
        raise RevisionError(f"{name}: revision '{rev_spec}' resolved to 0 commits")
    if len(rows) > 1:
        raise RevisionError(
            f"{name}: revision '{rev_spec}' resolved to multiple commits ({len(rows)}): "
            f"{[r[0] for r in rows]}"
        )
    return rows[0][0], rows[0][1] == "true"


def _warn_if_stale_bookmark(repo_path: Path, rev_spec: str, commit_id: str, name: str) -> None:
    """Warn when a bare name resolves to a local bookmark that differs from its @origin."""
    if "@" in rev_spec:
        return
    try:
        origin_id, _ = _jj_resolve(repo_path, f"{rev_spec}@origin", name)
    except RevisionError:
        return
    if origin_id != commit_id:
        print(
            f"warning: {name}: '{rev_spec}' ({commit_id[:8]}) differs from '{rev_spec}@origin' "
            f"({origin_id[:8]}); the local bookmark may be stale",
            file=sys.stderr,
        )


def resolve_revision(repo_path: Path, rev_spec: str, checkout_name: str = "") -> ResolvedRev:
    """Resolve a revision specification (branch, tag, SHA, jj change_id, or revset) to a full commit ID."""
    repo_path = repo_path.resolve()
    name = checkout_name or repo_path.name
    if not repo_path.is_dir():
        raise RevisionError(f"{name}: repository path does not exist: {repo_path}")

    if is_jj_repo(repo_path):
        commit_id, conflicted = _jj_resolve(repo_path, rev_spec, name)
        if conflicted:
            raise RevisionError(
                f"{name}: revision '{rev_spec}' ({commit_id[:8]}) is conflicted, its tree holds "
                f"conflict markers. Resolve the conflict in jj before evaluating it."
            )
        _warn_if_stale_bookmark(repo_path, rev_spec, commit_id, name)
        return ResolvedRev(name, repo_path, rev_spec, commit_id, "jj")

    git_spec = rev_spec
    if git_spec.endswith("-"):
        base = git_spec[:-1] or "HEAD"
        git_spec = f"{base}~1"

    res = subprocess.run(
        ["git", "-C", str(repo_path), "rev-parse", "--verify", f"{git_spec}^{{commit}}"],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        err = res.stderr.strip() or res.stdout.strip()
        raise RevisionError(f"{name}: failed to resolve git revision '{rev_spec}': {err}")
    commit_id = res.stdout.strip()
    return ResolvedRev(name, repo_path, rev_spec, commit_id, "git")


def export_tree(resolved: ResolvedRev, target_dir: Path) -> Path:
    """Export the files of resolved.commit_id into target_dir.

    First tries git-archive (fastest for commits reachable by git).
    If that fails (e.g. unexported jj working copy or non-git commit), falls back to jj file list/show.
    """
    target_dir.mkdir(parents=True, exist_ok=True)

    # Try git archive first
    res = subprocess.run(
        ["git", "-C", str(resolved.repo_path), "archive", resolved.commit_id],
        capture_output=True,
    )
    if res.returncode == 0:
        with tarfile.open(fileobj=io.BytesIO(res.stdout), mode="r:*") as tar:
            tar.extractall(path=target_dir)
        return target_dir

    if resolved.vcs == "jj":
        # Fall back to jj file list & jj file show
        list_res = subprocess.run(
            ["jj", "--ignore-working-copy", "file", "list", "-r", resolved.commit_id],
            cwd=str(resolved.repo_path),
            capture_output=True,
            text=True,
        )
        if list_res.returncode != 0:
            err = list_res.stderr.strip()
            raise RevisionError(f"{resolved.checkout_name}: jj file list failed for {resolved.commit_id}: {err}")
        files = [f.strip() for f in list_res.stdout.splitlines() if f.strip()]
        for f in files:
            dest = target_dir / f
            dest.parent.mkdir(parents=True, exist_ok=True)
            show_res = subprocess.run(
                ["jj", "--ignore-working-copy", "file", "show", "-r", resolved.commit_id, f],
                cwd=str(resolved.repo_path),
                capture_output=True,
            )
            if show_res.returncode != 0:
                err = show_res.stderr.decode(errors="replace").strip()
                raise RevisionError(f"{resolved.checkout_name}: jj file show failed for {f}: {err}")
            dest.write_bytes(show_res.stdout)
        return target_dir

    err = res.stderr.decode(errors="replace").strip()
    raise RevisionError(f"{resolved.checkout_name}: git archive failed for {resolved.commit_id}: {err}")


def parse_target(target: str, checkouts: dict[str, Path]) -> tuple[str, str]:
    """Parse 'checkout@rev' or 'checkout' into (checkout_name, rev_spec).

    checkout name aliases:
      'bips' -> 'bip375-reference'
      'generator' -> 'bip375-test-generator'
    """
    if "@" in target:
        name, rev = target.split("@", 1)
    else:
        name, rev = target, "@"

    if name == "bips":
        name = "bip375-reference"
    elif name == "generator":
        name = "bip375-test-generator"

    if name not in checkouts:
        raise RevisionError(f"Unknown checkout '{name}'. Available: {sorted(checkouts.keys())}")
    return name, rev


def changed_files(resolved: ResolvedRev) -> list[str]:
    """Paths the resolved commit changes relative to its parent(s)."""
    if resolved.vcs == "jj":
        cmd = ["jj", "-R", str(resolved.repo_path), "diff", "-r", resolved.commit_id, "--name-only"]
    else:
        cmd = ["git", "-C", str(resolved.repo_path), "diff-tree", "--no-commit-id", "--name-only", "-r",
               resolved.commit_id]
    # jj prints paths relative to the working directory, so run from the repo root.
    res = subprocess.run(cmd, capture_output=True, text=True, cwd=resolved.repo_path)
    if res.returncode != 0:
        raise RevisionError(f"{resolved.checkout_name}: cannot list changes of {resolved.commit_id[:8]}: "
                            f"{res.stderr.strip()}")
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]
