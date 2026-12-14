from __future__ import annotations

import json
from pathlib import Path

import pytest
from embit import bip32, bip39
from embit.hashes import hash160

from sp_interop.adapters.sparrow import (
    SparrowCoordinatorAdapter,
    SparrowCoordinatorError,
    sparrow_coordinator_jar,
)
from sp_interop.core.psbt_maps import parse_psbt
from sp_interop.core.test_seeds import mnemonic_for

from .local_checkouts import local_checkout


def _get_sparrow_checkout() -> Path | None:
    sparrow_dir = local_checkout("sparrow")
    if sparrow_dir and (sparrow_dir / "drongo/build.gradle").is_file():
        return sparrow_dir
    return None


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


def test_coordinator_resolve_is_honestly_rejected(tmp_path: Path):
    checkout, coord_dir = _fake_checkout(tmp_path)
    adapter = SparrowCoordinatorAdapter(checkout, coordinator_dir=coord_dir)
    with pytest.raises(SparrowCoordinatorError, match="removed"):
        adapter.resolve(tmp_path / "manifest.json", tmp_path / "in.psbt", tmp_path / "out.psbt")


def test_coordinator_real_create_and_judge(tmp_path: Path):
    jar = sparrow_coordinator_jar()
    if not jar.is_file():
        pytest.skip(f"sparrow-coordinator not built at {jar}")

    checkout = _get_sparrow_checkout()
    if checkout is None:
        pytest.skip("sparrow checkout not available")

    adapter = SparrowCoordinatorAdapter(checkout)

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
    assert sp_outputs[0].get(b"\x04") is None or sp_outputs[0].get(b"\x04") == b""

    # Step 2: Judge parses the created PSBTv2; unfinalized, so drongo gives no verdict
    verdict = adapter.judge(psbt_created)
    assert verdict["verdict"] == "n/a"

    # Step 3: Resolve is honestly unsupported by Drongo
    psbt_resolved = tmp_path / "resolved.psbt"
    with pytest.raises(SparrowCoordinatorError, match="removed"):
        adapter.resolve(manifest_path, psbt_created, psbt_resolved)
