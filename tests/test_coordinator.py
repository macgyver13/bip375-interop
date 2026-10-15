from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import json

import pytest

from bip375_interop import cli
from bip375_interop.config import load_scenario
from bip375_interop.coordinator import prepare_manifest
from bip375_interop.errors import ConfigurationError
from bip375_interop.models import Scenario, independent_validators
from bip375_interop.verification import manifest_claim_fields


def coordinator_scenario(backend="spdk"):
    return load_scenario(Path(f"scenarios/bip375-{backend}-coord-" +
        ("jade-single" if backend == "btclib" else "coldcard-jade" if backend == "caravan" else "coldcard-single") + ".yaml"))


def test_manifest_preserves_declared_outpoints_and_hardened_hardware_origins():
    original = coordinator_scenario()
    scenario, manifest = prepare_manifest(original)
    inp = manifest["inputs"][0]
    assert inp["txid"] == original.inputs[0]["txid"]
    assert inp["vout"] == original.inputs[0]["vout"]
    assert inp["bip32_derivations"][0]["path"] == [0x80000054, 0x80000001, 0x80000000, 0, 0]
    assert inp["bip32_derivations"][0]["master_fingerprint_hex"] == "73c5da0a"
    assert scenario.inputs[0]["script_pubkey_hex"] == inp["script_pubkey_hex"]
    assert "seed" not in json.dumps(manifest)


@pytest.mark.parametrize("backend", ["spdk", "btclib", "caravan", "sparrow"])
def test_coordinator_roles_cannot_validate_or_extract_themselves(backend):
    scenario = coordinator_scenario(backend)
    assert backend not in scenario.validators
    assert scenario.extractor != backend
    assert scenario.extractor in {"spdk", "btclib"}
    with pytest.raises(ConfigurationError, match="validate its own"):
        Scenario.from_dict({**scenario.__dict__, "signers": [s.__dict__ for s in scenario.signers],
                            "validators": [backend]})
    with pytest.raises(ConfigurationError, match="independent"):
        Scenario.from_dict({**scenario.__dict__, "signers": [s.__dict__ for s in scenario.signers],
                            "extractor": backend})


def test_full_validation_cannot_hide_a_missing_coordinator_or_extractor_stage():
    scenario = coordinator_scenario()
    records = [{"name": name, "status": "passed", "snapshots": 2, "validated": 2}
               for name in independent_validators(scenario)]
    lab = {"status": "passed", "snapshots": 4, "validated": 4}
    for complete, extracted in [(False, False), (True, False), (False, True)]:
        fields = manifest_claim_fields(scenario, (), records, lab,
                                       coordinator_complete=complete, extractor_verified=extracted)
        assert fields["verification_scope"] == "not-evidence"
    assert manifest_claim_fields(scenario, (), records, lab, coordinator_complete=True,
                                 extractor_verified=True)["verification_scope"] == "evidence"
    fields = manifest_claim_fields(scenario, (), [records[0]], lab, coordinator_complete=True,
                                   extractor_verified=True)
    assert fields["verification_scope"] == "not-evidence"


def test_coordinator_failure_retains_stage_and_never_starts_signers(tmp_path, monkeypatch):
    scenario = coordinator_scenario()
    monkeypatch.setattr(cli, "run_preflight", lambda *a: [])
    monkeypatch.setattr(cli, "_start_workers", lambda *a: pytest.fail("signers started before intent binding"))
    # An incomplete coordinator output is rejected before any worker receives it.
    monkeypatch.setattr("bip375_interop.coordinator.COORDINATOR_ADAPTERS", {
        "spdk": lambda path: SimpleNamespace(plan_create=lambda *a: SimpleNamespace(
            argv=(), name="bad-coordinator", cwd=path, env={},
        )),
    })
    def fake_execute(plan, runner, check):
        # Deliberately malformed PSBT: the manifest must retain it on failure.
        output = next(tmp_path.glob("*/coordinator.json")).with_name("created.psbt")
        output.write_bytes(b"not a PSBT")
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr("bip375_interop.adapters.base.execute_plan", fake_execute)
    result = cli._run_coordinator_scenario(SimpleNamespace(
        artifact_root=tmp_path, checkouts={"spdk": SimpleNamespace(path=tmp_path)},
    ), scenario)
    assert result["status"] == "failed"
    assert result["failed_stage"] == "bind-intent"
    assert result["verification_scope"] == "not-evidence"
    payload = json.loads(Path(result["manifest"]).read_text())
    assert "created.psbt" in payload["files"]
    assert next(stage for stage in payload["stages"] if stage["name"] == "bind-intent")["status"] == "failed"


def test_catalog_selects_a_coordinator_without_confusing_its_validator_role():
    from bip375_interop.catalog import discover, select
    entries = select(discover(Path("scenarios")), "spdk")
    assert any(entry.scenario.coordinator == "spdk" for entry in entries)
    attached = cli.attach_bip375_validators(entries)
    for entry in attached:
        if entry.scenario.coordinator:
            assert entry.scenario.coordinator not in entry.scenario.validators


