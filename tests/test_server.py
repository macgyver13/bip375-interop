"""Tests for the local HTTP + SSE backend (``sp_interop.server``)."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from sp_interop import __version__
from sp_interop.report import INTEROP_RUN_SCHEMA, VECTOR_MATRIX_SCHEMA, write_report, write_vector_matrix
from sp_interop.server import REPO_ROOT, ServerContext, create_server


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _make_git_repo(path: Path) -> tuple[str, str]:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test User")
    (path / "file.txt").write_text("first\n")
    _git(path, "add", "file.txt")
    _git(path, "commit", "-m", "initial commit")
    c1 = _git(path, "rev-parse", "HEAD")
    _git(path, "tag", "v1.0.0")
    (path / "file.txt").write_text("second\n")
    _git(path, "add", "file.txt")
    _git(path, "commit", "-m", "second commit")
    c2 = _git(path, "rev-parse", "HEAD")
    return c1, c2


def _sample_vector_matrix(
    run_id: str,
    started: str,
    statuses: dict[str, str],
    *,
    exit_code: int = 0,
) -> dict[str, Any]:
    vectors = [
        {
            "id": "valid:0",
            "key": "valid:simple valid vector",
            "section": "valid",
            "index": 0,
            "description": "simple valid vector",
            "task": "finalize",
            "expected": "accept",
            "checks": None,
            "workflow": None,
            "psbt_sha256": "a" * 64,
            "rule_ids": [],
            "cells": {
                "btclib": {
                    "status": statuses["valid:0"],
                    "role": "judge",
                    "operation": "judge",
                    "reason": f"btclib: {statuses['valid:0']}",
                    "differences": [],
                    "artifact": None,
                    "votes": [],
                    "rule_ids": [],
                    "finding_rule": None,
                },
            },
        },
        {
            "id": "invalid:0",
            "key": "invalid:bad ecdh share",
            "section": "invalid",
            "index": 0,
            "description": "bad ecdh share",
            "task": "fail_sign",
            "expected": "reject",
            "checks": None,
            "workflow": None,
            "psbt_sha256": "b" * 64,
            "rule_ids": [],
            "cells": {
                "btclib": {
                    "status": statuses["invalid:0"],
                    "role": "judge",
                    "operation": "judge",
                    "reason": f"btclib: {statuses['invalid:0']}",
                    "differences": [],
                    "artifact": None,
                    "votes": [],
                    "rule_ids": [],
                    "finding_rule": None,
                },
            },
        },
    ]
    counts = {s: 0 for s in ("pass", "fail", "differs", "unsupported", "error")}
    for st in statuses.values():
        counts[st] += 1
    return {
        "schema": VECTOR_MATRIX_SCHEMA,
        "run_id": run_id,
        "started": started,
        "finished": started,
        "source": {
            "kind": "target",
            "path": "/tmp/bip375_test_vectors.json",
            "target": f"bips@{run_id}",
            "checkout": "bip375-reference",
            "commit": "1234567890abcdef" * 2 + "12345678",
            "version": "1.3.0",
            "warnings": [],
        },
        "spec": {
            "target": "bips@main",
            "commit": "abcdef1234567890" * 2 + "abcdef12",
        },
        "projects": {
            "btclib": {
                "id": "btclib",
                "name": "btclib-wallet",
                "kind": "library",
                "installed": True,
                "roles": ["judge"],
                "features": [],
                "implementation": None,
                "checkout": None,
            },
        },
        "vectors": vectors,
        "summary": {
            "total_vectors": len(vectors),
            "by_section": {"valid": 1, "invalid": 1, "workflow": 0},
            "by_project": {"btclib": counts},
            "by_project_role": {"btclib": {"judge": counts}},
            "unmatched_findings": counts["fail"] + counts["error"],
        },
        "comparison": None,
        "coverage_gaps": [],
        "exit_code": exit_code,
    }


def _sample_interop_report(run_id: str, started: str) -> dict[str, Any]:
    return {
        "schema": INTEROP_RUN_SCHEMA,
        "run_id": run_id,
        "mode": "run",
        "mode_label": "Single case",
        "started": started,
        "finished": started,
        "backend": "offline",
        "profile": None,
        "projects": {},
        "checkouts": {},
        "providers": {},
        "cases": [
            {
                "id": "sample-case",
                "label": "btclib creates -> coldcard signs",
                "seed": 0,
                "backend": "offline",
                "status": "clean",
                "spec": {
                    "id": "sample-case",
                    "coordinator": "btclib",
                    "participants": [{"name": "alice", "provider": "coldcard", "seed": "alice"}],
                    "resolver": "alice",
                    "finalizer": "btclib",
                    "extractor": "btclib",
                    "receivers": ["btclib"],
                    "spend": None,
                    "inputs": [],
                    "outputs": [],
                    "judges": "all",
                },
                "hops": [],
                "ground_truth": {
                    "txid": None,
                    "script": {"verdict": "valid", "provider": "tx-verify", "reason": None, "inputs": []},
                    "receivers": [],
                    "spend": None,
                    "mempool": None,
                    "mined": None,
                },
                "final": {
                    "txid": None,
                    "script": {"verdict": "valid", "provider": "tx-verify", "reason": None, "inputs": []},
                    "receivers": [],
                    "spend": None,
                    "mempool": None,
                    "mined": None,
                },
                "findings": [],
                "shrunk": None,
            },
        ],
        "overview": {
            "verdict": "explained",
            "cases": {"total": 1, "clean": 1, "known": 0, "stopped": 0, "new": 0},
            "ground_truth": {
                "script_valid": 1,
                "script_total": 1,
                "found": 0,
                "found_expected": 0,
                "stopped": 0,
                "spent": 0,
                "spend_attempted": 0,
                "mempool": 0,
                "mined": 0,
                "regtest_cases": 0,
            },
            "causes": [],
            "grid": {"roles": ["create", "contribute", "resolve", "sign", "finalize", "extract", "spend"], "rows": []},
        },
        "coverage_gaps": [],
        "coverage": {"gaps": []},
        "fuzz": None,
        "replay_of": None,
        "summary": {"cases": 1, "clean": 1, "known": 0, "unmatched": 0, "errors": 0, "not_run": []},
        "exit_code": 0,
    }


def _http_json(url: str, *, method: str = "GET", body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def _read_sse_events(url: str, timeout: float = 10.0) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    with urlopen(url, timeout=timeout) as resp:
        assert "text/event-stream" in (resp.headers.get("Content-Type") or "")
        event_name = "message"
        data_lines: list[str] = []
        for raw in resp:
            line = raw.decode("utf-8").rstrip("\r\n")
            if line.startswith(":"):
                continue
            if line == "":
                if data_lines:
                    payload = json.loads("\n".join(data_lines))
                    events.append((event_name, payload))
                    if event_name == "job_done":
                        break
                event_name = "message"
                data_lines = []
                continue
            if line.startswith("event:"):
                event_name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].strip())
    return events


@pytest.fixture
def live_server(tmp_path: Path):
    fake_bips = tmp_path / "bips"
    c1, c2 = _make_git_repo(fake_bips)
    artifact_root = tmp_path / "artifacts"
    runs_dir = artifact_root / "runs"
    runs_dir.mkdir(parents=True)

    before_report = _sample_vector_matrix(
        "vectors-20261207T100000Z-before",
        "2026-12-07T10:00:00Z",
        {"valid:0": "pass", "invalid:0": "fail"},
        exit_code=1,
    )
    after_report = _sample_vector_matrix(
        "vectors-20261207T110000Z-after",
        "2026-12-07T11:00:00Z",
        {"valid:0": "fail", "invalid:0": "pass"},
        exit_code=1,
    )
    interop_report = _sample_interop_report(
        "20261207T120000Z-interop",
        "2026-12-07T12:00:00Z",
    )

    write_vector_matrix(runs_dir / before_report["run_id"], before_report)
    write_vector_matrix(runs_dir / after_report["run_id"], after_report)
    write_report(runs_dir / interop_report["run_id"], interop_report)

    config_path = tmp_path / "interop.yaml"
    config_path.write_text(
        f"artifact_root: {artifact_root}\n"
        f"allow_dirty: false\n"
        f"checkouts:\n"
        f"  bip375-reference:\n"
        f"    path: {fake_bips}\n"
        f"    revision: null\n"
    )

    ctx = ServerContext(
        repo_root=REPO_ROOT,
        config_path=config_path,
        python_executable=sys.executable,
    )
    server = create_server(port=0, context=ctx)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield {
            "base_url": f"http://127.0.0.1:{port}",
            "ctx": ctx,
            "commits": (c1, c2),
            "fake_bips": fake_bips,
            "before_id": before_report["run_id"],
            "after_id": after_report["run_id"],
            "interop_id": interop_report["run_id"],
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_health_and_static_assets(live_server):
    base = live_server["base_url"]
    status, data = _http_json(f"{base}/api/health")
    assert status == 200
    assert data["ok"] is True
    assert data["version"] == __version__
    assert data["repo"] == str(REPO_ROOT)

    for path, mime_part, snippet in (
        ("/", "text/html", "BIP-375 Interop"),
        ("/app.css", "text/css", "--accent"),
        ("/app.js", "javascript", "EventSource"),
    ):
        with urlopen(f"{base}{path}", timeout=5) as resp:
            assert resp.status == 200
            assert mime_part in (resp.headers.get("Content-Type") or "")
            body = resp.read().decode("utf-8")
            assert snippet in body

    status, err = _http_json(f"{base}/does-not-exist.txt")
    assert status == 404
    assert "error" in err


def test_projects_and_revisions(live_server):
    base = live_server["base_url"]
    status, data = _http_json(f"{base}/api/projects")
    assert status == 200
    assert data["schema"] == "sp-interop.projects/1"
    assert data["action"] == "status"
    assert "bip375-reference" in data["projects"]
    ref = data["projects"]["bip375-reference"]
    assert ref["checkout"]["head_revision"] == live_server["commits"][1]

    status, rev_data = _http_json(f"{base}/api/projects/bips/revisions?limit=5")
    assert status == 200
    assert rev_data["schema"] == "sp-interop.projects/1"
    assert rev_data["action"] == "revisions"
    refs = {r["ref"] for r in rev_data["revisions"]}
    assert "main" in refs
    assert "v1.0.0" in refs

    status, bad_rev = _http_json(f"{base}/api/projects/nonexistent-project/revisions")
    assert status == 400
    assert "error" in bad_rev


def test_projects_remote_provenance_is_opt_in(live_server, monkeypatch):
    """GET /api/projects adds provenance only with remote=1 (no network in this test)."""
    calls: list[str | None] = []

    def fake_provenance_block(checkout, checkout_info):
        calls.append(checkout_info.get("head_revision") if checkout_info else None)
        return {"local": {"ref": "main", "revision": "f" * 40}, "branch": None, "pr": None}

    monkeypatch.setattr("sp_interop.projects.provenance_block", fake_provenance_block)
    base = live_server["base_url"]

    status, data = _http_json(f"{base}/api/projects")
    assert status == 200
    assert data["projects"]["bip375-reference"]["provenance"] is None
    assert calls == []

    status, data = _http_json(f"{base}/api/projects?remote=1")
    assert status == 200
    prov = data["projects"]["bip375-reference"]["provenance"]
    assert prov == {"local": {"ref": "main", "revision": "f" * 40}, "branch": None, "pr": None}
    assert live_server["commits"][1] in calls


def test_runs_list_detail_and_markdown(live_server):
    base = live_server["base_url"]
    status, data = _http_json(f"{base}/api/runs")
    assert status == 200
    runs = data["runs"]
    assert [r["run_id"] for r in runs] == [
        live_server["interop_id"],
        live_server["after_id"],
        live_server["before_id"],
    ]
    by_id = {r["run_id"]: r for r in runs}
    assert by_id[live_server["after_id"]]["kind"] == "vectors"
    assert by_id[live_server["after_id"]]["schema"] == VECTOR_MATRIX_SCHEMA
    assert by_id[live_server["interop_id"]]["kind"] == "interop"
    assert by_id[live_server["interop_id"]]["schema"] == INTEROP_RUN_SCHEMA

    status, detail = _http_json(f"{base}/api/runs/{live_server['after_id']}")
    assert status == 200
    assert detail["run_id"] == live_server["after_id"]
    assert len(detail["vectors"]) == 2

    with urlopen(f"{base}/api/runs/{live_server['after_id']}/markdown", timeout=5) as resp:
        assert resp.status == 200
        assert "text/markdown" in (resp.headers.get("Content-Type") or "")
        md = resp.read().decode("utf-8")
        assert "# BIP-375 Vector Matrix Assessment" in md
        assert live_server["after_id"] in md

    with urlopen(f"{base}/api/runs/{live_server['after_id']}/markdown?vector=valid:0", timeout=5) as resp:
        assert resp.status == 200
        md_one = resp.read().decode("utf-8")
        assert "# Vector `valid:0`" in md_one

    # Non-vector report rejects markdown export cleanly
    status, md_err = _http_json(f"{base}/api/runs/{live_server['interop_id']}/markdown")
    assert status == 400
    assert "error" in md_err

    # Missing run -> 404
    status, not_found = _http_json(f"{base}/api/runs/does-not-exist")
    assert status == 404
    assert "error" in not_found


def test_vectors_diff_endpoint(live_server):
    base = live_server["base_url"]
    status, data = _http_json(
        f"{base}/api/vectors/diff",
        method="POST",
        body={
            "before_run_id": live_server["before_id"],
            "after_run_id": live_server["after_id"],
        },
    )
    assert status == 200
    assert data["before_run_id"] == live_server["before_id"]
    assert data["after_run_id"] == live_server["after_id"]
    totals = data["comparison"]["totals"]
    assert totals["regressions"] == 1
    assert totals["improvements"] == 1
    assert "# BIP-375 Vector Comparison" in data["markdown"]


def test_interop_cases_endpoint(live_server):
    base = live_server["base_url"]
    status, data = _http_json(f"{base}/api/interop/cases")
    assert status == 200
    cases = data["cases"]
    assert len(cases) > 0
    ids = {c["id"] for c in cases}
    assert "m1-btclib-coldcard-spdk" in ids
    assert any(c["pinned"] for c in cases)
    sample = next(c for c in cases if c["id"] == "m1-btclib-coldcard-spdk")
    assert sample["coordinator"] == "btclib"
    assert sample["finalizer"] == "spdk"
    assert sample["extractor"] == "spdk"
    assert "spdk" in sample["receivers"]
    assert len(sample["participants"]) == 1


def test_single_job_lock_sse_stream_and_cancel(live_server):
    base = live_server["base_url"]
    ctx: ServerContext = live_server["ctx"]

    # 1. Start a real Python subprocess emitting NDJSON progress events on stderr + JSON on stdout
    script = (
        "import json, sys, time\n"
        "print(json.dumps({'event': 'run_start', 'ts': '2026-12-07T12:00:00Z', 'workflow': 'vectors', 'total': 1}), file=sys.stderr, flush=True)\n"
        "time.sleep(0.35)\n"
        "print(json.dumps({'event': 'cell_done', 'ts': '2026-12-07T12:00:01Z', 'vector_id': 'valid:0', 'project': 'btclib', 'role': 'judge', 'status': 'pass'}), file=sys.stderr, flush=True)\n"
        "print(json.dumps({'event': 'run_done', 'ts': '2026-12-07T12:00:02Z', 'run_id': 'vectors-demo-01', 'exit_code': 0}), file=sys.stderr, flush=True)\n"
        "print(json.dumps({'run_id': 'vectors-demo-01', 'exit_code': 0}), flush=True)\n"
    )
    job = ctx.jobs.start_job(
        "vectors",
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        env=ctx.cli_env(),
    )

    # 2. Attempting to start another job via HTTP while active MUST return 409 Conflict
    status, conflict = _http_json(
        f"{base}/api/vectors/run",
        method="POST",
        body={},
    )
    assert status == 409
    assert "already running" in conflict["error"]
    assert conflict["active_job"]["job_id"] == job.job_id

    # 3. Stream SSE events until job_done
    events = _read_sse_events(f"{base}/api/jobs/{job.job_id}/events")
    event_names = [name for name, _ in events]
    assert "progress" in event_names
    assert event_names[-1] == "job_done"
    progress_kinds = [p["event"] for n, p in events if n == "progress"]
    assert progress_kinds == ["run_start", "cell_done", "run_done"]
    done = events[-1][1]
    assert done["exit_code"] == 0
    assert done["report_run_id"] == "vectors-demo-01"
    assert done["result"] == {"run_id": "vectors-demo-01", "exit_code": 0}

    # 4. GET /api/jobs/current reflects completed job
    status, cur = _http_json(f"{base}/api/jobs/current")
    assert status == 200
    assert cur["job"]["job_id"] == job.job_id
    assert cur["job"]["status"] == "completed"

    # 5. Start a long job and cancel it via POST /api/jobs/<id>/cancel
    sleep_script = (
        "import json, sys, time\n"
        "print(json.dumps({'event': 'run_start', 'ts': '2026-12-07T12:00:00Z'}), file=sys.stderr, flush=True)\n"
        "time.sleep(30)\n"
    )
    long_job = ctx.jobs.start_job(
        "build",
        [sys.executable, "-c", sleep_script],
        cwd=REPO_ROOT,
        env=ctx.cli_env(),
    )
    time.sleep(0.15)
    status, cancelled = _http_json(f"{base}/api/jobs/{long_job.job_id}/cancel", method="POST", body={})
    assert status == 200
    assert cancelled["cancelled"] is True

    cancel_events = _read_sse_events(f"{base}/api/jobs/{long_job.job_id}/events")
    assert cancel_events[-1][0] == "job_done"
    assert cancel_events[-1][1]["cancelled"] is True
    assert cancel_events[-1][1]["status"] == "cancelled"


def test_switch_endpoint_runs_cli_on_isolated_repo(live_server):
    base = live_server["base_url"]
    c1, c2 = live_server["commits"]
    status, res = _http_json(
        f"{base}/api/projects/bips/switch",
        method="POST",
        body={"rev": "v1.0.0", "build": False},
    )
    assert status == 200
    assert res["schema"] == "sp-interop.projects/1"
    assert res["action"] == "switch"
    assert _git(live_server["fake_bips"], "rev-parse", "HEAD") == c1

    # Switch back to main
    status, res2 = _http_json(
        f"{base}/api/projects/bips/switch",
        method="POST",
        body={"rev": "main", "build": False},
    )
    assert status == 200
    assert _git(live_server["fake_bips"], "rev-parse", "HEAD") == c2


def test_path_traversal_and_input_validation(live_server):
    base = live_server["base_url"]

    # Path traversal in static route or run_id must be rejected
    status, err = _http_json(f"{base}/..%2F..%2Fpyproject.toml")
    assert status in (400, 403, 404)
    assert "error" in err

    status, err = _http_json(f"{base}/api/runs/..%2Fsecret")
    assert status in (400, 404)
    assert "error" in err

    # Missing required fields on POST endpoints return 400
    status, err = _http_json(f"{base}/api/interop/gate", method="POST", body={})
    assert status == 400
    assert "project" in err["error"]

    status, err = _http_json(f"{base}/api/interop/run", method="POST", body={})
    assert status == 400
    assert "error" in err

    status, err = _http_json(f"{base}/api/interop/promote", method="POST", body={})
    assert status == 400
    assert "case_id" in err["error"]


def test_vectors_run_endpoint_invokes_cli_and_streams_job_done(live_server):
    base = live_server["base_url"]
    status, job = _http_json(
        f"{base}/api/vectors/run",
        method="POST",
        body={"vectors": "/nonexistent/bip375_test_vectors.json"},
    )
    assert status == 202
    assert job["kind"] == "vectors"
    assert "job_id" in job

    events = _read_sse_events(f"{base}/api/jobs/{job['job_id']}/events")
    assert events[-1][0] == "job_done"
    done = events[-1][1]
    assert done["exit_code"] == 2
    assert done["status"] == "failed"
    assert done["stderr"]


def test_desktop_icon_renderer():
    import importlib.util

    builder_path = REPO_ROOT / "desktop" / "build_app.py"
    spec = importlib.util.spec_from_file_location("test_desktop_build", builder_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    png_bytes = mod._render_icon_png(32)
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(png_bytes) > 100


def _minimal_psbt_v2() -> bytes:
    from sp_interop.core.psbt_maps import PsbtEntry, PsbtMap, PsbtV2

    return PsbtV2(
        globals=PsbtMap((
            PsbtEntry(b"\x02", (2).to_bytes(4, "little")),
            PsbtEntry(b"\x04", b"\x01"),
            PsbtEntry(b"\x05", b"\x01"),
            PsbtEntry(b"\xfb", (2).to_bytes(4, "little")),
        )),
        inputs=(PsbtMap((
            PsbtEntry(b"\x0e", b"\x11" * 32),
            PsbtEntry(b"\x0f", (0).to_bytes(4, "little")),
        )),),
        outputs=(PsbtMap((
            PsbtEntry(b"\x03", (1000).to_bytes(8, "little")),
            PsbtEntry(b"\x04", b"\x51\x20" + b"\x22" * 32),
        )),),
    ).serialize()


def test_psbt_inspection_and_export_finding_endpoints(live_server):
    import base64
    from urllib.parse import quote

    base = live_server["base_url"]
    ctx: ServerContext = live_server["ctx"]
    psbt_bytes = _minimal_psbt_v2()
    psbt_b64 = base64.b64encode(psbt_bytes).decode()

    # 1. Interop binary .psbt and .tx artifacts
    interop_id = live_server["interop_id"]
    interop_report_path = ctx.artifact_root() / "runs" / interop_id / "report.json"
    interop_report = json.loads(interop_report_path.read_text())
    case_id = interop_report["cases"][0]["id"]
    case_dir = ctx.artifact_root() / "runs" / interop_id / case_id
    case_dir.mkdir(parents=True, exist_ok=True)
    (case_dir / "01-create-btclib.psbt").write_bytes(psbt_bytes)
    (case_dir / "final.tx").write_text("02000000000000000000\n")

    status, psbt_res = _http_json(
        f"{base}/api/runs/{interop_id}/psbt?case={case_id}&artifact=01-create-btclib.psbt"
    )
    assert status == 200
    assert psbt_res["kind"] == "psbt"
    assert psbt_res["parsed"] is True
    assert psbt_res["base64"] == psbt_b64
    assert any(e["field"] == "psbt_version" for e in psbt_res["globals"])
    assert len(psbt_res["inputs"]) == 1
    assert len(psbt_res["outputs"]) == 1

    status, tx_res = _http_json(
        f"{base}/api/runs/{interop_id}/psbt?case={case_id}&artifact=final.tx"
    )
    assert status == 200
    assert tx_res["kind"] == "tx"
    assert tx_res["hex"] == "02000000000000000000"

    # 2. Vector base64 artifact and vector_id input PSBT lookup
    after_id = live_server["after_id"]
    vec_run_dir = ctx.artifact_root() / "runs" / after_id
    art_path = vec_run_dir / "artifacts" / "valid-0" / "sign-spdk.psbt"
    art_path.parent.mkdir(parents=True, exist_ok=True)
    art_path.write_text(psbt_b64 + "\n")

    status, vec_art = _http_json(
        f"{base}/api/runs/{after_id}/psbt?path={quote(str(art_path))}"
    )
    assert status == 200
    assert vec_art["parsed"] is True
    assert vec_art["base64"] == psbt_b64

    vec_file = ctx.artifact_root() / "sample_vectors.json"
    vec_file.write_text(json.dumps({
        "valid": [{"description": "sample", "psbt": psbt_b64}],
        "invalid": [],
    }))
    report_path = vec_run_dir / "report.json"
    vec_report = json.loads(report_path.read_text())
    vec_report["source"]["path"] = str(vec_file)
    report_path.write_text(json.dumps(vec_report))

    status, vec_in = _http_json(f"{base}/api/runs/{after_id}/psbt?vector_id=valid:0")
    assert status == 200
    assert vec_in["parsed"] is True
    assert vec_in["source"] == "vector:valid:0"
    assert vec_in["base64"] == psbt_b64

    # 3. Path traversal rejection
    status, trav = _http_json(
        f"{base}/api/runs/{after_id}/psbt?path={quote('../../pyproject.toml')}"
    )
    assert status == 400
    assert "escapes" in trav["error"]

    # 4. POST /api/interop/export-finding
    status, bad_fmt = _http_json(
        f"{base}/api/interop/export-finding",
        method="POST",
        body={"run_id": interop_id, "case_id": case_id, "format": "silentwitness"},
    )
    assert status == 400
    assert "unsupported export format" in bad_fmt["error"]

    # Clean case -> CLI refuses because there is no finding
    status, clean_err = _http_json(
        f"{base}/api/interop/export-finding",
        method="POST",
        body={"run_id": interop_id, "case_id": case_id, "format": "bip-vector"},
    )
    assert status == 400
    assert "no finding" in clean_err["error"]

    # Add a finding on hop 1 so export-finding succeeds via canonical CLI
    interop_report["cases"][0]["status"] = "finding"
    interop_report["cases"][0]["hops"] = [{
        "n": 1,
        "kind": "create",
        "role": "create",
        "operation": "sp-create",
        "provider": "btclib",
        "stage": "create",
        "status": "ok",
        "artifact": "01-create-btclib.psbt",
        "votes": [
            {"judge": "bip375-reference", "verdict": "reject", "reason": "bad", "rule_ids": ["GEN-1"]},
            {"judge": "embit", "verdict": "accept", "reason": "ok", "rule_ids": []},
        ],
    }]
    interop_report["cases"][0]["findings"] = [{
        "class": "judge-split",
        "provider": "btclib",
        "role": "create",
        "hop": 1,
        "reason": "bip375-reference rejects: bad; accepted by embit",
        "rule": None,
    }]
    interop_report_path.write_text(json.dumps(interop_report))

    status, exported = _http_json(
        f"{base}/api/interop/export-finding",
        method="POST",
        body={"run_id": interop_id, "case_id": case_id, "format": "bip-vector"},
    )
    assert status == 200
    assert exported["format"] == "bip-vector"
    assert exported["case_id"] == case_id
    assert exported["entry"]["psbt"] == psbt_b64
    assert "judge-split" in exported["entry"]["description"]


def test_server_project_check_defaults_dirty_and_extracts_run_id(live_server, tmp_path, monkeypatch):
    """POST /api/projects/<id>/check enables --allow-dirty + --progress-json and populates report_run_id."""
    base = live_server["base_url"]
    ctx = live_server["ctx"]

    fake_cli = tmp_path / "fake_check_cli.py"
    fake_cli.write_text(
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "assert '--allow-dirty' in args, args\n"
        "assert '--progress-json' in args, args\n"
        "assert 'projects' in args and 'check' in args and 'coldcard' in args, args\n"
        "sys.stderr.write(json.dumps({'event': 'run_start', 'run_id': 'vectors-check-1'}) + '\\n')\n"
        "sys.stderr.flush()\n"
        "payload = {\n"
        "  'schema': 'sp-interop.projects/1',\n"
        "  'action': 'check',\n"
        "  'project': 'coldcard',\n"
        "  'ok': False,\n"
        "  'vectors': {\n"
        "    'run_id': 'vectors-check-1',\n"
        "    'report': '/tmp/report.json',\n"
        "    'summary': {'by_project': {'coldcard': {'pass': 10, 'fail': 1, 'differs': 0, 'unsupported': 0, 'error': 0}}},\n"
        "    'findings': [{'id': 'invalid:33', 'status': 'fail', 'task': 'fail_sign', 'role': 'sign', 'reason': 'signed'}],\n"
        "  },\n"
        "}\n"
        "sys.stdout.write(json.dumps(payload))\n"
        "sys.exit(1)\n"
    )

    real_cli_argv = ctx.cli_argv

    def fake_cli_argv(subargs, *, allow_dirty=False):
        argv = real_cli_argv(subargs, allow_dirty=allow_dirty)
        # Replace "-m sp_interop.cli" with our fake script while preserving all CLI flags.
        return [sys.executable, str(fake_cli), *argv[3:]]

    monkeypatch.setattr(ctx, "cli_argv", fake_cli_argv)

    status, job = _http_json(f"{base}/api/projects/coldcard/check", method="POST", body={})
    assert status == 202
    job_id = job["job_id"]

    events = _read_sse_events(f"{base}/api/jobs/{job_id}/events")
    done_events = [data for ev, data in events if ev == "job_done"]
    assert len(done_events) == 1
    done = done_events[0]
    assert done["exit_code"] == 1
    assert done["status"] == "completed"
    assert done["report_run_id"] == "vectors-check-1"
    assert done["result"]["vectors"]["findings"][0]["id"] == "invalid:33"




def test_server_project_internal_test_runs_cli_job_without_run_id(live_server, tmp_path, monkeypatch):
    """POST /api/projects/<id>/internal-test starts `projects internal-test` as a job, not a vector run."""
    base = live_server["base_url"]
    ctx = live_server["ctx"]
    runs_before = sorted(p.name for p in (ctx.artifact_root() / "runs").iterdir())

    fake_cli = tmp_path / "fake_internal_test_cli.py"
    fake_cli.write_text(
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "assert args[-5:] == ['projects', 'internal-test', 'coldcard', '--json', '--progress-json'], args\n"
        "assert '--allow-dirty' in args, args\n"
        "sys.stderr.write(json.dumps({'event': 'build_log', 'project': 'coldcard', 'step': 'pytest', 'line': 'PASSED'}) + '\\n')\n"
        "payload = {'schema': 'sp-interop.projects/1', 'action': 'internal-test', 'project': 'coldcard',\n"
        "           'ok': False, 'pytest_exit_code': 1, 'counts': {'pass': 140, 'fail': 1, 'error': 0, 'skip': 0},\n"
        "           'failures': [{'test': 'test_a::test_bad', 'outcome': 'fail', 'reason': 'nope'}]}\n"
        "sys.stdout.write(json.dumps(payload))\n"
        "sys.exit(1)\n"
    )
    real_cli_argv = ctx.cli_argv
    monkeypatch.setattr(
        ctx, "cli_argv",
        lambda subargs, *, allow_dirty=False: [sys.executable, str(fake_cli), *real_cli_argv(subargs, allow_dirty=allow_dirty)[3:]],
    )

    status, job = _http_json(f"{base}/api/projects/coldcard/internal-test", method="POST", body={})
    assert status == 202
    assert job["kind"] == "internal-test"

    events = _read_sse_events(f"{base}/api/jobs/{job['job_id']}/events")
    assert any(ev == "progress" and data.get("line") == "PASSED" for ev, data in events)
    done = [data for ev, data in events if ev == "job_done"][0]
    assert done["status"] == "completed"
    assert done["exit_code"] == 1
    assert done["report_run_id"] is None
    assert done["result"]["counts"]["pass"] == 140
    assert sorted(p.name for p in (ctx.artifact_root() / "runs").iterdir()) == runs_before
