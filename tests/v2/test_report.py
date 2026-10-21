import json

import pytest

from bip375_interop.errors import ConfigurationError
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
        cases=list(cases), gaps=[{"provider": "jade", "reason": "not installed", "would_add": "sign"}],
        exit_code=1,
    )


def test_summary_counts():
    clean = {**CASE, "id": "c-1", "status": "clean", "findings": []}
    assert _report([CASE, clean])["summary"] == {
        "cases": 2, "clean": 1, "known": 1, "unmatched": 1, "errors": 0,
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
