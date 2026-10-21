"""Judge shim that wraps one psbt-interop-lab adapter (``psbt-lab.adapter/0.2``).

SP_PSBTLAB_MANIFEST names a psbt-lab adapter manifest (``psbt-lab.adapters/0.1``) and
SP_PSBTLAB_ADAPTER names the entry to run. The shim starts that adapter once,
negotiates its ``hello``, and answers the v2 contract with ``hello`` and ``judge``
only.

A parser adapter cannot assert BIP-375 validity, so the bridge only votes against a
PSBT. A native-parse or inspect rejection rejects, with the adapter's class and message.
A roundtrip that changes or drops a field rejects, and the reason names the field. A
known behaviour (interop_lab KNOWN_FINDINGS) rejects with its label in the reason. A
roundtrip that only adds fields, and a clean parse, are n/a.
"""

from __future__ import annotations

import base64
import json
import os
import select
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from bip375_interop.errors import InteropError
from bip375_interop.interop_lab import KNOWN_FINDINGS, _known_roundtrip_change, _unresolved
from bip375_interop.psbt_maps import FieldChange, semantic_diff

from ..contract import serve
from . import verdict

ADAPTER_PROTOCOL = "psbt-lab.adapter/0.2"
MANIFEST_SCHEMA = "psbt-lab.adapters/0.1"
ADAPTER_STATUSES = ("ok", "unsupported", "rejected", "crashed", "timeout")
ENV_MANIFEST = "SP_PSBTLAB_MANIFEST"
ENV_ADAPTER = "SP_PSBTLAB_ADAPTER"
DEFAULT_TIMEOUT_MS = 10_000
PSBT_STAGES = ("create", "contribute", "resolve", "sign", "finalize")
DIFF_LIST_LIMIT = 5
# An unfinalized PSBT is not an extraction failure: extraction simply does not apply to it.
NOT_FINALIZED = "extract.not_finalized"
LIBWALLY_UNRESOLVED = "libwally-rejects-unresolved"
NO_SEMANTIC_CHECK = "parses and roundtrips; no BIP-375 semantic check"


class AdapterCrash(Exception):
    """The adapter could not answer: it failed to start, exited, timed out or broke the envelope."""


@dataclass(frozen=True)
class AdapterSpec:
    id: str
    command: str
    args: tuple[str, ...]
    cwd: Path
    env: Mapping[str, str]
    timeout: float
    expected: Mapping[str, Any]


def load_spec(manifest: Path, adapter_id: str) -> AdapterSpec:
    try:
        value = json.loads(manifest.read_text())
    except (OSError, ValueError) as exc:
        raise AdapterCrash(f"cannot read psbt-lab manifest {manifest}: {exc}") from exc
    if not isinstance(value, dict) or value.get("schema") != MANIFEST_SCHEMA:
        raise AdapterCrash(f"{manifest} is not a {MANIFEST_SCHEMA} manifest")
    matches = [entry for entry in value.get("adapters", [])
               if isinstance(entry, dict) and entry.get("id") == adapter_id]
    if len(matches) != 1:
        raise AdapterCrash(f"{manifest} does not declare adapter {adapter_id!r} exactly once")
    entry = matches[0]
    command = entry.get("command")
    if not isinstance(command, str) or not command:
        raise AdapterCrash(f"adapter {adapter_id!r} has no command")
    # psbt-lab resolves a relative cwd against the manifest file, and defaults to its directory.
    return AdapterSpec(
        id=adapter_id, command=command, args=tuple(entry.get("args", [])),
        cwd=(manifest.parent / entry.get("cwd", ".")).resolve(), env=dict(entry.get("env", {})),
        timeout=entry.get("timeoutMs", DEFAULT_TIMEOUT_MS) / 1000,
        expected=entry.get("expected") or {},
    )


