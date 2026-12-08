from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from embit import bip32, bip39, script

from sp_interop.adapters.spdk import (
    SpdkCoordinatorAdapter,
    SpdkCoordinatorError,
    spdk_coordinator_binary,
)
from sp_interop.core.errors import InteropError
from sp_interop.core.psbt_maps import parse_psbt
from sp_interop.core.test_seeds import mnemonic_for

from .local_checkouts import local_checkout


def _fake_checkout(tmp_path: Path) -> Path:
    checkout = tmp_path / "spdk"
    (checkout / "psbt").mkdir(parents=True)
    (checkout / "psbt/Cargo.toml").write_text("")
    return checkout


def test_coordinator_backend_identifier_is_distinct(tmp_path: Path):
    adapter = SpdkCoordinatorAdapter(_fake_checkout(tmp_path))
    assert adapter.backend == "spdk-coordinator"
    assert adapter.role == "coordinator"


def test_coordinator_argv_does_not_expose_secrets(tmp_path: Path):
    adapter = SpdkCoordinatorAdapter(_fake_checkout(tmp_path))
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


def test_coordinator_binary_follows_cargo_target_dir(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CARGO_TARGET_DIR", str(tmp_path / "shared-target"))
    adapter = SpdkCoordinatorAdapter(_fake_checkout(tmp_path), crate_dir=tmp_path / "spdk-coordinator")
    assert adapter.binary == tmp_path / "shared-target/release/spdk-coordinator"


def test_coordinator_unbuilt_binary_is_reported(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("CARGO_TARGET_DIR", raising=False)
    fake_crate = tmp_path / "spdk-coordinator"
    fake_crate.mkdir()
    adapter = SpdkCoordinatorAdapter(_fake_checkout(tmp_path), crate_dir=fake_crate)
    assert not adapter.binary.is_file()

    with pytest.raises(SpdkCoordinatorError, match="not built"):
        adapter.create(tmp_path / "manifest.json", tmp_path / "out.psbt")


@pytest.mark.parametrize("input_type", ["p2wpkh", "p2tr"])
@pytest.mark.parametrize("root_path", [False, True])
def test_coordinator_real_wallet_lifecycle(tmp_path: Path, input_type: str, root_path: bool):
    binary = spdk_coordinator_binary()
    if not binary.is_file():
        pytest.skip(f"spdk-coordinator not built at {binary}")
    adapter = SpdkCoordinatorAdapter(_fake_checkout(tmp_path))
    assert_wallet_lifecycle(adapter, tmp_path, input_type, root_path)


def assert_wallet_lifecycle(
    adapter,
    tmp_path: Path,
    input_type: str,
    root_path: bool,
    *,
    allows_reresolve: bool = False,
):
    """Shared helper regression: exact manifest, two owners, independent resolution/extraction."""
    btclib = local_checkout("btclib")
    btclib_python = btclib / ".venv/bin/python" if btclib else None
    if btclib_python is None or not btclib_python.is_file():
        pytest.skip("btclib-wallet venv unavailable for independent lifecycle verification")
    inputs = []
    secrets = []
    mnemonics = [mnemonic_for("test-a"), mnemonic_for("test-b")]
    for index, mnemonic in enumerate(mnemonics):
        root = bip32.HDKey.from_seed(bip39.mnemonic_to_seed(mnemonic))
        purpose = 84 if input_type == "p2wpkh" else 86
        path = [] if root_path else [0x80000000 + purpose, 0x80000001, 0x80000000, 0, index]
        child = root.derive(path)
        pubkey = child.get_public_key()
        spk = script.p2wpkh(pubkey) if input_type == "p2wpkh" else script.p2tr(pubkey)
        origin = {"pubkey_hex": pubkey.sec().hex(),
                  "master_fingerprint_hex": root.my_fingerprint.hex(), "path": path}
        inp = {"txid": bytes(range(index, index + 32)).hex(), "vout": index + 3,
               "amount_sat": 50000, "script_pubkey_hex": spk.data.hex(),
               "sequence": 0 if root_path else 0xFFFFFFFD, "sighash_type": 1,
               "bip32_derivations": [origin] if input_type == "p2wpkh" else []}
        if input_type == "p2tr":
            inp["taproot_internal_key_hex"] = pubkey.xonly().hex()
            inp["taproot_bip32_derivations"] = [origin]
        inputs.append(inp)
        key = child.key if input_type == "p2wpkh" else child.key.taproot_tweak()
        secrets.append(int.from_bytes(key.secret, "big"))
    plain_script = inputs[0]["script_pubkey_hex"]
    manifest = {"network": "regtest", "scan_sk_hex": "11" * 32,
                "spend_pubkey_hex": inputs[0].get("taproot_bip32_derivations", inputs[0]["bip32_derivations"])[0]["pubkey_hex"],
                "inputs": inputs, "fee_rate_sat_per_vb": 2,
                "recipients": [
                    {"amount_sat": 1000, "script_pubkey_hex": plain_script},
                    {"amount_sat": 40000,
                     "scan_pubkey_hex": "027a487fc19fb769877b8742d6ea18118f3c4e72b1ea8c6de602a7ad4a41dbe068",
                     "spend_pubkey_hex": "0361e1b1e9de5e42cb2007f7ca54b9e0d57ed13938fad56d3f19e57513a8fce039"},
                    {"amount_sat": 500, "script_pubkey_hex": plain_script}]}
    config = tmp_path / "manifest.json"
    config.write_text(json.dumps(manifest))
    created = tmp_path / "created.psbt"
    resolved = tmp_path / "resolved.psbt"
    reference = tmp_path / "reference.psbt"
    adapter.create(config, created)
    parsed = parse_psbt(created.read_bytes())
    assert parsed.globals.get(b"\xfb") == (2).to_bytes(4, "little")
    assert parsed.globals.get(b"\x06") == b"\x03"
    assert not any(entry.key_type in (7, 8) for entry in parsed.globals.entries)
    assert len(parsed.inputs) == 2
    assert len(parsed.outputs) == 3
    for inp, actual in zip(inputs, parsed.inputs):
        assert actual.get(b"\x0e") == bytes.fromhex(inp["txid"])[::-1]
        assert actual.get(b"\x0f") == inp["vout"].to_bytes(4, "little")
        assert actual.get(b"\x10") == inp["sequence"].to_bytes(4, "little")
        assert actual.get(b"\x03") == (1).to_bytes(4, "little")
        assert not any(entry.key_type in (2, 0x13, 0x1D, 0x1E, 0x1F, 0x20) for entry in actual.entries)
        taproot = input_type == "p2tr"
        origin = inp["taproot_bip32_derivations" if taproot else "bip32_derivations"][0]
        public_key = bytes.fromhex(origin["pubkey_hex"])
        expected_origin = bytes.fromhex(origin["master_fingerprint_hex"]) + b"".join(n.to_bytes(4, "little") for n in origin["path"])
        if taproot:
            assert actual.get(b"\x17") == public_key[1:]
            assert actual.get(b"\x16" + public_key[1:]) == b"\x00" + expected_origin
        else:
            assert actual.get(b"\x06" + public_key) == expected_origin
    for declared, actual in zip(manifest["recipients"], parsed.outputs):
        assert actual.get(b"\x03") == declared["amount_sat"].to_bytes(8, "little")
        if "script_pubkey_hex" in declared:
            assert actual.get(b"\x04") == bytes.fromhex(declared["script_pubkey_hex"])
            assert actual.get(b"\x09") is None
        else:
            assert actual.get(b"\x04") in (None, b"")
            assert actual.get(b"\x09") == bytes.fromhex(declared["scan_pubkey_hex"] + declared["spend_pubkey_hex"])
    with pytest.raises(InteropError):
        adapter.resolve(config, created, resolved)

    signer_config = tmp_path / "signers.json"
    signer_config.write_text(json.dumps({"secrets": secrets, "mnemonics": mnemonics,
                                         "global": root_path}))
    share_script = """
import json, sys
from pathlib import Path
from btclib_wallet.psbt.psbt import Psbt
from btclib_wallet.psbt.silent_payments import set_global_share, set_input_share, set_output_scripts
created, reference, config = map(Path, sys.argv[1:])
settings = json.loads(config.read_text())
psbt = Psbt.parse(created.read_bytes())
keys = settings['secrets']
if settings['global']:
    set_global_share(psbt, keys)
else:
    for index, key in enumerate(keys):
        set_input_share(psbt, index, key)
created.write_bytes(psbt.serialize())
set_output_scripts(psbt)
reference.write_bytes(psbt.serialize())
"""
    result = subprocess.run([str(btclib_python), "-I", "-B", "-c", share_script, str(created), str(reference), str(signer_config)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    adapter.resolve(config, created, resolved)
    actual = parse_psbt(resolved.read_bytes())
    expected = parse_psbt(reference.read_bytes())
    assert actual.globals.get(b"\x06") in (None, b"\x00")
    assert [{entry.key: entry.value for entry in output.entries} for output in actual.outputs] == [
        {entry.key: entry.value for entry in output.entries} for output in expected.outputs
    ]

    extracted = tmp_path / "delegated.tx"
    sign_script = """
import json, sys
from pathlib import Path
from btclib_wallet.psbt.psbt import Psbt, sign, finalize, extract_tx
from btclib_wallet.psbt_signer import SoftwareSigner
from btclib_wallet.mnemonic import bip39
resolved, extracted, config = map(Path, sys.argv[1:])
settings = json.loads(config.read_text())
psbt = Psbt.parse(resolved.read_bytes())
for index, mnemonic in enumerate(settings['mnemonics']):
    root = bip39.mxprv_from_mnemonic(mnemonic)
    psbt, signed = sign(psbt, SoftwareSigner(root), require_non_witness_utxo=False)
    assert index in signed, signed
resolved.write_bytes(psbt.serialize())
tx = extract_tx(finalize(psbt))
assert len(tx.vin) == 2 and all(vin.script_witness.stack for vin in tx.vin)
assert len(tx.vout) == 3
extracted.write_bytes(tx.serialize(include_witness=True))
"""
    result = subprocess.run([str(btclib_python), "-I", "-B", "-c", sign_script, str(resolved), str(extracted), str(signer_config)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    signed = parse_psbt(resolved.read_bytes())
    resolved_again = tmp_path / "resolved-again.psbt"
    if allows_reresolve:
        adapter.resolve(config, resolved, resolved_again)
        reparsed = parse_psbt(resolved_again.read_bytes())
        for before, after in zip((*signed.inputs, *signed.outputs), (*reparsed.inputs, *reparsed.outputs)):
            assert {entry.key: entry.value for entry in before.entries} == {
                entry.key: entry.value for entry in after.entries
            }
    else:
        with pytest.raises(InteropError):
            adapter.resolve(config, resolved, resolved_again)
    sp_output = signed.outputs[1]
    script_bytes = sp_output.get(b"\x04")
    corrupt_script = script_bytes[:-1] + bytes([script_bytes[-1] ^ 1])
    corrupted = replace(sp_output, entries=tuple(
        replace(entry, value=corrupt_script) if entry.key == b"\x04" else entry
        for entry in sp_output.entries
    ))
    corrupted_path = tmp_path / "corrupted-signed.psbt"
    corrupted_path.write_bytes(replace(signed, outputs=(signed.outputs[0], corrupted, signed.outputs[2])).serialize())
    with pytest.raises(InteropError):
        adapter.resolve(config, corrupted_path, tmp_path / "must-not-resolve.psbt")
    if adapter.plan_finalize(config, resolved, tmp_path / "coordinator.tx") is not None:
        coordinator_tx = tmp_path / "coordinator.tx"
        adapter.finalize(config, resolved, coordinator_tx)
        assert coordinator_tx.read_bytes() == extracted.read_bytes()
