"""Tier 0: semantic PSBT comparison, the workflow step model, and the vector tier
run against the installed judges and role providers."""

import base64
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from embit.script import Script
from embit.transaction import Transaction, TransactionInput, TransactionOutput

from sp_interop.core.psbt_maps import PsbtEntry, PsbtMap, PsbtV2
from sp_interop.core.test_seeds import mnemonic_for
from sp_interop import cli, vectors
from sp_interop.contract import Result
from sp_interop.report import CELL_STATUSES, VECTOR_MATRIX_SCHEMA, validate_vector_matrix
from sp_interop.roles import Role

REPO = Path(__file__).resolve().parents[1]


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
    actual = _psbt(globals_extra=[(b"\x07" + SCAN, b"\x02" * 33)], input_extra=[(b"\x1d" + SCAN, b"\x03" * 33)])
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
    assert differences == [vectors.Difference("outputs", "", "count", "2", "1")]


def test_fields_outside_the_silent_payment_spec_are_not_compared():
    # Fallback locktime, an xpub and the sequence: optional or unrelated to silent
    # payments, so a conforming role may add or change them.
    actual = _psbt(globals_extra=[(b"\x03", b"\x00" * 4), (b"\x01" + b"\x05" * 78, b"\x00" * 8)],
                   input_extra=[(b"\x10", b"\xfd\xff\xff\xff")])
    assert vectors.compare(_psbt(), actual) == []


def test_tx_version_and_output_amount_are_compared():
    version = vectors.compare(_psbt(), _psbt().replace(b"\x02\x00\x00\x00", b"\x03\x00\x00\x00", 1))
    assert [(d.scope, d.key, d.kind) for d in version] == [("global", "02", "value")]
    amount = vectors.compare(_psbt(), _psbt().replace((1000).to_bytes(8, "little"), (999).to_bytes(8, "little")))
    assert [(d.scope, d.key, d.kind) for d in amount] == [("output[0]", "03", "value")]


def test_tx_modifiable_compares_by_meaning():
    cleared = [(b"\x06", b"\x00")]
    assert vectors.compare(_psbt(globals_extra=cleared), _psbt()) == []
    assert vectors.compare(_psbt(), _psbt(globals_extra=cleared)) == []
    left_set = vectors.compare(_psbt(globals_extra=cleared), _psbt(globals_extra=[(b"\x06", b"\x03")]))
    assert [(d.scope, d.key, d.kind) for d in left_set] == [("global", "06", "value")]
    assert [d.kind for d in vectors.compare(_psbt(globals_extra=[(b"\x06", b"\x03")]), _psbt())] == ["value"]


def test_sighash_type_compares_by_meaning():
    sighash_all = [(b"\x03", b"\x01\x00\x00\x00")]
    # Absent means SIGHASH_ALL on a non-taproot input.
    assert vectors.compare(_psbt(), _psbt(input_extra=sighash_all)) == []
    assert [d.kind for d in vectors.compare(_psbt(), _psbt(input_extra=[(b"\x03", b"\x02\x00\x00\x00")]))] == ["value"]
    # On a taproot input absent means SIGHASH_DEFAULT, so an explicit SIGHASH_ALL differs.
    taproot_utxo = [(b"\x01", (1000).to_bytes(8, "little") + b"\x22\x51\x20" + b"\x66" * 32)]
    assert vectors.compare(_psbt(input_extra=taproot_utxo),
                           _psbt(input_extra=[*taproot_utxo, (b"\x03", b"\x00" * 4)])) == []
    assert [d.kind for d in vectors.compare(_psbt(input_extra=taproot_utxo),
                                            _psbt(input_extra=[*taproot_utxo, *sighash_all]))] == ["value"]
    # With only NON_WITNESS_UTXO the spent output (index 0 in _psbt) decides.
    prev = Transaction(vin=[TransactionInput(b"\x00" * 32, 0)],
                       vout=[TransactionOutput(1000, Script(b"\x51\x20" + b"\x66" * 32))]).serialize()
    taproot_prev = [(b"\x00", prev)]
    assert vectors.compare(_psbt(input_extra=[*taproot_prev, (b"\x03", b"\x00" * 4)]),
                           _psbt(input_extra=taproot_prev)) == []
    assert [d.kind for d in vectors.compare(_psbt(input_extra=taproot_prev),
                                            _psbt(input_extra=[*taproot_prev, *sighash_all]))] == ["value"]