class LabAdapter:
    """One long-lived adapter process speaking psbt-lab.adapter/0.2 over JSON lines."""

    def __init__(self, spec: AdapterSpec) -> None:
        self.spec = spec
        self._process: subprocess.Popen | None = None
        self._buffer = b""
        self._next_id = 0

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def start(self) -> None:
        environment = os.environ.copy()
        environment.update(self.spec.env)
        try:
            self._process = subprocess.Popen(
                [self.spec.command, *self.spec.args], cwd=self.spec.cwd, env=environment,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            )
        except OSError as exc:
            raise AdapterCrash(f"cannot launch {self.spec.command}: {exc}") from exc

    def call(self, operation: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        """The adapter's reply with any status. Crashes, timeouts and bad envelopes raise."""

        if not self.running:
            raise AdapterCrash(f"{operation}: adapter is not running")
        process = self._process
        self._next_id += 1
        request_id = f"judge-{self._next_id}"
        line = json.dumps({"protocol": ADAPTER_PROTOCOL, "id": request_id,
                           "operation": operation, "payload": dict(payload)},
                          separators=(",", ":"))
        try:
            process.stdin.write(line.encode() + b"\n")
            process.stdin.flush()
        except OSError:
            self.close()
            raise AdapterCrash(f"{operation}: adapter closed its input") from None
        raw = self._read_line(process, self.spec.timeout)
        if raw is None:
            self.close()
            raise AdapterCrash(f"{operation} timed out after {self.spec.timeout}s")
        if not raw:
            self.close()
            raise AdapterCrash(f"{operation}: adapter exited without a response")
        try:
            reply = json.loads(raw)
        except ValueError:
            reply = None
        if not (isinstance(reply, dict) and reply.get("protocol") == ADAPTER_PROTOCOL
                and reply.get("id") == request_id and reply.get("status") in ADAPTER_STATUSES
                and isinstance(reply.get("implementation"), dict)):
            self.close()
            raise AdapterCrash(f"{operation}: reply does not match the request envelope")
        return reply

    def close(self) -> None:
        process, self._process = self._process, None
        if process is None:
            return
        try:
            process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        process.stdout.close()

    def _read_line(self, process: subprocess.Popen, timeout: float) -> bytes | None:
        """One reply line, b"" on EOF, None on timeout."""

        deadline = time.monotonic() + timeout
        fd = process.stdout.fileno()
        while b"\n" not in self._buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
                return None
            chunk = os.read(fd, 65536)
            if not chunk:
                return b""
            self._buffer += chunk
        line, _, self._buffer = self._buffer.partition(b"\n")
        return line


def _error_text(reply: Mapping[str, Any]) -> str:
    error = reply.get("error") or {}
    return f"{error.get('class')}: {error.get('message')}"


def _check_identity(expected: Mapping[str, Any], actual: Mapping[str, Any]) -> None:
    for key in ("name", "version", "sourceRevision", "artifactDigest"):
        if key in expected and expected[key] != actual.get(key):
            raise AdapterCrash(f"adapter {key} is {actual.get(key)!r}, manifest expects {expected[key]!r}")


def _unresolved_or_false(raw: bytes) -> bool:
    """interop_lab's unresolved check, false for a PSBT the harness parser cannot read."""

    try:
        return _unresolved(raw)
    except InteropError:
        return False


def _describe(change: FieldChange, kind: str) -> str:
    where = change.scope if change.index is None else f"{change.scope} {change.index}"
    return f"{where} {change.field} {kind}"


def _listing(changes: list[tuple[FieldChange, str]]) -> str:
    text = "; ".join(_describe(change, kind) for change, kind in changes[:DIFF_LIST_LIMIT])
    if len(changes) > DIFF_LIST_LIMIT:
        text += f"; and {len(changes) - DIFF_LIST_LIMIT} more"
    return text


class Bridge:
    """The judge the shim serves: one wrapped adapter, started on ``hello``."""

    def __init__(self, environment: Mapping[str, str]) -> None:
        self.environment = environment
        self.adapter_id = environment.get(ENV_ADAPTER, "")
        # Filled in place by hello, so every later response reports the adapter's identity.
        self.identity: dict[str, Any] = {"name": self.adapter_id, "version": None,
                                         "sourceRevision": None, "artifactDigest": None}
        self.adapter: LabAdapter | None = None
        self.operations: frozenset[str] = frozenset()
        self.script_types: list[str] = []

    def hello(self, _payload: Mapping[str, Any]) -> dict[str, Any]:
        if self.adapter is None:
            self._start()
        return {"capabilities": {
            "operations": ["hello", "judge"], "roles": ["judge"], "psbtVersions": [2],
            "scriptTypes": self.script_types, "features": [],
        }}

    def _start(self) -> None:
        manifest = self.environment.get(ENV_MANIFEST)
        if not manifest or not self.adapter_id:
            raise AdapterCrash(f"{ENV_MANIFEST} and {ENV_ADAPTER} must name a psbt-lab adapter")
        spec = load_spec(Path(manifest), self.adapter_id)
        adapter = LabAdapter(spec)
        adapter.start()
        try:
            reply = adapter.call("hello", {})
            if reply["status"] != "ok":
                raise AdapterCrash(f"hello {reply['status']}: {_error_text(reply)}")
            _check_identity(spec.expected, reply["implementation"])
        except AdapterCrash:
            adapter.close()
            raise
        self.identity.update(reply["implementation"])
        self.operations = frozenset((reply.get("output") or {}).get("operations", []))
        self.script_types = list((reply.get("output") or {}).get("scriptTypes", []))
        self.adapter = adapter

    def close(self) -> None:
        if self.adapter is not None:
            self.adapter.close()

    def judge(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        stage, psbt = payload.get("stage"), payload.get("psbt")
        if stage not in PSBT_STAGES or not isinstance(psbt, str):
            return verdict("n/a", f"{self.adapter_id} judges the PSBT stages only")
        try:
            raw = base64.b64decode(psbt, validate=True)
        except ValueError:
            return verdict("reject", f"{self.adapter_id}: psbt is not base64")

        # A parser adapter cannot assert BIP-375 validity, so a successful check is n/a.
        # Only failures reject: a native-parse rejection, or a changed or dropped field.
        checked: list[str] = []
        for operation in ("native-parse", "inspect"):
            if operation not in self.operations:
                continue
            reply = self._run(operation, {"psbt": psbt})
            if reply is None:
                continue
            if reply["status"] == "rejected":
                return verdict("reject", self._native_refusal(operation, reply, raw))
            checked.append(operation)

        note = None
        if "roundtrip" in self.operations:
            reply = self._run("roundtrip", {"psbt": psbt})
            if reply is not None and reply["status"] == "rejected":
                return verdict("reject", self._refusal("roundtrip", reply))
            if reply is not None:
                outcome = self._roundtrip_verdict(raw, reply.get("output") or {})
                if outcome is not None:
                    kind, reason = outcome
                    if kind == "reject":
                        return verdict("reject", reason)
                    note = reason
                checked.append("roundtrip")

        if stage == "finalize" and "extract" in self.operations:
            reply = self._run("extract", {"psbt": psbt})
            if reply is not None and reply["status"] == "ok":
                checked.append("extract")
            elif reply is not None and (reply.get("error") or {}).get("class") != NOT_FINALIZED:
                return verdict("reject", self._refusal("extract", reply))

        if note is not None:
            return verdict("n/a", note)
        if not checked:
            return verdict("n/a", f"{self.adapter_id} declares no operation that checks stage {stage}")
        return verdict("n/a", NO_SEMANTIC_CHECK)

    def _call(self, operation: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        if self.adapter is None:
            raise AdapterCrash(f"{operation}: hello has not started the adapter")
        return self.adapter.call(operation, payload)

    def _run(self, operation: str, payload: Mapping[str, Any]) -> dict[str, Any] | None:
        """The reply for ok and rejected, None when the adapter does not support the request."""

        reply = self._call(operation, payload)
        if reply["status"] == "unsupported":
            return None
        if reply["status"] in ("ok", "rejected"):
            return reply
        raise AdapterCrash(f"{operation} {reply['status']}: {_error_text(reply)}")

    def _refusal(self, operation: str, reply: Mapping[str, Any]) -> str:
        error = reply.get("error") or {}
        return f"{self.adapter_id}: {operation} rejected with {error.get('class')}: {error.get('message')}"

    def _native_refusal(self, operation: str, reply: Mapping[str, Any], raw: bytes) -> str:
        reason = self._refusal(operation, reply)
        # Same allowance as interop_lab: libwally refuses PSBTs with unresolved silent payment outputs.
        if operation == "native-parse" and self.adapter_id == "libwally" and _unresolved_or_false(raw):
            reason += f" (known behaviour {LIBWALLY_UNRESOLVED})"
        return reason

    def _roundtrip_verdict(self, before: bytes, output: Mapping[str, Any]) -> tuple[str, str] | None:
        """None when the PSBT survived intact, else ("reject" | "n/a", reason).

        A changed or dropped field rejects, and a known behaviour rejects with its label.
        Added fields alone are n/a: the reason names them.
        """

        try:
            after = base64.b64decode(output.get("psbt") or "", validate=True)
            diff = semantic_diff(before, after)
        except (ValueError, InteropError) as exc:
            # The harness parser is stricter than some adapters (BIP-375 field sizes), so a
            # PSBT it cannot read is a rejection, not a crash of the shim.
            return "reject", f"{self.adapter_id}: roundtrip cannot be compared: {exc}"
        if not (diff.added or diff.removed or diff.modified):
            return None
        all_changes = [(c, "added") for c in diff.added] + [(c, "removed") for c in diff.removed] \
            + [(c, "modified") for c in diff.modified]
        known = _known_roundtrip_change(self.adapter_id, before, after)
        if known in KNOWN_FINDINGS:
            return "reject", (f"{self.adapter_id}: roundtrip changed {_listing(all_changes)} "
                              f"(known behaviour {known})")
        if diff.removed or diff.modified:
            changed = [(c, k) for c, k in all_changes if k != "added"]
            return "reject", (f"{self.adapter_id}: roundtrip changed {_listing(changed)}; "
                              "not a known roundtrip change")
        return "n/a", (f"{self.adapter_id}: roundtrip changed {_listing(all_changes)}; "
                       "no BIP-375 semantic check")


def main() -> None:
    bridge = Bridge(os.environ)
    try:
        serve({"hello": bridge.hello, "judge": bridge.judge}, bridge.identity)
    finally:
        bridge.close()


if __name__ == "__main__":
    main()
