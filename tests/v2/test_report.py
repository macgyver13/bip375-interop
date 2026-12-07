import json

import pytest

from sp_interop.core.errors import ConfigurationError
from sp_interop.report import SCHEMA, build_report, write_report

CASE = {
    "id": "c-0123456789", "seed": 7, "spec": {}, "status": "finding",
    "hops": [
        {"n": 1, "role": "create", "operation": "sp-create", "provider": "btclib", "status": "ok",
         "artifact": "01-create-btclib.psbt", "invariants": {"ok": True, "failures": []},
         "votes": [{"judge": "spdk", "verdict": "accept", "reason": ""},
                   {"judge": "bip375-reference", "verdict": "reject", "reason": "missing <script>"}]},
        {"n": 2, "role": "sign", "operation": "sp-sign", "provider": "coldcard", "status": "ok",
         "artifact": "02-sign-coldcard.psbt", "invariants": {"ok": False, "failures": ["bad sig"]},
         "votes": []},
    ],
    "final": {"script": {"verdict": "valid", "reason": ""},
              "receivers": [{"provider": "spdk", "found": 1, "expected": 1, "verdict": "found", "reason": ""}],
              "mempool": None, "mined": None, "spend": None},
    "findings": [
        {"class": "judge-split", "provider": "btclib", "role": "create", "hop": 1,
         "reason": "missing <script>", "rule": None},
        {"class": "invariant-violation", "provider": "coldcard", "role": "sign", "hop": 2,
         "reason": "bad sig", "rule": "known-bad-sig"},
    ],
}


def _report(cases=(CASE,)):
    return build_report(
        run_id="20261020T000000Z-abc", mode="case", started="2026-10-20T00:00:00Z",
        finished="2026-10-20T00:01:00Z", backend="offline", profile=None,
        checkouts={"spdk": {"revision": "abc", "dirty": False}},
        providers={"spdk": {"installed": True, "implementation": {}, "capabilities": {}, "kit": True}},
        cases=list(cases), gaps=[{"provider": "jade", "reason": "not installed", "roles": ["sign"]}],
        exit_code=1,
    )


def test_summary_counts():
    clean = {**CASE, "id": "c-1", "status": "clean", "findings": []}
    assert _report([CASE, clean])["summary"] == {
        "cases": 2, "clean": 1, "known": 1, "unmatched": 1, "errors": 0, "not_run": [],
    }


def test_write_report(tmp_path):
    json_path, html_path = write_report(tmp_path / "run", _report())
    data = json.loads(json_path.read_text())
    assert data["schema"] == SCHEMA
    assert data["cases"][0]["hops"][0]["votes"][1]["verdict"] == "reject"
    html = html_path.read_text()
    assert html.startswith("<!doctype html>")
    assert "#1B1B1B" in html and "<script" not in html and "http" not in html
    assert "missing &lt;script&gt;" in html
    assert "unmatched" in html and "known-bad-sig" in html


def test_bad_case_status_is_rejected():
    with pytest.raises(ConfigurationError):
        _report([{**CASE, "status": "great"}])


from sp_interop.findings import Rule  # noqa: E402
from sp_interop.report import build_overview, case_label, render_html  # noqa: E402
from sp_interop.vectors import workflow_steps  # noqa: E402

RULES = (
    Rule(id="known-a", cls="judge-split", status="known", title="Known A", detail="A detail"),
    Rule(id="known-b", cls="provider-error", status="upstream-reported"),
)


def _hop(n, role, provider):
    return {"n": n, "role": role, "provider": provider, "status": "ok", "invariants": {"ok": True},
            "votes": []}


def _case(case_id, status, hops, findings, final=None, backend="regtest"):
    return {"id": case_id, "seed": 1, "spec": {}, "status": status, "hops": hops,
            "final": final, "findings": findings, "backend": backend}


def _finding(cls, provider, role, reason, rule=None):
    return {"class": cls, "provider": provider, "role": role, "hop": 1, "reason": reason,
            "rule": rule}


