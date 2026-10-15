from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from bip375_interop.adapters.spdk import SpdkAdapter, SpdkValidationError
from bip375_interop.catalog import discover, select
from bip375_interop.models import Scenario


SCENARIO = {
    "name": "two-way",
    "suite": "bip375",
    "network": "regtest",
    "signers": [
        {"name": "one", "backend": "coldcard", "seed_id": "test-a"},
        {"name": "two", "backend": "jade", "seed_id": "test-b"},
    ],
    "suite_config": {"contribution_mode": "per-input"},
    "inputs": [
        {"owner": "one", "type": "p2wpkh", "amount_sat": 100_000},
        {"owner": "two", "type": "p2wpkh", "amount_sat": 110_000},
    ],
    "outputs": [{"type": "silent-payment", "recipient_id": "recipient-a", "amount_sat": 209_000}],
}


def _fake_checkout(tmp_path: Path) -> Path:
    """A fake external spdk *library* checkout (see adapters/spdk.py)."""
    checkout = tmp_path / "spdk"
    (checkout / "psbt").mkdir(parents=True)
    (checkout / "psbt/Cargo.toml").write_text("")
    return checkout


def _fake_crate(tmp_path: Path, monkeypatch) -> Path:
    """A fake in-repo spdk-cli crate dir, standing in for the real one."""
    # The fake binary sits in the crate's own target/, as it does without CARGO_TARGET_DIR.
    monkeypatch.delenv("CARGO_TARGET_DIR", raising=False)
    crate = tmp_path / "spdk-cli"
    target = crate / "target/release"
    target.mkdir(parents=True)
    (target / "spdk-cli").write_text("")
    return crate


def _runner(lines):
    def run(argv, **_kwargs):
        stdout = "".join(json.dumps(line) + "\n" for line in lines)
        return subprocess.CompletedProcess(argv, 0, stdout, "")
    return run


def test_scenario_validators_accept_spdk():
    assert Scenario.from_dict({**SCENARIO, "validators": ["spdk"]}).validators == ("spdk",)


def test_catalog_selects_validator_scenarios_for_spdk_project(tmp_path: Path):
    (tmp_path / "plain.yaml").write_text(json.dumps({**SCENARIO, "name": "plain"}))
    (tmp_path / "checked.yaml").write_text(
        json.dumps({**SCENARIO, "name": "checked", "validators": ["spdk"]})
    )

    entries = select(discover(tmp_path), "spdk")

    assert [entry.scenario.name for entry in entries] == ["checked"]


def test_spdk_plan_passes_binary_and_snapshots(tmp_path: Path, monkeypatch):
    adapter = SpdkAdapter(_fake_checkout(tmp_path), crate_dir=_fake_crate(tmp_path, monkeypatch))

    plan = adapter.plan_validate([tmp_path / "final.psbt"])

    assert plan.argv == (str(adapter.binary), str(tmp_path / "final.psbt"))


def test_spdk_plan_resolves_relative_psbt_path(tmp_path: Path, monkeypatch):
    adapter = SpdkAdapter(_fake_checkout(tmp_path), crate_dir=_fake_crate(tmp_path, monkeypatch))
    monkeypatch.chdir(tmp_path)

    plan = adapter.plan_validate([Path("final.psbt")])

    assert plan.argv[-1] == str(tmp_path / "final.psbt")


def test_spdk_only_validates_final_psbt():
    assert SpdkAdapter.snapshot_glob == "final.psbt"


def test_spdk_rejection_raises_with_file_and_reason(tmp_path: Path, monkeypatch):
    adapter = SpdkAdapter(
        _fake_checkout(tmp_path),
        crate_dir=_fake_crate(tmp_path, monkeypatch),
        runner=_runner([
            {"file": "/run/final.psbt", "ok": False, "error": "interpreter_check: bad signature"},
        ]),
    )

    with pytest.raises(SpdkValidationError, match="final.psbt: interpreter_check: bad signature"):
        adapter.validate([Path("/run/final.psbt")])


