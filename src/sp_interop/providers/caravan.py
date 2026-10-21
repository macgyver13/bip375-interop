"""Judge shim over Caravan's PsbtV2 parser (caravan-psbt), run through node.

PsbtV2's constructor runs Caravan's BIP-375 validation: field shapes, DLEQ
proofs and output script derivation. The checkout comes from CARAVAN_CHECKOUT,
set by the manifest, and needs its caravan-psbt dist built.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import subprocess
import tempfile
from pathlib import Path

import bip375_interop

from sp_interop.providers._judge import implementation, serve_judge

CHECKOUT_ENV = "CARAVAN_CHECKOUT"
DIST = Path("packages/caravan-psbt/dist/index.js")
VALIDATOR = Path(bip375_interop.__file__).resolve().parent / "caravan_validate.cjs"


def _judge_psbt_with(checkout: Path):
    def judge_psbt(text: str) -> tuple[bool, str]:
        try:
            raw = base64.b64decode(text, validate=True)
        except binascii.Error:
            return False, "caravan: PSBT is not base64"
        with tempfile.TemporaryDirectory() as scratch:
            snapshot = Path(scratch) / "snapshot.psbt"
            snapshot.write_bytes(raw)
            done = subprocess.run(
                ["node", str(VALIDATOR), str(checkout / DIST), str(snapshot)],
                capture_output=True, text=True, check=False,
            )
        if done.returncode != 0:
            raise RuntimeError(f"caravan validator crashed: {done.stderr.strip()}")
        result = json.loads(done.stdout.splitlines()[0])
        if result["ok"]:
            return True, "caravan: PsbtV2 accepted the PSBT"
        return False, f"caravan: {result['error']}"

    return judge_psbt


if __name__ == "__main__":
    checkout = Path(os.environ[CHECKOUT_ENV])
    version = json.loads((checkout / DIST.parent.parent / "package.json").read_text())["version"]
    serve_judge(
        _judge_psbt_with(checkout),
        implementation("caravan-psbt", version, Path(__file__), checkout),
    )
