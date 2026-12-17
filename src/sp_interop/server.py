"""Local HTTP + Server-Sent Events backend for the BIP-375 Interop desktop UI.

Binds strictly to ``127.0.0.1`` using the Python standard library
``http.server.ThreadingHTTPServer``. Serves static assets from
``src/sp_interop/ui/`` and exposes ``/api/`` endpoints that invoke the
canonical ``sp-interop`` CLI and typed Python engine.
"""

from __future__ import annotations

import base64
import binascii
import json
import mimetypes
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import yaml

from sp_interop import __version__
from sp_interop.core.config import load_config
from sp_interop.core.errors import ConfigurationError, InteropError
from sp_interop.core.psbt_maps import PSBT_MAGIC, inspect_psbt
from sp_interop.impact import diff_matrices, load_vector_report
from sp_interop.manifest import Registry
from sp_interop.markdown import render_comparison_markdown, render_markdown
from sp_interop.projects import projects_revisions, projects_status
from sp_interop.report import INTEROP_RUN_SCHEMA, LEGACY_REPORT_SCHEMA, VECTOR_MATRIX_SCHEMA

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_UI_DIR = Path(__file__).resolve().parent / "ui"
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_MAX_BODY_BYTES = 2 * 1024 * 1024
_MAX_RETAINED_JOBS = 25


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate_run_id(run_id: str) -> str:
    if not run_id or run_id in (".", "..") or not _SAFE_ID_RE.match(run_id):
        raise ConfigurationError(f"invalid run_id: {run_id!r}")
    return run_id


def _validate_project_id(project_id: str) -> str:
    if not project_id or project_id in (".", "..") or not _SAFE_ID_RE.match(project_id):
        raise ConfigurationError(f"invalid project id: {project_id!r}")
    return project_id


def _parse_json_maybe(text: str) -> Any:
    stripped = text.strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return None


