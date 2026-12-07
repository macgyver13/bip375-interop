"""Tier 0: semantic PSBT comparison, the workflow step model, and the vector tier
run against the installed judges and role providers."""

import base64
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from bip375_interop.psbt_maps import PsbtEntry, PsbtMap, PsbtV2
from bip375_interop.test_seeds import mnemonic_for
from sp_interop import cli, vectors
from sp_interop.contract import Result
from sp_interop.report import validate_report
from sp_interop.roles import Role

REPO = Path(__file__).resolve().parents[2]


def _map(*fields):
    return PsbtMap(tuple(PsbtEntry(bytes(key), bytes(value)) for key, value in fields))


def _psbt(globals_extra=(), input_extra=(), output_extra=(), outputs=1):
    """A minimal one-input PSBTv2 with extra fields per map."""

    base_globals = [(b"\x02", b"\x02\x00\x00\x00"), (b"\x04", b"\x01"), (b"\x05", bytes([outputs])),
                    (b"\xfb", b"\x02\x00\x00\x00")]
    base_input = [(b"\x0e", b"\x11" * 32), (b"\x0f", b"\x00\x00\x00\x00")]
    base_output = [(b"\x03", (1000).to_bytes(8, "little")), (b"\x04", b"\x51\x20" + b"\x22" * 32)]
    return PsbtV2(
        _map(*base_globals, *globals_extra),
        (_map(*base_input, *input_extra),),
        tuple(_map(*base_output, *output_extra) for _ in range(outputs)),
    ).serialize()


SCAN = b"\x02" + b"\x33" * 32
PUB = b"\x03" + b"\x44" * 32


def test_identical_and_reordered_psbts_compare_equal():
    psbt = _psbt(input_extra=[(b"\x1d" + SCAN, b"\x02" * 33), (b"\x06" + PUB, b"\x01" * 8)])
    assert vectors.compare(psbt, psbt) == []
    reordered = _psbt(input_extra=[(b"\x06" + PUB, b"\x01" * 8), (b"\x1d" + SCAN, b"\x02" * 33)])
    assert vectors.compare(psbt, reordered) == []


def test_missing_extra_and_changed_fields_are_reported():
    expected = _psbt(input_extra=[(b"\x1d" + SCAN, b"\x02" * 33)])
    assert vectors.compare(expected, _psbt()) == [
        vectors.Difference("input[0]", "1d" + SCAN.hex(), "missing", "02" * 33)]
    actual = _psbt(globals_extra=[(b"\x03", b"\x00" * 4)], input_extra=[(b"\x1d" + SCAN, b"\x03" * 33)])
    differences = vectors.compare(expected, actual)
    assert [(d.scope, d.kind) for d in differences] == [("global", "extra"), ("input[0]", "value")]
    assert "differs: expected" in str(differences[1])


def test_randomized_fields_compare_by_presence():
    for key in (b"\x1e" + SCAN, b"\x13"):
        assert vectors.compare(_psbt(input_extra=[(key, b"\x01" * 64)]),
                               _psbt(input_extra=[(key, b"\x02" * 64)])) == []
        assert vectors.compare(_psbt(input_extra=[(key, b"\x01" * 64)]), _psbt())[0].kind == "missing"
    global_dleq = (b"\x08" + SCAN,)
    assert vectors.compare(_psbt(globals_extra=[(*global_dleq, b"\x01" * 64)]),
                           _psbt(globals_extra=[(*global_dleq, b"\x02" * 64)])) == []


def test_deterministic_signatures_and_witnesses_compare_by_value():
    # An ECDSA partial signature and an input's final witness (0x08, unlike the
    # global DLEQ proof that shares the key type) must match exactly.
    for key in (b"\x02" + PUB, b"\x08"):
        differences = vectors.compare(_psbt(input_extra=[(key, b"\x01" * 70)]),
                                      _psbt(input_extra=[(key, b"\x02" * 70)]))
        assert [d.kind for d in differences] == ["value"]


def test_output_count_difference():
    differences = vectors.compare(_psbt(outputs=2), _psbt(outputs=1))
    assert differences == [vectors.Difference("global", "05", "value", "02", "01"),
                           vectors.Difference("outputs", "", "count", "2", "1")]


# Against the BIP-375 vectors


