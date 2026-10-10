from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from embit import bip32, bip39
from embit.hashes import hash160

from bip375_interop.adapters.btclib import (
    BtclibCoordinatorAdapter,
    BtclibCoordinatorError,
)
from bip375_interop.adapters.spdk import spdk_cli_binary
from bip375_interop.psbt_maps import parse_psbt
from bip375_interop.test_seeds import mnemonic_for

BASELINE_CHECKOUT = Path(os.path.expanduser("~/work/interop/baseline/btclib-wallet"))


def _fake_checkout(tmp_path: Path) -> Path:
    checkout = tmp_path / "btclib-wallet"
    checkout.mkdir(parents=True)
    (checkout / "pyproject.toml").write_text("")
    (checkout / "src/btclib_wallet/psbt").mkdir(parents=True)
    (checkout / "src/btclib_wallet/psbt/psbt.py").write_text("")
    return checkout


def test_coordinator_backend_identifier_is_distinct(tmp_path: Path):
    adapter = BtclibCoordinatorAdapter(_fake_checkout(tmp_path))
    assert adapter.backend == "btclib-coordinator"
    assert adapter.role == "coordinator"


def test_coordinator_argv_does_not_expose_secrets(tmp_path: Path):
    adapter = BtclibCoordinatorAdapter(_fake_checkout(tmp_path))
    config_path = tmp_path / "config.json"
    in_psbt = tmp_path / "in.psbt"
    out_psbt = tmp_path / "out.psbt"

    secret_key = "deadbeef" * 8
    config_path.write_text(json.dumps({"scan_sk_hex": secret_key}))

    plan_create = adapter.plan_create(config_path, out_psbt)
    plan_resolve = adapter.plan_resolve(config_path, in_psbt, out_psbt)
    plan_finalize = adapter.plan_finalize(config_path, in_psbt, out_psbt)

    for plan in (plan_create, plan_resolve, plan_finalize):
        for arg in plan.argv:
            assert secret_key not in arg, f"Secret exposed in argv: {plan.argv}"


def test_coordinator_unbuilt_venv_is_reported(tmp_path: Path):
    adapter = BtclibCoordinatorAdapter(_fake_checkout(tmp_path))
    assert not adapter.python.is_file()

    with pytest.raises(BtclibCoordinatorError, match="not built"):
        adapter.create(tmp_path / "manifest.json", tmp_path / "out.psbt")


def _get_btclib_checkout() -> Path | None:
    env_path = os.environ.get("BTCLIB_CHECKOUT")
    if env_path and Path(env_path).is_dir():
        return Path(env_path)
    if BASELINE_CHECKOUT.is_dir() and (BASELINE_CHECKOUT / ".venv/bin/python").is_file():
        return BASELINE_CHECKOUT
    return None


