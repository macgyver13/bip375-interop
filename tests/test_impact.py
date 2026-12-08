"""Tests for unified vector comparison (`diff_matrices`, `classify_change`, `vectors diff`)."""

from __future__ import annotations

import json
from pathlib import Path

from sp_interop import cli
from sp_interop.impact import (
    change_summary,
    classify_change,
    diff_matrices,
    diff_reports,
    is_target,
    notable,
    psbt_digests,
    render,
)
from sp_interop.report import (
    LEGACY_REPORT_SCHEMA as LEGACY_SCHEMA,
    VECTOR_MATRIX_SCHEMA,
    validate_vector_matrix,
)


def _cell(status: str, *, role: str = "judge", operation: str = "judge", reason: str | None = None) -> dict:
    return {
        "status": status,
        "role": role,
        "operation": operation,
        "reason": reason,
        "differences": [],
        "artifact": None,
        "votes": [],
        "rule_ids": [],
        "finding_rule": None,
    }


def _row(section: str, index: int, description: str, cells: dict, *, task: str | None = None, sha: str = "aa") -> dict:
    return {
        "id": f"{section}:{index}",
        "key": f"{section}:{description}",
        "section": section,
        "index": index,
        "description": description,
        "task": task,
        "expected": "accept" if section == "valid" else "reject",
        "checks": None,
        "workflow": None,
        "psbt_sha256": sha,
        "rule_ids": [],
        "cells": cells,
    }


def _matrix(
    run_id: str,
    rows: list[dict],
    *,
    source_target: str | None = "bips@before",
    source_commit: str | None = "111111111111",
    project_revs: dict[str, str] | None = None,
) -> dict:
    by_section = {"valid": 0, "invalid": 0, "workflow": 0}
    by_project: dict[str, dict[str, int]] = {}
    by_project_role: dict[str, dict[str, dict[str, int]]] = {}
    for row in rows:
        by_section[row["section"]] += 1
        for cell_key, cell in row["cells"].items():
            pid = cell_key.split(":", 1)[0]
            role = cell["role"]
            status = cell["status"]
            by_project.setdefault(pid, {"pass": 0, "fail": 0, "differs": 0, "unsupported": 0, "error": 0})[status] += 1
            by_project_role.setdefault(pid, {}).setdefault(
                role, {"pass": 0, "fail": 0, "differs": 0, "unsupported": 0, "error": 0}
            )[status] += 1
    projects = {}
    for pid in by_project:
        rev = (project_revs or {}).get(pid, "aaaaaaaaaaaa")
        projects[pid] = {
            "id": pid,
            "name": pid,
            "kind": "library",
            "installed": True,
            "roles": list(by_project_role[pid]),
            "features": [],
            "implementation": {"name": pid, "version": "1.0", "source_revision": rev, "artifact_digest": None},
            "checkout": None,
        }
    report = {
        "schema": VECTOR_MATRIX_SCHEMA,
        "run_id": run_id,
        "started": "2026-12-07T18:00:00Z",
        "finished": "2026-12-07T18:00:01Z",
        "source": {
            "kind": "target" if source_target else "file",
            "path": "/tmp/v.json",
            "target": source_target,
            "checkout": "bip375-reference" if source_target else None,
            "commit": source_commit,
            "version": "1.3.0",
            "warnings": [],
        },
        "spec": None,
        "projects": projects,
        "vectors": rows,
        "summary": {
            "total_vectors": len(rows),
            "by_section": by_section,
            "by_project": by_project,
            "by_project_role": by_project_role,
            "unmatched_findings": sum(c["fail"] + c["error"] for c in by_project.values()),
        },
        "coverage_gaps": [],
        "comparison": None,
        "exit_code": 0,
    }
    validate_vector_matrix(report)
    return report


def _legacy_judge_case(kind: str, description: str, votes: list[tuple[str, str, str]]) -> dict:
    return {
        "kind": kind,
        "description": description,
        "hops": [{"votes": [{"judge": j, "agreement": a, "reason": r} for j, a, r in votes]}],
    }


def _legacy_report(run_id: str, mode: str, cases: list[dict]) -> dict:
    return {
        "schema": LEGACY_SCHEMA,
        "run_id": run_id,
        "mode": mode,
        "started": "",
        "finished": "",
        "backend": "none",
        "profile": None,
        "checkouts": {},
        "providers": {},
        "coverage": {"gaps": []},
        "summary": {},
        "exit_code": 0,
        "cases": [dict(case, status="clean") for case in cases],
        "vectors": {"path": "/tmp/v.json", "judges": {"j": {}}, "roles": {}},
    }


