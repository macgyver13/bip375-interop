from __future__ import annotations

import json
from pathlib import Path

import pytest
from embit import bip32, bip39

from bip375_interop.adapters.spdk import (
    SpdkCoordinatorAdapter,
    SpdkCoordinatorError,
    spdk_coordinator_binary,
)
from bip375_interop.psbt_maps import parse_psbt
from bip375_interop.test_seeds import mnemonic_for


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


def test_coordinator_real_binary_create_and_precondition_rejection(tmp_path: Path):
    binary = spdk_coordinator_binary()
    if not binary.is_file():
        pytest.skip(f"spdk-coordinator not built at {binary}")

    checkout = _fake_checkout(tmp_path)
    adapter = SpdkCoordinatorAdapter(checkout)

    scan_sk_hex = "11" * 32
    seed = bip39.mnemonic_to_seed(mnemonic_for("test-a"))
    root = bip32.HDKey.from_seed(seed)
    spend_priv = root.key
    spend_pubkey_hex = spend_priv.sec().hex()

    manifest = {
        "network": "regtest",
        "scan_sk_hex": scan_sk_hex,
        "spend_pubkey_hex": spend_pubkey_hex,
        "inputs": [
            {
                "txid": "22" * 32,
                "vout": 0,
                "amount_sat": 50000,
                "script_pubkey_hex": "5120" + "33" * 32,
                "tweak_hex": "01" * 32,
            }
        ],
        "recipients": [
            {
                "scan_pubkey_hex": "027a487fc19fb769877b8742d6ea18118f3c4e72b1ea8c6de602a7ad4a41dbe068",
                "spend_pubkey_hex": "0361e1b1e9de5e42cb2007f7ca54b9e0d57ed13938fad56d3f19e57513a8fce039",
                "amount_sat": 40000,
            }
        ],
        "fee_rate_sat_per_vb": 2,
        "drain": False,
    }

    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    psbt_created = tmp_path / "created.psbt"

    # Step 1: create
    adapter.create(manifest_path, psbt_created)
    assert psbt_created.is_file()

    parsed = parse_psbt(psbt_created.read_bytes())
    assert len(parsed.inputs) == 1
    sp_outputs = [o for o in parsed.outputs if o.get(b"\x09") is not None]
    # SpClient adds an SP payment output and an SP change output
    assert len(sp_outputs) == 2
    for out in sp_outputs:
        assert out.get(b"\x04") is None or out.get(b"\x04") == b""

    # Step 2: resolve without shares must fail
    psbt_resolved = tmp_path / "resolved.psbt"
    with pytest.raises(SpdkCoordinatorError, match="commit_sp_outputs failed"):
        adapter.resolve(manifest_path, psbt_created, psbt_resolved)
