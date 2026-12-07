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
    try:
        from validator.validate_psbt import validate_bip375_psbt
    except ImportError:
        try:
            # Later revisions keep it in test_runner.py; their checks raise instead of returning.
            from test_runner import validate_bip375_psbt
        except ImportError:
            validate_bip375_psbt = _sequential_checks()

    def judge_psbt(text: str) -> tuple[bool, str]:
        ok, message, failing_check = validate_bip375_psbt(text)
        if ok:
            return True, "reference: all BIP-375 checks passed"
        return False, f"reference: {failing_check} failed: {message}"

    return judge_psbt


def _sequential_checks():
    """The reference before it exported validate_bip375_psbt (bips master): run its four
    checks in order, as that revision's test_runner.py does."""

    from validator.psbt_bip375 import BIP375PSBT
    from validator.validate_psbt import (
        validate_ecdh_coverage,
        validate_input_eligibility,
        validate_output_scripts,
        validate_psbt_structure,
    )

    checks = (("psbt_structure", validate_psbt_structure), ("ecdh_coverage", validate_ecdh_coverage),
              ("input_eligibility", validate_input_eligibility), ("output_scripts", validate_output_scripts))

    def validate(text: str) -> tuple[bool, str, str | None]:
        psbt = BIP375PSBT.from_base64(text)
        for name, check in checks:
            ok, message = check(psbt)
            if not ok:
                return False, message, name
        return True, "All checks passed", None

    return validate


if __name__ == "__main__":
    checkout = Path(os.environ[CHECKOUT_ENV])
    serve_judge(
        _reference_judge(checkout),
        implementation("bip375-reference", "unversioned", Path(__file__), checkout),
    )
