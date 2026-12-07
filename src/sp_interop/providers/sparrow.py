"""Sparrow provider: Sparrow/Drongo PSBTv2 creator and judge.

Runs ``sparrow-coordinator`` (this repo's Gradle jar, built with ``./gradlew jar`` in
``sparrow-coordinator/``) through java, via ``SparrowCoordinatorAdapter``. The registry
reports the provider as not installed until that jar exists.

Upstream Drongo exposes PSBTv2 creation (``new PSBT(tx)``) and PSBT parsing/validation
(``new PSBT(bytes)`` plus ``extractTransaction()`` -> ``validateSilentPayments`` on
finalized PSBTs). Drongo has no coordinator-side ECDH share resolution API (its
``Wallet.computeSilentPaymentOutputs`` requires private wallet keys), so ``resolve`` is
not claimed.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from bip375_interop.adapters.sparrow import SparrowCoordinatorAdapter, SparrowCoordinatorError

from ..contract import ProviderRejected, serve
from . import checkout_dir, decode_psbt, encode_psbt, hello, implementation, verdict

OPERATIONS = ("hello", "sp-create", "judge")
SCRIPT_TYPES = ("p2wpkh", "p2tr-keypath")
FEATURES = ("multi-recipient",)


def create(adapter: SparrowCoordinatorAdapter, payload: dict) -> dict:
    manifest = payload.get("manifest")
    if not isinstance(manifest, dict):
        raise ProviderRejected("invalid-request", "sp-create needs a manifest object")
    with tempfile.TemporaryDirectory() as tmp:
        manifest_path, out = Path(tmp, "manifest.json"), Path(tmp, "created.psbt")
        manifest_path.write_text(json.dumps(manifest))
        try:
            adapter.create(manifest_path, out)
        except SparrowCoordinatorError as exc:
            raise ProviderRejected("create-refused", str(exc)) from None
        return {"psbt": encode_psbt(out.read_bytes())}


def judge(adapter: SparrowCoordinatorAdapter, payload: dict) -> dict:
    if not payload.get("psbt"):
        return verdict("n/a", "sparrow judges PSBTs, not bare transactions")
    try:
        raw = decode_psbt(payload)
    except Exception as exc:  # noqa: BLE001 - unparseable input is a reject verdict
        return verdict("reject", f"drongo: invalid base64 psbt: {exc}")
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp, "judge.psbt")
        source.write_bytes(raw)
        try:
            out = adapter.judge(source)
        except SparrowCoordinatorError as exc:
            raise RuntimeError(str(exc)) from None
    return verdict(out.get("verdict", "reject"), str(out.get("reason", "")))


def main() -> None:
    checkout = checkout_dir()
    if checkout is None:
        raise SystemExit("SP_INTEROP_CHECKOUT must name the sparrow checkout")
    adapter = SparrowCoordinatorAdapter(checkout)
    serve({
        "hello": lambda payload: hello(OPERATIONS, SCRIPT_TYPES, FEATURES),
        "sp-create": lambda payload: create(adapter, payload),
        "judge": lambda payload: judge(adapter, payload),
    }, implementation("sparrow", checkout, artifact=adapter.jar))


if __name__ == "__main__":
    main()