def test_classify_change_covers_all_contract_transitions():
    assert classify_change("pass", "fail") == ("regression", True)
    assert classify_change("pass", "error") == ("regression", True)
    assert classify_change("pass", "differs") == ("regression", True)
    assert classify_change("differs", "fail") == ("regression", True)
    assert classify_change("unsupported", "fail") == ("regression", True)
    assert classify_change("fail", "error") == ("regression", True)
    assert classify_change("missing", "fail") == ("regression", True)
    assert classify_change("missing", "error") == ("regression", True)

    assert classify_change("fail", "pass") == ("improvement", True)
    assert classify_change("error", "pass") == ("improvement", True)
    assert classify_change("differs", "pass") == ("improvement", True)
    assert classify_change("error", "fail") == ("improvement", True)
    assert classify_change("fail", "unsupported") == ("improvement", True)

    assert classify_change("pass", "unsupported") == ("shift", True)
    assert classify_change("unsupported", "pass") == ("shift", True)
    assert classify_change("missing", "pass") == ("added", False)
    assert classify_change("missing", "unsupported") == ("added", False)
    assert classify_change("missing", "differs") == ("added", True)
    assert classify_change("pass", "missing") == ("removed", False)


def test_diff_matrices_pairs_by_stable_key_not_position():
    before = _matrix("run-a", [
        _row("valid", 0, "x", {"j": _cell("pass")}),
        _row("invalid", 0, "y", {"j": _cell("fail", reason="accepted")}),
    ], source_target="bips@v1", source_commit="111111111111")
    after = _matrix("run-b", [
        _row("invalid", 0, "new", {"j": _cell("fail", reason="accepted")}),  # inserted first
        _row("valid", 1, "x", {"j": _cell("fail", reason="rejected")}),
        _row("invalid", 2, "y", {"j": _cell("pass")}),
    ], source_target="bips@v2", source_commit="222222222222")

    comparison = diff_matrices(before, after)
    assert comparison["dimension"] == "vectors"
    assert comparison["before"]["run_id"] == "run-a"
    assert comparison["after"]["run_id"] == "run-b"

    by_desc = {c["description"]: c for c in comparison["cell_changes"]}
    assert (by_desc["x"]["before_status"], by_desc["x"]["after_status"], by_desc["x"]["classification"]) == (
        "pass", "fail", "regression"
    )
    assert (by_desc["y"]["before_status"], by_desc["y"]["after_status"], by_desc["y"]["classification"]) == (
        "fail", "pass", "improvement"
    )
    assert (by_desc["new"]["before_status"], by_desc["new"]["after_status"], by_desc["new"]["classification"]) == (
        "missing", "fail", "regression"
    )
    assert {d for d, c in by_desc.items() if notable(c)} == {"x", "y", "new"}
    assert comparison["totals"] == {
        "regressions": 2,
        "improvements": 1,
        "shifts": 0,
        "added": 1,
        "removed": 0,
        "persisting_failures": 0,
    }


def test_diff_matrices_covers_workflow_and_multi_role_cells():
    before = _matrix("a", [
        _row("workflow", 0, "W: sign", {"jade": _cell("pass", role="sign", operation="sp-sign", reason="ok")}),
        _row("valid", 0, "sign both", {
            "btclib:judge": _cell("pass", role="judge", operation="judge"),
            "btclib:sign": _cell("pass", role="sign", operation="sp-sign"),
        }),
    ])
    after = _matrix("b", [
        _row("workflow", 0, "W: sign", {"jade": _cell("fail", role="sign", operation="sp-sign", reason="r")}),
        _row("valid", 0, "sign both", {
            "btclib:judge": _cell("pass", role="judge", operation="judge"),
            "btclib:sign": _cell("differs", role="sign", operation="sp-sign", reason="refused"),
        }),
    ])
    changes = diff_reports(before, after)
    assert [(c["project"], c["role"], c["before_status"], c["after_status"], c["classification"]) for c in changes] == [
        ("btclib", "sign", "pass", "differs", "regression"),
        ("jade", "sign", "pass", "fail", "regression"),
    ]


def test_diff_matrices_lists_added_removed_persisting_and_regenerated():
    before = _matrix("a", [
        _row("valid", 0, "kept", {"j": _cell("pass")}, sha="sha-old"),
        _row("invalid", 0, "still wrong", {"j": _cell("fail", reason="accepted")}, sha="sha-same"),
        _row("valid", 1, "gone", {"j": _cell("pass")}, sha="sha-gone"),
    ])
    after = _matrix("b", [
        _row("valid", 0, "kept", {"j": _cell("pass")}, sha="sha-new"),
        _row("invalid", 0, "still wrong", {"j": _cell("fail", reason="accepted")}, sha="sha-same"),
        _row("invalid", 1, "new", {"j": _cell("pass")}, sha="sha-added"),
    ])
    summary = change_summary(before, after)
    assert summary["vectors_added"] == [{"key": "invalid:new", "section": "invalid", "description": "new"}]
    assert summary["vectors_removed"] == [{"key": "valid:gone", "section": "valid", "description": "gone"}]
    assert summary["persisting_failures"] == [{
        "vector_key": "invalid:still wrong",
        "section": "invalid",
        "description": "still wrong",
        "project": "j",
        "role": "judge",
        "status": "fail",
        "reason": "accepted",
    }]
    assert summary["psbt_changed_unchanged_status"] == [{
        "key": "valid:kept",
        "section": "valid",
        "description": "kept",
    }]


