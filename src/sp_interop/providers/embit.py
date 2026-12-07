"""Judge shim over embit's silent payments code.

Every check reads only the PSBT, so no scenario intent is needed: embit's own
BIP-375 validation, share and DLEQ proofs, output scripts recomputed from the
shares, and signatures against the keys the PSBT declares. embit has no
receiver scanner, so this provider only judges.

Finalize is not judged: the Input Finalizer prunes the redeem scripts and
taproot internal keys that embit needs to decide silent payment eligibility,
so for a finalized PSBT that eligibility is undetermined and the verdict is n/a.
"""

from __future__ import annotations

import base64
from importlib.metadata import version as package_version
from pathlib import Path

import embit
from embit import ec
from embit.base import EmbitError
from embit.hashes import hash160
from embit.silent_payments import SilentPaymentsPSBT
from embit.silent_payments.dleq import verify_dleq_proof
from embit.silent_payments.sp import (
    derive_recipient_outputs,
    get_eligible_inputs,
    get_input_hash,
    group_sp_outputs_by_scan_key,
    pubkey_hash_from_script,
)
from embit.util.secp256k1 import (
    EC_COMPRESSED,
    ec_pubkey_combine,
    ec_pubkey_parse,
    ec_pubkey_serialize,
    ec_pubkey_tweak_mul,
)

from sp_interop.providers._judge import implementation, serve_judge

PSBT_IN_SP_DLEQ = 0x1E
PSBT_IN_SP_ECDH_SHARE = 0x1D
SIGHASH_ALL = 0x01
SIGHASH_DEFAULT = 0x00
P2TR_PREFIX = b"\x51\x20"
STAGES = ("create", "contribute", "resolve", "sign")


def _input_pubkey(inp) -> bytes | None:
    """The public key a BIP-352 input contributes, or None when the PSBT does not carry it.

    A taproot input contributes its output key. Otherwise it is the BIP32
    derivation whose hash160 the prevout commits to.
    """

    script = inp.script_pubkey
    if script.script_type() == "p2tr":
        return b"\x02" + script.data[2:34]
    commitment = pubkey_hash_from_script(script, inp.redeem_script)
    return next((pub.sec() for pub in inp.bip32_derivations if hash160(pub.sec()) == commitment), None)


def _sum_points(points: list[bytes]) -> bytes:
    total = None
    for point in points:
        handle = ec_pubkey_parse(point)
        total = handle if total is None else ec_pubkey_combine(total, handle)
    return ec_pubkey_serialize(total, EC_COMPRESSED)


def _scan_key_failure(psbt, eligible, pubkeys, outpoints, scan_sec, spend_keys, out_indices):
    """Check one scan key's shares, DLEQ proofs and output scripts. Returns a failure or None."""

    global_share = psbt.sp_ecdh_shares.get(scan_sec)
    shares = {i: psbt.inputs[i].unknown.get(bytes([PSBT_IN_SP_ECDH_SHARE]) + scan_sec) for i in eligible}
    scripted = [out for out in out_indices if psbt.outputs[out].script_pubkey is not None]
    if not eligible:
        if scripted or global_share is not None:
            return f"output {out_indices[0]} needs an eligible input, and the PSBT has none"
        return None
    unkeyed = [i for i in eligible if pubkeys[i] is None]
    if unkeyed and (global_share is not None or scripted or any(shares.values())):
        return f"eligible input {unkeyed[0]} has no public key to verify its share against"

    try:
        a_sum = _sum_points([pubkeys[i] for i in eligible])
    except ValueError:  # secp256k1 cannot combine to the point at infinity
        return "the eligible input keys sum to the point at infinity"
    if global_share is not None:
        proof = psbt.sp_dleq_proofs.get(scan_sec)
        if proof is None:
            return "global ECDH share has no DLEQ proof"
        if not verify_dleq_proof(a_sum, scan_sec, global_share, proof):
            return "global DLEQ proof does not verify"
        combined, missing = global_share, None
    else:
        for i in eligible:
            if shares[i] is None:
                continue
            proof = psbt.inputs[i].unknown.get(bytes([PSBT_IN_SP_DLEQ]) + scan_sec)
            if proof is None:
                return f"input {i} ECDH share has no DLEQ proof"
            if not verify_dleq_proof(pubkeys[i], scan_sec, shares[i], proof):
                return f"input {i} DLEQ proof does not verify"
        missing = next((i for i in eligible if shares[i] is None), None)
        combined = None if missing is not None else _sum_points(list(shares.values()))

    if not scripted:
        return None
    if combined is None:
        return f"output {scripted[0]} has a script but eligible input {missing} has no ECDH share"
    point = bytearray(ec_pubkey_parse(combined))
    ec_pubkey_tweak_mul(point, get_input_hash(outpoints, a_sum))
    expected = derive_recipient_outputs(ec_pubkey_serialize(point, EC_COMPRESSED), spend_keys)
    for position, out in enumerate(out_indices):
        script = psbt.outputs[out].script_pubkey
        if script is not None and script.data != P2TR_PREFIX + expected[position]:
            return f"output {out} script does not match the silent payment derivation"
    return None


