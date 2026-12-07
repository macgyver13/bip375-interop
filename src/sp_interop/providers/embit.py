"""Judge shim over embit's silent payments code.

Delegates strictly to upstream ``SilentPaymentsPSBT.parse()`` and
``psbt.validate_sp()``. Any BIP-375 check not performed by upstream embit
surfaces honestly as an ``accept`` verdict rather than being masked by
harness-owned validation logic.
"""

from __future__ import annotations

import base64
from importlib.metadata import version as package_version
from pathlib import Path

import embit
from embit.base import EmbitError
from embit.silent_payments import SilentPaymentsPSBT

from sp_interop.providers._judge import PSBT_STAGES, implementation, serve_judge


def _judge_psbt(text: str) -> tuple[bool, str]:
    try:
        psbt = SilentPaymentsPSBT.parse(base64.b64decode(text, validate=True))
    except Exception as exc:  # noqa: BLE001 - a PSBT that does not parse is a rejection
        return False, f"embit: PSBT does not parse: {exc}"
    try:
        psbt.validate_sp()
    except EmbitError as exc:
        return False, f"embit: {exc}"
    return True, "embit: SilentPaymentsPSBT.parse and validate_sp passed"


if __name__ == "__main__":
    checkout = Path(embit.__file__).resolve().parents[2]
    serve_judge(
        _judge_psbt,
        implementation("embit", package_version("embit"), Path(__file__), checkout),
        PSBT_STAGES,
    )
