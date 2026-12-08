"""Krux worker: runs Krux's own PSBT signer headless, one JSON line in, one out.

Not a provider. ``sp_interop.providers.krux`` starts this file as a separate process
with ``python -I -S`` and a scrubbed environment, so Krux's vendored embit never meets
the harness's and the firmware code sees nothing of the caller's environment.
Hardware modules are stubbed the way Krux's own tests do (tests/conftest.py), then
``PSBTSigner`` runs as the firmware runs it: validate on load, sign, export.

Environment: ``KRUX_CHECKOUT``, a Krux checkout with ``vendor/embit`` initialized.

Request:  {"psbt": base64, "mnemonic": str}
Response: {"outcome": "signed"|"refused"|"crashed", "reason": str, "psbt": base64|null}
"""

import base64
import hashlib
import json
import os
import random
import sys
import time
import traceback
import types
from unittest import mock

# The m5stickv board Krux's tests use (tests/shared_mocks.py: board_m5stickv), only
# what the signing path reads.
BOARD_CONFIG = {
    "type": "m5stickv",
    "lcd": {"height": 135, "width": 240, "invert": 0, "dir": 40, "lcd_type": 3},
    "board_info": {"BUTTON_A": 36, "BUTTON_B": 37},
    "krux": {
        "pins": {"BUTTON_A": 36, "BUTTON_B": 37, "I2C_SCL": 28, "I2C_SDA": 29},
        "display": {"touch": False, "font": [8, 14], "font_wide": [14, 14]},
    },
}


def _setup(root):
    for rel in ("vendor/embit/src", "src"):
        sys.path.insert(0, os.path.join(root, rel))
    from embit.util import secp256k1

    sys.modules["secp256k1"] = mock.MagicMock(wraps=secp256k1)
    sys.modules["urandom"] = random
    sys.modules["ujson"] = json
    sys.modules["uhashlib_hw"] = mock.MagicMock(
        pbkdf2_hmac_sha256=lambda secret, salt, rounds: hashlib.pbkdf2_hmac(
            "sha256", secret, salt, rounds),
        sha256=hashlib.sha256,
    )
    # uUR is a native extension on the device. Only the UR paths use it and this
    # worker passes base64, so a stand-in is enough.
    ur = types.ModuleType("uUR")
    ur.UR = type("UR", (), {})
    ur.Types = mock.MagicMock()
    sys.modules["uUR"] = ur
    for name in ("qrcode", "flash", "machine", "sensor", "lcd", "Maix", "fpioa_manager",
                 "pmu", "image", "ucryptolib", "shannon", "deflate", "uos"):
        sys.modules[name] = mock.MagicMock()
    sys.modules["board"] = mock.MagicMock(config=BOARD_CONFIG)
    time.sleep_ms = mock.MagicMock()
    time.ticks_ms = mock.MagicMock(return_value=1)
    sys.print_exception = mock.MagicMock()


def _where():
    """The last frames of the current traceback, so a crash says where it happened."""

    frames = traceback.extract_tb(sys.exc_info()[2])[-3:]
    return " > ".join("%s:%d" % (os.path.basename(f.filename), f.lineno) for f in frames)


def _handle(request):
    from embit.networks import NETWORKS
    from krux.key import TYPE_SINGLESIG, Key
    from krux.psbt import PSBTSigner
    from krux.qr import FORMAT_NONE
    from krux.wallet import Wallet

    wallet = Wallet(Key(request["mnemonic"], TYPE_SINGLESIG, NETWORKS["test"]))
    try:
        signer = PSBTSigner(wallet, request["psbt"], FORMAT_NONE)
        signer.sign()
    except ValueError as exc:
        # Krux's own refusals, on load or while signing.
        return {"outcome": "refused", "reason": str(exc), "psbt": None}
    exported, _ = signer.psbt_qr()
    if isinstance(exported, bytes):
        exported = exported.decode()
    # A base64 request comes back base64; anything else would be raw bytes.
    base64.b64decode(exported, validate=True)
    return {"outcome": "signed", "reason": "", "psbt": exported}


def main():
    _setup(os.environ["KRUX_CHECKOUT"])
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            response = _handle(json.loads(line))
        except Exception as exc:  # noqa: BLE001 - anything else is Krux crashing
            response = {"outcome": "crashed", "psbt": None,
                        "reason": "%s: %s @ %s" % (type(exc).__name__, exc, _where())}
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
