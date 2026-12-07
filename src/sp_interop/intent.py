"""Intent binding of a created PSBT against its case spec and prevouts.

Unlike ``verification._verify_scenario_intent``, it knows the named recipient wallets
(``rcpt-1``, ``rcpt-2``) as well as the pubkey-only ones.
"""

from __future__ import annotations

from typing import Sequence

from embit.transaction import TransactionOutput

from sp_interop.core.psbt_maps import parse_psbt
from sp_interop.core.invariants import VerificationError, expected_plain_output_script

from .case import CaseSpec
from .prevouts import Prevout
from .recipients import sp_info

# Key types a freshly created PSBT must not carry yet.
_SIGNED_INPUT_KEYS = {
    0x02: "partial signature", 0x07: "final scriptSig", 0x08: "final witness",
    0x13: "taproot key signature", 0x1D: "ECDH share", 0x1E: "DLEQ proof",
}
_SIGNED_GLOBAL_KEYS = {0x07: "global ECDH share", 0x08: "global DLEQ proof"}


def check_created(spec: CaseSpec, prevouts: Sequence[Prevout], psbt: bytes) -> None:
    """Raise VerificationError unless ``psbt`` spends exactly the case's prevouts, in
    order, to exactly the case's outputs, and carries no signing evidence yet."""

    parsed = parse_psbt(psbt)
    if len(parsed.inputs) != len(spec.inputs):
        raise VerificationError(
            f"created PSBT has {len(parsed.inputs)} inputs, case has {len(spec.inputs)}")
    for index, (item, prevout) in enumerate(zip(parsed.inputs, prevouts)):
        txid = item.get(b"\x0e")[::-1].hex()
        vout = int.from_bytes(item.get(b"\x0f"), "little")
        if (txid, vout) != (prevout.txid, prevout.vout):
            raise VerificationError(
                f"input {index} spends {txid}:{vout}, expected {prevout.txid}:{prevout.vout}")
        witness_utxo = item.get(b"\x01")
        if witness_utxo is None:
            raise VerificationError(f"input {index} has no witness_utxo")
        utxo = TransactionOutput.parse(witness_utxo)
        if utxo.value != prevout.amount_sat or utxo.script_pubkey.data != prevout.script_pubkey:
            raise VerificationError(f"input {index} witness_utxo does not match its prevout")
        for entry in item.entries:
            if entry.key_type in _SIGNED_INPUT_KEYS:
                raise VerificationError(
                    f"created PSBT input {index} already has a {_SIGNED_INPUT_KEYS[entry.key_type]}")
    for entry in parsed.globals.entries:
        if entry.key_type in _SIGNED_GLOBAL_KEYS:
            raise VerificationError(f"created PSBT already has a {_SIGNED_GLOBAL_KEYS[entry.key_type]}")
    if len(parsed.outputs) != len(spec.outputs):
        raise VerificationError(
            f"created PSBT has {len(parsed.outputs)} outputs, case has {len(spec.outputs)}")
    for index, (item, expected) in enumerate(zip(parsed.outputs, spec.outputs)):
        amount = int.from_bytes(item.get(b"\x03"), "little")
        if amount != expected.amount_sat:
            raise VerificationError(
                f"output {index} pays {amount} sat, expected {expected.amount_sat}")
        if expected.type == "silent-payment":
            if item.get(b"\x09") != sp_info(expected.recipient, expected.label):
                raise VerificationError(
                    f"output {index} silent payment info does not match {expected.recipient}"
                    + (f" label {expected.label}" if expected.label is not None else ""))
        elif item.get(b"\x04") != expected_plain_output_script(expected.type):
            raise VerificationError(f"output {index} script is not the expected {expected.type} script")