def test_prepare_rejects_fee_exhaustion_and_unknown_hardware_owners():
    scenario = coordinator_scenario()
    with pytest.raises(ConfigurationError, match="positive transaction fee"):
        prepare_manifest(replace(scenario, outputs=({**scenario.outputs[0], "amount_sat":100000},)))
    with pytest.raises(ConfigurationError, match="unknown owner"):
        prepare_manifest(replace(scenario, inputs=({**scenario.inputs[0], "owner":"missing"},)))


def test_resolution_cannot_replace_device_signatures_or_transaction_fields():
    from bip375_interop.coordinator import assert_resolution_preserves_signatures
    from bip375_interop.fixtures import build_bip375_fixture
    from bip375_interop.psbt_maps import PsbtV2, PsbtMap, PsbtEntry, parse_psbt
    from bip375_interop.verification import VerificationError

    base = load_scenario(Path("scenarios/bip375-coldcard-jade-two-way.yaml"))
    parsed = parse_psbt(build_bip375_fixture(base))
    pubkey = bytes.fromhex("02" + "11" * 32)
    inp = PsbtMap(parsed.inputs[0].entries + (PsbtEntry(b"\x02" + pubkey, b"signature"),))
    signed = PsbtV2(parsed.globals, (inp, *parsed.inputs[1:]), parsed.outputs).serialize()
    for changed in (
        PsbtMap(tuple(e if e.key != b"\x02" + pubkey else PsbtEntry(e.key,b"other") for e in inp.entries)),
        PsbtMap(tuple(e if e.key != b"\x10" else PsbtEntry(e.key,b"\xff" * 4) for e in inp.entries)),
    ):
        after = PsbtV2(parsed.globals, (changed, *parsed.inputs[1:]), parsed.outputs).serialize()
        with pytest.raises(VerificationError, match="resolution changed"):
            assert_resolution_preserves_signatures(signed, after)
    assert_resolution_preserves_signatures(signed, signed)


@pytest.mark.parametrize("failure", ["validators", "interop-lab"])
def test_late_failures_retain_extracted_artifacts_without_claiming_evidence(tmp_path, monkeypatch, failure):
    from bip375_interop.fixtures import build_bip375_fixture
    from embit.silent_payments import SilentPaymentsPSBT

    scenario = coordinator_scenario("caravan")
    from bip375_interop.psbt_maps import PsbtV2, PsbtMap, PsbtEntry, parse_psbt
    parsed = parse_psbt(build_bip375_fixture(scenario))
    outputs = tuple(PsbtMap(tuple(entry for entry in output.entries if entry.key != b"\x04") +
                            (PsbtEntry(b"\x04", bytes.fromhex("5120" + "11" * 32)),))
                    for output in parsed.outputs)
    raw = PsbtV2(parsed.globals, parsed.inputs, outputs).serialize()
    monkeypatch.setattr(cli, "run_preflight", lambda *a: [])
    monkeypatch.setattr(cli, "require_input_utxos", lambda *a: "witness-utxo")
    monkeypatch.setattr(cli, "bind_intent", lambda *a: None)
    monkeypatch.setattr(cli, "verify_bip375_completion", lambda *a: None)
    monkeypatch.setattr("bip375_interop.coordinator.assert_created_inputs", lambda *a: None)
    monkeypatch.setattr(cli, "_start_workers", lambda *a: ({}, []))
    monkeypatch.setattr(cli, "run_rounds", lambda *a, **kw: (raw, ()))
    def plan(output):
        return SimpleNamespace(name="coordinator-test", output=output, argv=(), cwd=tmp_path, env={})
    monkeypatch.setattr("bip375_interop.coordinator.COORDINATOR_ADAPTERS", {
        "caravan": lambda path: SimpleNamespace(
            plan_create=lambda config, output: plan(output),
            plan_resolve=lambda config, source, output: plan(output),
            plan_finalize=lambda *a: None,
        )})
    def execute(plan, runner, check):
        plan.output.write_bytes(raw)
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr("bip375_interop.adapters.base.execute_plan", execute)
    def extract(source, finalized, tx):
        finalized.write_bytes(raw)
        tx.write_bytes(SilentPaymentsPSBT.parse(raw).tx.serialize())
    monkeypatch.setattr(cli, "_VALIDATOR_ADAPTERS", {
        "spdk": lambda path: SimpleNamespace(extract=extract)})
    records = [{"name": name, "status": "passed", "snapshots": 2, "validated": 2}
               for name in independent_validators(scenario)]
    if failure == "validators":
        records[0].update(status="failed", error="rejected snapshot")
    monkeypatch.setattr(cli, "_run_validators", lambda *a: records)
    monkeypatch.setattr(cli, "_interop_stage", lambda *a: {
        "status": "failed", "reason": "container storage I/O error", "snapshots": 0, "validated": 0})
    result = cli._run_coordinator_scenario(SimpleNamespace(
        artifact_root=tmp_path, checkouts={name: SimpleNamespace(path=tmp_path)
                                         for name in ("caravan", "spdk")},
    ), scenario, release=True)
    assert result["status"] == "failed"
    assert result["failed_stage"] == failure, result
    assert result["verification_scope"] == "not-evidence"
    for field in ("final_psbt", "raw_tx", "finalized_psbt", "manifest"):
        assert Path(result[field]).is_file()
    assert next(stage for stage in result["stages"] if stage["name"] == failure)["status"] == "failed"
