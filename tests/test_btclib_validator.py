from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from bip375_interop.adapters.btclib import BtclibAdapter, BtclibValidationError
from bip375_interop.models import Checkout, HarnessConfig, Scenario
from bip375_interop.preflight import validator_build_problems


SCENARIO = {
    "name": "single", "suite": "bip375", "network": "regtest",
    "signers": [{"name": "one", "backend": "coldcard", "seed_id": "test-a"}],
    "inputs": [{"owner": "one", "type": "p2wpkh", "amount_sat": 100_000}],
    "outputs": [{"type": "silent-payment", "recipient_id": "recipient-a", "amount_sat": 90_000}],
}


def _fake_checkout(tmp_path: Path, *, built: bool = True) -> Path:
    checkout = tmp_path / "btclib-wallet"
    (checkout / "src/btclib_wallet/psbt").mkdir(parents=True)
    (checkout / "pyproject.toml").write_text("")
    (checkout / "src/btclib_wallet/psbt/psbt.py").write_text("")
    if built:
        (checkout / ".venv/bin").mkdir(parents=True)
        (checkout / ".venv/bin/python").write_text("")
    return checkout


def _runner(lines):
    def run(argv, **_kwargs):
        stdout = "".join(json.dumps(line) + "\n" for line in lines)
        return subprocess.CompletedProcess(argv, 0, stdout, "")
    return run


def test_scenario_validators_accept_btclib():
    assert Scenario.from_dict({**SCENARIO, "validators": ["btclib"]}).validators == ("btclib",)


def test_btclib_builds_its_own_venv_and_validates_with_it(tmp_path: Path):
    adapter = BtclibAdapter(_fake_checkout(tmp_path))

    venv, install = adapter.plan_build()
    plan = adapter.plan_validate([tmp_path / "final.psbt"])

    assert venv.argv[-2:] == ("venv", ".venv")
    assert install.argv[0] == str(adapter.python)
    assert install.argv[-1] == ".[secp256k1]"
    assert plan.argv[0] == str(adapter.python)
    assert plan.argv[1] == "-I"
    assert plan.argv[2].endswith("btclib_validate.py")
    assert plan.argv[3:] == (str(tmp_path / "final.psbt"),)


def test_btclib_only_validates_final_psbt():
    assert BtclibAdapter.snapshot_glob == "final.psbt"


def test_btclib_rejection_raises_with_file_and_reason(tmp_path: Path):
    adapter = BtclibAdapter(_fake_checkout(tmp_path), runner=_runner([
        {"file": "/run/final.psbt", "ok": False, "error": "extract_tx: bad signature"},
    ]))

    with pytest.raises(BtclibValidationError, match="final.psbt: extract_tx: bad signature"):
        adapter.validate([Path("/run/final.psbt")])


def test_btclib_unbuilt_venv_is_reported_by_adapter_and_preflight(tmp_path: Path):
    checkout = _fake_checkout(tmp_path, built=False)
    config = HarnessConfig(Path("artifacts"), {"btclib": Checkout("btclib", checkout)})
    scenario = Scenario.from_dict({**SCENARIO, "validators": ["btclib"]})

    with pytest.raises(BtclibValidationError, match="not built"):
        BtclibAdapter(checkout).validate([])
    assert validator_build_problems(config, [scenario]) == [
        f"btclib: {checkout / '.venv/bin/python'} is not built (run bip375-interop build btclib)"
    ]