def test_silent_payment_spend_fields_are_compared():
    spend_bip32 = (b"\x1f" + PUB, b"\x01" * 8)
    tweak = (b"\x20", b"\x55" * 32)
    expected = _psbt(input_extra=[spend_bip32, tweak])
    assert vectors.compare(expected, expected) == []
    differences = vectors.compare(expected, _psbt(input_extra=[(b"\x20", b"\x56" * 32)]))
    assert [(d.scope, d.key[:2], d.kind) for d in differences] == [("input[0]", "1f", "missing"),
                                                                    ("input[0]", "20", "value")]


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
    assert len(steps) == sum(tasks.count(task) for task in vectors.SIGNER_TASKS)
    assert {step.task for step in steps} <= set(vectors.SIGNER_TASKS)
    # A PSBT that does not parse is played by the first wallet.
    malformed = next(step for step in steps if step.task == "fail_deserialize")
    assert vectors.sign_wallet(malformed, vector_data["wallets"]) == vector_data["wallets"][0]["mnemonic"]
    # Taproot inputs name their wallet through PSBT_IN_TAP_BIP32_DERIVATION.
    (taproot,) = [step for step in steps
                  if step.vector["description"] == "in progress: two P2TR inputs, neither is signed"]
    assert vectors.step_wallet(taproot, vector_data["wallets"])
    # A vector that discloses no key is signed by the wallet its input derivations name.
    (undisclosed,) = [step for step in steps if step.vector["description"] ==
                      "in progress: one P2TR input / one sp output with no ECDH shares when "
                      "PSBT_OUT_SCRIPT field is not set"]
    with pytest.raises(vectors.VectorError):
        vectors.step_wallet(undisclosed, vector_data["wallets"])
    assert vectors.sign_wallet(undisclosed, vector_data["wallets"]) == mnemonic_for("vector-zoo")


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


@pytest.fixture(scope="module")
def library_report(registry, vector_path, workflow_data):
    for provider_id in (vectors.REFERENCE, "btclib", "spdk"):
        _installed(registry, provider_id)
    return vectors.run(registry, vector_path, providers=[vectors.REFERENCE, "btclib", "spdk"])


def _workflow_cells(report, provider_id):
    return {
        row["workflow"]["step_id"]: row["cells"][provider_id]
        for row in report["vectors"]
        if row["section"] == "workflow" and provider_id in row["cells"]
    }


def test_btclib_role_tier(library_report):
    validate_vector_matrix(library_report)
    cells = _workflow_cells(library_report, "btclib")
    for step in ("workflow1-step2", "workflow2-step2", "workflow3-step2"):
        # FIXME: the reference's Updater check wants the previous transaction of every
        # non-taproot input. The manifest carries it as prev_tx_hex, which btclib ignores.
        assert cells[step]["status"] == "fail", cells[step]
        assert "update role check failed" in cells[step]["reason"]
    assert cells["workflow3-step3"]["status"] == "pass"  # contribute
    for step in ("workflow1-step3", "workflow2-step3", "workflow3-step4", "workflow3-step5"):
        # Low-R grinding may change an ECDSA signature: differs, never fail.
        assert cells[step]["status"] in ("pass", "differs"), cells[step]
    for step in ("workflow1-step4", "workflow2-step4", "workflow3-step6",
                 "workflow1-step5", "workflow2-step5", "workflow3-step7"):
        assert cells[step]["status"] == "pass", cells[step]
    # The three workflow finalize steps and every valid finalize vector.
    finalize_vectors = sum(row["task"] == "finalize" and row["section"] == "valid" for row in library_report["vectors"])
    assert library_report["summary"]["by_project_role"]["btclib"]["finalize"]["pass"] == 3 + finalize_vectors
    # Each valid and invalid vector runs through the role its task names, and no project judges.
    static_rows = [row for row in library_report["vectors"] if row["section"] in ("valid", "invalid")]
    assert static_rows
    for row in static_rows:
        role = {"finalize": "finalize", "fail_extract": "extract"}.get(row["task"], "sign")
        assert {cell["role"] for cell in row["cells"].values()} == {role}, row["id"]
        assert "btclib" in row["cells"] and vectors.REFERENCE not in row["cells"]


