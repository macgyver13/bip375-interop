from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from embit import bip32, bip39
from embit.hashes import hash160

from sp_interop.adapters.caravan import (
    CaravanCoordinatorAdapter,
    CaravanCoordinatorError,
)
from sp_interop.adapters.spdk import spdk_cli_binary
from sp_interop.core.psbt_maps import parse_psbt
from sp_interop.core.test_seeds import mnemonic_for

from .local_checkouts import local_checkout

BASELINE_CHECKOUT = local_checkout("caravan")


def _fake_checkout(tmp_path: Path) -> Path:
    checkout = tmp_path / "caravan"
    checkout.mkdir(parents=True)
    (checkout / "turbo.json").write_text("{}")
    pkg_dir = checkout / "packages/caravan-psbt"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "package.json").write_text("{}")
    return checkout


def test_coordinator_backend_identifier_is_distinct(tmp_path: Path):
    adapter = CaravanCoordinatorAdapter(_fake_checkout(tmp_path))
    assert adapter.backend == "caravan-coordinator"
    assert adapter.role == "coordinator"


def test_coordinator_unbuilt_dist_is_reported(tmp_path: Path):
    adapter = CaravanCoordinatorAdapter(_fake_checkout(tmp_path))
    assert not adapter.dist.is_file()

    with pytest.raises(CaravanCoordinatorError, match="not built"):
        adapter.create(tmp_path / "manifest.json", tmp_path / "out.psbt")


def test_coordinator_plan_finalize_is_none(tmp_path: Path):
    adapter = CaravanCoordinatorAdapter(_fake_checkout(tmp_path))
    plan = adapter.plan_finalize(tmp_path / "cfg.json", tmp_path / "in.psbt", tmp_path / "out.psbt")
    assert plan is None


def test_coordinator_real_dist_create_and_precondition_rejection(tmp_path: Path):
    if BASELINE_CHECKOUT is None or not (BASELINE_CHECKOUT / "packages/caravan-psbt/dist/index.js").is_file():
        pytest.skip(f"Caravan dist not built at {BASELINE_CHECKOUT}")

    adapter = CaravanCoordinatorAdapter(BASELINE_CHECKOUT)

    manifest = {
        "inputs": [
            {
                "txid": "22" * 32,
                "vout": 0,
                "amount_sat": 50000,
                "script_pubkey_hex": "0014" + "33" * 20,
                "sequence": 0xFFFFFFFD,
                "bip32_derivations": [
                    {
                        "pubkey_hex": "02" + "44" * 32,
                        "master_fingerprint_hex": "11223344",
                        "path": "m/84'/0'/0'/0/0",
                    }
                ],
                "sighash_type": 1,
            }
        ],
        "recipients": [
            {
                "scan_pubkey_hex": "027a487fc19fb769877b8742d6ea18118f3c4e72b1ea8c6de602a7ad4a41dbe068",
                "spend_pubkey_hex": "0361e1b1e9de5e42cb2007f7ca54b9e0d57ed13938fad56d3f19e57513a8fce039",
                "amount_sat": 40000,
            }
        ],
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
    assert len(sp_outputs) == 1
    # Check that output script is unset
    assert sp_outputs[0].get(b"\x04") is None or sp_outputs[0].get(b"\x04") == b""

    # Step 2: resolve without shares must fail
    psbt_resolved = tmp_path / "resolved.psbt"
    with pytest.raises(CaravanCoordinatorError, match="incomplete ECDH coverage"):
        adapter.resolve(manifest_path, psbt_created, psbt_resolved)


@pytest.mark.parametrize("input_type", ["p2wpkh", "p2tr"])
@pytest.mark.parametrize("root_path", [False, True])
def test_declared_wallet_lifecycle(tmp_path: Path, input_type: str, root_path: bool):
    from .test_spdk_coordinator import assert_wallet_lifecycle

    if BASELINE_CHECKOUT is None or not (BASELINE_CHECKOUT / "packages/caravan-psbt/dist/index.js").is_file():
        pytest.skip("Caravan dist not built")
    adapter = CaravanCoordinatorAdapter(BASELINE_CHECKOUT)
    assert_wallet_lifecycle(adapter, tmp_path, input_type, root_path, allows_reresolve=True)
