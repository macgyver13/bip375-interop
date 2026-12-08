"""Shared BIP-375/376 invariants, phase contracts, and test recipient constants."""

from __future__ import annotations

from binascii import unhexlify

from .errors import InteropError
from .models import Scenario
from .psbt_maps import DiffSummary, _encode_compact_size, parse_psbt, semantic_diff


class VerificationError(InteropError):
    """A run completed transport but did not produce required PSBT evidence."""


_RECIPIENTS = {
    "recipient-a": (
        unhexlify("027a487fc19fb769877b8742d6ea18118f3c4e72b1ea8c6de602a7ad4a41dbe068"),
        unhexlify("0361e1b1e9de5e42cb2007f7ca54b9e0d57ed13938fad56d3f19e57513a8fce039"),
    ),
    "recipient-b": (
        unhexlify("034f355bdcb7cc0af728ef3cceb9615d90684bb5b2ca5f859ab0f0b704075871aa"),
        unhexlify("02466d7fcae563e5cb09a0d1870bb580344804617879a14949cf22285f1bae3f27"),
    ),
}
_PLAIN_DEST_PUBKEY = unhexlify(
    "0230282f721a0742d05986818c9cbd71757394d4c6602cd6814d5647e50b57e28c"
)

# BIP-376 spend key: one fixed key per account, per Coldcard's
# validate_silent_payment_inputs and Jade's wallet_is_expected_sp_spend_path
# required shape (352h/coin_type'/account'/0h/0).
_BIP352_SPEND_PATH = (0x80000160, 0x80000001, 0x80000000, 0x80000000, 0)

_SIGNATURE_FIELDS = {"partial_signature", "tap_key_signature"}
_UTXO_FIELDS = {"witness_utxo", "non_witness_utxo"}
_SECURITY_FIELDS = {
    "input": _SIGNATURE_FIELDS | _UTXO_FIELDS | {
        "sighash_type", "final_scriptsig", "final_scriptwitness",
        "sp_ecdh_share", "sp_dleq",
    },
    "output": {"script", "sp_v0_info"},
    "global": {"sp_ecdh_share", "sp_dleq", "tx_modifiable"},
}


def recipient_keys(recipient_id: str) -> tuple[bytes, bytes]:
    """Scan and spend keys for a named recipient. Unknown ids raise KeyError."""

    try:
        return _RECIPIENTS[recipient_id]
    except KeyError:
        raise KeyError(recipient_id) from None


def known_recipient_ids() -> tuple[str, ...]:
    return tuple(sorted(_RECIPIENTS))


def expected_plain_output_script(output_type: str) -> bytes:
    """Raw script written for a plain p2wpkh or p2tr output."""

    from embit import ec, script

    pubkey = ec.PublicKey.parse(_PLAIN_DEST_PUBKEY)
    if output_type == "p2wpkh":
        return script.p2wpkh(pubkey).data
    if output_type == "p2tr":
        return script.p2tr(pubkey).data
    raise VerificationError(f"no plain output script for type {output_type!r}")


def sp_spend_test_tweak(index: int) -> bytes:
    """Fixed sp_tweak carried by a generated sp-spend input at ``index``."""

    from embit.hashes import tagged_hash

    return tagged_hash("bip375-interop/sp-spend-test-tweak", bytes([index]))


def sp_spend_input(scope, root, amount: int, tweak: bytes, sighash_type: int) -> None:
    """Fill ``scope`` as a BIP-376 input spending a Silent Payment output."""

    from embit import script
    from embit.psbt import DerivationPath
    from embit.transaction import TransactionOutput

    path = _BIP352_SPEND_PATH
    spend_hd = root.derive(path)
    spend_pubkey = spend_hd.get_public_key()
    output_key = spend_hd.key.sp_spend_tweak(tweak)
    scope.witness_utxo = TransactionOutput(amount, script.Script(b"\x51\x20" + output_key.xonly()))
    scope.sp_tweak = tweak
    scope.sp_spend_bip32_derivations[spend_pubkey.sec()] = DerivationPath(root.my_fingerprint, path)
    scope.sighash_type = sighash_type


