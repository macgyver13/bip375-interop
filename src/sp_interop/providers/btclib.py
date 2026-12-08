"""btclib-wallet provider: coordinator, signer, finalizer, extractor, judge and receiver.

Runs under btclib-wallet's own venv (manifest ``python: btclib``). Creation reuses
``sp_interop.adapters.btclib_coordinator``, the signer phases reuse
``signer_worker.BtclibWorker``, and the judge mirrors ``btclib_validate``.
"""

from __future__ import annotations

import importlib.metadata
import os
import sys
from pathlib import Path
from typing import Any


def _prefer_configured_checkout() -> Path | None:
    configured = os.environ.get("SP_INTEROP_CHECKOUT")
    if not configured:
        return None
    checkout = Path(configured).expanduser()
    for candidate in (checkout / "src", checkout):
        if (candidate / "btclib_wallet" / "__init__.py").is_file():
            text = str(candidate)
            if text not in sys.path:
                sys.path.insert(0, text)
            break
    return checkout


_prefer_configured_checkout()

from btclib.exceptions import BTClibTypeError, BTClibValueError  # noqa: E402
from btclib.script.script_pub_key import is_p2tr  # noqa: E402
from btclib.script.witness import Witness  # noqa: E402
from btclib.tx import Tx  # noqa: E402
from btclib_ecc.curves import point_from_pub_key, secp256k1, tweak_add_var  # noqa: E402
from btclib_wallet import silent_payments as bip352  # noqa: E402
from btclib_wallet.psbt import psbt as psbt_module  # noqa: E402
from btclib_wallet.psbt import silent_payments as bip375  # noqa: E402
from btclib_wallet.psbt.psbt import Psbt, extract_tx, finalize  # noqa: E402

from sp_interop.adapters.btclib_coordinator import create_psbt, resolve_psbt
from sp_interop.adapters.signer_worker import BtclibWorker, WorkerRequestError

from ..contract import ProviderRejected, serve
from . import checked_psbt, checkout_dir, decode_psbt, encode_psbt, fully_signed, hello, implementation, verdict

OPERATIONS = ("hello", "reset", "sp-create", "sp-contribute", "sp-resolve", "sp-sign",
              "finalize", "extract", "judge", "scan")
SCRIPT_TYPES = ("p2wpkh", "p2tr-keypath")
# No sighash-default: btclib-wallet still applies the SIGHASH_ALL rule from before BIP-375 0.1.4.
FEATURES = ("global-share", "per-input-share", "co-owner", "resolve-signs",
            "label-recipient", "multi-recipient")
# btclib refuses a bad PSBT with these; anything else is a shim or library bug.
_REFUSALS = (BTClibValueError, BTClibTypeError)


class BtclibProvider:
    def __init__(self) -> None:
        self.worker = BtclibWorker()
        self.mnemonic: str | None = None

    def handlers(self) -> dict:
        return {
            "hello": lambda payload: hello(OPERATIONS, SCRIPT_TYPES, FEATURES),
            "reset": self.reset,
            "sp-create": self.create,
            "sp-contribute": lambda payload: self.process(payload, "contribute"),
            "sp-resolve": self.resolve,
            "sp-sign": lambda payload: self.process(payload, "sign"),
            "finalize": self.finalize,
            "extract": self.extract,
            "judge": self.judge,
            "scan": scan,
        }

    def reset(self, payload: dict) -> dict:
        mnemonic = payload.get("mnemonic")
        if not isinstance(mnemonic, str) or not mnemonic:
            raise ProviderRejected("invalid-request", "reset needs a mnemonic")
        self.mnemonic = mnemonic
        return {}

    def create(self, payload: dict) -> dict:
        manifest = payload.get("manifest")
        if not isinstance(manifest, dict):
            raise ProviderRejected("invalid-request", "sp-create needs a manifest object")
        try:
            psbt = create_psbt(manifest)
        except _REFUSALS as exc:
            raise ProviderRejected("create-refused", str(exc)) from None
        return {"psbt": encode_psbt(psbt.serialize())}

    def resolve(self, payload: dict) -> dict:
        if payload.get("as") != "coordinator":
            return self.process(payload, "resolve-sign")
        raw = checked_psbt(payload)
        try:
            psbt = resolve_psbt(_parse(raw))
        except (ValueError, *_REFUSALS) as exc:
            raise ProviderRejected("resolve-refused", str(exc)) from None
        return {"psbt": encode_psbt(psbt.serialize())}

    def process(self, payload: dict, phase: str) -> dict:
        raw = checked_psbt(payload)
        if self.mnemonic is None:
            raise ProviderRejected("no-seed", "reset with a mnemonic before signing")
        request = {"suite": "bip375", "phase": phase, "psbt": encode_psbt(raw),
                   "mnemonic": self.mnemonic}
        try:
            result = self.worker.process(request)
        except WorkerRequestError as exc:
            raise ProviderRejected(exc.code.replace("_", "-"), str(exc)) from None
        except _REFUSALS as exc:
            raise ProviderRejected("signer-refused", str(exc)) from None
        return {"psbt": result["psbt"]}

    def finalize(self, payload: dict) -> dict:
        psbt = _parse(decode_psbt(payload))
        try:
            return {"psbt": encode_psbt(finalize(psbt).serialize())}
        except _REFUSALS as exc:
            raise ProviderRejected("finalize-refused", str(exc)) from None

    def extract(self, payload: dict) -> dict:
        psbt = _parse(decode_psbt(payload))
        try:
            # finalize is a no-op on finalized inputs, as btclib_validate relies on.
            tx = extract_tx(finalize(psbt))
        except _REFUSALS as exc:
            raise ProviderRejected("extract-refused", str(exc)) from None
        return {"tx": tx.serialize(include_witness=True).hex()}

    def judge(self, payload: dict) -> dict:
        if not payload.get("psbt"):
            return verdict("n/a", "btclib judges PSBTs, not bare transactions")
        stage = "decode"
        try:
            raw = decode_psbt(payload)
            stage = "parse"
            psbt = Psbt.parse(raw)
            if payload.get("stage") == "final" or fully_signed(raw):
                stage = "finalize"
                finalized = finalize(psbt)
                stage = "extract_tx"
                extract_tx(finalized)
                return verdict("accept", "finalized and extracted with BIP-375 extractor checks")
            stage = "bip375"
            bip375.assert_as_valid(psbt)
        except Exception as exc:  # noqa: BLE001 - any rejection is a verdict, not a crash
            return verdict("reject", f"{stage}: {exc}")
        return verdict("accept", "BIP-375 field, share, eligibility and output script checks pass")


