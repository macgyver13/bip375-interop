"""Where a checkout stands against its tracked branch and pull request (``projects status --remote``).

The tracked branch is ``track.branch`` from interop.yaml, or else the upstream of the
checked-out git branch. Read-only: remote heads come from ``git ls-remote`` and
``gh pr view``, and nothing is fetched, so a remote commit the checkout does not have
gets no ahead/behind counts.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Mapping

from sp_interop.core.models import Checkout


def _run(cmd: list[str]) -> tuple[str | None, str | None]:
    """Return ``(stdout, None)`` on success, ``(None, error)`` otherwise."""
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, str(exc)
    if done.returncode != 0:
        return None, (done.stderr.strip().splitlines() or [f"exit {done.returncode}"])[-1]
    return done.stdout.strip(), None


def _git(path: Path, *args: str) -> str | None:
    return _run(["git", "-C", str(path), *args])[0]


def github_url(repo: str) -> str:
    return f"https://github.com/{repo}.git"


def _tracked_branch(checkout: Checkout) -> tuple[str, str, str] | None:
    """Return ``(label, url, branch)`` for the branch this checkout tracks, if any."""
    if checkout.track_branch:
        repo, branch = checkout.track_branch.split(":", 1)
        return checkout.track_branch, github_url(repo), branch
    upstream = _git(checkout.path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if not upstream or "/" not in upstream:
        return None
    remote, branch = upstream.split("/", 1)
    url = _git(checkout.path, "remote", "get-url", remote)
    return (upstream, url, branch) if url else None


def _compare(path: Path, local: str | None, remote: str | None) -> dict[str, Any]:
    """Ahead counts local commits the remote lacks; behind counts the reverse."""
    out: dict[str, Any] = {"matches_local": None, "ahead": None, "behind": None}
    if not local or not remote:
        return out
    out["matches_local"] = local == remote
    counts = _git(path, "rev-list", "--left-right", "--count", f"{local}...{remote}")
    if counts:
        ahead, behind = counts.split()
        out["ahead"], out["behind"] = int(ahead), int(behind)
    return out


def _branch_block(checkout: Checkout, local: str | None) -> dict[str, Any] | None:
    tracked = _tracked_branch(checkout)
    if tracked is None:
        return None
    label, url, branch = tracked
    out, error = _run(["git", "ls-remote", url, f"refs/heads/{branch}"])
    revision = out.split()[0] if out else None
    return {
        "spec": label,
        "source": "config" if checkout.track_branch else "upstream",
        "revision": revision,
        "exists": None if error else revision is not None,
        "error": error,
        **_compare(checkout.path, local, revision),
    }


def _pr_block(checkout: Checkout, local: str | None) -> dict[str, Any] | None:
    if not checkout.track_pr:
        return None
    repo, number = checkout.track_pr.split("#", 1)
    out, error = _run([
        "gh", "pr", "view", number, "-R", repo,
        "--json", "state,headRefOid,headRefName,headRepositoryOwner,updatedAt,url",
    ])
    data: Mapping[str, Any] = json.loads(out) if out else {}
    revision = data.get("headRefOid")
    owner = (data.get("headRepositoryOwner") or {}).get("login")
    return {
        "spec": checkout.track_pr,
        "state": data.get("state"),
        "head_ref": f"{owner}:{data['headRefName']}" if data.get("headRefName") else None,
        "revision": revision,
        "updated_at": data.get("updatedAt"),
        "url": data.get("url"),
        "error": error,
        **_compare(checkout.path, local, revision),
    }


def provenance_block(checkout: Checkout | None, checkout_info: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The checkout's own revision (the jj working-copy commit when it has changes, else
    git HEAD) vs the tracked branch and PR."""
    if checkout is None or checkout_info is None or not checkout.path.is_dir():
        return None
    # An unchanged jj working copy holds the same files as git HEAD (its parent).
    changed = checkout_info.get("dirty") is not False
    local = (changed and checkout_info.get("jj_working_copy")) or checkout_info.get("head_revision")
    return {
        "local": {"ref": checkout_info.get("branch"), "revision": local},
        "branch": _branch_block(checkout, local),
        "pr": _pr_block(checkout, local),
    }


def _relation(block: Mapping[str, Any]) -> str:
    if block.get("matches_local"):
        return "matches local"
    if block.get("ahead") is None:
        return "differs from local; not fetched" if block.get("matches_local") is False else "no local revision"
    return f"local {block['ahead']} ahead, {block['behind']} behind"


def render_provenance_lines(prov: Mapping[str, Any] | None, indent: str) -> list[str]:
    if not prov:
        return []
    local = prov["local"]
    lines = [f"{indent}local: {local.get('ref') or 'detached'} @ {(local.get('revision') or '-')[:8]}"]
    branch = prov.get("branch")
    if branch is None:
        lines.append(f"{indent}tracked: none (set track.branch in interop.yaml)")
    elif branch["error"]:
        lines.append(f"{indent}tracked: {branch['spec']}: {branch['error']}")
    elif not branch["exists"]:
        lines.append(f"{indent}tracked: {branch['spec']} NOT PUSHED")
    else:
        lines.append(f"{indent}tracked: {branch['spec']} @ {branch['revision'][:8]} ({_relation(branch)})")
    pr = prov.get("pr")
    if pr is not None:
        if pr["error"]:
            lines.append(f"{indent}pr: {pr['spec']}: {pr['error']}")
        else:
            lines.append(
                f"{indent}pr: {pr['spec']} {pr['state']} {pr['head_ref']} @ {pr['revision'][:8]}, "
                f"updated {(pr['updated_at'] or '')[:10]} ({_relation(pr)})"
            )
    return lines