def test_spdk_binary_follows_cargo_target_dir(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CARGO_TARGET_DIR", str(tmp_path / "shared-target"))

    adapter = SpdkAdapter(_fake_checkout(tmp_path), crate_dir=tmp_path / "spdk-cli")

    assert adapter.binary == tmp_path / "shared-target/release/spdk-cli"


def test_spdk_unbuilt_crate_is_reported(tmp_path: Path, monkeypatch):
    adapter = SpdkAdapter(_fake_checkout(tmp_path), crate_dir=_fake_crate(tmp_path, monkeypatch))
    adapter.binary.unlink()

    with pytest.raises(SpdkValidationError, match="not built"):
        adapter.validate([])


@pytest.mark.skipif(
    not os.environ.get("SPDK_CHECKOUT"),
    reason=(
        "set SPDK_CHECKOUT to the external spdk checkout, and build "
        "spdk-cli/ at the repo root with cargo build --release"
    ),
)
@pytest.mark.parametrize("input_type", ["p2wpkh", "p2tr"])
def test_real_spdk_accepts_signed_fixture_and_rejects_tampered_signature(tmp_path: Path, input_type):
    pytest.importorskip("embit")
    from bip375_interop.fixtures import build_bip375_fixture
    from bip375_interop.psbt_maps import PsbtEntry, PsbtMap, PsbtV2, parse_psbt
    from embit import bip32, bip39
    from embit.psbt import SIGHASH
    from embit.silent_payments import SilentPaymentsPSBT
    from bip375_interop.test_seeds import mnemonic_for

    scenario = Scenario.from_dict({
        "name": "single", "suite": "bip375", "network": "regtest",
        "signers": [{"name": "one", "backend": "coldcard", "seed_id": "test-a"}],
        "inputs": [{"owner": "one", "type": input_type, "amount_sat": 100_000}],
        "outputs": [{"type": "silent-payment", "recipient_id": "recipient-a", "amount_sat": 90_000}],
    })
    raw = build_bip375_fixture(scenario)
    psbt = SilentPaymentsPSBT.parse(raw)
    root = bip32.HDKey.from_seed(bip39.mnemonic_to_seed(mnemonic_for("test-a")))
    psbt.sign_with(root, sighash=SIGHASH.DEFAULT if input_type == "p2tr" else SIGHASH.ALL)
    # embit also sets a taproot final witness; remove it to exercise the
    # independent finalizer on the signature field rather than that witness.
    psbt.inputs[0].final_scriptwitness = None
    signed = psbt.serialize()

    good = tmp_path / "good.psbt"
    good.write_bytes(signed)

    parsed = parse_psbt(signed)
    inputs = list(parsed.inputs)
    signature_type = 0x13 if input_type == "p2tr" else 0x02
    entry = next(e for e in inputs[0].entries if e.key_type == signature_type)
    tampered_value = bytearray(entry.value)
    tampered_value[10] ^= 1
    inputs[0] = PsbtMap(tuple(
        e if e.key_type != signature_type else PsbtEntry(e.key, bytes(tampered_value))
        for e in inputs[0].entries
    ))
    bad = tmp_path / "bad.psbt"
    bad.write_bytes(PsbtV2(parsed.globals, tuple(inputs), parsed.outputs).serialize())

    adapter = SpdkAdapter(os.environ["SPDK_CHECKOUT"])

    assert adapter.validate([good])[0]["ok"]
    with pytest.raises(SpdkValidationError, match="bad.psbt"):
        adapter.validate([good, bad])

    finalized = tmp_path / "finalized.psbt"
    raw_tx = tmp_path / "transaction.bin"
    assert adapter.extract(good, finalized, raw_tx) == {
        "file": str(good), "ok": True, "error": None,
    }
    from embit.finalizer import finalize_psbt
    from embit.script import Witness
    from embit.transaction import Transaction

    finalized_maps = parse_psbt(finalized.read_bytes())
    final_witness = next(e for e in finalized_maps.inputs[0].entries if e.key_type == 0x08)
    assert not any(e.key_type == signature_type for e in finalized_maps.inputs[0].entries)
    transaction = Transaction.parse(raw_tx.read_bytes())
    assert transaction.vin[0].witness.items
    assert transaction.vout[0].value == 90_000
    assert transaction.vout[0].script_pubkey == psbt.tx.vout[0].script_pubkey
    assert finalize_psbt(SilentPaymentsPSBT.parse(finalized.read_bytes())).serialize() == raw_tx.read_bytes()
    assert adapter.validate([finalized])[0]["ok"]

    # Already-finalized inputs bypass signature assembly; the interpreter must
    # still reject a corrupt witness before either artifact is overwritten.
    witness = Witness.parse(final_witness.value)
    signature = bytearray(witness.items[0])
    signature[10] ^= 1
    witness.items[0] = bytes(signature)
    finalized_inputs = list(finalized_maps.inputs)
    finalized_inputs[0] = PsbtMap(tuple(
        PsbtEntry(e.key, witness.serialize()) if e.key_type == 0x08 else e
        for e in finalized_inputs[0].entries
    ))
    bad_final = tmp_path / "bad-final.psbt"
    bad_final.write_bytes(PsbtV2(
        finalized_maps.globals, tuple(finalized_inputs), finalized_maps.outputs
    ).serialize())
    # Corrupt only proof metadata: transaction signatures still verify, but
    # the BIP-375 extractor must reject the silent payment derivation proof.
    proof_maps = [finalized_maps.globals, *finalized_maps.inputs]
    proof_count = 0
    for index, proof_map in enumerate(proof_maps):
        proof_type = 0x08 if index == 0 else 0x1E
        entries = []
        for entry in proof_map.entries:
            if entry.key_type == proof_type:
                proof = bytearray(entry.value)
                proof[10] ^= 1
                entry = PsbtEntry(entry.key, bytes(proof))
                proof_count += 1
            entries.append(entry)
        proof_maps[index] = PsbtMap(tuple(entries))
    assert proof_count > 0
    bad_proof = tmp_path / "bad-proof.psbt"
    bad_proof.write_bytes(PsbtV2(
        proof_maps[0], tuple(proof_maps[1:]), finalized_maps.outputs
    ).serialize())
    with pytest.raises(SpdkValidationError, match="bad-proof.psbt: extract_tx"):
        adapter.extract(bad_proof, tmp_path / "rejected.psbt", tmp_path / "rejected.bin")

    original_artifacts = (finalized.read_bytes(), raw_tx.read_bytes())
    for invalid in (bad, bad_final, bad_proof):
        with pytest.raises(SpdkValidationError, match=invalid.name):
            adapter.extract(invalid, finalized, raw_tx)
        assert (finalized.read_bytes(), raw_tx.read_bytes()) == original_artifacts
        rejected_final = tmp_path / "rejected.psbt"
        rejected_tx = tmp_path / "rejected.bin"
        with pytest.raises(SpdkValidationError, match=invalid.name):
            adapter.extract(invalid, rejected_final, rejected_tx)
        assert not rejected_final.exists() and not rejected_tx.exists()

    # Incomplete extraction flags or multiple inputs are usage errors, while
    # artifact write errors retain the one-line per-file verdict contract.
    plan = adapter.plan_extract(good, rejected_final, rejected_tx)
    for argv in (plan.argv[:-3] + plan.argv[-1:], plan.argv + (str(good),)):
        result = subprocess.run(argv, cwd=plan.cwd, capture_output=True, text=True)
        assert result.returncode == 2
        assert result.stdout == ""
        assert not rejected_final.exists() and not rejected_tx.exists()
    with pytest.raises(SpdkValidationError, match="write finalized PSBT"):
        adapter.extract(good, tmp_path / "missing" / "finalized.psbt", rejected_tx)
    assert not rejected_tx.exists()


def test_preflight_looks_for_spdk_cli_where_the_adapter_does(tmp_path: Path, monkeypatch):
    from bip375_interop.preflight import default_spdk_binary

    monkeypatch.setenv("CARGO_TARGET_DIR", str(tmp_path / "shared-target"))

    assert default_spdk_binary() == tmp_path / "shared-target/release/spdk-cli"


def test_spdk_extraction_plan_resolves_all_paths(tmp_path: Path, monkeypatch):
    def run(*_args, **_kwargs):
        raise AssertionError("planning must not execute")

    adapter = SpdkAdapter(_fake_checkout(tmp_path), crate_dir=_fake_crate(tmp_path, monkeypatch), runner=run)
    monkeypatch.chdir(tmp_path)
    plan = adapter.plan_extract(Path("signed.psbt"), Path("finalized.psbt"), Path("tx.bin"))

    assert plan.name == "spdk-extract"
    assert plan.argv[-5:] == (
        "--finalized-psbt", str(tmp_path / "finalized.psbt"),
        "--raw-tx", str(tmp_path / "tx.bin"), str(tmp_path / "signed.psbt"),
    )


@pytest.mark.parametrize("missing", [None, "finalized.psbt", "tx.bin"])
def test_spdk_extraction_requires_both_outputs(tmp_path: Path, monkeypatch, missing):
    verdict = {"file": str(tmp_path / "signed.psbt"), "ok": True, "error": None}

    def run(argv, **kwargs):
        assert kwargs["check"] is False
        for name in ("finalized.psbt", "tx.bin"):
            if name != missing:
                (tmp_path / name).write_bytes(b"artifact")
        return subprocess.CompletedProcess(argv, 0, json.dumps(verdict), "")

    adapter = SpdkAdapter(_fake_checkout(tmp_path), crate_dir=_fake_crate(tmp_path, monkeypatch), runner=run)
    paths = (tmp_path / "signed.psbt", tmp_path / "finalized.psbt", tmp_path / "tx.bin")
    if missing is None:
        assert adapter.extract(*paths) == verdict
    else:
        with pytest.raises(SpdkValidationError, match="did not write.*" + missing):
            adapter.extract(*paths)


@pytest.mark.parametrize("response, message", [
    ("", "exactly one"),
    ("not JSON", "invalid JSON"),
    ("[]", "exactly one"),
    ("null", "exactly one"),
    ('{"file": "wrong.psbt", "ok": true, "error": null}', "exactly one"),
    ("duplicate", "exactly one"),
    ("truthy", "exactly one"),
    ("missing-error", "exactly one"),
    ("inconsistent", "inconsistent"),
    ("rejected", "signed.psbt: bad signature"),
])
def test_spdk_extraction_rejects_invalid_verdicts(tmp_path: Path, monkeypatch, response, message):
    verdict = {"file": str(tmp_path / "signed.psbt"), "ok": True, "error": None}
    if response == "duplicate":
        response = json.dumps(verdict) + "\n" + json.dumps(verdict)
    elif response == "truthy":
        response = json.dumps({**verdict, "ok": 1})
    elif response == "missing-error":
        response = json.dumps({"file": verdict["file"], "ok": True})
    elif response == "inconsistent":
        response = json.dumps({**verdict, "error": "bad signature"})
    elif response == "rejected":
        response = json.dumps({**verdict, "ok": False, "error": "bad signature"})

    def run(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 0, response, "")

    adapter = SpdkAdapter(_fake_checkout(tmp_path), crate_dir=_fake_crate(tmp_path, monkeypatch), runner=run)
    with pytest.raises(SpdkValidationError, match=message):
        adapter.extract(tmp_path / "signed.psbt", tmp_path / "finalized.psbt", tmp_path / "tx.bin")


@pytest.mark.parametrize("failure", ["crash", "launch", "unbuilt"])
def test_spdk_extraction_reports_execution_failures(tmp_path: Path, monkeypatch, failure):
    def run(argv, **_kwargs):
        if failure == "launch":
            raise OSError("cannot launch")
        return subprocess.CompletedProcess(argv, 2, "", "extractor failed")

    adapter = SpdkAdapter(_fake_checkout(tmp_path), crate_dir=_fake_crate(tmp_path, monkeypatch), runner=run)
    if failure == "unbuilt":
        adapter.binary.unlink()
    with pytest.raises(SpdkValidationError, match={
        "crash": "extractor crashed: extractor failed",
        "launch": "extraction failed: cannot launch",
        "unbuilt": "not built",
    }[failure]):
        adapter.extract(tmp_path / "signed.psbt", tmp_path / "finalized.psbt", tmp_path / "tx.bin")