@pytest.fixture(scope="module")
def vector_path(registry):
    try:
        path = vectors.default_path(registry)
    except vectors.VectorError as exc:
        pytest.skip(str(exc))
    if not path.is_file():
        pytest.skip(f"no vectors at {path}")
    return path


@pytest.fixture(scope="module")
def vector_data(vector_path):
    return vectors.load_vectors(vector_path)


@pytest.fixture(scope="module")
def workflow_data(vector_data):
    # BIP-375 1.2.0 has no workflows; they come with a later version.
    if "workflows" not in vector_data:
        pytest.skip("these vectors have no workflows")
    return vector_data


def test_task_steps_hold_a_vector_wallet(vector_data):
    steps = vectors.task_steps(vector_data)
    tasks = [vector["task"] for kind in ("valid", "invalid") for vector in vector_data[kind]]
    assert len(steps) == tasks.count("sign") + tasks.count("fail_sign")
    assert {step.task for step in steps} <= {"sign", "fail_sign"}
    # Taproot inputs name their wallet through PSBT_IN_TAP_BIP32_DERIVATION.
    (taproot,) = [step for step in steps
                  if step.vector["description"] == "in progress: two P2TR inputs, neither is signed"]
    assert vectors.step_wallet(taproot, vector_data["wallets"])


def test_workflow_steps_and_roles(workflow_data):
    vector_data = workflow_data
    steps = vectors.workflow_steps(vector_data)
    roles = [step.role for step in steps]
    single = [None, Role.CREATE, Role.RESOLVE, Role.FINALIZE, Role.EXTRACT]
    assert roles == single * 2 + [None, Role.CREATE, Role.CONTRIBUTE, Role.RESOLVE, Role.SIGN,
                                  Role.FINALIZE, Role.EXTRACT]
    assert [step.id for step in steps[:5]] == ["workflow1-step1", "workflow1-step2", "workflow1-step3", "workflow1-step4", "workflow1-step5"]
    assert steps[-1].id == "workflow3-step7"
    by_id = {step.id: step for step in steps}
    wallets = vector_data["wallets"]
    assert vectors.step_wallet(by_id["workflow3-step3"], wallets) == mnemonic_for("test-a")
    assert vectors.step_wallet(by_id["workflow3-step4"], wallets) == mnemonic_for("vector-zoo")
    assert vectors.step_needs(by_id["workflow1-step3"]) == ((Role.SIGN,), ("global-share",))
    assert vectors.step_needs(by_id["workflow3-step3"]) == ((), ("per-input-share", "co-owner"))
    assert vectors.step_needs(by_id["workflow3-step5"]) == ((), ("co-owner",))


def test_manifest_from_the_updater_psbt(workflow_data):
    vector_data = workflow_data
    updater = vector_data["workflows"][1]
    manifest = vectors.manifest_from_psbt(base64.b64decode(updater["expected"]["psbt"]))
    creator = vector_data["workflows"][0]["supplementary"]
    (inp,) = manifest["inputs"]
    assert inp["txid"] == creator["inputs"][0]["prevout_txid"]
    assert inp["sequence"] == creator["inputs"][0]["sequence"]
    assert inp["script_pubkey_hex"] == updater["supplementary"]["inputs"][0]["witness_utxo"][18:]
    # The vectors write the path as text, for example "m/84'/1'/0'/0/0".
    path = [int(step.rstrip("'")) + (0x80000000 if step.endswith("'") else 0)
            for step in updater["supplementary"]["inputs"][0]["derivation_path"].split("/")[1:]]
    assert inp["bip32_derivations"] == [{
        "pubkey_hex": updater["supplementary"]["inputs"][0]["public_key"],
        "master_fingerprint_hex": "73c5da0a",
        "path": path}]
    info = creator["outputs"][0]["sp_v0_info"]
    assert manifest["recipients"] == [{"amount_sat": 95000, "scan_pubkey_hex": info[:66],
                                       "spend_pubkey_hex": info[66:]}]


def _installed(registry, provider_id):
    entry = registry.get(provider_id)
    if not entry.installed:
        pytest.skip(f"{provider_id} not installed: {entry.reason}")