def require_input_utxos(psbt: bytes) -> str:
    """Require every input to already carry a UTXO before any signer runs.

    An input may carry ``witness_utxo``, ``non_witness_utxo``, or both. Both
    must agree: the embedded transaction's txid matches ``previous_txid``, and
    the output at ``output_index`` matches ``witness_utxo`` when present.
    Returns ``declared`` when any input has only ``witness_utxo``, or
    ``non_witness_utxo`` when every input was checked against its embedded tx.
    """

    parsed = parse_psbt(psbt)
    if not parsed.inputs:
        raise VerificationError("PSBT has no inputs to check for a UTXO")
    declared_only = False
    for index, item in enumerate(parsed.inputs):
        witness = item.get(b"\x01")
        non_witness = item.get(b"\x00")
        if witness is None and non_witness is None:
            raise VerificationError(
                f"input {index} is missing witness_utxo and non_witness_utxo"
            )
        if non_witness is not None:
            _check_non_witness_utxo(index, item, non_witness, witness)
        else:
            declared_only = True
    return "declared" if declared_only else "non_witness_utxo"


def _check_non_witness_utxo(
    index: int, item, raw_tx: bytes, witness: bytes | None
) -> None:
    from embit.transaction import Transaction

    prev = item.get(b"\x0e")
    vout_raw = item.get(b"\x0f")
    if prev is None or vout_raw is None:
        raise VerificationError(
            f"input {index} is missing previous txid or output index"
        )
    try:
        tx = Transaction.parse(raw_tx)
    except Exception as exc:
        raise VerificationError(
            f"input {index} non_witness_utxo is not a transaction"
        ) from exc
    if tx.txid() != bytes(reversed(prev)):
        raise VerificationError(
            f"input {index} non_witness_utxo txid does not match previous_txid"
        )
    vout = int.from_bytes(vout_raw, "little")
    if vout >= len(tx.vout):
        raise VerificationError(
            f"input {index} output index {vout} is past the non_witness_utxo outputs"
        )
    if witness is not None and tx.vout[vout].serialize() != witness:
        raise VerificationError(
            f"input {index} witness_utxo does not match non_witness_utxo output {vout}"
        )


def assert_created_inputs(manifest: dict, raw: bytes) -> None:
    """The coordinator must retain the declared transaction fields and key origins."""

    from embit import ec
    from embit.silent_payments import SilentPaymentsPSBT

    parsed = parse_psbt(raw)
    psbt = SilentPaymentsPSBT.parse(raw)
    for index, expected in enumerate(manifest["inputs"]):
        inp = parsed.inputs[index]
        if inp.get(b"\x10") != expected["sequence"].to_bytes(4, "little"):
            raise VerificationError(f"coordinator input {index} changed sequence")
        if inp.get(b"\x03") != expected["sighash_type"].to_bytes(4, "little"):
            raise VerificationError(f"coordinator input {index} changed sighash")
        actual = psbt.inputs[index]
        for field in ("bip32_derivations", "taproot_bip32_derivations"):
            for derivation in expected.get(field, []):
                pubkey = ec.PublicKey.parse(bytes.fromhex(derivation["pubkey_hex"]))
                origins = getattr(actual, field)
                origin = (next((value for key, value in origins.items() if key.xonly() == pubkey.xonly()), None)
                          if field == "taproot_bip32_derivations" else origins.get(pubkey))
                if field == "taproot_bip32_derivations" and origin is not None:
                    leaves, origin = origin
                    if leaves:
                        raise VerificationError(f"coordinator input {index} added taproot leaves")
                if (origin is None or origin.fingerprint.hex() != derivation["master_fingerprint_hex"]
                        or list(origin.derivation) != derivation["path"]):
                    raise VerificationError(f"coordinator input {index} changed key origin")
        if "taproot_internal_key_hex" in expected:
            if actual.taproot_internal_key is None or actual.taproot_internal_key.xonly().hex() != expected["taproot_internal_key_hex"]:
                raise VerificationError(f"coordinator input {index} changed taproot internal key")


def assert_resolution_preserves_signatures(before: bytes, after: bytes) -> None:
    """A coordinator may confirm resolution but may not replace device evidence."""

    diff = semantic_diff(before, after)
    for change in (*diff.added, *diff.removed, *diff.modified):
        if (change.scope == "global" and change.field == "tx_modifiable"
                and change.after_hex in {None, "00"}):
            continue
        raise VerificationError(f"coordinator resolution changed signed {change.scope} {change.field}")


def _global_share_phase(scenario: Scenario) -> bool:
    """Single-owner and explicit global runs write the global share."""

    owners = {item.get("owner") for item in scenario.inputs}
    mode = scenario.suite_config.get("contribution_mode", "per-input")
    return mode == "global" or len(owners) <= 1


def _witness(*items: bytes) -> bytes:
    return _encode_compact_size(len(items)) + b"".join(
        _encode_compact_size(len(item)) + item for item in items
    )


