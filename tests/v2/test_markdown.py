"""Tests for Markdown assessment export (`sp_interop.markdown` and `vectors export`)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from sp_interop.core.errors import ConfigurationError
from sp_interop import cli, vectors
from sp_interop.impact import diff_matrices
from sp_interop.markdown import render_comparison_markdown, render_markdown
from sp_interop.report import VECTOR_MATRIX_SCHEMA, validate_vector_matrix

REPO = Path(__file__).resolve().parents[2]
_FORBIDDEN_GLYPHS = re.compile(r"[\u2013\u2014\U0001F300-\U0001FAFF\u2600-\u27BF]")


def _assert_clean_prose(text: str) -> None:
    assert not _FORBIDDEN_GLYPHS.search(text), f"forbidden glyph in markdown: {text!r}"
    assert " -- " not in text, f"double-dash separator in markdown: {text!r}"


def _cell(
    status: str,
    *,
    role: str = "judge",
    operation: str = "judge",
    reason: str | None = None,
    differences: list[str] | None = None,
    finding_rule: str | None = None,
) -> dict:
    return {
        "status": status,
        "role": role,
        "operation": operation,
        "reason": reason,
        "differences": list(differences or []),
        "artifact": None,
        "votes": [],
        "rule_ids": [],
        "finding_rule": finding_rule,
    }


def _sample_report(*, with_comparison: bool = False) -> dict:
    rows = [
        {
            "id": "valid:0",
            "key": "valid:single input spend",
            "section": "valid",
            "index": 0,
            "description": "single input spend",
            "task": "sign",
            "expected": "accept",
            "checks": None,
            "workflow": None,
            "psbt_sha256": "a" * 64,
            "rule_ids": ["GEN-SP-001"],
            "cells": {
                "bip375-reference": _cell("pass"),
                "btclib:judge": _cell("pass", role="judge", operation="judge"),
                "btclib:sign": _cell(
                    "differs",
                    role="sign",
                    operation="sp-sign",
                    reason="low-R | custom nonce",
                    differences=["input[0] 02aa value differs"],
                ),
            },
        },
        {
            "id": "invalid:0",
            "key": "invalid:bad dleq proof",
            "section": "invalid",
            "index": 0,
            "description": "bad dleq proof",
            "task": "fail_sign",
            "expected": "reject",
            "checks": None,
            "workflow": None,
            "psbt_sha256": "b" * 64,
            "rule_ids": [],
            "cells": {
                "bip375-reference": _cell("pass"),
                "btclib:judge": _cell(
                    "fail",
                    role="judge",
                    operation="judge",
                    reason="accepted invalid proof",
                    finding_rule="btclib-known-dleq",
                ),
                "btclib:sign": _cell("pass", role="sign", operation="sp-sign"),
            },
        },
    ]
    report = {
        "schema": VECTOR_MATRIX_SCHEMA,
        "run_id": "vectors-20261207T180000Z-abc123",
        "started": "2026-12-07T18:00:00Z",
        "finished": "2026-12-07T18:00:02Z",
        "source": {
            "kind": "target",
            "path": "/tmp/bip375_test_vectors.json",
            "target": "bips@2324@pr",
            "checkout": "bip375-reference",
            "commit": "abcdef1234567890abcdef1234567890abcdef12",
            "version": "1.3.0",
            "warnings": ["using synthetic test vectors"],
        },
        "spec": {
            "target": "bip375-reference@abcdef12",
            "commit": "abcdef1234567890abcdef1234567890abcdef12",
        },
        "projects": {
            "bip375-reference": {
                "id": "bip375-reference",
                "name": "BIP-375 reference",
                "kind": "reference",
                "installed": True,
                "roles": ["judge"],
                "features": [],
                "implementation": {"name": "bips", "version": "1.3.0", "source_revision": "abcdef12", "artifact_digest": None},
                "checkout": None,
            },
            "btclib": {
                "id": "btclib",
                "name": "btclib-wallet",
                "kind": "library",
                "installed": True,
                "roles": ["judge", "sign"],
                "features": [],
                "implementation": {"name": "btclib", "version": "0.1.0", "source_revision": "12345678", "artifact_digest": None},
                "checkout": None,
            },
        },
        "vectors": rows,
        "summary": {
            "total_vectors": 2,
            "by_section": {"valid": 1, "invalid": 1, "workflow": 0},
            "by_project": {
                "bip375-reference": {"pass": 2, "fail": 0, "differs": 0, "unsupported": 0, "error": 0},
                "btclib": {"pass": 2, "fail": 1, "differs": 1, "unsupported": 0, "error": 0},
            },
            "by_project_role": {
                "bip375-reference": {
                    "judge": {"pass": 2, "fail": 0, "differs": 0, "unsupported": 0, "error": 0},
                },
                "btclib": {
                    "judge": {"pass": 1, "fail": 1, "differs": 0, "unsupported": 0, "error": 0},
                    "sign": {"pass": 1, "fail": 0, "differs": 1, "unsupported": 0, "error": 0},
                },
            },
            "unmatched_findings": 0,
        },
        "coverage_gaps": [],
        "comparison": None,
        "exit_code": 0,
    }
    if with_comparison:
        baseline = json.loads(json.dumps(report))
        baseline["run_id"] = "vectors-20261207T170000Z-000000"
        baseline["source"]["target"] = "bips@master"
        baseline["source"]["commit"] = "0000000000000000000000000000000000000000"
        baseline["vectors"][0]["cells"]["btclib:sign"]["status"] = "pass"
        baseline["vectors"][0]["psbt_sha256"] = "c" * 64
        baseline["vectors"][1]["cells"]["btclib:judge"]["status"] = "fail"
        report["comparison"] = diff_matrices(baseline, report)
    validate_vector_matrix(report)
    return report


def test_render_markdown_summary_roles_findings_and_comparison():
    report = _sample_report(with_comparison=True)
    md = render_markdown(report)
    _assert_clean_prose(md)

    assert "# BIP-375 Vector Matrix Assessment" in md
    assert "`bips@2324@pr`" in md
    assert "`abcdef123456`" in md
    assert "using synthetic test vectors" in md
    assert "| Project | Pass | Fail | Differs | Unsupported | Error |" in md
    assert "| bip375-reference | 2 | 0 | 0 | 0 | 0 |" in md
    assert "| btclib | 2 | 1 | 1 | 0 | 0 |" in md
    assert "### Role Breakdown" in md
    assert "| btclib | `judge` | 1 | 1 | 0 | 0 | 0 |" in md
    assert "| btclib | `sign` | 1 | 0 | 1 | 0 | 0 |" in md
    assert "## Non-Passing Findings" in md
    # Pipe characters in reasons must be escaped so GFM tables stay valid.
    assert r"low-R \| custom nonce" in md
    assert "[btclib-known-dleq] accepted invalid proof" in md
    assert "## Comparison" in md
    assert "### Regressions" in md
    assert "### Persisting Failures" in md

    standalone_diff = render_comparison_markdown(report["comparison"])
    _assert_clean_prose(standalone_diff)
    assert standalone_diff.startswith("# BIP-375 Vector Comparison\n")
    assert "## Comparison" not in standalone_diff


def test_render_markdown_single_vector_by_id_and_key():
    report = _sample_report()
    by_id = render_markdown(report, vector_id="valid:0")
    by_key = render_markdown(report, vector_id="valid:single input spend")
    assert by_id == by_key
    _assert_clean_prose(by_id)
    assert "# Vector `valid:0`" in by_id
    assert "`GEN-SP-001`" in by_id
    assert "### Differences (btclib:sign)" in by_id
    assert "input[0] 02aa value differs" in by_id

    with pytest.raises(ConfigurationError):
        render_markdown(report, vector_id="valid:999")


def test_vectors_export_cli(tmp_path: Path, capsys):
    report_path = tmp_path / "report.json"
    report_path.write_text(json.dumps(_sample_report()))

    assert cli.main(["vectors", "export", str(report_path), "--format", "markdown"]) == 0
    out = capsys.readouterr().out
    _assert_clean_prose(out)
    assert "# BIP-375 Vector Matrix Assessment" in out

    vec_out = tmp_path / "nested" / "valid_0.md"
    assert cli.main([
        "vectors", "export", str(report_path),
        "--format", "markdown",
        "--vector", "valid:0",
        "--out", str(vec_out),
    ]) == 0
    assert capsys.readouterr().out == ""
    content = vec_out.read_text()
    _assert_clean_prose(content)
    assert "# Vector `valid:0`" in content

    assert cli.main([
        "vectors", "export", str(report_path),
        "--format", "markdown",
        "--vector", "missing:0",
    ]) == 2
    assert "not found" in capsys.readouterr().err

    assert cli.main(["vectors", "export", str(report_path), "--format", "bip-vector"]) == 2
    assert "not implemented" in capsys.readouterr().err


def test_vectors_cli_markdown_and_compare_end_to_end(registry, tmp_path: Path, capsys):
    if not registry.get(vectors.REFERENCE).installed:
        pytest.skip("bip375-reference not installed")
    vec_path = vectors.default_path(registry)
    if not vec_path.is_file():
        pytest.skip(f"no vectors at {vec_path}")

    # First run writes a baseline report.json.
    assert cli.main([
        "--config", str(REPO / "interop.yaml"),
        "vectors",
        "--vectors", str(vec_path),
        "--provider", vectors.REFERENCE,
        "--section", "valid",
        "--task", "finalize",
        "--json",
    ]) == 0
    first_meta = json.loads(capsys.readouterr().out)
    baseline_report = Path(first_meta["report"])
    assert baseline_report.is_file()

    # Second run compares against that saved report and writes Markdown to --markdown-out.
    md_out = tmp_path / "assessment.md"
    assert cli.main([
        "--config", str(REPO / "interop.yaml"),
        "vectors",
        "--vectors", str(vec_path),
        "--provider", vectors.REFERENCE,
        "--section", "valid",
        "--task", "finalize",
        "--compare", str(baseline_report),
        "--markdown",
        "--markdown-out", str(md_out),
    ]) == 0
    stdout_md = capsys.readouterr().out
    _assert_clean_prose(stdout_md)
    assert md_out.read_text() == stdout_md
    assert "## Comparison" in stdout_md
    assert "All evaluated cells passed." in stdout_md