@pytest.mark.skipif(
    not os.environ.get("BTCLIB_CHECKOUT"),
    reason="set BTCLIB_CHECKOUT to a btclib-wallet checkout built with bip375-interop build btclib",
)
@pytest.mark.parametrize("input_type", ["p2wpkh", "p2tr"])
def test_real_btclib_accepts_signed_fixture_and_rejects_tampered_signature(tmp_path: Path, input_type):
    pytest.importorskip("embit")
    from bip375_interop.fixtures import build_bip375_fixture
    from bip375_interop.psbt_maps import PsbtEntry, PsbtMap, PsbtV2, parse_psbt
    from bip375_interop.test_seeds import mnemonic_for
    from embit import bip32, bip39
    from embit.psbt import SIGHASH
    from embit.silent_payments import SilentPaymentsPSBT

    scenario = Scenario.from_dict({
        **SCENARIO, "inputs": [{**SCENARIO["inputs"][0], "type": input_type}],
    })
    psbt = SilentPaymentsPSBT.parse(build_bip375_fixture(scenario))
    psbt.sign_with(bip32.HDKey.from_seed(bip39.mnemonic_to_seed(mnemonic_for("test-a"))),
                   sighash=SIGHASH.DEFAULT if input_type == "p2tr" else SIGHASH.ALL)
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
    tampered = bytearray(entry.value)
    tampered[10] ^= 1
    inputs[0] = PsbtMap(tuple(
        e if e.key_type != signature_type else PsbtEntry(e.key, bytes(tampered)) for e in inputs[0].entries
    ))
    bad = tmp_path / "bad.psbt"
    bad.write_bytes(PsbtV2(parsed.globals, tuple(inputs), parsed.outputs).serialize())

    adapter = BtclibAdapter(os.environ["BTCLIB_CHECKOUT"])

    assert adapter.validate([good])[0]["ok"]
    with pytest.raises(BtclibValidationError, match="bad.psbt"):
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
    with pytest.raises(BtclibValidationError, match="bad-proof.psbt: extract_tx"):
        adapter.extract(bad_proof, tmp_path / "rejected.psbt", tmp_path / "rejected.bin")

    original_artifacts = (finalized.read_bytes(), raw_tx.read_bytes())
    for invalid in (bad, bad_final, bad_proof):
        with pytest.raises(BtclibValidationError, match=invalid.name):
            adapter.extract(invalid, finalized, raw_tx)
        assert (finalized.read_bytes(), raw_tx.read_bytes()) == original_artifacts
        rejected_final = tmp_path / "rejected.psbt"
        rejected_tx = tmp_path / "rejected.bin"
        with pytest.raises(BtclibValidationError, match=invalid.name):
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
    with pytest.raises(BtclibValidationError, match="write finalized PSBT"):
        adapter.extract(good, tmp_path / "missing" / "finalized.psbt", rejected_tx)
    assert not rejected_tx.exists()


def test_btclib_worker_reports_a_missing_runtime_and_refuses_musig2():
    from bip375_interop.signer_worker import BtclibWorker, handle_request

    def missing(_name: str):
        raise ImportError("No module named 'btclib_wallet'")

    worker = BtclibWorker(missing)
    capabilities = handle_request(worker, {"id": 1, "op": "capabilities"})["result"]
    musig2 = handle_request(worker, {"id": 2, "op": "process_psbt", "suite": "musig2-sp"})

    assert capabilities["plain_bip375"] is False and capabilities["musig2_sp"] is False
    assert "btclib_wallet" in capabilities["unavailable_reason"]
    assert musig2["error"] == {"code": "unsupported", "message": "the btclib signer supports plain BIP-375 only"}


def test_btclib_worker_runs_the_harness_module_in_btclib_venv(tmp_path: Path):
    plan = BtclibAdapter(_fake_checkout(tmp_path)).plan_worker()

    assert plan.argv[0].endswith(".venv/bin/python")
    assert plan.argv[2:] == ("-m", "bip375_interop.signer_worker", "--backend", "btclib")
    assert Path(plan.env["PYTHONPATH"], "bip375_interop/signer_worker.py").is_file()