def test_judge_tier_over_installed_judges(registry, vector_path, vector_data):
    _installed(registry, vectors.REFERENCE)
    report = vectors.run(registry, vector_path, judges_only=True)
    validate_report(report)
    assert report["mode"] == "vectors"
    total = len(vector_data["valid"]) + len(vector_data["invalid"])
    assert len(report["cases"]) == total
    judges = report["vectors"]["judges"]
    assert judges[vectors.REFERENCE] == {"agree": total, "disagree": 0, "n/a": 0,
                                         "not comparable": 0, "error": 0}
    for judge, counts in judges.items():
        assert counts["error"] == 0, judge
        assert sum(counts.values()) == total
    by_id = {case["id"]: case for case in report["cases"]}
    assert by_id["vector-valid-0"]["expected"] == "accept"
    for case in report["cases"]:
        for finding in case["findings"]:
            assert finding["class"] == "judge-split"
            assert finding["provider"] != vectors.REFERENCE


@pytest.fixture(scope="module")
def library_report(registry, vector_path, workflow_data):
    for provider_id in (vectors.REFERENCE, "btclib", "spdk"):
        _installed(registry, provider_id)
    return vectors.run(registry, vector_path, subjects=["btclib", "spdk"],
                       judges=[vectors.REFERENCE])


def _results(report, provider_id):
    return {case["id"]: hop for case in report["cases"] if case["kind"] == "workflow"
            for hop in case["hops"] if hop["provider"] == provider_id}


def test_btclib_role_tier(library_report):
    hops = _results(library_report, "btclib")
    for step in ("workflow1-step2", "workflow2-step2", "workflow3-step2"):
        # The manifest always carries a sighash type and btclib adds a fallback
        # locktime; neither is in the Updater's PSBT, and the reference accepts both.
        assert hops[step]["result"] == "differs", hops[step]
        assert all(" extra = " in d for d in hops[step]["differences"])
    assert hops["workflow3-step3"]["result"] == "pass"            # contribute
    for step in ("workflow1-step3", "workflow2-step3", "workflow3-step4", "workflow3-step5"):
        # Low-R grinding may change an ECDSA signature: differs, never fail.
        assert hops[step]["result"] in ("pass", "differs"), hops[step]
    for step in ("workflow1-step4", "workflow2-step4", "workflow3-step6", "workflow1-step5", "workflow2-step5", "workflow3-step7"):
        assert hops[step]["result"] == "pass", hops[step]
    assert library_report["vectors"]["roles"]["btclib"]["finalize"]["pass"] == 3


def test_spdk_role_tier(library_report):
    hops = _results(library_report, "spdk")
    for step in ("workflow1-step2", "workflow2-step2", "workflow3-step2"):
        assert hops[step]["result"] in ("pass", "differs"), hops[step]
    for step in ("workflow1-step3", "workflow2-step3", "workflow3-step3", "workflow3-step4", "workflow3-step5"):
        assert hops[step]["result"] == "unsupported", hops[step]
    for step in ("workflow1-step4", "workflow2-step4", "workflow3-step6", "workflow1-step5", "workflow2-step5", "workflow3-step7"):
        assert hops[step]["result"] == "pass", hops[step]
    creator = next(case for case in library_report["cases"] if case["id"] == "workflow1-step1")
    assert creator["covered_by"] == "workflow1-step2" and creator["hops"] == []


def test_provider_check_on_a_judge(registry, capsys):
    _installed(registry, "embit")
    _installed(registry, vectors.REFERENCE)
    code = cli.main(["--config", str(REPO / "interop.yaml"), "provider-check",
                     str(REPO / "providers/embit.yaml")])
    out = json.loads(capsys.readouterr().out)
    assert out["provider"] == "embit" and out["missing_roles"] == []
    assert out["roles"] == {"judge": "holds"}
    assert code == 0


@pytest.mark.device
def test_coldcard_signer_steps(registry, vector_path, workflow_data):
    for provider_id in (vectors.REFERENCE, "coldcard"):
        _installed(registry, provider_id)
    report = vectors.run(registry, vector_path, subjects=["coldcard"], judges=[vectors.REFERENCE])
    hops = _results(report, "coldcard")
    # Global share as the sole owner; low-R ECDSA makes the signature differ.
    for step in ("workflow1-step3", "workflow2-step3"):
        assert hops[step]["result"] in ("pass", "differs"), hops[step]
    assert hops["workflow3-step3"]["result"] == "pass"            # contribute as test-a
    assert hops["workflow3-step4"]["result"] == "pass"            # resolve as vector-zoo
    assert hops["workflow3-step5"]["result"] in ("pass", "differs")