def _signature_witnesses(diff: DiffSummary, index: int) -> set[bytes]:
    """Final witnesses made of exactly a signature added on this input in this step."""

    stacks = set()
    for change in diff.added:
        if change.scope != "input" or change.index != index:
            continue
        if change.field == "tap_key_signature":
            stacks.add(_witness(bytes.fromhex(change.after_hex)))
        elif change.field == "partial_signature":
            pubkey = bytes.fromhex(change.key_hex)[1:]
            stacks.add(_witness(bytes.fromhex(change.after_hex), pubkey))
    return stacks


def _addition_allowed(
    scenario: Scenario, phase: str, owned: set[int], change, diff: DiffSummary
) -> bool:
    """Security-relevant additions this phase is supposed to make.

    Proprietary and unknown fields are not in this set and stay additive.
    """

    if change.scope == "input" and change.field in _SIGNATURE_FIELDS:
        return phase in {"resolve-sign", "sign"} and change.index in owned
    # A signer that also finalizes (SeedSigner's embit, on taproot inputs) may
    # add a final witness, but only one carrying the signature it just added,
    # since verification checks the signature and the witness is what is broadcast.
    if change.scope == "input" and change.field == "final_scriptwitness":
        return (
            phase in {"resolve-sign", "sign"}
            and change.index in owned
            and bytes.fromhex(change.after_hex) in _signature_witnesses(diff, change.index)
        )
    if change.scope == "input" and change.field in {"sp_ecdh_share", "sp_dleq"}:
        if phase == "contribute" and change.index in owned:
            return True
        # The resolving signer has no contribute round, so their share lands here.
        return (
            phase == "resolve-sign"
            and change.index in owned
            and not _global_share_phase(scenario)
        )
    if change.scope == "output" and change.field == "script":
        return phase == "resolve-sign"
    if change.scope == "global" and change.field in {"sp_ecdh_share", "sp_dleq"}:
        # A contribute phase in a global run only happens when a coordinator resolves.
        return phase in {"contribute", "resolve-sign"} and _global_share_phase(scenario)
    return False


def _reject_security_addition(signer: str, phase: str, change) -> None:
    if change.scope == "input" and change.field in _SIGNATURE_FIELDS:
        raise VerificationError(
            f"signer {signer!r} added a signature on unowned input {change.index} "
            f"during the {phase} phase"
        )
    if change.field in _UTXO_FIELDS:
        raise VerificationError(
            f"signer {signer!r} added a witness UTXO during the {phase} phase"
        )
    where = change.scope if change.index is None else f"{change.scope} {change.index}"
    raise VerificationError(
        f"signer {signer!r} added {where} {change.field} during the {phase} phase"
    )


def _assert_phase_contract(
    scenario: Scenario, phase: str, signer: str, diff: DiffSummary
) -> None:
    if phase not in {"contribute", "resolve-sign", "sign"}:
        return
    owned = {
        index for index, item in enumerate(scenario.inputs) if item.get("owner") == signer
    }
    for change in diff.added:
        fields = _SECURITY_FIELDS.get(change.scope)
        if fields is None or change.field not in fields:
            continue
        if _addition_allowed(scenario, phase, owned, change, diff):
            continue
        if change.scope == "input" and change.field in _SIGNATURE_FIELDS and phase == "contribute":
            if change.index not in owned:
                raise VerificationError(
                    f"signer {signer!r} added a signature on unowned input {change.index} "
                    "during the contribute phase"
                )
            raise VerificationError(
                f"signer {signer!r} added a signature during the contribute phase"
            )
        _reject_security_addition(signer, phase, change)
    if phase == "contribute":
        if not owned:
            return
        for index in sorted(owned):
            added = {
                change.field
                for change in diff.added
                if change.scope == "input" and change.index == index
            }
            if "sp_ecdh_share" not in added:
                raise VerificationError(
                    f"signer {signer!r} did not add a Silent Payment ECDH share during "
                    "the contribute phase"
                )
            if "sp_dleq" not in added:
                raise VerificationError(
                    f"signer {signer!r} did not add a Silent Payment DLEQ proof during "
                    "the contribute phase"
                )
        return
    if not owned:
        return
    if not any(
        change.scope == "input" and change.index in owned and change.field in _SIGNATURE_FIELDS
        for change in diff.added
    ):
        raise VerificationError(
            f"signer {signer!r} did not add a signature during the {phase} phase"
        )