def test_spdk_role_tier(library_report):
    cells = _workflow_cells(library_report, "spdk")
    for step in ("workflow1-step2", "workflow2-step2", "workflow3-step2"):
        # FIXME: as for btclib, spdk ignores the manifest's prev_tx_hex.
        assert cells[step]["status"] == "fail", cells[step]
    for step in ("workflow1-step3", "workflow2-step3", "workflow3-step3",
                 "workflow3-step4", "workflow3-step5"):
        assert cells[step]["status"] == "unsupported", cells[step]
    for step in ("workflow1-step4", "workflow2-step4", "workflow3-step6",
                 "workflow1-step5", "workflow2-step5", "workflow3-step7"):
        assert cells[step]["status"] == "pass", cells[step]
    creator = next(
        row for row in library_report["vectors"]
        if row["section"] == "workflow" and row["workflow"]["step_id"] == "workflow1-step1"
    )
    assert creator["workflow"]["covered_by"] == "workflow1-step2" and creator["cells"] == {}


def test_provider_check_on_a_judge(registry, capsys):
    _installed(registry, vectors.REFERENCE)
    code = cli.main(["--config", str(REPO / "interop.yaml"), "provider-check",
                     str(REPO / "providers/bip375-reference.yaml")])
    out = json.loads(capsys.readouterr().out)
    assert out["provider"] == vectors.REFERENCE and out["missing_roles"] == []
    # A judge plays no vector role.
    assert out["roles"] == {"judge": "untested"}
    assert code == 0

    if registry.get("embit").installed:
        # Thin provider honesty: upstream embit exposes real validation gaps rather than faking passes.
        embit_code = cli.main(["--config", str(REPO / "interop.yaml"), "provider-check",
                               str(REPO / "providers/embit.yaml")])
        embit_out = json.loads(capsys.readouterr().out)
        assert embit_out["provider"] == "embit" and embit_out["missing_roles"] == []
        assert embit_out["roles"] == {"judge": "untested"}
        assert embit_code == 0


@pytest.mark.device
def test_coldcard_signer_steps(registry, vector_path, workflow_data):
    for provider_id in (vectors.REFERENCE, "coldcard"):
        _installed(registry, provider_id)
    report = vectors.run(registry, vector_path, subjects=["coldcard"], judges=[vectors.REFERENCE])
    cells = _workflow_cells(report, "coldcard")
    # Global share as the sole owner; low-R ECDSA makes the signature differ.
    for step in ("workflow1-step3", "workflow2-step3"):
        assert cells[step]["status"] in ("pass", "differs"), cells[step]
    assert cells["workflow3-step3"]["status"] == "pass"  # contribute as test-a
    assert cells["workflow3-step4"]["status"] == "pass"  # resolve as vector-zoo
    assert cells["workflow3-step5"]["status"] in ("pass", "differs")


def test_workflows_without_wallets_skip_the_role_tier(registry, tmp_path, capsys):
    path = tmp_path / "vectors.json"
    path.write_text(json.dumps({"valid": [], "invalid": [], "workflows": [
        {"psbt": "", "description": "w: step", "task": "create", "supplementary": {}}]}))
    report = vectors.run(registry, path, subjects=["btclib"], judges=[])
    validate_vector_matrix(report)
    assert report["vectors"] == []
    assert "no wallets" in capsys.readouterr().err


