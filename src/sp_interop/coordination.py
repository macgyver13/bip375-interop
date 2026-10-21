"""Coordinator manifests for v2 cases.

Mirrors ``bip375_interop.coordinator.prepare_manifest`` field for field, so the four
coordinator helpers read the same shape. The differences: txid, vout and the parent
transaction come from a prevout backend, and recipients may be the v2 wallets
``rcpt-1`` and ``rcpt-2``, with BIP-352 labels on the spend key.
"""

from __future__ import annotations

from typing import Sequence

from bip375_interop.verification import expected_plain_output_script

from .case import CaseSpec
from .prevouts import Prevout
from .recipients import labeled_spend_pk, recipient
from .wallets import input_key

SEQUENCE = 0xFFFFFFFE  # prepare_manifest default for inputs that declare no sequence
_SIGHASH = {"all": 1, "default": 0}


def build_manifest(spec: CaseSpec, prevouts: Sequence[Prevout]) -> dict:
    """The ``sp-create`` payload for ``spec``, spending ``prevouts`` in input order."""

    seeds = {p.name: p.seed_id for p in spec.participants}
    inputs = []
    for index, (item, prevout) in enumerate(zip(spec.inputs, prevouts, strict=True)):
        key = input_key(seeds[item.owner], item.type, index)
        derivation = {"pubkey_hex": key.pubkey.hex(),
                      "master_fingerprint_hex": key.fingerprint.hex(), "path": list(key.path)}
        inp = {"txid": prevout.txid, "vout": prevout.vout, "amount_sat": prevout.amount_sat,
               "script_pubkey_hex": prevout.script_pubkey.hex(), "sequence": SEQUENCE,
               "sighash_type": _SIGHASH[item.sighash], "bip32_derivations": [],
               "prev_tx_hex": prevout.parent_tx.hex()}
        if item.type == "p2wpkh":
            inp["bip32_derivations"] = [derivation]
        else:
            inp["taproot_internal_key_hex"] = key.pubkey[1:].hex()  # x-only key
            inp["taproot_bip32_derivations"] = [derivation]
        inputs.append(inp)
    recipients = []
    for item in spec.outputs:
        if item.type == "silent-payment":
            recipients.append({
                "amount_sat": item.amount_sat,
                "scan_pubkey_hex": recipient(item.recipient).scan_pk.hex(),
                "spend_pubkey_hex": labeled_spend_pk(item.recipient, item.label).hex(),
            })
        else:
            recipients.append({"amount_sat": item.amount_sat,
                               "script_pubkey_hex": expected_plain_output_script(item.type).hex()})
    # prepare_manifest takes this from the last input's key; kept for the same shape.
    return {"network": "regtest", "scan_sk_hex": "11" * 32,
            "spend_pubkey_hex": key.pubkey.hex(), "inputs": inputs,
            "recipients": recipients, "fee_rate_sat_per_vb": 2}
