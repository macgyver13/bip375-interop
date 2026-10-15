from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from embit import bip32, bip39
from embit.hashes import hash160

from bip375_interop.adapters.sparrow import (
    SparrowCoordinatorAdapter,
    SparrowCoordinatorError,
    sparrow_coordinator_jar,
)
from bip375_interop.adapters.spdk import spdk_cli_binary
from bip375_interop.models import Scenario
from bip375_interop.psbt_maps import parse_psbt
from bip375_interop.test_seeds import mnemonic_for
from bip375_interop.verification import bind_intent


def _get_sparrow_checkout() -> Path | None:
    sparrow_dir = Path("/Users/macgyver/src/sparrow")
    if (sparrow_dir / "drongo/build.gradle").is_file():
        return sparrow_dir
    return None


def _get_btclib_python() -> Path | None:
    btclib_dir = Path("/Users/macgyver/src/btclib-wallet")
    py = btclib_dir / ".venv/bin/python"
    return py if py.is_file() else None


def _fake_checkout(tmp_path: Path) -> tuple[Path, Path]:
    checkout = tmp_path / "sparrow"
    (checkout / "drongo").mkdir(parents=True)
    (checkout / "drongo/build.gradle").write_text("// dummy")

    coord_dir = tmp_path / "sparrow-coordinator"
    coord_dir.mkdir(parents=True)
    (coord_dir / "build.gradle").write_text("// dummy")
    return checkout, coord_dir


def test_coordinator_backend_identifier_is_distinct(tmp_path: Path):
    checkout, coord_dir = _fake_checkout(tmp_path)
    adapter = SparrowCoordinatorAdapter(checkout, coordinator_dir=coord_dir)
    assert adapter.backend == "sparrow-coordinator"
    assert adapter.role == "coordinator"


def test_coordinator_argv_does_not_expose_secrets(tmp_path: Path):
    checkout, coord_dir = _fake_checkout(tmp_path)
    adapter = SparrowCoordinatorAdapter(checkout, coordinator_dir=coord_dir)
    config_path = tmp_path / "config.json"
    in_psbt = tmp_path / "in.psbt"
    out_psbt = tmp_path / "out.psbt"

    create_plan = adapter.plan_create(config_path, out_psbt)
    resolve_plan = adapter.plan_resolve(config_path, in_psbt, out_psbt)
    for plan in (create_plan, resolve_plan):
        assert plan is not None
        for arg in plan.argv:
            assert "xprv" not in arg
            assert "mnemonic" not in arg
            assert "seed" not in arg
        assert config_path.resolve().as_posix() in [Path(a).as_posix() for a in plan.argv]



def test_coordinator_plan_finalize_is_none(tmp_path: Path):
    checkout, coord_dir = _fake_checkout(tmp_path)
    adapter = SparrowCoordinatorAdapter(checkout, coordinator_dir=coord_dir)
    plan = adapter.plan_finalize(tmp_path / "cfg.json", tmp_path / "in.psbt", tmp_path / "out.psbt")
    assert plan is None

def test_coordinator_unbuilt_jar_is_reported(tmp_path: Path):
    checkout, coord_dir = _fake_checkout(tmp_path)
    adapter = SparrowCoordinatorAdapter(checkout, coordinator_dir=coord_dir)
    assert not adapter.jar.is_file()

    with pytest.raises(SparrowCoordinatorError, match="not built"):
        adapter.create(tmp_path / "manifest.json", tmp_path / "out.psbt")


def test_coordinator_plan_build(tmp_path: Path):
    checkout, coord_dir = _fake_checkout(tmp_path)
    adapter = SparrowCoordinatorAdapter(checkout, coordinator_dir=coord_dir)
    plans = adapter.plan_build()
    assert len(plans) == 1
    plan = plans[0]
    assert plan.name == "sparrow-coordinator-build"
    assert "jar" in plan.argv
    assert plan.env.get("SPARROW_CHECKOUT") == str(checkout)


def test_coordinator_real_create_and_precondition_rejection(tmp_path: Path):
    jar = sparrow_coordinator_jar()
    if not jar.is_file():
        pytest.skip(f"sparrow-coordinator not built at {jar}")

    checkout = _get_sparrow_checkout()
    if checkout is None:
        pytest.skip("sparrow checkout not available")

    adapter = SparrowCoordinatorAdapter(checkout)

    # test-a seed
    seed = bip39.mnemonic_to_seed(mnemonic_for("test-a"))
    root = bip32.HDKey.from_seed(seed)
    owner_priv = root.key
    owner_pub_bytes = owner_priv.get_public_key().sec()
    p2wpkh_spk = b"\x00\x14" + hash160(owner_pub_bytes)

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
                "sighash_type": 1,
            }
        ],
        "recipients": [
            {
                "scan_pubkey_hex": rcpt_scan_hex,
                "spend_pubkey_hex": rcpt_spend_hex,
                "amount_sat": 40000,
            }
        ],
    }

    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    psbt_created = tmp_path / "created.psbt"

    # Step 1: Coordinator creates PSBTv2
    adapter.create(manifest_path, psbt_created)
    assert psbt_created.is_file()

    parsed = parse_psbt(psbt_created.read_bytes())
    assert len(parsed.inputs) == 1
    sp_outputs = [o for o in parsed.outputs if o.get(b"\x09") is not None]
    assert len(sp_outputs) == 1
    # Check that output script is unset
    assert sp_outputs[0].get(b"\x04") is None or sp_outputs[0].get(b"\x04") == b""
    # Check that modifiable flags are set
    assert parsed.globals.get(b"\x06") == b"\x03"

    # Step 2: Intent binding passes on created PSBT
    scenario = Scenario.from_dict({
        "name": "sparrow-case", "suite": "bip375", "network": "regtest",
        "signers": [{"name": "a", "backend": "coldcard", "seed_id": "test-a"}],
        "inputs": [{"owner": "a", "type": "p2wpkh", "amount_sat": 50000}],
        "outputs": [{"type": "silent-payment", "recipient_id": "recipient-a", "amount_sat": 40000}],
    })
    bind_intent(scenario, psbt_created.read_bytes())

    # Step 3: Resolve without shares must strictly fail (hardware share precondition)
    psbt_resolved = tmp_path / "resolved.psbt"
    with pytest.raises(SparrowCoordinatorError, match="precondition failed"):
        adapter.resolve(manifest_path, psbt_created, psbt_resolved)