class _FakeClient:
    """A test client that answers ``reset``, ``judge``, and signing operations."""

    def __init__(self, reply, *, judge_reply=None):
        self.reply = reply
        self.judge_reply = judge_reply or Result("ok", {"verdict": "accept", "reason": "ok"})
        self.operations = []

    def call(self, operation, payload, timeout=None):
        self.operations.append(operation)
        if operation == "reset":
            return Result("ok", {})
        if operation == "judge":
            return self.judge_reply
        return self.reply


def test_task_tier_signs_through_resolve_when_resolve_signs(monkeypatch):
    signer = _FakeClient(Result("rejected", error={"class": "signer-refused", "message": "no"}))
    manifests = {
        "s": SimpleNamespace(roles=(Role.SIGN,), features=()),
        "r": SimpleNamespace(roles=(Role.RESOLVE,), features=("resolve-signs",)),
        "x": SimpleNamespace(roles=(Role.RESOLVE,), features=()),
    }
    registry = SimpleNamespace(
        providers={},
        get=lambda provider: SimpleNamespace(manifest=manifests[provider], installed=True),
    )
    monkeypatch.setattr(vectors, "_timeout", lambda registry, provider: 1)
    monkeypatch.setattr(vectors, "commitment", lambda raw: "")
    dispatcher = vectors.VectorDispatcher(
        SimpleNamespace(get=lambda provider: signer),
        registry,
        ["s", "r", "x"],
        eval_judges=[],
        wallets=[{"fingerprint": "00", "mnemonic": "m"}],
    )
    psbt = base64.b64encode(_psbt()).decode()
    vector = {"task": "fail_sign", "psbt": psbt, "description": "d", "supplementary": {"inputs": []}}
    row = dispatcher.evaluate_row(vectors._RowSpec("invalid:0", "invalid:d", "invalid", 0, vector))
    assert list(row["cells"]) == ["s", "r"]
    assert [op for op in signer.operations if op != "reset"] == ["sp-sign", "sp-resolve"]
    assert row["cells"]["s"]["status"] == "pass"
    assert row["cells"]["r"]["status"] == "pass"


def _sign_task(task, reply, monkeypatch):
    monkeypatch.setattr(vectors, "_timeout", lambda registry, provider: 1)
    monkeypatch.setattr(vectors, "commitment", lambda raw: "")
    monkeypatch.setattr(vectors, "collect_votes", lambda pool, judges, payload: [])
    psbt = base64.b64encode(_psbt()).decode()
    vector = {"task": task, "psbt": psbt, "description": "d", "supplementary": {"inputs": []}}
    step = vectors.Step("vector-invalid-0-sign", "invalid", vector, Role.SIGN, 0, 0)
    registry = SimpleNamespace(
        providers={},
        get=lambda provider: SimpleNamespace(
            manifest=SimpleNamespace(roles=(Role.SIGN,), features=()), installed=True
        ),
    )
    pool = SimpleNamespace(get=lambda provider: _FakeClient(reply))
    dispatcher = vectors.VectorDispatcher(
        pool, registry, ["s"], eval_judges=[], wallets=[{"fingerprint": "00", "mnemonic": "m"}]
    )
    return dispatcher._eval_sign_task(step, "s", "invalid:0")