def _overview_report():
    final = {"script": {"verdict": "valid", "reason": ""},
             "receivers": [{"provider": "spdk", "found": 1, "expected": 1},
                           {"provider": "x", "found": 0, "expected": 0}],
             "mempool": True, "mined": True, "spend": {"verdict": "spent"}}
    cases = [
        _case("pairwise-1", "finding",
              [_hop(1, "create", "btclib"), _hop(2, "finalize", "coldcard"),
               _hop(3, "extract", "spdk")],
              [_finding("judge-split", "coldcard", "finalize",
                        "pairwise-1: known reason", "known-a")], final),
        _case("pairwise-2", "finding",
              [_hop(1, "create", "btclib"), _hop(2, "sign", "coldcard")],
              [_finding("judge-split", "coldcard", "sign",
                        "pairwise-2: judge-x rejects: input 0 bad")]),
        _case("pairwise-3", "finding",
              [_hop(1, "create", "btclib"), _hop(2, "sign", "coldcard")],
              [_finding("judge-split", "coldcard", "sign",
                        "pairwise-3: judge-x rejects: input 4 bad")]),
        _case("pairwise-4", "error", [_hop(1, "create", "btclib")],
              [_finding("provider-error", "btclib", "create", "pairwise-4: boom", "known-b")],
              {"script": {"verdict": "skipped", "reason": "case stopped"}, "receivers": [],
               "mempool": None, "mined": None, "spend": None}, backend="offline"),
        _case("pairwise-5", "clean", [_hop(1, "create", "btclib")], []),
        _case("pairwise-6", "finding",
              [_hop(1, "create", "btclib"), _hop(2, "finalize", "caravan")],
              [_finding("judge-split", "caravan", "finalize", "pairwise-6: known reason",
                        "known-a")]),
    ]
    return build_report(
        run_id="r", mode="gate", started="s", finished="f", backend="mixed", profile=None,
        checkouts={}, providers={}, cases=cases, exit_code=1, rules=RULES)


def test_overview_buckets_verdict_and_ground_truth():
    overview = _overview_report()["overview"]
    assert overview["verdict"] == "new"
    assert overview["cases"] == {"total": 6, "clean": 1, "known": 2, "stopped": 1, "new": 2}
    assert overview["ground_truth"] == {
        "script_valid": 1, "script_total": 1, "found": 1, "found_expected": 1, "stopped": 1,
        "spent": 1, "spend_attempted": 1, "mempool": 1, "mined": 1, "regtest_cases": 5,
    }


def test_vector_judge_causes_group_by_dissenter_and_vector_kind():
    def vector(n, kind, reason):
        case = _case(f"vector-{kind}-{n}", "finding", [_hop(1, "judge", None)],
                     [_finding("judge-split", "caravan", "judge", f"vector-{kind}-{n}: {reason}")])
        return {**case, "kind": kind}
    long_detail = "caravan accepts (caravan: PsbtV2 accepted the PSBT after a long explanation of why)"
    cases = [
        vector(1, "invalid", f"{long_detail}; bip375-reference, btclib, embit reject"),
        vector(2, "invalid", f"{long_detail}; bip375-reference, spdk reject"),
        vector(3, "valid", "caravan rejects (bad); bip375-reference accept"),
    ]
    causes = build_report(
        run_id="r", mode="vectors", started="s", finished="f", backend="offline", profile=None,
        checkouts={}, providers={}, cases=cases, exit_code=1, rules=RULES)["overview"]["causes"]
    assert [(c["title"], c["cases"]) for c in causes] == [
        ("caravan accepts invalid vectors", ["vector-invalid-1", "vector-invalid-2"]),
        ("caravan rejects valid vectors", ["vector-valid-3"]),
    ]
    assert causes[0]["detail"] == f"{long_detail}; bip375-reference, btclib, embit reject"


