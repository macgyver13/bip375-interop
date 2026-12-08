"""SeedSigner worker: runs SeedSigner's own PSBT signing & trimming headless, one JSON line in, one out.

Not a provider. ``sp_interop.providers.seedsigner`` starts this file as a separate
process using the SeedSigner checkout's own ``.venv`` (when present) and puts
``<checkout>/src`` first on ``sys.path``, executing upstream
``seedsigner.models.psbt_parser.PSBTParser`` directly (matching
``src/seedsigner/views/psbt_views.py``: ``SilentPaymentsPSBT.parse`` ->
``psbt.sign_with(root)`` -> ``PSBTParser.trim(psbt)`` / ``validate_sp_export``).

Environment: ``SEEDSIGNER_CHECKOUT``, a SeedSigner checkout with
``src/seedsigner/models/psbt_parser.py``.

Request:  {"psbt": base64, "mnemonic": str, "network": str}
Response: {"outcome": "signed"|"refused"|"crashed", "reason": str, "psbt": base64|null}
"""

import base64
import json
import os
import sys
import traceback


def _setup(root: str) -> None:
    script_dir = os.path.realpath(os.path.dirname(os.path.abspath(__file__)))
    sys.path[:] = [p for p in sys.path if os.path.realpath(p) != script_dir]
    src_dir = os.path.join(root, "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)


def _where() -> str:
    frames = traceback.extract_tb(sys.exc_info()[2])[-3:]
    return " > ".join("%s:%d" % (os.path.basename(f.filename), f.lineno) for f in frames)


def _handle(request: dict) -> dict:
    from embit import bip32, bip39
    from embit.base import EmbitError
    from embit.networks import NETWORKS
    from embit.silent_payments.psbt import SilentPaymentsPSBT
    from seedsigner.models.psbt_parser import PSBTParser

    raw = base64.b64decode(request["psbt"], validate=True)
    network_name = request.get("network") or "regtest"
    net = NETWORKS["main"] if network_name == "main" else NETWORKS["test"]
    seed = bip39.mnemonic_to_seed(request["mnemonic"])
    root = bip32.HDKey.from_seed(seed, version=net["xprv"])

    try:
        psbt = SilentPaymentsPSBT.parse(raw)
        has_sp = PSBTParser.has_sp_content(psbt)
        progress_before = PSBTParser.sig_count(psbt)
        sig_result = psbt.sign_with(root)
        if has_sp:
            if sig_result == 0:
                return {"outcome": "refused", "reason": "SeedSigner signed 0 inputs", "psbt": None}
        else:
            if PSBTParser.sig_count(psbt) == progress_before:
                return {"outcome": "refused", "reason": "SeedSigner signed 0 inputs", "psbt": None}
        # trim() also runs PSBTParser.validate_sp_export(trimmed) on SP PSBTs.
        trimmed = PSBTParser.trim(psbt)
    except (EmbitError, ValueError) as exc:
        return {"outcome": "refused", "reason": f"{type(exc).__name__}: {exc}", "psbt": None}

    encoded = base64.b64encode(trimmed.serialize()).decode("ascii")
    return {"outcome": "signed", "reason": "", "psbt": encoded}


def main() -> None:
    _setup(os.environ["SEEDSIGNER_CHECKOUT"])
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            response = _handle(json.loads(line))
        except Exception as exc:  # noqa: BLE001 - anything else is SeedSigner crashing
            response = {
                "outcome": "crashed",
                "psbt": None,
                "reason": "%s: %s @ %s" % (type(exc).__name__, exc, _where()),
            }
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