def test_sign_task_verdicts(monkeypatch):
    refused = Result("rejected", error={"class": "signer-refused", "message": "no"})
    unsigned = Result("ok", {"psbt": base64.b64encode(_psbt()).decode()})
    signed = Result("ok", {"psbt": base64.b64encode(_psbt(input_extra=[(b"\x02" + PUB, b"\x30")])).decode()})
    unsupported = Result("unsupported", error={"class": "unsupported", "message": "nope"})
    crashed = Result("crashed", error={"class": "crash", "message": "boom"})

    assert _sign_task("fail_sign", refused, monkeypatch)["status"] == "pass"
    assert _sign_task("fail_sign", signed, monkeypatch)["status"] == "fail"
    assert _sign_task("fail_sign", unsigned, monkeypatch)["status"] == "differs"
    assert _sign_task("sign", refused, monkeypatch)["status"] == "differs"
    assert _sign_task("sign", signed, monkeypatch)["status"] == "pass"
    assert _sign_task("sign", unsupported, monkeypatch)["status"] == "unsupported"
    assert _sign_task("sign", crashed, monkeypatch)["status"] == "error"


def test_multi_role_cell_keying_and_summary(monkeypatch):
    signed_psbt = base64.b64encode(_psbt(input_extra=[(b"\x02" + PUB, b"\x30")])).decode()
    clients = {
        "dual": _FakeClient(
            Result("ok", {"psbt": signed_psbt}),
            judge_reply=Result("ok", {"verdict": "accept", "reason": "valid"}),
        ),
        "onlyjudge": _FakeClient(
            Result("unsupported", error={"class": "unsupported", "message": "no sign"}),
            judge_reply=Result("ok", {"verdict": "reject", "reason": "bad"}),
        ),
    }
    manifests = {
        "dual": SimpleNamespace(roles=(Role.JUDGE, Role.SIGN), features=()),
        "onlyjudge": SimpleNamespace(roles=(Role.JUDGE,), features=()),
    }
    registry = SimpleNamespace(
        providers={},
        get=lambda pid: SimpleNamespace(manifest=manifests[pid], installed=True),
    )
    monkeypatch.setattr(vectors, "_timeout", lambda registry, pid: 1)
    monkeypatch.setattr(vectors, "commitment", lambda raw: "")
    monkeypatch.setattr(vectors, "collect_votes", lambda pool, judges, payload: [])
    dispatcher = vectors.VectorDispatcher(
        SimpleNamespace(get=lambda pid: clients[pid]),
        registry,
        ["dual", "onlyjudge"],
        eval_judges=[],
        wallets=[{"fingerprint": "00", "mnemonic": "m"}],
    )
    vector = {
        "task": "sign",
        "psbt": base64.b64encode(_psbt()).decode(),
        "description": "sign valid",
        "supplementary": {"inputs": []},
    }
    row = dispatcher.evaluate_row(vectors._RowSpec("valid:0", "valid:sign valid", "valid", 0, vector))
    # Only the signer gets a cell: a vector is run through its task's role, never judged.
    assert set(row["cells"]) == {"dual"}
    assert row["cells"]["dual"]["role"] == "sign"
    assert row["cells"]["dual"]["status"] == "pass"

    summary = vectors._build_summary([row], ["dual", "onlyjudge"])
    assert summary["by_project"]["dual"]["pass"] == 1
    assert summary["by_project_role"]["dual"] == {"sign": {**dict.fromkeys(CELL_STATUSES, 0), "pass": 1}}
    assert summary["unmatched_findings"] == 0


