"""BIP-375 Coordinator using btclib-wallet.

Runs in btclib-wallet's own venv (see adapters/btclib.py), so it imports
nothing from bip375_interop.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from btclib.fee import FeeRate
from btclib.tx import TxOut
from btclib_wallet.psbt.psbt import (
    INPUTS_MODIFIABLE,
    OUTPUTS_MODIFIABLE,
    Psbt,
    extract_tx,
    finalize,
)
from btclib_wallet.bip32.key_origin import BIP32KeyOrigin
from btclib_wallet.psbt.psbt_in import PsbtIn
from btclib_wallet.psbt.silent_payments import set_output_scripts
from btclib_wallet.tx_builder import build_psbt


def create(manifest_path: str, out_path: str) -> None:
    manifest = json.loads(Path(manifest_path).read_text())
    Path(out_path).write_bytes(create_psbt(manifest).serialize())


def create_psbt(manifest: dict) -> Psbt:
    inputs: list[PsbtIn] = []
    for inp in manifest.get("inputs", []):
        txid_hex = inp["txid"]
        # Internal byte order for txid
        txid_bytes = bytes.fromhex(txid_hex)
        vout = int(inp["vout"])
        amount_sat = int(inp["amount_sat"])
        script_pubkey = bytes.fromhex(inp["script_pubkey_hex"])
        sequence = inp.get("sequence", 0xFFFFFFFF)

        # BIP-375 input key metadata for eligibility
        hd_key_paths: dict[bytes, BIP32KeyOrigin] = {}
        for d in inp.get("bip32_derivations", []):
            pk = bytes.fromhex(d["pubkey_hex"])
            fp = bytes.fromhex(d.get("master_fingerprint_hex", "00000000"))
            path = d.get("path", [0])
            hd_key_paths[pk] = BIP32KeyOrigin(fp, path)

        # BIP-371 key origins are keyed by x-only key and carry no leaf hashes
        taproot_hd_key_paths: dict[bytes, tuple[list[bytes], BIP32KeyOrigin]] = {}
        for d in inp.get("taproot_bip32_derivations", []):
            pk = bytes.fromhex(d["pubkey_hex"])[-32:]
            fp = bytes.fromhex(d.get("master_fingerprint_hex", "00000000"))
            path = d.get("path", [0])
            taproot_hd_key_paths[pk] = ([], BIP32KeyOrigin(fp, path))

        taproot_internal_key = (
            bytes.fromhex(inp["taproot_internal_key_hex"])
            if "taproot_internal_key_hex" in inp
            else b""
        )
        sig_hash_type = inp.get("sighash_type")

        witness_utxo = TxOut(amount_sat, script_pubkey)
        inputs.append(
            PsbtIn(
                previous_tx_id=txid_bytes,
                output_index=vout,
                witness_utxo=witness_utxo,
                sequence=sequence,
                hd_key_paths=hd_key_paths,
                taproot_hd_key_paths=taproot_hd_key_paths,
                taproot_internal_key=taproot_internal_key,
                sig_hash_type=sig_hash_type,
            )
        )

    outputs: list[TxOut] = []
    sp_data: list[tuple[int, bytes]] = []

    for idx, r in enumerate(manifest.get("recipients", [])):
        amount_sat = int(r["amount_sat"])
        if "scan_pubkey_hex" in r and "spend_pubkey_hex" in r:
            scan_bytes = bytes.fromhex(r["scan_pubkey_hex"])
            spend_bytes = bytes.fromhex(r["spend_pubkey_hex"])
            # Temporary dummy script for sizing in build_psbt (P2TR 34 bytes)
            dummy_script = b"\x51\x20" + b"\x00" * 32
            outputs.append(TxOut(amount_sat, dummy_script))
            sp_data.append((idx, scan_bytes + spend_bytes))
        elif "script_pubkey_hex" in r:
            spk = bytes.fromhex(r["script_pubkey_hex"])
            outputs.append(TxOut(amount_sat, spk))
        else:
            raise ValueError(f"recipient {idx}: unsupported recipient format")

    fee_rate_sat_per_vb = manifest.get("fee_rate_sat_per_vb", 2)
    fee_rate = FeeRate(sats_per_kvbyte=int(fee_rate_sat_per_vb * 1000))

    funded = build_psbt(inputs, outputs, fee_rate, change_script_pub_key=None)
    psbt_v2 = funded.psbt.to_v2()

    # Attach sp_v0_info to Silent Payment outputs and clear temporary scriptPubKey
    for out_idx, info in sp_data:
        psbt_v2.outputs[out_idx].sp_v0_info = info
        psbt_v2.outputs[out_idx].script_pub_key = None

    # Set modifiable flags
    psbt_v2.tx_modifiable = INPUTS_MODIFIABLE | OUTPUTS_MODIFIABLE
    psbt_v2.assert_valid()
    return psbt_v2


def resolve(config_path: str, in_path: str, out_path: str) -> None:
    psbt_bytes = Path(in_path).read_bytes()
    psbt = Psbt.parse(psbt_bytes)
    Path(out_path).write_bytes(resolve_psbt(psbt).serialize())


def resolve_psbt(psbt: Psbt) -> Psbt:
    # Precondition: verify that external hardware shares are present
    has_sp_outputs = any(o.sp_v0_info for o in psbt.outputs)
    if has_sp_outputs:
        has_global_share = bool(psbt.sp_ecdh_shares)
        has_input_shares = any(bool(i.sp_ecdh_shares) for i in psbt.inputs)
        if not has_global_share and not has_input_shares:
            raise ValueError("precondition failed: missing external hardware ECDH shares on PSBT")

    # Derives silent payment output scripts and clears modifiable flags
    set_output_scripts(psbt)
    psbt.assert_valid()
    return psbt


def finalize_tx(config_path: str, in_path: str, out_path: str) -> None:
    psbt_bytes = Path(in_path).read_bytes()
    psbt = Psbt.parse(psbt_bytes)

    finalized = finalize(psbt)
    tx = extract_tx(finalized)

    Path(out_path).write_bytes(tx.serialize(include_witness=True))


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python btclib_coordinator.py <create|resolve|finalize> [args...]", file=sys.stderr)
        sys.exit(1)

    cmd = sys.argv[1]
    try:
        if cmd == "create":
            if len(sys.argv) != 4:
                raise ValueError("Usage: btclib_coordinator.py create <manifest.json> <out.psbt>")
            create(sys.argv[2], sys.argv[3])
        elif cmd == "resolve":
            if len(sys.argv) != 5:
                raise ValueError("Usage: btclib_coordinator.py resolve <config.json> <in.psbt> <out.psbt>")
            resolve(sys.argv[2], sys.argv[3], sys.argv[4])
        elif cmd == "finalize":
            if len(sys.argv) != 5:
                raise ValueError("Usage: btclib_coordinator.py finalize <config.json> <in.psbt> <out.tx>")
            finalize_tx(sys.argv[2], sys.argv[3], sys.argv[4])
        else:
            raise ValueError(f"Unknown command: {cmd}")
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
