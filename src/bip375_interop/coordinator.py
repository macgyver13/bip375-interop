"""Prepare library manifests without using the harness's PSBT fixture builder."""

from __future__ import annotations

from dataclasses import replace

from .adapters import (
    BtclibCoordinatorAdapter, CaravanCoordinatorAdapter, SparrowCoordinatorAdapter,
    SpdkCoordinatorAdapter,
)
from .errors import ConfigurationError
from .models import Scenario
from .test_seeds import mnemonic_for
from .verification import expected_plain_output_script, recipient_keys

COORDINATOR_ADAPTERS = {
    "spdk": SpdkCoordinatorAdapter,
    "btclib": BtclibCoordinatorAdapter,
    "caravan": CaravanCoordinatorAdapter,
    "sparrow": SparrowCoordinatorAdapter,
}


def prepare_manifest(scenario: Scenario) -> tuple[Scenario, dict]:
    """Bind deterministic test-wallet UTXOs and preserve their complete key origins."""

    from embit import bip32, bip39, script

    if not scenario.coordinator:
        raise ConfigurationError("scenario has no coordinator")
    if scenario.network not in {"regtest", "localtest"}:
        raise ConfigurationError("coordinator test-wallet creation requires regtest")
    owners = {signer.name: signer for signer in scenario.signers}
    inputs, declarations = [], []
    for index, item in enumerate(scenario.inputs):
        owner = owners.get(item.get("owner"))
        if owner is None:
            raise ConfigurationError(f"input {index} names an unknown owner")
        kind = item.get("type")
        if kind not in {"p2wpkh", "p2tr"}:
            raise ConfigurationError("coordinator test wallets support p2wpkh and p2tr inputs")
        amount = item.get("amount_sat")
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
            raise ConfigurationError(f"input {index} must have a positive amount_sat")
        root = bip32.HDKey.from_seed(bip39.mnemonic_to_seed(mnemonic_for(owner.seed_id)))
        purpose = 84 if kind == "p2wpkh" else 86
        path = [purpose | 0x80000000, 0x80000001, 0x80000000, 0, index]
        pubkey = root.derive(path).get_public_key()
        spk = script.p2wpkh(pubkey) if kind == "p2wpkh" else script.p2tr(pubkey)
        sighash = {"all": 1, "default": 0}.get(item.get("sighash", "all"))
        if sighash is None or (kind == "p2wpkh" and sighash != 1):
            raise ConfigurationError(f"input {index} has an unsupported sighash")
        txid = item.get("txid", bytes([index + 1] * 32).hex())
        try:
            if len(bytes.fromhex(txid)) != 32:
                raise ValueError("length")
        except (TypeError, ValueError) as exc:
            raise ConfigurationError(f"input {index} txid must be 32-byte display hex") from exc
        vout = item.get("vout", index)
        sequence = item.get("sequence", 0xFFFFFFFE)
        if any(not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= 0xFFFFFFFF
               for v in (vout, sequence)):
            raise ConfigurationError(f"input {index} vout and sequence must be uint32")
        derivation = {"pubkey_hex": pubkey.sec().hex(),
                      "master_fingerprint_hex": root.my_fingerprint.hex(), "path": path}
        inp = {"txid": txid, "vout": vout, "amount_sat": amount,
               "script_pubkey_hex": spk.data.hex(), "sequence": sequence,
               "sighash_type": sighash, "bip32_derivations": [derivation] if kind == "p2wpkh" else []}
        if kind == "p2tr":
            inp["taproot_internal_key_hex"] = pubkey.xonly().hex()
            inp["taproot_bip32_derivations"] = [derivation]
        inputs.append(inp)
        declarations.append({**item, "txid": txid, "vout": vout, "sequence": sequence,
                             "script_pubkey_hex": spk.data.hex()})
    recipients = []
    for index, item in enumerate(scenario.outputs):
        amount = item.get("amount_sat")
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
            raise ConfigurationError(f"output {index} must have a positive amount_sat")
        if item.get("type") == "silent-payment":
            try:
                scan, spend = recipient_keys(item.get("recipient_id"))
            except KeyError as exc:
                raise ConfigurationError(f"output {index} has an unknown recipient_id") from exc
            recipients.append({"amount_sat": amount, "scan_pubkey_hex": scan.hex(),
                               "spend_pubkey_hex": spend.hex()})
        elif item.get("type") in {"p2wpkh", "p2tr"}:
            recipients.append({"amount_sat": amount,
                               "script_pubkey_hex": expected_plain_output_script(item["type"]).hex()})
        else:
            raise ConfigurationError(f"output {index} has an unsupported type")
    if sum(x["amount_sat"] for x in inputs) <= sum(x["amount_sat"] for x in recipients):
        raise ConfigurationError("coordinator outputs must leave a positive transaction fee")
    manifest = {"network": "regtest", "scan_sk_hex": "11" * 32,
                "spend_pubkey_hex": pubkey.sec().hex(), "inputs": inputs,
                "recipients": recipients, "fee_rate_sat_per_vb": 2}
    return replace(scenario, inputs=tuple(declarations)), manifest


def assert_created_inputs(manifest: dict, raw: bytes) -> None:
    """The coordinator must retain the declared transaction fields and key origins."""

    from embit import ec
    from embit.silent_payments import SilentPaymentsPSBT
    from .psbt_maps import parse_psbt
    from .verification import VerificationError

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

    from .psbt_maps import semantic_diff
    from .verification import VerificationError

    diff = semantic_diff(before, after)
    for change in (*diff.added, *diff.removed, *diff.modified):
        if (change.scope == "global" and change.field == "tx_modifiable"
                and change.after_hex in {None, "00"}):
            continue
        raise VerificationError(f"coordinator resolution changed signed {change.scope} {change.field}")
