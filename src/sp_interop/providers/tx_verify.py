"""Offline consensus script verifier: judges the extracted transaction.

Wraps the harness's own ``tx-verify`` binary (``tx-verify/`` crate, built under the
shared Rust target dir). PSBT stages are not its to judge.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from ..contract import ProviderRejected, serve
from ..manifest import rust_target
from . import git, hello, implementation, verdict

OPERATIONS = ("hello", "judge")
REPO = Path(__file__).resolve().parents[3]


def _binary() -> Path:
    return rust_target() / "release" / "tx-verify"


def judge(payload: dict) -> dict:
    if payload.get("stage") != "final-tx":
        return verdict("n/a", "tx-verify judges the extracted transaction only")
    if not isinstance(payload.get("tx"), str) or not isinstance(payload.get("prevouts"), list):
        raise ProviderRejected("invalid-request", "final-tx judging needs tx and prevouts")
    binary = _binary()
    if not binary.is_file():
        raise RuntimeError(f"{binary} is not built")
    request = json.dumps({"tx": payload["tx"], "prevouts": payload["prevouts"]})
    result = subprocess.run([str(binary)], input=request, capture_output=True, text=True,
                            timeout=60)
    if result.returncode != 0:
        # Exit 2 is malformed input: the harness sent something tx-verify cannot read.
        raise RuntimeError(f"tx-verify exited {result.returncode}: {result.stderr.strip()}")
    output = json.loads(result.stdout)
    return verdict(output["verdict"], output.get("reason") or "")


def main() -> None:
    # The binary is built from this repo, so the harness checkout is its source.
    # TODO: read the version from tx-verify/Cargo.toml once the crate lands on this branch.
    serve({"hello": lambda payload: hello(OPERATIONS, (), ()), "judge": judge},
          implementation("tx-verify", REPO, git(REPO, "describe", "--tags", "--always", "--dirty"),
                         _binary()))


if __name__ == "__main__":
    main()