def test_coordinator_real_create_resolve_and_finalize(tmp_path: Path):
    jar = sparrow_coordinator_jar()
    if not jar.is_file():
        pytest.skip(f"sparrow-coordinator not built at {jar}")

    checkout = _get_sparrow_checkout()
    if checkout is None:
        pytest.skip("sparrow checkout not available")

    btclib_python = _get_btclib_python()
    if btclib_python is None:
        pytest.skip("btclib python not available for signer simulation")

    adapter = SparrowCoordinatorAdapter(checkout)

    # Seed test-a for input owner
    seed = bip39.mnemonic_to_seed(mnemonic_for("test-a"))
    root = bip32.HDKey.from_seed(seed)
    owner_priv = root.key
    owner_pub_bytes = owner_priv.get_public_key().sec()
    p2wpkh_spk = b"\x00\x14" + hash160(owner_pub_bytes)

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
                "sighash_type": 1,
            }
        ],
        "recipients": [
            {
                "scan_pubkey_hex": rcpt_scan_hex,
                "spend_pubkey_hex": rcpt_spend_hex,
                "amount_sat": 40000,
            }
        ],
    }

    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    psbt_created = tmp_path / "created.psbt"

    # 1. Create PSBTv2
    adapter.create(manifest_path, psbt_created)
    assert psbt_created.is_file()

    # 2. Simulate hardware signer: add global ECDH share & DLEQ proof using btclib-wallet
    signer_script = f"""
from btclib_wallet.psbt.psbt import Psbt
from btclib_wallet.psbt.silent_payments import set_global_share
raw = open('{psbt_created}', 'rb').read()
psbt = Psbt.parse(raw)
set_global_share(psbt, [{int.from_bytes(owner_priv.secret, 'big')}])
open('{psbt_created}', 'wb').write(psbt.serialize())
"""
    res = subprocess.run([str(btclib_python), "-c", signer_script], capture_output=True, text=True)
    assert res.returncode == 0, f"Signer script failed: {res.stderr}"

    # 3. Coordinator resolves output scripts
    psbt_resolved = tmp_path / "resolved.psbt"
    adapter.resolve(manifest_path, psbt_created, psbt_resolved)
    assert psbt_resolved.is_file()

    resolved_parsed = parse_psbt(psbt_resolved.read_bytes())
    resolved_sp_output = [o for o in resolved_parsed.outputs if o.get(b"\x09") is not None][0]
    # Output script is derived (34-byte P2TR)
    assert resolved_sp_output.get(b"\x04") is not None and len(resolved_sp_output.get(b"\x04")) == 34
    # Modifiable flags are cleared
    assert resolved_parsed.globals.get(b"\x06") in (b"\x00", None)

    # 4. Hardware signer signs input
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
    res = subprocess.run([str(btclib_python), "-c", sign_script], capture_output=True, text=True)
    assert res.returncode == 0, f"Sign script failed: {res.stderr}"

    # 5. Delegated finalization: assemble input witness and extract tx via btclib
    tx_extracted = tmp_path / "extracted.tx"
    finalize_script = f"""
from btclib_wallet.psbt.psbt import Psbt, finalize, extract_tx
raw = open('{psbt_resolved}', 'rb').read()
psbt = Psbt.parse(raw)
finalized = finalize(psbt)
tx = extract_tx(finalized)
tx_bytes = tx.serialize(include_witness=True)
assert tx_bytes.startswith(b"\\x02\\x00\\x00\\x00")
open('{tx_extracted}', 'wb').write(tx_bytes)
"""
    res = subprocess.run([str(btclib_python), "-c", finalize_script], capture_output=True, text=True)
    assert res.returncode == 0, f"Finalize script failed: {res.stderr}"
    assert tx_extracted.is_file()

    # 6. Independent cross-validation with SPDK finalizer
    spdk_bin = spdk_cli_binary()
    if spdk_bin.is_file():
        spdk_res = subprocess.run([str(spdk_bin), str(psbt_resolved)], capture_output=True, text=True)
        assert spdk_res.returncode == 0
        line = json.loads(spdk_res.stdout.strip())
        assert line["ok"], f"SPDK rejected sparrow-coordinated final PSBT: {line['error']}"


@pytest.mark.parametrize("input_type", ["p2wpkh", "p2tr"])
@pytest.mark.parametrize("root_path", [False, True])
def test_declared_wallet_lifecycle(tmp_path: Path, input_type: str, root_path: bool):
    from test_spdk_coordinator import assert_wallet_lifecycle

    if not sparrow_coordinator_jar().is_file():
        pytest.skip("sparrow-coordinator not built")
    checkout = _get_sparrow_checkout()
    if checkout is None:
        pytest.skip("Sparrow checkout unavailable")
    adapter = SparrowCoordinatorAdapter(checkout)
    assert_wallet_lifecycle(adapter, tmp_path, input_type, root_path)