def _terminate_process_group(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            return
    try:
        proc.wait(timeout=2.0)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


class JobConflictError(Exception):
    """Raised when attempting to start a job while another job is active."""

    def __init__(self, active_job: Job) -> None:
        self.active_job = active_job
        super().__init__(
            f"another job is already running ({active_job.kind}: {active_job.job_id})"
        )


@dataclass
class Job:
    job_id: str
    kind: str
    command: list[str]
    started: str = field(default_factory=_now)
    finished: str | None = None
    status: str = "running"
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    result: Any = None
    report_run_id: str | None = None
    cancelled: bool = False
    events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    _cond: threading.Condition = field(default_factory=threading.Condition, repr=False)
    _proc: subprocess.Popen[str] | None = field(default=None, repr=False)

    def summary_dict(self) -> dict[str, Any]:
        with self._cond:
            last_event = self.events[-1][1] if self.events else None
            return {
                "job_id": self.job_id,
                "kind": self.kind,
                "command": list(self.command),
                "started": self.started,
                "finished": self.finished,
                "status": self.status,
                "exit_code": self.exit_code,
                "report_run_id": self.report_run_id,
                "cancelled": self.cancelled,
                "event_count": len(self.events),
                "last_event": last_event,
            }

    def done_payload(self) -> dict[str, Any]:
        with self._cond:
            return {
                "job_id": self.job_id,
                "kind": self.kind,
                "status": self.status,
                "exit_code": self.exit_code,
                "stdout": self.stdout,
                "stderr": self.stderr,
                "result": self.result,
                "report_run_id": self.report_run_id,
                "cancelled": self.cancelled,
            }

    def append_event(self, event_name: str, payload: dict[str, Any]) -> None:
        with self._cond:
            self.events.append((event_name, payload))
            self._cond.notify_all()


class JobManager:
    """Tracks background CLI subprocesses and enforces single-job execution."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._current: Job | None = None
        self._jobs: dict[str, Job] = {}
        self._job_order: list[str] = []

    def current_job(self) -> Job | None:
        with self._lock:
            return self._current

    def get_job(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def _register_job_locked(self, job: Job) -> None:
        self._current = job
        self._jobs[job.job_id] = job
        self._job_order.append(job.job_id)
        while len(self._job_order) > _MAX_RETAINED_JOBS:
            oldest = self._job_order.pop(0)
            if self._current is None or self._current.job_id != oldest:
                self._jobs.pop(oldest, None)

    def _check_idle_locked(self) -> None:
        if self._current is not None and self._current.status == "running":
            raise JobConflictError(self._current)

    def start_job(
        self,
        kind: str,
        argv: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        display_command: list[str] | None = None,
    ) -> Job:
        with self._lock:
            self._check_idle_locked()
            job_id = "job-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)
            job = Job(
                job_id=job_id,
                kind=kind,
                command=list(display_command if display_command is not None else argv),
            )
            proc = subprocess.Popen(
                argv,
                cwd=str(cwd),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
            job._proc = proc
            self._register_job_locked(job)

        worker = threading.Thread(
            target=self._run_job,
            args=(job, proc),
            name=f"sp-interop-{job.job_id}",
            daemon=True,
        )
        worker.start()
        return job

    def _run_job(self, job: Job, proc: subprocess.Popen[str]) -> None:
        stdout_chunks: list[str] = []
        stderr_lines: list[str] = []
        discovered_run_id: list[str | None] = [None]

        def _read_stdout() -> None:
            assert proc.stdout is not None
            try:
                for chunk in proc.stdout:
                    stdout_chunks.append(chunk)
            finally:
                proc.stdout.close()

        stdout_thread = threading.Thread(target=_read_stdout, daemon=True)
        stdout_thread.start()

        assert proc.stderr is not None
        try:
            for raw_line in proc.stderr:
                stderr_lines.append(raw_line)
                line = raw_line.rstrip("\r\n")
                if not line:
                    continue
                parsed = _parse_json_maybe(line)
                if isinstance(parsed, dict) and "event" in parsed:
                    if isinstance(parsed.get("run_id"), str):
                        discovered_run_id[0] = parsed["run_id"]
                    job.append_event("progress", parsed)
                else:
                    job.append_event(
                        "log",
                        {"event": "log", "ts": _now(), "line": line},
                    )
        finally:
            proc.stderr.close()

        stdout_thread.join()
        rc = proc.wait()
        stdout_text = "".join(stdout_chunks)
        stderr_text = "".join(stderr_lines)
        parsed_result = _parse_json_maybe(stdout_text)

        report_run_id = discovered_run_id[0]
        if isinstance(parsed_result, dict) and isinstance(parsed_result.get("run_id"), str):
            report_run_id = parsed_result["run_id"]
        elif (
            isinstance(parsed_result, dict)
            and isinstance(parsed_result.get("vectors"), dict)
            and isinstance(parsed_result["vectors"].get("run_id"), str)
        ):
            report_run_id = parsed_result["vectors"]["run_id"]

        with job._cond:
            job.stdout = stdout_text
            job.stderr = stderr_text
            job.result = parsed_result
            job.report_run_id = report_run_id
            job.exit_code = rc
            job.finished = _now()
            if job.cancelled:
                job.status = "cancelled"
            elif rc in (0, 1):
                job.status = "completed"
            else:
                job.status = "failed"
            done_data = {
                "job_id": job.job_id,
                "kind": job.kind,
                "status": job.status,
                "exit_code": job.exit_code,
                "stdout": job.stdout,
                "stderr": job.stderr,
                "result": job.result,
                "report_run_id": job.report_run_id,
                "cancelled": job.cancelled,
            }
            job.events.append(("job_done", done_data))
            job._cond.notify_all()

    def run_sync_exclusive(
        self,
        kind: str,
        argv: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
    ) -> subprocess.CompletedProcess[str]:
        with self._lock:
            self._check_idle_locked()
            job_id = "job-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)
            job = Job(job_id=job_id, kind=kind, command=list(argv))
            self._register_job_locked(job)

        stdout_text = ""
        stderr_text = ""
        rc = 2
        try:
            proc = subprocess.Popen(
                argv,
                cwd=str(cwd),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            job._proc = proc
            stdout_text, stderr_text = proc.communicate()
            rc = proc.returncode
        except Exception as exc:
            stderr_text = str(exc)
            rc = 2
        finally:
            parsed_result = _parse_json_maybe(stdout_text)
            with job._cond:
                job.stdout = stdout_text
                job.stderr = stderr_text
                job.result = parsed_result
                job.exit_code = rc
                job.finished = _now()
                job.status = "completed" if rc in (0, 1) else "failed"
                done_data = {
                    "job_id": job.job_id,
                    "kind": job.kind,
                    "status": job.status,
                    "exit_code": job.exit_code,
                    "stdout": job.stdout,
                    "stderr": job.stderr,
                    "result": job.result,
                    "report_run_id": job.report_run_id,
                    "cancelled": job.cancelled,
                }
                job.events.append(("job_done", done_data))
                job._cond.notify_all()
        return subprocess.CompletedProcess(argv, rc, stdout_text, stderr_text)

    def cancel(self, job_id: str) -> Job | None:
        job = self.get_job(job_id)
        if job is None:
            return None
        with job._cond:
            if job.status != "running":
                return job
            job.cancelled = True
            proc = job._proc
        if proc is not None:
            _terminate_process_group(proc)
        return job

    def shutdown(self) -> None:
        with self._lock:
            current = self._current
        if current is not None and current.status == "running" and current._proc is not None:
            current.cancelled = True
            _terminate_process_group(current._proc)


@dataclass
class ServerContext:
    repo_root: Path = REPO_ROOT
    config_path: Path = field(default_factory=lambda: REPO_ROOT / "interop.yaml")
    ui_dir: Path = DEFAULT_UI_DIR
    python_executable: str = field(default_factory=lambda: sys.executable)
    include_psbtlab: bool = False
    jobs: JobManager = field(default_factory=JobManager)

    def load_config_and_registry(self, *, allow_dirty: bool = False) -> tuple[Any, Registry]:
        config = load_config(self.config_path)
        if allow_dirty:
            from dataclasses import replace
            config = replace(config, allow_dirty=True)
        registry = Registry.load(self.repo_root, config, include_psbtlab=self.include_psbtlab)
        return config, registry

    def artifact_root(self) -> Path:
        try:
            config = load_config(self.config_path)
            return config.artifact_root
        except InteropError:
            return self.repo_root / "artifacts"

    def cli_argv(
        self,
        subargs: list[str],
        *,
        allow_dirty: bool = False,
    ) -> list[str]:
        argv = [
            self.python_executable,
            "-m",
            "sp_interop.cli",
            "--config",
            str(self.config_path),
        ]
        if allow_dirty:
            argv.append("--allow-dirty")
        if self.include_psbtlab:
            argv.append("--psbtlab")
        argv.extend(subargs)
        return argv

    def cli_env(self) -> dict[str, str]:
        env = dict(os.environ)
        src_path = str(self.repo_root / "src")
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = f"{src_path}{os.pathsep}{existing}" if existing else src_path
        env["PYTHONUNBUFFERED"] = "1"
        return env

    def list_runs(self) -> list[dict[str, Any]]:
        runs_dir = self.artifact_root() / "runs"
        if not runs_dir.is_dir():
            return []
        entries: list[tuple[str, float, dict[str, Any]]] = []
        for report_path in runs_dir.glob("*/report.json"):
            try:
                stat = report_path.stat()
                data = json.loads(report_path.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            schema = data.get("schema")
            mode = data.get("mode")
            if schema == VECTOR_MATRIX_SCHEMA or mode == "vectors":
                kind = "vectors"
                mode = mode or "vectors"
            elif schema in (INTEROP_RUN_SCHEMA, LEGACY_REPORT_SCHEMA):
                kind = "interop"
            else:
                continue
            run_id = str(data.get("run_id") or report_path.parent.name)
            started = data.get("started")
            summary = data.get("summary")
            source = data.get("source")
            compact_source = None
            if isinstance(source, dict):
                compact_source = {
                    "kind": source.get("kind"),
                    "target": source.get("target"),
                    "path": source.get("path"),
                    "commit": source.get("commit"),
                    "version": source.get("version"),
                }
            overview = data.get("overview")
            item = {
                "run_id": run_id,
                "schema": schema,
                "kind": kind,
                "mode": mode,
                "mode_label": data.get("mode_label") or mode,
                "started": started,
                "finished": data.get("finished"),
                "exit_code": data.get("exit_code"),
                "summary": summary,
                "source": compact_source,
                "spec": data.get("spec"),
                "has_comparison": bool(data.get("comparison")),
                "overview_verdict": overview.get("verdict") if isinstance(overview, dict) else None,
                "backend": data.get("backend"),
                "path": str(report_path),
            }
            entries.append((str(started or ""), stat.st_mtime, item))
        entries.sort(key=lambda tup: (tup[0], tup[1]), reverse=True)
        return [item for _, _, item in entries]

    def report_path_for_run(self, run_id: str) -> Path:
        safe_id = _validate_run_id(run_id)
        path = self.artifact_root() / "runs" / safe_id / "report.json"
        if not path.is_file():
            raise FileNotFoundError(f"run not found: {safe_id}")
        return path

    def resolve_report_ref(self, *, report: str | None = None, run_id: str | None = None) -> Path:
        if run_id:
            return self.report_path_for_run(run_id)
        if not report:
            raise ConfigurationError("either 'report' or 'run_id' is required")
        # Allow passing a bare run_id in the report field as a convenience.
        if "/" not in report and "\\" not in report and _SAFE_ID_RE.match(report):
            candidate = self.artifact_root() / "runs" / report / "report.json"
            if candidate.is_file():
                return candidate
        raw = Path(report)
        resolved = raw if raw.is_absolute() else (self.repo_root / raw)
        resolved = resolved.resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"report file not found: {report}")
        return resolved

    def list_interop_cases(self) -> list[dict[str, Any]]:
        cases_dir = self.repo_root / "cases"
        if not cases_dir.is_dir():
            return []
        paths: list[tuple[bool, Path]] = []
        for p in sorted(cases_dir.glob("*.yaml")):
            paths.append((False, p))
        pinned_dir = cases_dir / "pinned"
        if pinned_dir.is_dir():
            for p in sorted(pinned_dir.glob("*.yaml")):
                paths.append((True, p))
        result: list[dict[str, Any]] = []
        for is_pinned, path in paths:
            try:
                data = yaml.safe_load(path.read_text())
            except (OSError, yaml.YAMLError):
                continue
            if not isinstance(data, dict):
                continue
            rel_path = path.relative_to(self.repo_root).as_posix()
            result.append({
                "id": str(data.get("id") or path.stem),
                "path": rel_path,
                "pinned": is_pinned,
                "coordinator": data.get("coordinator"),
                "participants": data.get("participants") or [],
                "resolver": data.get("resolver"),
                "finalizer": data.get("finalizer"),
                "extractor": data.get("extractor"),
                "receivers": data.get("receivers") or [],
                "spend": data.get("spend"),
                "contribution_mode": data.get("contribution_mode"),
                "inputs": data.get("inputs") or [],
                "outputs": data.get("outputs") or [],
            })
        return result

    def inspect_run_psbt(
        self,
        run_id: str,
        *,
        case_id: str | None = None,
        artifact: str | None = None,
        artifact_path: str | None = None,
        vector_id: str | None = None,
    ) -> dict[str, Any]:
        """Load and decode a PSBT or tx artifact belonging to ``run_id``."""

        report_path = self.report_path_for_run(run_id)
        run_dir = report_path.parent.resolve()

        if vector_id:
            report = json.loads(report_path.read_text())
            source = report.get("source") or {}
            source_path_raw = source.get("path")
            if not isinstance(source_path_raw, str) or not source_path_raw:
                raise FileNotFoundError(f"run {run_id!r} has no vector source path recorded")
            vec_file = Path(source_path_raw)
            if not vec_file.is_absolute():
                vec_file = (self.repo_root / vec_file).resolve()
            if not vec_file.is_file():
                raise FileNotFoundError(f"vector source file not found: {source_path_raw}")
            vectors_doc = json.loads(vec_file.read_text())
            parts = vector_id.split(":", 1)
            if len(parts) != 2:
                raise ConfigurationError(f"invalid vector_id: {vector_id!r}")
            section, idx_str = parts
            try:
                idx = int(idx_str)
            except ValueError as exc:
                raise ConfigurationError(f"invalid vector_id index: {vector_id!r}") from exc
            sec_key = "workflows" if section == "workflow" else section
            items = vectors_doc.get(sec_key)
            if not isinstance(items, list) or idx < 0 or idx >= len(items):
                raise FileNotFoundError(f"vector {vector_id!r} not found in {vec_file.name}")
            vec = items[idx]
            psbt_b64 = vec.get("psbt")
            if not isinstance(psbt_b64, str) or not psbt_b64:
                raise ConfigurationError(f"vector {vector_id!r} has no input PSBT")
            try:
                raw = base64.b64decode(psbt_b64.strip(), validate=True)
            except (ValueError, binascii.Error) as exc:
                raise ConfigurationError(f"vector {vector_id!r} input PSBT is not valid base64: {exc}") from exc
            return {
                "kind": "psbt",
                "source": f"vector:{vector_id}",
                **inspect_psbt(raw),
            }

        target: Path
        if case_id and artifact:
            safe_case = _validate_run_id(case_id)
            safe_art = _validate_run_id(artifact)
            target = (run_dir / safe_case / safe_art).resolve()
        elif artifact_path:
            candidate = Path(artifact_path)
            target = candidate.resolve() if candidate.is_absolute() else (run_dir / candidate).resolve()
        else:
            raise ConfigurationError("provide 'case' + 'artifact', 'path', or 'vector_id'")

        try:
            rel = target.relative_to(run_dir).as_posix()
        except ValueError as exc:
            raise ConfigurationError("artifact path escapes run directory") from exc
        if not target.is_file():
            raise FileNotFoundError(f"artifact not found: {rel}")

        raw_bytes = target.read_bytes()
        if target.suffix == ".tx":
            hex_text = raw_bytes.decode("utf-8", errors="replace").strip()
            return {
                "kind": "tx",
                "source": rel,
                "hex": hex_text,
                "bytes": len(hex_text) // 2 if hex_text else 0,
            }
        if raw_bytes.startswith(PSBT_MAGIC):
            psbt_bytes = raw_bytes
        else:
            text = raw_bytes.decode("utf-8", errors="replace").strip()
            try:
                psbt_bytes = base64.b64decode(text, validate=True)
            except (ValueError, binascii.Error):
                psbt_bytes = raw_bytes
        return {
            "kind": "psbt",
            "source": rel,
            **inspect_psbt(psbt_bytes),
        }


class InteropHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], context: ServerContext) -> None:
        self.context = context
        super().__init__(server_address, InteropRequestHandler)

    def server_close(self) -> None:
        self.context.jobs.shutdown()
        super().server_close()


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, list):
        items: list[str] = []
        for entry in value:
            if isinstance(entry, str) and entry.strip():
                items.append(entry.strip())
        return items
    return []


class InteropRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: InteropHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        # Keep stdout/stderr clean (especially for --print-url mode).
        return

    @property
    def ctx(self) -> ServerContext:
        return self.server.context

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload, indent=2).encode("utf-8")
        self._send_bytes(status, raw, "application/json; charset=utf-8")

    def _send_error_json(self, status: int, message: str, **extra: Any) -> None:
        body: dict[str, Any] = {"error": message}
        body.update(extra)
        self._send_json(status, body)

    def _read_json_body(self) -> dict[str, Any]:
        length_header = self.headers.get("Content-Length")
        if not length_header:
            return {}
        try:
            length = int(length_header)
        except ValueError as exc:
            raise ConfigurationError("invalid Content-Length header") from exc
        if length < 0 or length > _MAX_BODY_BYTES:
            raise ConfigurationError("request body size out of bounds")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ConfigurationError(f"invalid JSON request body: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ConfigurationError("JSON request body must be an object")
        return parsed

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query)
        try:
            if path.startswith("/api/"):
                self._handle_api_get(path, query)
            else:
                self._serve_static(path)
        except FileNotFoundError as exc:
            self._send_error_json(HTTPStatus.NOT_FOUND, str(exc))
        except (ConfigurationError, InteropError) as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
        except Exception as exc:
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, f"internal error: {exc}")

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        try:
            if not path.startswith("/api/"):
                self._send_error_json(HTTPStatus.NOT_FOUND, f"unknown endpoint: {path}")
                return
            body = self._read_json_body()
            self._handle_api_post(path, body)
        except JobConflictError as exc:
            self._send_error_json(
                HTTPStatus.CONFLICT,
                str(exc),
                active_job=exc.active_job.summary_dict(),
            )
        except FileNotFoundError as exc:
            self._send_error_json(HTTPStatus.NOT_FOUND, str(exc))
        except (ConfigurationError, InteropError) as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
        except Exception as exc:
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, f"internal error: {exc}")

    # ------------------------------------------------------------------
    # Static file serving
    # ------------------------------------------------------------------

    def _serve_static(self, path: str) -> None:
        rel = "index.html" if path in ("", "/") else path.lstrip("/")
        ui_root = self.ctx.ui_dir.resolve()
        target = (ui_root / rel).resolve()
        try:
            target.relative_to(ui_root)
        except ValueError:
            self._send_error_json(HTTPStatus.FORBIDDEN, "forbidden path")
            return
        if not target.is_file():
            self._send_error_json(HTTPStatus.NOT_FOUND, f"asset not found: {path}")
            return
        mime, _ = mimetypes.guess_type(str(target))
        if mime is None:
            mime = "application/octet-stream"
        if mime.startswith("text/") or mime in ("application/javascript", "application/json"):
            content_type = f"{mime}; charset=utf-8"
        else:
            content_type = mime
        self._send_bytes(HTTPStatus.OK, target.read_bytes(), content_type)

    # ------------------------------------------------------------------
    # GET /api/*
    # ------------------------------------------------------------------

    def _handle_api_get(self, path: str, query: dict[str, list[str]]) -> None:
        if path == "/api/health":
            self._send_json(HTTPStatus.OK, {
                "ok": True,
                "repo": str(self.ctx.repo_root),
                "version": __version__,
            })
            return

        if path == "/api/projects":
            hello_raw = (query.get("hello") or [""])[0].lower()
            run_hello = hello_raw in ("1", "true", "yes")
            # Opt-in: remote provenance runs git ls-remote and gh pr view per checkout.
            remote_raw = (query.get("remote") or [""])[0].lower()
            remote = remote_raw in ("1", "true", "yes")
            _, registry = self.ctx.load_config_and_registry()
            payload = projects_status(registry, run_hello=run_hello, remote=remote)
            self._send_json(HTTPStatus.OK, payload)
            return

        m_revs = re.fullmatch(r"/api/projects/([^/]+)/revisions", path)
        if m_revs:
            project_id = _validate_project_id(m_revs.group(1))
            limit_raw = (query.get("limit") or ["25"])[0]
            try:
                limit = max(1, min(200, int(limit_raw)))
            except ValueError as exc:
                raise ConfigurationError(f"invalid limit: {limit_raw!r}") from exc
            _, registry = self.ctx.load_config_and_registry()
            payload = projects_revisions(registry, project_id, limit=limit)
            self._send_json(HTTPStatus.OK, payload)
            return

        if path == "/api/runs":
            self._send_json(HTTPStatus.OK, {"runs": self.ctx.list_runs()})
            return

        m_run_md = re.fullmatch(r"/api/runs/([^/]+)/markdown", path)
        if m_run_md:
            run_id = _validate_run_id(m_run_md.group(1))
            report_path = self.ctx.report_path_for_run(run_id)
            report = json.loads(report_path.read_text())
            if report.get("schema") != VECTOR_MATRIX_SCHEMA:
                raise ConfigurationError(
                    f"run {run_id!r} has schema {report.get('schema')!r}; Markdown export requires {VECTOR_MATRIX_SCHEMA}"
                )
            vector_id = (query.get("vector") or [None])[0]
            rendered = render_markdown(report, vector_id=vector_id)
            self._send_bytes(
                HTTPStatus.OK,
                rendered.encode("utf-8"),
                "text/markdown; charset=utf-8",
                extra_headers={"Content-Disposition": f'inline; filename="{run_id}.md"'},
            )
            return

        m_run_psbt = re.fullmatch(r"/api/runs/([^/]+)/psbt", path)
        if m_run_psbt:
            run_id = _validate_run_id(m_run_psbt.group(1))
            payload = self.ctx.inspect_run_psbt(
                run_id,
                case_id=(query.get("case") or [None])[0],
                artifact=(query.get("artifact") or [None])[0],
                artifact_path=(query.get("path") or [None])[0],
                vector_id=(query.get("vector_id") or [None])[0],
            )
            self._send_json(HTTPStatus.OK, payload)
            return

        m_run = re.fullmatch(r"/api/runs/([^/]+)", path)
        if m_run:
            run_id = _validate_run_id(m_run.group(1))
            report_path = self.ctx.report_path_for_run(run_id)
            data = json.loads(report_path.read_text())
            self._send_json(HTTPStatus.OK, data)
            return

        if path == "/api/interop/cases":
            self._send_json(HTTPStatus.OK, {"cases": self.ctx.list_interop_cases()})
            return

        if path == "/api/jobs/current":
            job = self.ctx.jobs.current_job()
            self._send_json(HTTPStatus.OK, {"job": job.summary_dict() if job else None})
            return

        m_events = re.fullmatch(r"/api/jobs/([^/]+)/events", path)
        if m_events:
            job_id = _validate_run_id(m_events.group(1))
            job = self.ctx.jobs.get_job(job_id)
            if job is None:
                raise FileNotFoundError(f"job not found: {job_id}")
            self._stream_job_events(job)
            return

        self._send_error_json(HTTPStatus.NOT_FOUND, f"unknown endpoint: {path}")

    def _stream_job_events(self, job: Job) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        idx = 0
        try:
            while True:
                batch: list[tuple[str, dict[str, Any]]] = []
                done = False
                with job._cond:
                    while idx >= len(job.events) and job.status == "running":
                        woke = job._cond.wait(timeout=15.0)
                        if not woke and idx >= len(job.events) and job.status == "running":
                            break
                    if idx < len(job.events):
                        batch = job.events[idx:]
                        idx = len(job.events)
                    done = job.status != "running" and idx >= len(job.events)

                if not batch and not done:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue

                for event_name, payload in batch:
                    chunk = f"event: {event_name}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"
                    self.wfile.write(chunk.encode("utf-8"))
                    self.wfile.flush()
                    if event_name == "job_done":
                        return

                if done:
                    return
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    # ------------------------------------------------------------------
    # POST /api/*
    # ------------------------------------------------------------------

    def _handle_api_post(self, path: str, body: dict[str, Any]) -> None:
        m_build = re.fullmatch(r"/api/projects/([^/]+)/build", path)
        if m_build:
            project_id = _validate_project_id(m_build.group(1))
            subargs = ["projects", "build", project_id, "--json", "--progress-json"]
            job = self._start_cli_job("build", subargs, allow_dirty=bool(body.get("allow_dirty")))
            self._send_json(HTTPStatus.ACCEPTED, job.summary_dict())
            return

        m_switch = re.fullmatch(r"/api/projects/([^/]+)/switch", path)
        if m_switch:
            project_id = _validate_project_id(m_switch.group(1))
            rev = str(body.get("rev") or "").strip()
            if not rev:
                raise ConfigurationError("missing required field 'rev'")
            do_build = bool(body.get("build"))
            force = bool(body.get("force"))
            subargs = ["projects", "switch", project_id, rev]
            if do_build:
                subargs.append("--build")
            if force:
                subargs.append("--force")
            subargs.append("--json")
            if do_build:
                subargs.append("--progress-json")
                job = self._start_cli_job("switch", subargs, allow_dirty=bool(body.get("allow_dirty")))
                self._send_json(HTTPStatus.ACCEPTED, job.summary_dict())
                return
            argv = self.ctx.cli_argv(subargs, allow_dirty=bool(body.get("allow_dirty")))
            proc = self.ctx.jobs.run_sync_exclusive(
                "switch", argv, cwd=self.ctx.repo_root, env=self.ctx.cli_env()
            )
            parsed = _parse_json_maybe(proc.stdout)
            if proc.returncode != 0:
                message = proc.stderr.strip() or proc.stdout.strip() or f"switch exited with code {proc.returncode}"
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    message,
                    exit_code=proc.returncode,
                    result=parsed,
                )
                return
            self._send_json(HTTPStatus.OK, parsed if parsed is not None else {"ok": True})
            return

        if path in ("/api/projects/check-all", "/api/projects/internal-test-all"):
            kind = "check" if path.endswith("check-all") else "internal-test"
            allow_dirty = True if "allow_dirty" not in body else bool(body.get("allow_dirty"))
            job = self._start_cli_job(kind + "-all", ["projects", kind, "--all", "--json", "--progress-json"],
                                      allow_dirty=allow_dirty)
            self._send_json(HTTPStatus.ACCEPTED, job.summary_dict())
            return

        m_check = re.fullmatch(r"/api/projects/([^/]+)/check", path)
        if m_check:
            project_id = _validate_project_id(m_check.group(1))
            subargs = ["projects", "check", project_id, "--json", "--progress-json"]
            allow_dirty = True if "allow_dirty" not in body else bool(body.get("allow_dirty"))
            job = self._start_cli_job("check", subargs, allow_dirty=allow_dirty)
            self._send_json(HTTPStatus.ACCEPTED, job.summary_dict())
            return

        m_internal = re.fullmatch(r"/api/projects/([^/]+)/internal-test", path)
        if m_internal:
            project_id = _validate_project_id(m_internal.group(1))
            subargs = ["projects", "internal-test", project_id, "--json", "--progress-json"]
            allow_dirty = True if "allow_dirty" not in body else bool(body.get("allow_dirty"))
            job = self._start_cli_job("internal-test", subargs, allow_dirty=allow_dirty)
            self._send_json(HTTPStatus.ACCEPTED, job.summary_dict())
            return

        if path == "/api/vectors/run":
            subargs = ["vectors", "run"]
            if body.get("vectors"):
                subargs.extend(["--vectors", str(body["vectors"]).strip()])
            if body.get("spec"):
                subargs.extend(["--spec", str(body["spec"]).strip()])
            if body.get("compare"):
                compare_val = str(body["compare"]).strip()
                # If a saved run_id is passed, resolve it to its report.json path.
                if "/" not in compare_val and "@" not in compare_val and _SAFE_ID_RE.match(compare_val):
                    candidate = self.ctx.artifact_root() / "runs" / compare_val / "report.json"
                    if candidate.is_file():
                        compare_val = str(candidate)
                subargs.extend(["--compare", compare_val])
            if body.get("compare_provider"):
                subargs.extend(["--compare-provider", str(body["compare_provider"]).strip()])
            for pid in _as_str_list(body.get("providers")):
                subargs.extend(["--provider", pid])
            for role in _as_str_list(body.get("roles")):
                subargs.extend(["--role", role])
            for sec in _as_str_list(body.get("section")):
                subargs.extend(["--section", sec])
            for task in _as_str_list(body.get("task")):
                subargs.extend(["--task", task])
            subargs.extend(["--json", "--progress-json"])
            job = self._start_cli_job("vectors", subargs, allow_dirty=bool(body.get("allow_dirty")))
            self._send_json(HTTPStatus.ACCEPTED, job.summary_dict())
            return

        if path == "/api/vectors/diff":
            before_id = body.get("before_run_id")
            after_id = body.get("after_run_id")
            before_path = self.ctx.resolve_report_ref(
                report=body.get("before"),
                run_id=str(before_id) if before_id else None,
            )
            after_path = self.ctx.resolve_report_ref(
                report=body.get("after"),
                run_id=str(after_id) if after_id else None,
            )
            before_report = load_vector_report(before_path)
            after_report = load_vector_report(after_path)
            comparison = diff_matrices(before_report, after_report)
            markdown = render_comparison_markdown(comparison)
            self._send_json(HTTPStatus.OK, {
                "before_run_id": before_report.get("run_id"),
                "after_run_id": after_report.get("run_id"),
                "comparison": comparison,
                "markdown": markdown,
            })
            return

        if path == "/api/interop/gate":
            project = str(body.get("project") or "").strip()
            if not project:
                raise ConfigurationError("missing required field 'project'")
            subargs = ["interop", "gate", "--project", _validate_project_id(project)]
            if body.get("budget"):
                subargs.extend(["--budget", str(body["budget"]).strip()])
            if body.get("seed") is not None and str(body.get("seed")).strip() != "":
                subargs.extend(["--seed", str(int(body["seed"]))])
            if body.get("chain") in ("offline", "regtest"):
                subargs.extend(["--chain", str(body["chain"])])
            if body.get("spend"):
                subargs.append("--spend")
            if body.get("dry_run"):
                subargs.append("--dry-run")
            subargs.extend(["--json", "--progress-json"])
            job = self._start_cli_job("gate", subargs, allow_dirty=bool(body.get("allow_dirty")))
            self._send_json(HTTPStatus.ACCEPTED, job.summary_dict())
            return

        if path == "/api/interop/run":
            subargs = ["interop", "run"]
            case_path = body.get("case_path")
            if case_path:
                resolved_case = Path(str(case_path))
                if not resolved_case.is_absolute():
                    resolved_case = (self.ctx.repo_root / resolved_case).resolve()
                if not resolved_case.is_file():
                    raise FileNotFoundError(f"case file not found: {case_path}")
                subargs.append(str(resolved_case))
            else:
                coordinator = str(body.get("coordinator") or "").strip()
                signers = _as_str_list(body.get("signers"))
                if not coordinator:
                    raise ConfigurationError("provide 'case_path' or 'coordinator' and 'signers'")
                if not signers:
                    raise ConfigurationError("ad-hoc interop run requires at least one signer")
                subargs.extend(["--coordinator", coordinator])
                for signer in signers:
                    subargs.extend(["--signer", signer])
                if body.get("resolver"):
                    subargs.extend(["--resolver", str(body["resolver"]).strip()])
                if body.get("finalizer"):
                    subargs.extend(["--finalizer", str(body["finalizer"]).strip()])
                if body.get("extractor"):
                    subargs.extend(["--extractor", str(body["extractor"]).strip()])
                for rcpt in _as_str_list(body.get("receivers")):
                    subargs.extend(["--receiver", rcpt])
                if body.get("spend"):
                    subargs.extend(["--spend", str(body["spend"]).strip()])
                if body.get("input_type"):
                    subargs.extend(["--input-type", str(body["input_type"]).strip()])
                if body.get("sighash"):
                    subargs.extend(["--sighash", str(body["sighash"]).strip()])
                if body.get("mode"):
                    subargs.extend(["--mode", str(body["mode"]).strip()])
                if body.get("seed") is not None and str(body.get("seed")).strip() != "":
                    subargs.extend(["--seed", str(int(body["seed"]))])
            if body.get("chain") in ("offline", "regtest"):
                subargs.extend(["--chain", str(body["chain"])])
            judges = _as_str_list(body.get("judges"))
            if judges:
                subargs.extend(["--judges", ",".join(judges)])
            subargs.extend(["--json", "--progress-json"])
            job = self._start_cli_job("interop_run", subargs, allow_dirty=bool(body.get("allow_dirty")))
            self._send_json(HTTPStatus.ACCEPTED, job.summary_dict())
            return

        if path == "/api/interop/replay":
            case_id = str(body.get("case_id") or "").strip()
            if not case_id:
                raise ConfigurationError("missing required field 'case_id'")
            report_path = self.ctx.resolve_report_ref(
                report=body.get("report"),
                run_id=body.get("run_id"),
            )
            subargs = ["interop", "replay", str(report_path), case_id]
            if body.get("chain") in ("offline", "regtest"):
                subargs.extend(["--chain", str(body["chain"])])
            subargs.extend(["--json", "--progress-json"])
            job = self._start_cli_job("replay", subargs, allow_dirty=bool(body.get("allow_dirty")))
            self._send_json(HTTPStatus.ACCEPTED, job.summary_dict())
            return

        if path == "/api/interop/promote":
            case_id = str(body.get("case_id") or "").strip()
            if not case_id:
                raise ConfigurationError("missing required field 'case_id'")
            report_path = self.ctx.resolve_report_ref(
                report=body.get("report"),
                run_id=body.get("run_id"),
            )
            subargs = ["interop", "promote", str(report_path), case_id]
            if body.get("name"):
                subargs.extend(["--name", str(body["name"]).strip()])
            subargs.append("--json")
            argv = self.ctx.cli_argv(subargs)
            proc = subprocess.run(
                argv,
                cwd=str(self.ctx.repo_root),
                env=self.ctx.cli_env(),
                capture_output=True,
                text=True,
                check=False,
            )
            parsed = _parse_json_maybe(proc.stdout)
            if proc.returncode != 0:
                message = proc.stderr.strip() or proc.stdout.strip() or f"promote exited with code {proc.returncode}"
                self._send_error_json(HTTPStatus.BAD_REQUEST, message, exit_code=proc.returncode)
                return
            self._send_json(HTTPStatus.OK, parsed if parsed is not None else {"ok": True})
            return

        if path == "/api/interop/export-finding":
            case_id = str(body.get("case_id") or "").strip()
            if not case_id:
                raise ConfigurationError("missing required field 'case_id'")
            fmt = str(body.get("format") or "bip-vector").strip()
            if fmt != "bip-vector":
                raise ConfigurationError(f"unsupported export format: {fmt!r} (only 'bip-vector' is supported)")
            report_path = self.ctx.resolve_report_ref(
                report=body.get("report"),
                run_id=body.get("run_id"),
            )
            subargs = ["interop", "export-finding", str(report_path), case_id, "--format", fmt]
            argv = self.ctx.cli_argv(subargs)
            proc = subprocess.run(
                argv,
                cwd=str(self.ctx.repo_root),
                env=self.ctx.cli_env(),
                capture_output=True,
                text=True,
                check=False,
            )
            parsed = _parse_json_maybe(proc.stdout)
            if proc.returncode != 0:
                message = (
                    proc.stderr.strip()
                    or proc.stdout.strip()
                    or f"export-finding exited with code {proc.returncode}"
                )
                self._send_error_json(HTTPStatus.BAD_REQUEST, message, exit_code=proc.returncode)
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    "format": fmt,
                    "case_id": case_id,
                    "entry": parsed,
                    "json": proc.stdout,
                },
            )
            return

        m_cancel = re.fullmatch(r"/api/jobs/([^/]+)/cancel", path)
        if m_cancel:
            job_id = _validate_run_id(m_cancel.group(1))
            job = self.ctx.jobs.cancel(job_id)
            if job is None:
                raise FileNotFoundError(f"job not found: {job_id}")
            self._send_json(HTTPStatus.OK, job.summary_dict())
            return

        self._send_error_json(HTTPStatus.NOT_FOUND, f"unknown endpoint: {path}")

    def _start_cli_job(
        self,
        kind: str,
        subargs: list[str],
        *,
        allow_dirty: bool = False,
    ) -> Job:
        argv = self.ctx.cli_argv(subargs, allow_dirty=allow_dirty)
        display = ["sp-interop", *(["--allow-dirty"] if allow_dirty else []), *subargs]
        return self.ctx.jobs.start_job(
            kind,
            argv,
            cwd=self.ctx.repo_root,
            env=self.ctx.cli_env(),
            display_command=display,
        )


def create_server(
    *,
    port: int = 0,
    context: ServerContext | None = None,
) -> InteropHTTPServer:
    """Create a local-only HTTP+SSE server bound strictly to 127.0.0.1."""
    ctx = context if context is not None else ServerContext()
    return InteropHTTPServer(("127.0.0.1", port), ctx)


def serve_forever(
    *,
    port: int = 0,
    print_url: bool = False,
    open_browser: bool = False,
    context: ServerContext | None = None,
) -> int:
    """Run the HTTP+SSE server until interrupted or terminated."""
    server = create_server(port=port, context=context)
    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}"

    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)

    if print_url:
        print(url, flush=True)
    else:
        print(f"BIP-375 Interop UI listening on {url}", flush=True)

    if open_browser:
        import webbrowser
        webbrowser.open(url)

    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGINT, prev_sigint)
            signal.signal(signal.SIGTERM, prev_sigterm)
    return 0
