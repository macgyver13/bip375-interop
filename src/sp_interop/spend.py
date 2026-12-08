"""BIP-376 spends of received silent payment outputs.

The harness plays the recipient's side of BIP-352 to recover the tweak of an output a
receiver found. The sender's input keys come from the send transaction and its prevouts,
the scan and spend keys from the recipient's published test seed. The tweak is accepted
only when it reproduces the output script, so a wrong tweak fails here rather than at
the device. Only P2WPKH and P2TR inputs count, the only types a case spends.
"""

from __future__ import annotations

from typing import Iterable, Sequence

from embit import bip32, bip39
from embit.hashes import tagged_hash
from embit.silent_payments import SilentPaymentsPSBT
from embit.silent_payments.psbt import SPInputScope, SPOutputScope
from embit.silent_payments.sp import get_input_hash
from embit.script import Script
from embit.transaction import Transaction, TransactionOutput
from embit.util.key import SECP256K1_ORDER
from embit.util.secp256k1 import (
    EC_COMPRESSED,
    ec_pubkey_combine,
    ec_pubkey_parse,
    ec_pubkey_serialize,
    ec_pubkey_tweak_add,
    ec_pubkey_tweak_mul,
)

from sp_interop.core.invariants import sp_spend_input
from sp_interop.core.test_seeds import mnemonic_for
from sp_interop.core.invariants import expected_plain_output_script

from .case import OutputSpec
from .prevouts import Prevout
from .recipients import recipient

_SEQUENCE = 0xFFFFFFFE
_SIGHASH_ALL = 1
_P2TR_PREFIX = b"\x51\x20"


def _input_key(tx_in, prevout: Prevout) -> bytes | None:
    """The public key a sender's input contributes to BIP-352, or None if it contributes none."""

    script = prevout.script_pubkey
    if script[:2] == _P2TR_PREFIX:
        return b"\x02" + script[2:34]
    if len(script) == 22 and script[:2] == b"\x00\x14":
        return tx_in.witness.items[-1]
    return None


def _sum_points(points: Sequence[bytes]) -> bytes:
    total = None
    for point in points:
        handle = ec_pubkey_parse(point)
        total = handle if total is None else ec_pubkey_combine(total, handle)
    return ec_pubkey_serialize(total, EC_COMPRESSED)


def scan_tweak(tx: bytes, prevouts: Sequence[Prevout], recipient_id: str,
               labels: Iterable[int], vout: int) -> bytes | None:
    """The sp_tweak of output ``vout`` of ``tx``, paid to ``recipient_id`` on one of
    ``labels`` (or unlabeled), or None when no candidate reproduces its script.

    The tweak is t_k + label tweak, so the spend key the recipient holds plus the tweak
    is the output key. k runs over the transaction's outputs, as a receiver scans.
    """

    parsed = Transaction.parse(tx)
    keys = [key for tx_in, prevout in zip(parsed.vin, prevouts)
            if (key := _input_key(tx_in, prevout)) is not None]
    script = parsed.vout[vout].script_pubkey.data
    if not keys or script[:2] != _P2TR_PREFIX:
        return None
    item = recipient(recipient_id)
    a_sum = _sum_points(keys)
    shared = bytearray(ec_pubkey_parse(a_sum))
    ec_pubkey_tweak_mul(shared, get_input_hash(parsed.vin, a_sum))
    ec_pubkey_tweak_mul(shared, item.scan_sk)
    secret = ec_pubkey_serialize(shared, EC_COMPRESSED)
    for label in (None, *sorted(set(labels))):
        label_tweak = 0
        if label is not None:
            label_tweak = int.from_bytes(
                tagged_hash("BIP0352/Label", item.scan_sk + label.to_bytes(4, "big")), "big")
        for k in range(len(parsed.vout)):
            shared_tweak = int.from_bytes(
                tagged_hash("BIP0352/SharedSecret", secret + k.to_bytes(4, "big")), "big")
            total = (shared_tweak + label_tweak) % SECP256K1_ORDER
            if total == 0:
                continue
            tweak = total.to_bytes(32, "big")
            candidate = bytearray(ec_pubkey_parse(item.spend_pk))
            ec_pubkey_tweak_add(candidate, tweak)
            if ec_pubkey_serialize(candidate, EC_COMPRESSED)[1:] == script[2:34]:
                return tweak
    return None


def build_spend_psbt(seed_id: str, prevout: Prevout, tweak: bytes,
                     outputs: Sequence[OutputSpec]) -> bytes:
    """A BIP-376 PSBT spending ``prevout`` with the wallet of ``seed_id``, paying plain
    ``outputs``. The input carries the sp_tweak and the spend key's derivation."""

    root = bip32.HDKey.from_seed(bip39.mnemonic_to_seed(mnemonic_for(seed_id)))
    psbt = SilentPaymentsPSBT.create_v2()
    scope = SPInputScope()
    scope.txid = bytes.fromhex(prevout.txid)  # embit keeps display order and writes it reversed
    scope.vout = prevout.vout
    scope.sequence = _SEQUENCE
    sp_spend_input(scope, root, prevout.amount_sat, tweak, _SIGHASH_ALL)
    psbt.add_input(scope)
    for item in outputs:
        destination = Script(expected_plain_output_script(item.type))
        psbt.add_output(SPOutputScope(vout=TransactionOutput(item.amount_sat, destination)))
    return psbt.serialize()
