"""BIP-376 spend helpers, checked against BIP-352 sender-side derivation from embit.

The sender pays with embit's own derive_sp_outputs (the private input key, the scan key
and the spend keys), and the harness must recover the same outputs from the transaction
alone, as a receiver does, and build a spend PSBT that reproduces each output script.
"""

from embit import bip32, bip39, ec
from embit.script import Script
from embit.silent_payments import SilentPaymentsPSBT
from embit.silent_payments.sp import apply_label, derive_sp_outputs
from embit.transaction import Transaction, TransactionInput, TransactionOutput, Witness

from sp_interop.core.test_seeds import mnemonic_for
from sp_interop.case import OutputSpec
from sp_interop.prevouts import Prevout, output_prevout
from sp_interop.recipients import recipient
from sp_interop.spend import build_spend_psbt, scan_tweak
from sp_interop.wallets import input_key, input_script

FUNDING_TXID = "11" * 32   # display order, as a PSBT and a prevout carry it
AMOUNT = 100_000
PAID = 40_000              # each silent payment output, leaving a fee for two outputs


def _sender_key():
    key = input_key("test-a", "p2wpkh", 0)
    root = bip32.HDKey.from_seed(bip39.mnemonic_to_seed(mnemonic_for("test-a")))
    return root.derive(list(key.path)).key.secret, key.pubkey


PRIV, PUB = _sender_key()
PREVOUTS = [Prevout(FUNDING_TXID, 0, AMOUNT, input_script("test-a", "p2wpkh", 0), b"")]


def pay(spend_keys) -> Transaction:
    """A transaction spending the funding output that pays one silent payment output per
    spend key, all to rcpt-1's scan key, derived exactly as a sender derives them."""

    scan = recipient("rcpt-1")
    groups = {scan.scan_pk: (ec.PublicKey.parse(scan.scan_pk), list(spend_keys))}
    funding = TransactionInput(bytes.fromhex(FUNDING_TXID), 0)
    _, _, results = derive_sp_outputs([PRIV], [funding], groups)
    vin = [TransactionInput(bytes.fromhex(FUNDING_TXID), 0, witness=Witness([b"\x30" * 71, PUB]))]
    vout = [TransactionOutput(PAID, Script(b"\x51\x20" + xonly)) for xonly in results[scan.scan_pk][1]]
    return Transaction(vin=vin, vout=vout)


def test_scan_tweak_recovers_each_output_and_the_spend_reproduces_it():
    spend_pk = ec.PublicKey.parse(recipient("rcpt-1").spend_pk)
    raw = pay([spend_pk, spend_pk]).serialize()
    for vout in (0, 1):
        tweak = scan_tweak(raw, PREVOUTS, "rcpt-1", [], vout)
        assert tweak is not None, vout
        spend = SilentPaymentsPSBT.parse(build_spend_psbt(
            "test-c", output_prevout(raw, vout), tweak, [OutputSpec("p2wpkh", 98_000)]))
        assert spend.inputs[0].script_pubkey.data == Transaction.parse(raw).vout[vout].script_pubkey.data
        assert spend.inputs[0].sp_tweak == tweak


def test_labeled_output_needs_its_label_to_be_recovered():
    scan = recipient("rcpt-1")
    labeled = apply_label(ec.PublicKey.parse(scan.spend_pk), ec.PrivateKey(scan.scan_sk), 1)
    raw = pay([labeled]).serialize()
    assert scan_tweak(raw, PREVOUTS, "rcpt-1", [], 0) is None
    assert scan_tweak(raw, PREVOUTS, "rcpt-1", [1], 0) is not None


def test_output_is_not_recovered_for_another_recipient():
    raw = pay([ec.PublicKey.parse(recipient("rcpt-1").spend_pk)]).serialize()
    assert scan_tweak(raw, PREVOUTS, "rcpt-2", [], 0) is None


def test_output_prevout_is_the_transaction_txid():
    raw = pay([ec.PublicKey.parse(recipient("rcpt-1").spend_pk)]).serialize()
    prevout = output_prevout(raw, 0)
    assert prevout.txid == Transaction.parse(raw).txid().hex()
    assert (prevout.vout, prevout.amount_sat) == (0, PAID)