def _parse(raw: bytes) -> Psbt:
    try:
        return Psbt.parse(raw)
    except _REFUSALS as exc:
        raise ProviderRejected("invalid-psbt", f"btclib cannot parse the PSBT: {exc}") from None


def scan(payload: dict) -> dict:
    """BIP-352 receiver scan with ``scan_transaction_outputs`` for each recipient."""

    tx = Tx.parse(bytes.fromhex(payload["tx"]))
    prevouts = payload["prevouts"]
    if len(prevouts) != len(tx.vin):
        raise ProviderRejected("invalid-request", "prevouts must match the transaction's inputs")
    pub_keys = []
    for tx_in, prevout in zip(tx.vin, prevouts):
        script_pub_key = bytes.fromhex(prevout["script_pubkey"])
        key = bip352.pub_key_from_input(script_pub_key, tx_in.script_sig,
                                        tx_in.script_witness or Witness())
        if key is not None:
            pub_keys.append((key, script_pub_key))
    outpoints = [tx_in.prev_out for tx_in in tx.vin]
    taproot = {tx_out.script_pub_key.script[2:]: vout for vout, tx_out in enumerate(tx.vout)
               if is_p2tr(tx_out.script_pub_key.script)}
    found: list[dict[str, Any]] = []
    if not pub_keys or not taproot:
        return {"found": found}
    try:
        tweak = bip352.tweak_data(outpoints, bip352.pub_key_sum([key for key, _ in pub_keys]))
    except BTClibValueError:
        # Input keys summing to infinity: BIP-352 skips the transaction.
        return {"found": found}
    for recipient in payload["recipients"]:
        b_scan = int(recipient["scan_sk"], 16)
        spend_pk = bytes.fromhex(recipient["spend_pk"])
        labels = [int(m) for m in recipient.get("labels") or []]
        outputs = bip352.scan_transaction_outputs(
            b_scan, spend_pk, outpoints, pub_keys, list(taproot),
            bip352.label_lookup(b_scan, labels) if labels else None,
        )
        secret = bip352.shared_secret(b_scan, tweak)
        for output in outputs:
            vout = taproot[output.pub_key]
            item = {"recipient": recipient["id"], "vout": vout,
                    "amount_sat": tx.vout[vout].value}
            label = _label(output.pub_key, secret, spend_pk, b_scan, labels, len(outputs))
            if label is not None:
                item["label"] = label
            found.append(item)
    return {"found": found}


def _label(pub_key: bytes, secret, spend_pk: bytes, b_scan: int, labels: list[int],
           count: int) -> int | None:
    """Which label, if any, an output was paid to: the scan result folds it into the tweak."""

    spend = point_from_pub_key(spend_pk)
    for m in labels:
        B_m = tweak_add_var(spend, bip352.label_tweak(b_scan, m), secp256k1)
        if any(bip352.output_key(secret, B_m, k) == pub_key for k in range(count)):
            return m
    return None


def main() -> None:
    checkout = checkout_dir()
    serve(BtclibProvider().handlers(), implementation(
        "btclib-wallet", checkout, importlib.metadata.version("btclib_wallet"),
        psbt_module.__file__,
    ))


if __name__ == "__main__":
    main()
