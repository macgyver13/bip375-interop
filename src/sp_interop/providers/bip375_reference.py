"""Judge shim over the BIP-375 reference validator in the bips checkout.

The checkout comes from BIP375_REFERENCE_CHECKOUT, set by the manifest. The
reference tree (bip-0375/) is put on sys.path inside this process only, with
the same roots test_runner.py uses. The reference runs every check on every
PSBT stage, as its own workflow does: each check passes an unfinished PSBT
unless the data it reads is already present.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from sp_interop.providers._judge import implementation, serve_judge

CHECKOUT_ENV = "BIP375_REFERENCE_CHECKOUT"
REFERENCE_DIR = "bip-0375"


def _reference_judge(checkout: Path):
    reference = checkout / REFERENCE_DIR
    for root in (reference, reference / "deps", reference / "deps" / "secp256k1lab" / "src"):
        sys.path.insert(0, str(root))
    from validator.validate_psbt import validate_bip375_psbt

    def judge_psbt(text: str) -> tuple[bool, str]:
        ok, message, failing_check = validate_bip375_psbt(text)
        if ok:
            return True, "reference: all BIP-375 checks passed"
        return False, f"reference: {failing_check} failed: {message}"

    return judge_psbt


if __name__ == "__main__":
    checkout = Path(os.environ[CHECKOUT_ENV])
    serve_judge(
        _reference_judge(checkout),
        implementation("bip375-reference", "unversioned", Path(__file__), checkout),
    )