def test_vectors_cli_filtering_shorthand_and_progress_json(registry, vector_path, capsys):
    _installed(registry, vectors.REFERENCE)
    code = cli.main([
        "--config", str(REPO / "interop.yaml"),
        "vectors",
        "--vectors", str(vector_path),
        "--provider", "btclib",
        "--role", "finalize",
        "--section", "valid",
        "--task", "finalize",
        "--progress-json",
        "--full-json",
    ])
    captured = capsys.readouterr()
    assert code == 0
    report = json.loads(captured.out)
    validate_vector_matrix(report)
    assert report["vectors"]
    assert all(row["section"] == "valid" and row["task"] == "finalize" for row in report["vectors"])

    events = [json.loads(line) for line in captured.err.splitlines() if line.strip().startswith("{")]
    assert events[0]["event"] == "run_start"
    assert events[0]["workflow"] == "vectors"
    assert events[0]["total"] == len(report["vectors"])
    cell_events = [e for e in events if e["event"] == "cell_done"]
    assert len(cell_events) == len(report["vectors"])
    assert events[-1]["event"] == "run_done"
    assert events[-1]["exit_code"] == 0
    assert Path(events[-1]["report"]).is_file()

    # Explicit `vectors run` returns compact metadata by default.
    code2 = cli.main([
        "--config", str(REPO / "interop.yaml"),
        "vectors", "run",
        "--vectors", str(vector_path),
        "--provider", vectors.REFERENCE,
        "--section", "valid",
        "--task", "finalize",
        "--json",
    ])
    assert code2 == 0
    meta = json.loads(capsys.readouterr().out)
    assert set(meta) == {"run_id", "report", "summary", "comparison", "exit_code"}
    assert meta["comparison"] is None
    assert meta["exit_code"] == 0

    # Unknown provider fails cleanly with exit code 2.
    assert cli.main([
        "--config", str(REPO / "interop.yaml"),
        "vectors", "--provider", "does-not-exist",
    ]) == 2
    assert "does-not-exist" in capsys.readouterr().err


def test_collect_votes_and_sign_task_propagate_rule_ids_and_input_psbt(monkeypatch):
    before_b64 = base64.b64encode(_psbt()).decode()
    signed_b64 = base64.b64encode(_psbt(input_extra=[(b"\x02" + PUB, b"\x30")])).decode()
    judge_calls = []

    class _RecordingJudge:
        def call(self, op, payload, timeout=180):
            judge_calls.append((op, dict(payload)))
            return Result("ok", {
                "verdict": "reject",
                "reason": "psbt-spec: failed ROLE-S-1",
                "rule_ids": ["ROLE-S-1", "GEN-SP-2"],
            })

    clients = {
        "signer": _FakeClient(Result("ok", {"psbt": signed_b64})),
        "psbt-spec": _RecordingJudge(),
    }
    manifests = {
        "signer": SimpleNamespace(roles=(Role.SIGN,), features=()),
        "psbt-spec": SimpleNamespace(roles=(Role.JUDGE,), features=()),
    }
    registry = SimpleNamespace(
        providers={},
        get=lambda pid: SimpleNamespace(manifest=manifests[pid], installed=True),
    )
    monkeypatch.setattr(vectors, "_timeout", lambda reg, pid: 1)
    monkeypatch.setattr(vectors, "commitment", lambda raw: "")
    dispatcher = vectors.VectorDispatcher(
        SimpleNamespace(get=lambda pid: clients[pid]),
        registry,
        ["signer"],
        eval_judges=["psbt-spec"],
        wallets=[{"fingerprint": "00", "mnemonic": "m"}],
    )
    step = vectors.Step(
        "vector-valid-0-sign",
        "valid",
        {"task": "sign", "psbt": before_b64, "description": "sign valid", "supplementary": {"inputs": []}},
        Role.SIGN,
        0,
        0,
    )
    cell = dispatcher._eval_sign_task(step, "signer", "valid:0")
    assert judge_calls == [("judge", {"psbt": signed_b64, "input_psbt": before_b64, "stage": "sign",
                                      "vector": step.vector})]
    assert cell["votes"][0]["rule_ids"] == ["ROLE-S-1", "GEN-SP-2"]
    assert cell["rule_ids"] == ["ROLE-S-1", "GEN-SP-2"]