def test_overview_groups_causes_and_orders_new_first():
    causes = _overview_report()["overview"]["causes"]
    assert [c["status"] for c in causes] == ["new", "known", "upstream-reported"]
    new, known, stopped = causes
    assert new["key"] == "judge-split|judge-x|judge-x rejects: input N bad"
    assert new["title"] == "judge-x rejects coldcard sign output"
    assert new["detail"] == "judge-x rejects: input N bad"
    assert new["cases"] == ["pairwise-2", "pairwise-3"] and new["findings"] == 2
    assert new["rule"] is None and new["stops_cases"] is False
    assert known["rule"] == "known-a" and known["title"] == "Known A"
    assert known["detail"] == "A detail"
    assert known["cases"] == ["pairwise-1", "pairwise-6"]
    assert known["where"] == [{"provider": "coldcard", "role": "finalize", "count": 1},
                              {"provider": "caravan", "role": "finalize", "count": 1}]
    assert stopped["title"] == "known b" and stopped["stops_cases"] is True


def test_overview_grid_takes_the_worst_kind_per_cell():
    grid = _overview_report()["overview"]["grid"]
    assert grid["roles"] == ["create", "contribute", "resolve", "sign", "finalize", "extract", "spend"]
    rows = {row["provider"]: {c["role"]: c for c in row["cells"]} for row in grid["rows"]}
    assert list(rows) == ["btclib", "coldcard", "spdk", "caravan"]
    assert rows["btclib"]["create"] == {"role": "create", "kind": "stopped", "count": 1}
    assert rows["btclib"]["sign"]["kind"] == "none"
    assert rows["coldcard"]["sign"] == {"role": "sign", "kind": "new", "count": 2}
    assert rows["coldcard"]["finalize"] == {"role": "finalize", "kind": "known", "count": 1}
    assert rows["spdk"]["extract"] == {"role": "extract", "kind": "clean", "count": 0}


def test_overview_of_a_clean_run_is_explained_and_empty():
    clean = _case("c-1", "clean", [_hop(1, "create", "btclib")], [])
    overview = build_overview({"backend": "offline", "cases": [clean]}, RULES)
    assert overview["verdict"] == "explained"
    assert overview["cases"]["clean"] == 1 and overview["causes"] == []


def test_html_starts_with_the_overview_and_links_to_case_sections():
    html = render_html(_overview_report())
    overview = html.index("class='overview'")
    assert overview < html.index("<h2>Summary</h2>") < html.index("id='case-pairwise-1'")
    assert "href='#case-pairwise-2'" in html and "Verdict: new findings" in html
    assert "Random fuzz" not in html and "Project gate (pairwise)" in html


def test_case_label_from_spec():
    spec = {"participants": [{"name": "alice", "provider": "coldcard"}], "coordinator": "btclib",
            "resolver": "alice", "finalizer": "spdk", "extractor": "spdk",
            "inputs": [{}], "outputs": [{"type": "silent-payment"}], "spend": None}
    assert case_label({"id": "x", "spec": spec}) == (
        "btclib creates · coldcard resolves and signs · spdk finalizes and extracts "
        "· 1 input → 1 silent payment")
    spent = {**spec, "spend": {"provider": "coldcard", "outputs": []},
             "outputs": [{"type": "silent-payment"}, {"type": "p2wpkh"}],
             "inputs": [{}, {}]}
    assert case_label({"id": "x", "spec": spent}).endswith(
        "spdk finalizes and extracts · coldcard spends · 2 inputs → 1 silent payment, "
        "1 plain output")


def test_workflow_step_label_and_mode_labels():
    steps = workflow_steps({"workflows": [{"description": "Alpha: create it", "task": "create"}]})
    assert steps[0].id == "workflow1-step1"
    assert steps[0].label == "Workflow 1 step 1: Alpha: create it"
    assert _report()["mode_label"] == "Single case"
    assert _overview_report()["mode_label"] == "Project gate (pairwise)"