def _sp_failure(psbt) -> str | None:
    for index, inp in enumerate(psbt.inputs):
        for key in inp.unknown:
            if key[0] in (PSBT_IN_SP_ECDH_SHARE, PSBT_IN_SP_DLEQ):
                try:
                    ec_pubkey_parse(key[1:])
                except ValueError:
                    return f"input {index} keys a share or proof by a scan key that is not a valid point"
    scan_spend_groups, output_indices = group_sp_outputs_by_scan_key(psbt.outputs)
    if not scan_spend_groups:
        return None
    eligible = get_eligible_inputs(psbt.inputs)
    pubkeys = {i: _input_pubkey(psbt.inputs[i]) for i in eligible}
    outpoints = [inp.vin for inp in psbt.inputs]
    for scan_sec, (_, spend_keys) in scan_spend_groups.items():
        failure = _scan_key_failure(
            psbt, eligible, pubkeys, outpoints, scan_sec, spend_keys, output_indices[scan_sec],
        )
        if failure is not None:
            return failure
    return None


def _signature_failure(psbt) -> str | None:
    unscripted = next((i for i, out in enumerate(psbt.outputs) if out.script_pubkey is None), None)
    for index, inp in enumerate(psbt.inputs):
        # The sighash commits to every output script, so a signature cannot exist yet.
        if unscripted is not None and (inp.partial_sigs or inp.taproot_key_sig is not None):
            return f"input {index} is signed before output {unscripted} has a script"
        allowed = (SIGHASH_ALL, SIGHASH_DEFAULT) if inp.is_taproot else (SIGHASH_ALL,)
        if psbt.has_sp_outputs and inp.sighash_type is not None and inp.sighash_type not in allowed:
            return f"input {index} sighash type {inp.sighash_type} is not allowed with silent payments"
        for pub, raw in inp.partial_sigs.items():
            try:
                sig = ec.Signature.parse(raw[:-1])
            except Exception:  # noqa: BLE001 - any parse failure is a malformed signature
                return f"input {index} partial signature is not DER plus a sighash byte"
            if psbt.has_sp_outputs and raw[-1] != SIGHASH_ALL:
                return f"input {index} has a non-SIGHASH_ALL signature with silent payments"
            if not pub.verify(sig, psbt.sighash(index, sighash=raw[-1])):
                return f"input {index} partial signature does not verify"
        sig = inp.taproot_key_sig
        if sig is None:
            continue
        if not inp.is_taproot or len(sig) not in (64, 65):
            return f"input {index} taproot signature is malformed"
        sighash = sig[64] if len(sig) == 65 else SIGHASH_DEFAULT
        if len(sig) == 65 and sighash == SIGHASH_DEFAULT:
            return f"input {index} taproot signature has an explicit sighash byte 0x00"
        if psbt.has_sp_outputs and sighash not in (SIGHASH_DEFAULT, SIGHASH_ALL):
            return f"input {index} has a non-SIGHASH_ALL signature with silent payments"
        key = ec.PublicKey.parse(b"\x02" + inp.script_pubkey.data[2:34])
        if not key.schnorr_verify(ec.SchnorrSig(sig[:64]), psbt.sighash(index, sighash=sighash)):
            return f"input {index} taproot signature does not verify"
    return None


def _judge_psbt(text: str) -> tuple[bool, str]:
    try:
        psbt = SilentPaymentsPSBT.parse(base64.b64decode(text, validate=True))
    except Exception as exc:  # noqa: BLE001 - a PSBT that does not parse is a rejection
        return False, f"embit: PSBT does not parse: {exc}"
    try:
        psbt.validate_sp()
        failure = _sp_failure(psbt) or _signature_failure(psbt)
    except EmbitError as exc:
        return False, f"embit: {exc}"
    if failure is not None:
        return False, f"embit: {failure}"
    return True, "embit: BIP-375 share, DLEQ, output script and signature checks passed"


if __name__ == "__main__":
    checkout = Path(embit.__file__).resolve().parents[2]
    serve_judge(
        _judge_psbt,
        implementation("embit", package_version("embit"), Path(__file__), checkout),
        STAGES,
    )