def test_coordinator_real_create_resolve_and_finalize(tmp_path: Path):
    checkout = _get_btclib_checkout()
    if checkout is None:
        pytest.skip("btclib-wallet checkout with built .venv not available")

    adapter = BtclibCoordinatorAdapter(checkout)

    # Seed test-a for input owner
    seed = bip39.mnemonic_to_seed(mnemonic_for("test-a"))
    root = bip32.HDKey.from_seed(seed)
    owner_priv = root.key
    owner_pub = owner_priv.get_public_key()
    owner_pub_bytes = owner_pub.sec()
    p2wpkh_spk = b"\x00\x14" + hash160(owner_pub_bytes)

    # Recipient-a keys
    rcpt_scan_hex = "027a487fc19fb769877b8742d6ea18118f3c4e72b1ea8c6de602a7ad4a41dbe068"
    rcpt_spend_hex = "0361e1b1e9de5e42cb2007f7ca54b9e0d57ed13938fad56d3f19e57513a8fce039"

    manifest = {
        "network": "regtest",
        "inputs": [
            {
                "txid": "11" * 32,
                "vout": 0,
                "amount_sat": 50000,
                "script_pubkey_hex": p2wpkh_spk.hex(),
                "sequence": 0xFFFFFFFD,
                "bip32_derivations": [
                    {
                        "pubkey_hex": owner_pub_bytes.hex(),
                        "master_fingerprint_hex": "73c5da0a",
                        "path": [],
                    }
                ],
            }
        ],
        "recipients": [
            {
                "scan_pubkey_hex": rcpt_scan_hex,
                "spend_pubkey_hex": rcpt_spend_hex,
                "amount_sat": 40000,
            }
        ],
        "fee_rate_sat_per_vb": 2,
    }

    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    psbt_created = tmp_path / "created.psbt"

    # 1. Coordinator creates unsigned PSBTv2
    adapter.create(manifest_path, psbt_created)
    assert psbt_created.is_file()

    parsed = parse_psbt(psbt_created.read_bytes())
    assert len(parsed.inputs) == 1
    sp_outputs = [o for o in parsed.outputs if o.get(b"\x09") is not None]
    assert len(sp_outputs) == 1
    # Unresolved: no output script yet
    assert sp_outputs[0].get(b"\x04") is None or sp_outputs[0].get(b"\x04") == b""

    # 2. Precondition: resolve without external shares must fail
    psbt_resolved = tmp_path / "resolved.psbt"
    with pytest.raises(BtclibCoordinatorError, match="precondition failed|no ECDH share"):
        adapter.resolve(manifest_path, psbt_created, psbt_resolved)

    # 3. Simulate hardware signer: add ECDH share using btclib-wallet python script
    signer_script = f"""
from btclib_wallet.psbt.psbt import Psbt
from btclib_wallet.psbt.silent_payments import set_global_share
raw = open('{psbt_created}', 'rb').read()
psbt = Psbt.parse(raw)
set_global_share(psbt, [{int.from_bytes(owner_priv.secret, 'big')}])
open('{psbt_created}', 'wb').write(psbt.serialize())
"""
    res = subprocess.run([str(adapter.python), "-c", signer_script], capture_output=True, text=True)
    assert res.returncode == 0, f"Signer script failed: {res.stderr}"

    # 4. Coordinator resolves output scripts
    adapter.resolve(manifest_path, psbt_created, psbt_resolved)
    assert psbt_resolved.is_file()

    resolved_parsed = parse_psbt(psbt_resolved.read_bytes())
    resolved_sp_output = [o for o in resolved_parsed.outputs if o.get(b"\x09") is not None][0]
    # Output script is now derived
    assert resolved_sp_output.get(b"\x04") is not None and len(resolved_sp_output.get(b"\x04")) == 34
    # Modifiable flags cleared
    assert resolved_parsed.globals.get(b"\x06") in (b"\x00", None)

    # 5. Hardware signer signs input
    sign_script = f"""
from btclib_wallet.psbt.psbt import Psbt, sign
from btclib_wallet.psbt_signer import SoftwareSigner
from btclib_wallet.mnemonic import bip39
root = bip39.mxprv_from_mnemonic('{mnemonic_for("test-a")}')
raw = open('{psbt_resolved}', 'rb').read()
psbt = Psbt.parse(raw)
signed, signed_vins = sign(psbt, SoftwareSigner(root), require_non_witness_utxo=False)
assert 0 in signed_vins, f"Sign failed: signed_vins={{signed_vins}}"
open('{psbt_resolved}', 'wb').write(signed.serialize())
"""
    res = subprocess.run([str(adapter.python), "-c", sign_script], capture_output=True, text=True)
    assert res.returncode == 0, f"Sign script failed: {res.stderr}"

    # 6. Coordinator finalizes and extracts transaction
    tx_extracted = tmp_path / "extracted.tx"
    adapter.finalize(manifest_path, psbt_resolved, tx_extracted)
    assert tx_extracted.is_file()
    tx_bytes = tx_extracted.read_bytes()
    assert tx_bytes.startswith(b"\x02\x00\x00\x00")  # tx version 2

    # 7. Independent cross-validation with SPDK finalizer
    spdk_bin = spdk_cli_binary()
    if spdk_bin.is_file():
        spdk_res = subprocess.run([str(spdk_bin), str(psbt_resolved)], capture_output=True, text=True)
        assert spdk_res.returncode == 0
        line = json.loads(spdk_res.stdout.strip())
        assert line["ok"], f"SPDK rejected btclib-coordinated final PSBT: {line['error']}"
