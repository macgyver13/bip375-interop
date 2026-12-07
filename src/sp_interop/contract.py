"""Provider contract: JSON lines over stdin/stdout, one persistent process each.

Field names match psbt-interop-lab's ``psbt-lab.adapter/0.2`` envelope so a later
rename converges the two. ``ProviderClient`` is the harness side; ``serve`` is the
loop every Python provider shim runs.
"""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Callable, Mapping, Sequence

from sp_interop.core.errors import InteropError
from sp_interop.core.worker import WorkerClient

PROTOCOL = "sp-interop.provider/0.1"
STATUSES = ("ok", "unsupported", "rejected", "crashed", "timeout")
FEATURES = (
    "global-share", "per-input-share", "co-owner", "sighash-default",
    "label-recipient", "bip376", "multi-recipient", "resolve-signs",
)
SCRIPT_TYPES = ("p2wpkh", "p2tr-keypath")
DEFAULT_TIMEOUT = 180


class ProviderRejected(InteropError):
    """Raised by a provider handler that refuses the request on its merits."""

    def __init__(self, cls: str, message: str) -> None:
        super().__init__(message)
        self.cls = cls
        self.message = message


def request(request_id: str, operation: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    return {"protocol": PROTOCOL, "id": request_id, "operation": operation,
            "payload": dict(payload)}


def response(
    request_id: Any,
    implementation: Mapping[str, Any],
    status: str,
    output: Mapping[str, Any] | None = None,
    error: tuple[str, str] | None = None,
) -> dict[str, Any]:
    if status not in STATUSES:
        raise ValueError(f"unknown status {status!r}")
    message: dict[str, Any] = {"protocol": PROTOCOL, "id": request_id,
                               "implementation": dict(implementation), "status": status}
    if status == "ok":
        message["output"] = dict(output or {})
    else:
        cls, text = error or (status, status)
        message["error"] = {"class": cls, "message": text}
    return message


@dataclass(frozen=True)
class Result:
    status: str
    output: Mapping[str, Any] | None = None
    error: Mapping[str, str] | None = None
    implementation: Mapping[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def _failure(status: str, cls: str, message: str) -> Result:
    return Result(status, error={"class": cls, "message": message})


class ProviderClient:
    """One long-lived provider process. Process death and timeouts become results."""

    def __init__(
        self,
        argv: Sequence[str],
        cwd: Path,
        env: Mapping[str, str] | None = None,
        stderr_log: Path | None = None,
    ) -> None:
        self.argv = tuple(argv)
        self.cwd = cwd
        self.env = dict(env or {})
        self.stderr_log = stderr_log
        self.capabilities: Mapping[str, Any] | None = None
        self.implementation: Mapping[str, Any] | None = None
        self._process: subprocess.Popen | None = None
        self._stdout_buffer = b""
        self._next_id = 0
        self._stderr_thread: threading.Thread | None = None
        self._stderr_lock = threading.Lock()
        self._stderr_tail_lines: list[str] = []

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def start(self, timeout: float = DEFAULT_TIMEOUT) -> Result:
        """Launch the process and negotiate ``hello``; a failed hello stops it."""

        if self._process is not None:
            raise InteropError("provider is already started")
        environment = os.environ.copy()
        environment.update(self.env)
        try:
            self._process = subprocess.Popen(
                list(self.argv), cwd=self.cwd, env=environment,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            return _failure("crashed", "launch-failed", str(exc))
        self._stdout_buffer = b""
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, args=(self._process,), daemon=True,
        )
        self._stderr_thread.start()
        result = self.call("hello", {}, timeout=timeout)
        if not result.ok:
            self.stop()
            return result
        capabilities = (result.output or {}).get("capabilities")
        if not isinstance(capabilities, dict):
            self.stop()
            return _failure("crashed", "protocol-error", "hello returned no capabilities")
        self.capabilities = capabilities
        self.implementation = result.implementation
        return result

    def call(self, operation: str, payload: Mapping[str, Any], timeout: float = DEFAULT_TIMEOUT) -> Result:
        process = self._process
        if process is None:
            return _failure("crashed", "not-running", "provider is not running")
        self._next_id += 1
        request_id = str(self._next_id)
        line = json.dumps(request(request_id, operation, payload), separators=(",", ":"))
        try:
            process.stdin.write(line.encode() + b"\n")
            process.stdin.flush()
        except (BrokenPipeError, OSError):
            return self._crashed(process, "provider closed its input")
        raw = self._read_line(process, timeout)
        if raw is None:
            # A late answer would desynchronize the stream, so the process goes.
            self.stop()
            return _failure("timeout", "timeout", f"{operation} timed out after {timeout}s")
        if not raw:
            return self._crashed(process, "provider exited without a response")
        try:
            message = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self._crashed(process, "provider emitted non-JSON output")
        if (not isinstance(message, dict) or message.get("protocol") != PROTOCOL
                or message.get("id") != request_id or message.get("status") not in STATUSES):
            return self._crashed(process, "provider response does not match the request envelope")
        implementation = message.get("implementation")
        if message["status"] == "ok":
            output = message.get("output")
            return Result("ok", output if isinstance(output, dict) else {}, None, implementation)
        error = message.get("error")
        if not isinstance(error, dict):
            error = {"class": message["status"], "message": message["status"]}
        return Result(message["status"], None, error, implementation)

    def stop(self) -> None:
        process, self._process = self._process, None
        if process is None:
            return
        try:
            process.stdin.close()
        except OSError:
            pass
        # A device provider's emulator child shares the provider's process group.
        WorkerClient._signal_group(process, signal.SIGTERM)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            WorkerClient._signal_group(process, signal.SIGKILL)
            process.wait()
        process.stdout.close()
        thread, self._stderr_thread = self._stderr_thread, None
        if thread is not None:
            thread.join(timeout=5)

    def stderr_tail(self) -> str:
        with self._stderr_lock:
            return "".join(self._stderr_tail_lines)

    def _crashed(self, process: subprocess.Popen, message: str) -> Result:
        self.stop()
        tail = self.stderr_tail().strip()
        detail = f"{message} (code={process.returncode})" + (f": {tail}" if tail else "")
        return _failure("crashed", "crashed", detail)

    def _read_line(self, process: subprocess.Popen, timeout: float) -> bytes | None:
        """One response line, b"" on EOF, None on timeout."""

        deadline = time.monotonic() + timeout
        while b"\n" not in self._stdout_buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                return None
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk:
                return b""
            self._stdout_buffer += chunk
        line, _, self._stdout_buffer = self._stdout_buffer.partition(b"\n")
        return line

    def _drain_stderr(self, process: subprocess.Popen) -> None:
        log_file = self.stderr_log.open("w") if self.stderr_log is not None else None
        try:
            for raw in process.stderr:
                line = raw.decode("utf-8", errors="replace")
                if log_file is not None:
                    log_file.write(line)
                    log_file.flush()
                with self._stderr_lock:
                    self._stderr_tail_lines.append(line)
                    del self._stderr_tail_lines[:-40]
        finally:
            if log_file is not None:
                log_file.close()

    def __enter__(self) -> "ProviderClient":
        return self

    def __exit__(self, *_args) -> None:
        self.stop()


def serve(
    handlers: Mapping[str, Callable[[dict], dict]],
    implementation: Mapping[str, Any],
    stdin: IO[str] | None = None,
    stdout: IO[str] | None = None,
) -> None:
    """Answer requests until EOF. Handlers return the ``output`` dict.

    Anything a handler or its libraries print would corrupt the protocol stream,
    so ``sys.stdout`` points at stderr while serving.
    """

    source = stdin if stdin is not None else sys.stdin
    original = sys.stdout
    sink = stdout if stdout is not None else original
    sys.stdout = sys.stderr
    try:
        for line in source:
            if line.strip():
                sink.write(json.dumps(_answer(line, handlers, implementation),
                                      separators=(",", ":")) + "\n")
                sink.flush()
    finally:
        sys.stdout = original


def _answer(line: str, handlers: Mapping[str, Callable[[dict], dict]],
            implementation: Mapping[str, Any]) -> dict[str, Any]:
    try:
        message = json.loads(line)
    except json.JSONDecodeError as exc:
        return response(None, implementation, "crashed", error=("protocol-error", str(exc)))
    if not isinstance(message, dict):
        return response(None, implementation, "crashed",
                        error=("protocol-error", "request must be an object"))
    request_id = message.get("id")
    if message.get("protocol") != PROTOCOL:
        return response(request_id, implementation, "unsupported",
                        error=("protocol-mismatch", f"expected {PROTOCOL}"))
    operation = message.get("operation")
    handler = handlers.get(operation) if isinstance(operation, str) else None
    if handler is None:
        return response(request_id, implementation, "unsupported",
                        error=("unsupported-operation", f"unsupported operation {operation!r}"))
    payload = message.get("payload")
    try:
        output = handler(payload if isinstance(payload, dict) else {})
    except ProviderRejected as exc:
        return response(request_id, implementation, "rejected", error=(exc.cls, exc.message))
    except Exception as exc:  # noqa: BLE001 - every handler failure is a reported crash
        return response(request_id, implementation, "crashed",
                        error=(type(exc).__name__, str(exc)))
    return response(request_id, implementation, "ok", output=output)