def test_dimension_inference_project_vs_vectors_vs_mixed():
    base = _matrix("a", [_row("valid", 0, "x", {"j": _cell("pass")})],
                   source_target="bips@v1", source_commit="1111", project_revs={"j": "aaaa"})
    proj = _matrix("b", [_row("valid", 0, "x", {"j": _cell("pass")})],
                   source_target="bips@v1", source_commit="1111", project_revs={"j": "bbbb"})
    mixed = _matrix("c", [_row("valid", 0, "x", {"j": _cell("pass")})],
                    source_target="bips@v2", source_commit="2222", project_revs={"j": "bbbb"})
    assert diff_matrices(base, proj)["dimension"] == "project"
    assert diff_matrices(base, mixed)["dimension"] == "mixed"


def test_render_collapses_errors():
    before = _matrix("a", [_row("valid", 0, "x", {"j": _cell("pass")})])
    after = _matrix("b", [_row("valid", 0, "x", {"j": _cell("error", reason="Traceback\nImportError: nope")})])
    text = render(before, after)
    assert "1 vectors errored: ImportError: nope" in text
    assert "Traceback" not in text


def test_psbt_digests_key_workflow_steps_by_kind():
    digests = psbt_digests({"workflows": [{"description": "W: sign", "psbt": "AA", "expected": {"psbt": "BB"}}]})
    assert list(digests) == ["workflow:W: sign"]


def test_vectors_diff_and_legacy_alias_cli(tmp_path: Path, capsys):
    before = tmp_path / "before.json"
    after = tmp_path / "after.json"
    before.write_text(json.dumps(_matrix("a", [_row("valid", 0, "x", {"j": _cell("pass")})])))
    after.write_text(json.dumps(_matrix("b", [_row("valid", 0, "x", {"j": _cell("fail", reason="no")})])))

    # Regression causes exit code 1 for both canonical `vectors diff` and legacy `vectors-diff`.
    assert cli.main(["vectors", "diff", str(before), str(after), "--json"]) == 1
    diff = json.loads(capsys.readouterr().out)
    assert diff["before"]["run_id"] == "a"
    assert diff["after"]["run_id"] == "b"
    assert diff["totals"]["regressions"] == 1
    assert [(c["before_status"], c["after_status"]) for c in diff["cell_changes"]] == [("pass", "fail")]

    md_out = tmp_path / "diff.md"
    assert cli.main(["vectors-diff", str(before), str(after), "--markdown", "--markdown-out", str(md_out)]) == 1
    stdout_md = capsys.readouterr().out
    assert "# BIP-375 Vector Comparison" in stdout_md
    assert md_out.read_text() == stdout_md

    # Legacy sp-interop.report/1 vector reports remain diffable, and non-vector reports exit 2.
    legacy_a = tmp_path / "legacy_a.json"
    legacy_b = tmp_path / "legacy_b.json"
    legacy_a.write_text(json.dumps(_legacy_report("la", "vectors", [_legacy_judge_case("valid", "x", [("j", "disagree", "bad")])])))
    legacy_b.write_text(json.dumps(_legacy_report("lb", "vectors", [_legacy_judge_case("valid", "x", [("j", "agree", "")])])))
    assert cli.main(["vectors", "diff", str(legacy_a), str(legacy_b), "--json"]) == 0
    legacy_diff = json.loads(capsys.readouterr().out)
    assert legacy_diff["totals"]["improvements"] == 1
    assert legacy_diff["totals"]["regressions"] == 0

    gate = tmp_path / "gate.json"
    gate.write_text(json.dumps(_legacy_report("g", "gate", [])))
    assert cli.main(["vectors", "diff", str(gate), str(after)]) == 2
    assert "not a vectors report" in capsys.readouterr().err


def test_is_target_accepts_checkout_names_and_revisions(tmp_path: Path):
    assert is_target("bip375-test-generator")
    assert is_target("generator@uvrulpmy")
    assert not is_target(None)
    assert not is_target(str(tmp_path / "vectors.json"))