def test_workflows_without_wallets_skip_the_role_tier(registry, tmp_path, capsys):
    path = tmp_path / "vectors.json"
    path.write_text(json.dumps({"valid": [], "invalid": [], "workflows": [
        {"psbt": "", "description": "w: step", "task": "create", "supplementary": {}}]}))
    report = vectors.run(registry, path, subjects=["btclib"], judges=[])
    assert report["cases"] == []
    assert "no wallets" in capsys.readouterr().err


class _Signer:
    """A signer client that answers ``reset`` and replies to the signing operation with ``reply``."""

    def __init__(self, reply):
        self.reply = reply
        self.operations = []

    def call(self, operation, payload, timeout=None):
        self.operations.append(operation)
        return Result("ok", {}) if operation == "reset" else self.reply


def test_task_tier_signs_through_resolve_when_resolve_signs(monkeypatch):
    signer = _Signer(Result("rejected", error={"class": "signer-refused", "message": "no"}))
    manifests = {"s": SimpleNamespace(roles=(Role.SIGN,), features=()),
                 "r": SimpleNamespace(roles=(Role.RESOLVE,), features=("resolve-signs",)),
                 "x": SimpleNamespace(roles=(Role.RESOLVE,), features=())}
    registry = SimpleNamespace(get=lambda provider: SimpleNamespace(manifest=manifests[provider]))
    monkeypatch.setattr(vectors, "_timeout", lambda registry, provider: 1)
    monkeypatch.setattr(vectors, "commitment", lambda raw: "")
    runner = vectors.RoleRunner(SimpleNamespace(get=lambda provider: signer), registry, ["s", "r", "x"], [],
                                [{"fingerprint": "00", "mnemonic": "m"}])
    psbt = base64.b64encode(_psbt()).decode()
    vector = {"task": "fail_sign", "psbt": psbt, "description": "d", "supplementary": {"inputs": []}}
    [(case, _)] = runner.run_tasks([vectors.Step("vector-invalid-0-sign", "invalid", vector, Role.SIGN, 0, 0)])
    assert [hop["provider"] for hop in case["hops"]] == ["s", "r"]
    assert [op for op in signer.operations if op != "reset"] == ["sp-sign", "sp-resolve"]


def _sign_task(task, reply, monkeypatch):
    monkeypatch.setattr(vectors, "_timeout", lambda registry, provider: 1)
    monkeypatch.setattr(vectors, "commitment", lambda raw: "")
    monkeypatch.setattr(vectors, "collect_votes", lambda pool, judges, payload: [])
    psbt = base64.b64encode(_psbt()).decode()
    vector = {"task": task, "psbt": psbt, "description": "d", "supplementary": {"inputs": []}}
    step = vectors.Step("vector-invalid-0-sign", "invalid", vector, Role.SIGN, 0, 0)
    pool = SimpleNamespace(get=lambda provider: _Signer(reply))
    runner = vectors.RoleRunner(pool, None, ["s"], [], [{"fingerprint": "00", "mnemonic": "m"}])
    return runner.sign_task(step, "s")


def test_sign_task_verdicts(monkeypatch):
    refused = Result("rejected", error={"class": "signer-refused", "message": "no"})
    unsigned = Result("ok", {"psbt": base64.b64encode(_psbt()).decode()})
    signed = Result("ok", {"psbt": base64.b64encode(_psbt(input_extra=[(b"\x02" + PUB, b"\x30")])).decode()})
    assert _sign_task("fail_sign", refused, monkeypatch).result == "pass"
    assert _sign_task("fail_sign", signed, monkeypatch).result == "fail"
    assert _sign_task("fail_sign", unsigned, monkeypatch).result == "differs"
    assert _sign_task("sign", refused, monkeypatch).result == "differs"
    assert _sign_task("sign", signed, monkeypatch).result == "pass"
    crashed = _sign_task("sign", Result("crashed", error={"class": "x", "message": "y"}), monkeypatch)
    assert (crashed.result, crashed.status) == ("fail", "crashed")