@pytest.mark.skipif(
    not os.environ.get("BTCLIB_CHECKOUT"),
    reason="set BTCLIB_CHECKOUT to a btclib-wallet checkout built with bip375-interop build btclib",
)
@pytest.mark.parametrize("input_type", ["p2wpkh", "p2tr"])
def test_real_btclib_worker_signs_a_single_owner_send_and_btclib_extracts_it(tmp_path: Path, input_type):
    pytest.importorskip("embit")
    from bip375_interop.fixtures import build_bip375_fixture
    from bip375_interop.worker import WorkerClient

    scenario = Scenario.from_dict({**SCENARIO, "inputs": [{**SCENARIO["inputs"][0], "type": input_type}]})
    adapter = BtclibAdapter(os.environ["BTCLIB_CHECKOUT"])
    plan = adapter.plan_worker()
    worker = WorkerClient(plan.argv, cwd=plan.cwd, env=plan.env)
    worker.start("bip375", "test-a", tmp_path / "btclib-a", "regtest")
    try:
        result = worker.process_psbt(build_bip375_fixture(scenario), "resolve-sign")
    finally:
        worker.stop()
    final = tmp_path / "final.psbt"
    final.write_bytes(result.psbt)

    assert result.signatures_added == 1
    assert adapter.validate([final])[0]["ok"]


def test_btclib_extraction_plan_resolves_all_paths(tmp_path: Path, monkeypatch):
    def run(*_args, **_kwargs):
        raise AssertionError("planning must not execute")

    adapter = BtclibAdapter(_fake_checkout(tmp_path), runner=run)
    monkeypatch.chdir(tmp_path)
    plan = adapter.plan_extract(Path("signed.psbt"), Path("finalized.psbt"), Path("tx.bin"))

    assert plan.name == "btclib-extract"
    assert plan.argv[-5:] == (
        "--finalized-psbt", str(tmp_path / "finalized.psbt"),
        "--raw-tx", str(tmp_path / "tx.bin"), str(tmp_path / "signed.psbt"),
    )


@pytest.mark.parametrize("missing", [None, "finalized.psbt", "tx.bin"])
def test_btclib_extraction_requires_both_outputs(tmp_path: Path, monkeypatch, missing):
    verdict = {"file": str(tmp_path / "signed.psbt"), "ok": True, "error": None}

    def run(argv, **kwargs):
        assert kwargs["check"] is False
        for name in ("finalized.psbt", "tx.bin"):
            if name != missing:
                (tmp_path / name).write_bytes(b"artifact")
        return subprocess.CompletedProcess(argv, 0, json.dumps(verdict), "")

    adapter = BtclibAdapter(_fake_checkout(tmp_path), runner=run)
    paths = (tmp_path / "signed.psbt", tmp_path / "finalized.psbt", tmp_path / "tx.bin")
    if missing is None:
        assert adapter.extract(*paths) == verdict
    else:
        with pytest.raises(BtclibValidationError, match="did not write.*" + missing):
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
def test_btclib_extraction_rejects_invalid_verdicts(tmp_path: Path, monkeypatch, response, message):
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

    adapter = BtclibAdapter(_fake_checkout(tmp_path), runner=run)
    with pytest.raises(BtclibValidationError, match=message):
        adapter.extract(tmp_path / "signed.psbt", tmp_path / "finalized.psbt", tmp_path / "tx.bin")


@pytest.mark.parametrize("failure", ["crash", "launch", "unbuilt"])
def test_btclib_extraction_reports_execution_failures(tmp_path: Path, monkeypatch, failure):
    def run(argv, **_kwargs):
        if failure == "launch":
            raise OSError("cannot launch")
        return subprocess.CompletedProcess(argv, 2, "", "extractor failed")

    adapter = BtclibAdapter(_fake_checkout(tmp_path), runner=run)
    if failure == "unbuilt":
        adapter.python.unlink()
    with pytest.raises(BtclibValidationError, match={
        "crash": "extractor crashed: extractor failed",
        "launch": "extraction failed: cannot launch",
        "unbuilt": "not built",
    }[failure]):
        adapter.extract(tmp_path / "signed.psbt", tmp_path / "finalized.psbt", tmp_path / "tx.bin")