def test_vectors_compare_provider_compiled_returns_exit_2(tmp_path, monkeypatch, capsys):
    import yaml

    repo = tmp_path / "harness"
    (repo / "providers").mkdir(parents=True)
    for pid in ("coldcard", "jade", "sparrow", "spdk"):
        (repo / "providers" / f"{pid}.yaml").write_text(yaml.safe_dump({
            "id": pid,
            "name": pid,
            "kind": "library",
            "checkout": pid,
            "launch": {"module": f"sp_interop.providers.{pid}"},
            "roles": ["judge"],
        }, sort_keys=False))
    vec_file = tmp_path / "vectors.json"
    vec_file.write_text(json.dumps({
        "version": "1.2.0",
        "valid": [{"description": "v0", "task": "finalize", "psbt": base64.b64encode(_psbt()).decode()}],
        "invalid": [],
    }))
    config = repo / "interop.yaml"
    config.write_text(yaml.safe_dump({
        "artifact_root": str(tmp_path / "artifacts"),
        "checkouts": {pid: {"path": str(tmp_path / pid)} for pid in ("coldcard", "jade", "sparrow", "spdk")},
    }))
    monkeypatch.setattr(cli, "REPO_ROOT", repo)

    for pid in ("coldcard", "jade", "sparrow", "spdk"):
        code = cli.main([
            "--config", str(config),
            "vectors", "--vectors", str(vec_file),
            "--compare-provider", f"{pid}@HEAD",
        ])
        assert code == 2
        err = capsys.readouterr().err
        assert f"sp-interop projects switch {pid}" in err
        assert "vectors diff" in err


def test_vectors_compare_provider_scriptable_emits_project_comparison(tmp_path, monkeypatch, capsys):
    import subprocess
    import sys
    import yaml

    # Create a 2-commit git repo for a scriptable provider:
    # commit 1 refuses to finalize the valid vector (fail), commit 2 finalizes it (pass).
    prov_repo = tmp_path / "script-prov"
    prov_repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(prov_repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(prov_repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.invalid"], cwd=str(prov_repo), check=True, capture_output=True)

    (prov_repo / "verdict.txt").write_text("reject\n")
    subprocess.run(["git", "add", "."], cwd=str(prov_repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "v1 rejects"], cwd=str(prov_repo), check=True, capture_output=True)
    c1 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(prov_repo), check=True, capture_output=True, text=True).stdout.strip()

    (prov_repo / "verdict.txt").write_text("accept\n")
    subprocess.run(["git", "add", "."], cwd=str(prov_repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "v2 accepts"], cwd=str(prov_repo), check=True, capture_output=True)
    c2 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(prov_repo), check=True, capture_output=True, text=True).stdout.strip()

    shim = tmp_path / "script_shim.py"
    shim.write_text("""
import json, os, subprocess, sys
from pathlib import Path

checkout = Path(os.environ["SP_INTEROP_CHECKOUT"])
verdict = (checkout / "verdict.txt").read_text().strip()
rev = os.environ.get("SP_INTEROP_SOURCE_REVISION")
if not rev and (checkout / ".git").exists():
    done = subprocess.run(["git", "-C", str(checkout), "rev-parse", "HEAD"], capture_output=True, text=True)
    if done.returncode == 0:
        rev = done.stdout.strip()
impl = {"name": "script-prov", "version": verdict, "sourceRevision": rev, "artifactDigest": None}

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    op, rid = req.get("operation"), req.get("id")
    if op == "hello":
        reply = {
            "protocol": "sp-interop.provider/0.1",
            "id": rid,
            "implementation": impl,
            "status": "ok",
            "output": {
                "capabilities": {
                    "operations": ["hello", "finalize"],
                    "roles": ["finalize"],
                    "psbtVersions": [2],
                    "scriptTypes": [],
                    "features": [],
                }
            },
        }
    elif op == "finalize" and verdict == "accept":
        reply = {
            "protocol": "sp-interop.provider/0.1",
            "id": rid,
            "implementation": impl,
            "status": "ok",
            "output": {"psbt": req["payload"]["psbt"]},
        }
    elif op == "finalize":
        reply = {
            "protocol": "sp-interop.provider/0.1",
            "id": rid,
            "implementation": impl,
            "status": "rejected",
            "error": {"class": "rejected", "message": "verdict=reject"},
        }
    else:
        reply = {
            "protocol": "sp-interop.provider/0.1",
            "id": rid,
            "implementation": impl,
            "status": "unsupported",
            "error": {"class": "unsupported", "message": str(op)},
        }
    print(json.dumps(reply), flush=True)
""")

    vec_file = tmp_path / "vectors.json"
    vec_file.write_text(json.dumps({
        "version": "1.2.0",
        "valid": [{"description": "single valid psbt", "task": "finalize", "psbt": base64.b64encode(_psbt()).decode(),
                   "expected": {"psbt": base64.b64encode(_psbt()).decode()}}],
        "invalid": [],
    }))

    repo = tmp_path / "harness"
    (repo / "providers").mkdir(parents=True)
    (repo / "providers" / "script-prov.yaml").write_text(yaml.safe_dump({
        "id": "script-prov",
        "name": "Script Provider",
        "kind": "library",
        "checkout": "script-prov",
        "launch": {
            "argv": [sys.executable, str(shim)],
            "env": {"SP_INTEROP_CHECKOUT": "{checkout}"},
        },
        "roles": ["finalize"],
    }, sort_keys=False))
    config = repo / "interop.yaml"
    config.write_text(yaml.safe_dump({
        "artifact_root": str(tmp_path / "artifacts"),
        "checkouts": {"script-prov": {"path": str(prov_repo)}},
    }, sort_keys=False))
    monkeypatch.setattr(cli, "REPO_ROOT", repo)

    code = cli.main([
        "--config", str(config),
        "vectors",
        "--vectors", str(vec_file),
        "--provider", "script-prov",
        "--compare-provider", f"script-prov@{c1}",
        "--full-json",
    ])
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    validate_vector_matrix(report)

    comparison = report["comparison"]
    assert comparison is not None
    assert comparison["dimension"] == "project"
    assert comparison["totals"]["improvements"] == 1
    assert comparison["totals"]["regressions"] == 0
    assert len(comparison["cell_changes"]) == 1
    change = comparison["cell_changes"][0]
    assert change["project"] == "script-prov"
    assert change["before_status"] == "fail"
    assert change["after_status"] == "pass"

    # Real checkout on disk was never mutated (still at commit 2).
    head_after = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(prov_repo), check=True, capture_output=True, text=True).stdout.strip()
    assert head_after == c2
    assert (prov_repo / "verdict.txt").read_text().strip() == "accept"


