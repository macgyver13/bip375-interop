"""Helpers shared by the judge shims: stage routing, the judge loop, and identity.

A judge answers ``judge`` with ``{"verdict", "reason"}``. Only PSBT stages are
judged here; ``extract`` yields a transaction, which none of these shims checks,
so it returns ``n/a``.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path
from typing import Any, Callable, Mapping

from sp_interop.contract import serve

PSBT_STAGES = ("create", "contribute", "resolve", "sign", "finalize")

CAPABILITIES = {
    "operations": ["hello", "judge"],
    "roles": ["judge"],
    "psbtVersions": [2],
    "scriptTypes": ["p2wpkh", "p2tr-keypath"],
    "features": [],
}


def judge(
    payload: Mapping[str, Any],
    judge_psbt: Callable[[str], tuple[bool, str]],
    stages: tuple[str, ...] = PSBT_STAGES,
) -> dict:
    """Answer a judge request. ``judge_psbt(base64)`` returns ``(accepted, reason)``."""

    stage = payload.get("stage")
    psbt = payload.get("psbt")
    if stage not in stages:
        return {"verdict": "n/a", "reason": f"stage {stage!r} is not one this judge checks"}
    if not isinstance(psbt, str):
        return {"verdict": "n/a", "reason": f"stage {stage!r} has no psbt to judge"}
    accepted, reason = judge_psbt(psbt)
    return {"verdict": "accept" if accepted else "reject", "reason": reason}


def serve_judge(
    judge_psbt: Callable[[str], tuple[bool, str]],
    implementation: dict,
    stages: tuple[str, ...] = PSBT_STAGES,
) -> None:
    serve(
        {
            "hello": lambda _payload: {"capabilities": CAPABILITIES},
            "judge": lambda payload: judge(payload, judge_psbt, stages),
        },
        implementation,
    )


def implementation(name: str, version: str, source: Path, checkout: Path | None) -> dict:
    """Identity of a shim: its own source digest and the git revision of what it loads."""

    rev = _git_head(checkout) if checkout is not None else None
    if rev is None:
        rev = os.environ.get("SP_INTEROP_SOURCE_REVISION") or None
    return {
        "name": name,
        "version": version,
        "sourceRevision": rev,
        "artifactDigest": "sha256:" + hashlib.sha256(source.read_bytes()).hexdigest(),
    }


def _git_head(path: Path) -> str | None:
    done = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "HEAD"], capture_output=True, text=True, check=False,
    )
    return done.stdout.strip() if done.returncode == 0 else None
