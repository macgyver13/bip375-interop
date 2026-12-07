"""Judge shim over psbt-spec's ``attribute`` command.

Sends each PSBT to ``psbt-spec attribute`` as a ``deserialize`` task (the General
rules) and passes the rule IDs it reports through unchanged as ``rule_ids``. The
verdict is ``reject`` when psbt-spec lists any failed rule; the harness decides
nothing about which rules apply.
"""

from __future__ import annotations

import json
import os
import subprocess
import tomllib
from pathlib import Path
from typing import Any, Mapping

from sp_interop.contract import serve
from sp_interop.providers._judge import CAPABILITIES, PSBT_STAGES, implementation

# 370 is the PSBT version; 375 and 376 enable the silent payment rules.
BIPS = [370, 375, 376]

CHECKOUT = Path(os.environ["SP_INTEROP_CHECKOUT"]).expanduser()
BINARY = CHECKOUT / "rust/target/release/psbt-spec"


class Attribute:
    """One long-lived ``psbt-spec attribute`` process, one JSON line per request."""

    def __init__(self) -> None:
        self.proc = subprocess.Popen(
            [str(BINARY), "attribute"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        self.next_id = 0

    def ask(self, request: Mapping[str, Any]) -> dict[str, Any]:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.next_id += 1
        self.proc.stdin.write(json.dumps({"id": self.next_id, **request}) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError("psbt-spec attribute exited")
        return json.loads(line)


def judge(attribute: Attribute, payload: Mapping[str, Any]) -> dict[str, Any]:
    stage = payload.get("stage")
    psbt = payload.get("psbt")
    if stage not in PSBT_STAGES:
        return {"verdict": "n/a", "reason": f"stage {stage!r} is not one this judge checks"}
    if not isinstance(psbt, str):
        return {"verdict": "n/a", "reason": f"stage {stage!r} has no psbt to judge"}
    # TODO: role tasks (sign, finalize with psbt and returned) would add ROLE-* IDs on
    # interop hops, but the judge payload carries only the snapshot, not the hop's input.
    answer = attribute.ask({"task": "deserialize", "bips": BIPS, "psbt": psbt})
    if "error" in answer:
        return {"verdict": "error", "reason": f"psbt-spec: {answer['error']}"}
    failed = list(answer.get("failed") or [])
    incomplete = list(answer.get("incomplete") or [])
    if failed:
        reason = "psbt-spec: failed " + ", ".join(failed)
    else:
        reason = "psbt-spec: General rules passed"
    if incomplete:
        reason += "; incomplete " + ", ".join(incomplete)
    return {"verdict": "reject" if failed else "accept", "reason": reason, "rule_ids": failed}


def main() -> None:
    attribute = Attribute()
    spec = attribute.ask({"task": "hello"}).get("spec") or {}
    version = tomllib.loads((CHECKOUT / "rust/Cargo.toml").read_text())["package"]["version"]
    block = implementation("psbt-spec", version, BINARY, None)
    # psbt-spec reports its checkout's git HEAD at runtime, not the revision the binary was
    # built from. TODO: no build stamp yet, so a stale release binary goes unnoticed.
    block["sourceRevision"] = spec.get("revision")
    serve(
        {
            "hello": lambda _payload: {"capabilities": CAPABILITIES},
            "judge": lambda payload: judge(attribute, payload),
        },
        block,
    )


if __name__ == "__main__":
    main()