def test_finalize_vector_without_expected_output_is_scored_by_final_inputs():
    # 1.2.0 finalize vectors carry no expected output.
    step = vectors.Step("vector-valid-0-finalize", "valid", {"task": "finalize", "psbt": ""},
                        Role.FINALIZE, 0, 0)
    fake = SimpleNamespace(_write=lambda *args: None)
    finalized = base64.b64encode(_psbt(input_extra=[(b"\x08", b"\x01\x40" + b"\x00" * 64)])).decode()
    cell = vectors.VectorDispatcher._eval_unexpected_finalize(fake, step, "p", "r", {"psbt": finalized})
    assert cell["status"] == "pass"
    unfinalized = base64.b64encode(_psbt()).decode()
    cell = vectors.VectorDispatcher._eval_unexpected_finalize(fake, step, "p", "r", {"psbt": unfinalized})
    assert cell["status"] == "fail" and "not finalized" in cell["reason"]


def test_role_verdicts_count_a_scored_role_the_manifest_does_not_claim():
    # SeedSigner claims resolve but plays sign vectors through it.
    entry = SimpleNamespace(manifest=SimpleNamespace(id="seedsigner", roles=(Role.RESOLVE,)))
    counts = {"pass": 44, "differs": 7, "fail": 4, "error": 0, "unsupported": 2}
    report = {"summary": {"by_project_role": {"seedsigner": {"sign": counts}}}}
    assert vectors.role_verdicts(report, entry) == {"resolve": "untested", "sign": "fails"}
