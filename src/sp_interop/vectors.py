"""Tier 0: the BIP-375 test vectors against every installed provider.

Three parts. In the judge tier every judge votes on every ``valid`` and ``invalid``
vector. In the task tier every ``sign`` and ``fail_sign`` vector goes to every
provider that claims ``sign``, or whose ``resolve`` also signs, holding the vector wallet: it must refuse the second,
and should sign the first or say why it will not. In the role tier each ``workflows`` step is replayed against
every provider that claims the step's role, and the result is compared semantically
with the step's expected PSBT (or transaction). All produce ordinary report cases,
so the GUI and the findings rules read them like any other run.
"""

from __future__ import annotations

import base64
import json
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from embit.transaction import Transaction

from bip375_interop.checkouts import inspect_checkout
from bip375_interop.errors import InteropError
from bip375_interop.psbt_maps import PsbtMap, parse_psbt

from . import findings as findings_module
from .commitment import commitment
from .contract import ProviderClient, Result
from .findings import Finding
from .manifest import ProviderEntry, Registry
from .report import build_report
from .roles import Role, operation_for

VECTORS_FILE = Path("bip-0375/bip375_test_vectors.json")
REFERENCE = "bip375-reference"
WORKFLOW_ROLES = (Role.CREATE, Role.CONTRIBUTE, Role.RESOLVE, Role.SIGN, Role.FINALIZE, Role.EXTRACT)
RESULTS = ("pass", "differs", "fail", "unsupported")
DEVICE_TIMEOUT = 300

# PSBT key types this module reads, by map.
_GLOBAL_SHARE, _GLOBAL_DLEQ = 0x07, 0x08
_IN_WITNESS_UTXO, _IN_PARTIAL_SIG, _IN_SIGHASH, _IN_BIP32 = 0x01, 0x02, 0x03, 0x06
_IN_TXID, _IN_VOUT, _IN_SEQUENCE, _IN_TAP_BIP32 = 0x0E, 0x0F, 0x10, 0x16
_IN_TAP_KEY_SIG, _IN_TAP_SCRIPT_SIG, _IN_SHARE, _IN_DLEQ = 0x13, 0x14, 0x1D, 0x1E
_OUT_AMOUNT, _OUT_SCRIPT, _OUT_SP_INFO, _OUT_SP_LABEL = 0x03, 0x04, 0x09, 0x0A
# Fields whose value depends on aux randomness (DLEQ proofs, Schnorr signatures):
# compared by presence here and by verification through the reference judge.
_RANDOMIZED = {"global": {_GLOBAL_DLEQ}, "input": {_IN_DLEQ, _IN_TAP_KEY_SIG, _IN_TAP_SCRIPT_SIG}}
_SIGNATURES = (_IN_PARTIAL_SIG, _IN_TAP_KEY_SIG)


class VectorError(InteropError):
    """A vector step the harness cannot express as a provider request."""


# Semantic comparison


@dataclass(frozen=True)
class Difference:
    scope: str                  # "global", "input[1]", "output[0]", "inputs" or "outputs"
    key: str                    # full key bytes as hex; "" for a count difference
    kind: str                   # "missing" | "extra" | "value" | "count"
    expected: str | None = None
    actual: str | None = None

    def __str__(self) -> str:
        field = f"field {self.key}" if self.key else "count"
        if self.kind == "missing":
            return f"{self.scope}: {field} missing"
        if self.kind == "extra":
            return f"{self.scope}: {field} extra = {self.actual}"
        return f"{self.scope}: {field} differs: expected {self.expected}, got {self.actual}"


def compare(expected: bytes, actual: bytes) -> list[Difference]:
    """Field differences between two PSBTs, map by map.

    Field order is not significant. Every field must be present on both sides;
    values must be equal except for the randomized fields (DLEQ proofs and
    Schnorr signatures), which only have to be present.
    """

    want, got = parse_psbt(expected), parse_psbt(actual)
    differences = _compare_map("global", want.globals, got.globals, _RANDOMIZED["global"])
    for name, want_maps, got_maps in (("input", want.inputs, got.inputs),
                                      ("output", want.outputs, got.outputs)):
        if len(want_maps) != len(got_maps):
            differences.append(Difference(f"{name}s", "", "count", str(len(want_maps)), str(len(got_maps))))
        for index, (want_map, got_map) in enumerate(zip(want_maps, got_maps)):
            differences += _compare_map(f"{name}[{index}]", want_map, got_map,
                                        _RANDOMIZED.get(name, set()))
    return differences


def _compare_map(scope: str, want: PsbtMap, got: PsbtMap, randomized: set[int]) -> list[Difference]:
    want_fields = {entry.key: entry for entry in want.entries}
    got_fields = {entry.key: entry for entry in got.entries}
    differences = []
    for key, entry in want_fields.items():
        if key not in got_fields:
            differences.append(Difference(scope, key.hex(), "missing", entry.value.hex()))
        elif entry.key_type not in randomized and got_fields[key].value != entry.value:
            differences.append(Difference(scope, key.hex(), "value", entry.value.hex(),
                                          got_fields[key].value.hex()))
    for key, entry in got_fields.items():
        if key not in want_fields:
            differences.append(Difference(scope, key.hex(), "extra", None, entry.value.hex()))
    return differences


# Vectors and workflow steps


def default_path(registry: Registry) -> Path:
    checkout = registry.config.checkouts.get(REFERENCE)
    if checkout is None:
        raise VectorError(f"checkout {REFERENCE} is not configured; pass --vectors")
    return checkout.path / VECTORS_FILE


def hoist_task(vectors: dict) -> int:
    """Move each vector's ``supplementary.task`` to its top-level ``task``; return how many moved.

    The top-level ``task`` is canonical: it says what a consumer must do with the vector,
    while ``supplementary`` only holds fixture data. Older files nest it.
    """

    moved = 0
    for section in ("valid", "invalid", "workflows"):
        for vector in vectors.get(section, []):
            supplementary = vector.get("supplementary") or {}
            if "task" not in vector and "task" in supplementary:
                vector["task"] = supplementary.pop("task")
                moved += 1
    return moved


def load_vectors(path: Path) -> dict:
    try:
        vectors = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise VectorError(f"cannot read vectors {path}: {exc}") from exc
    hoist_task(vectors)
    return vectors


@dataclass(frozen=True)
class Step:
    id: str                     # "workflow1-step3": workflow and step, both counted from 1
    workflow: str
    vector: Mapping[str, Any]
    role: Role | None           # None for a Creator step, which the create role covers
    workflow_no: int
    step_no: int

    @property
    def task(self) -> str:
        return self.vector["task"]

    @property
    def label(self) -> str:
        return f"Workflow {self.workflow_no} step {self.step_no}: {_clip(self.vector['description'])}"


def _clip(text: str, limit: int = 80) -> str:
    return text if len(text) <= limit else text[:limit - 3] + "..."


def workflow_steps(vectors: Mapping[str, Any]) -> list[Step]:
    """The ``workflows`` steps grouped by the workflow their description names."""

    steps: list[Step] = []
    counts: dict[str, int] = {}
    for vector in vectors["workflows"]:
        name = vector["description"].split(":", 1)[0]
        counts[name] = counts.get(name, 0) + 1
        workflow = list(counts).index(name) + 1
        steps.append(Step(f"workflow{workflow}-step{counts[name]}", name, vector, _step_role(vector),
                          workflow, counts[name]))
    return steps


def _step_role(vector: Mapping[str, Any]) -> Role | None:
    task = vector["task"]
    if task == "create":
        return None
    if task == "update":
        return Role.CREATE
    if task in ("finalize", "extract"):
        return Role(task)
    if task != "sign":
        raise VectorError(f"unknown workflow task {task!r}")
    before = parse_psbt(base64.b64decode(vector["psbt"]))
    after = parse_psbt(base64.b64decode(vector["expected"]["psbt"]))
    if _resolved(after) and not _resolved(before):
        return Role.RESOLVE
    return Role.SIGN if _signature_count(after) > _signature_count(before) else Role.CONTRIBUTE


def _resolved(psbt) -> bool:
    return all(item.get(bytes([_OUT_SCRIPT])) for item in psbt.outputs
               if item.get(bytes([_OUT_SP_INFO])) is not None)


def _signature_count(psbt) -> int:
    return sum(1 for item in psbt.inputs for entry in item.entries if entry.key_type in _SIGNATURES)


def _share_count(psbt, key_type: int, maps: Iterable[PsbtMap]) -> int:
    return sum(1 for item in maps for entry in item.entries if entry.key_type == key_type)


def manifest_from_psbt(raw: bytes) -> dict:
    """The coordinator manifest (``coordination.build_manifest`` shape) an Updater
    result describes: every input's outpoint, UTXO, sequence and derivations, and
    every output's amount and SP info or script."""

    psbt = parse_psbt(raw)
    if psbt.globals.get(b"\x03") is not None:
        raise VectorError("the coordinator manifest has no fallback locktime field")
    inputs = []
    for index, item in enumerate(psbt.inputs):
        utxo = item.get(bytes([_IN_WITNESS_UTXO]))
        if utxo is None:
            # TODO: a non_witness_utxo-only input needs prev_tx_hex and an output lookup.
            raise VectorError(f"input {index} has no witness UTXO")
        script_length = utxo[8]
        inp = {
            "txid": item.get(bytes([_IN_TXID]))[::-1].hex(),     # display order
            "vout": int.from_bytes(item.get(bytes([_IN_VOUT])), "little"),
            "amount_sat": int.from_bytes(utxo[:8], "little"),
            "script_pubkey_hex": utxo[9:9 + script_length].hex(),
            "sequence": int.from_bytes(item.get(bytes([_IN_SEQUENCE])) or b"\xff" * 4, "little"),
            "bip32_derivations": [
                {"pubkey_hex": entry.key_data.hex(), "master_fingerprint_hex": entry.value[:4].hex(),
                 "path": [int.from_bytes(entry.value[n:n + 4], "little")
                          for n in range(4, len(entry.value), 4)]}
                for entry in item.entries if entry.key_type == _IN_BIP32
            ],
        }
        sighash = item.get(bytes([_IN_SIGHASH]))
        # Default when the vector sets none: spdk-coordinator requires the field.
        inp["sighash_type"] = int.from_bytes(sighash, "little") if sighash is not None else 1
        inputs.append(inp)
    recipients = []
    for index, item in enumerate(psbt.outputs):
        amount = int.from_bytes(item.get(bytes([_OUT_AMOUNT])), "little")
        info = item.get(bytes([_OUT_SP_INFO]))
        if item.get(bytes([_OUT_SP_LABEL])) is not None:
            raise VectorError(f"output {index} carries a label, which the manifest cannot express")
        if info is not None:
            recipients.append({"amount_sat": amount, "scan_pubkey_hex": info[:33].hex(),
                               "spend_pubkey_hex": info[33:].hex()})
        else:
            recipients.append({"amount_sat": amount,
                               "script_pubkey_hex": item.get(bytes([_OUT_SCRIPT])).hex()})
    last = inputs[-1]["bip32_derivations"] if inputs else []
    return {"network": "regtest", "scan_sk_hex": "11" * 32,
            "spend_pubkey_hex": last[0]["pubkey_hex"] if last else
            "0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798",
            "inputs": inputs, "recipients": recipients, "fee_rate_sat_per_vb": 2}


def step_wallet(step: Step, wallets: Sequence[Mapping[str, str]]) -> str:
    """Mnemonic of the vector wallet that owns the inputs a signer step holds keys for."""

    psbt = parse_psbt(base64.b64decode(step.vector["psbt"]))
    by_fingerprint = {wallet["fingerprint"]: wallet["mnemonic"] for wallet in wallets}
    owners = set()
    for held in step.vector["supplementary"]["inputs"]:
        if not held.get("private_key"):
            continue
        item = psbt.inputs[held["input_index"]]
        owners |= {_fingerprint(entry) for entry in item.entries if entry.key_type in (_IN_BIP32, _IN_TAP_BIP32)}
    mnemonics = {by_fingerprint[fp] for fp in owners if fp in by_fingerprint}
    if len(mnemonics) != 1:
        raise VectorError(f"{step.id}: held inputs do not belong to exactly one vector wallet")
    return mnemonics.pop()


def _fingerprint(entry) -> str:
    """Master fingerprint of a BIP32 or taproot BIP32 derivation value."""

    if entry.key_type == _IN_TAP_BIP32:
        # Leaf hash count (a compact size, always one byte here), the hashes, then the origin.
        start = 1 + 32 * entry.value[0]
        return entry.value[start:start + 4].hex()
    return entry.value[:4].hex()


def task_steps(vectors: Mapping[str, Any]) -> list[Step]:
    """The ``sign`` and ``fail_sign`` vectors, as signer steps."""

    return [Step(f"vector-{kind}-{index}-sign", kind, vector, Role.SIGN, 0, index)
            for kind in ("valid", "invalid") for index, vector in enumerate(vectors[kind])
            if vector["task"] in ("sign", "fail_sign")]


def step_needs(step: Step) -> tuple[tuple[Role, ...], tuple[str, ...]]:
    """Extra roles and features a provider needs to play a signer step."""

    before = parse_psbt(base64.b64decode(step.vector["psbt"]))
    after = parse_psbt(base64.b64decode(step.vector["expected"]["psbt"]))
    roles: list[Role] = []
    features: list[str] = []
    adds_global = (_share_count(after, _GLOBAL_SHARE, [after.globals])
                   > _share_count(before, _GLOBAL_SHARE, [before.globals]))
    adds_input = (_share_count(after, _IN_SHARE, after.inputs)
                  > _share_count(before, _IN_SHARE, before.inputs))
    if adds_global:
        features.append("global-share")
    if adds_input:
        features.append("per-input-share")
    held = [inp for inp in step.vector["supplementary"]["inputs"] if inp.get("private_key")]
    if len(held) < len(after.inputs):
        features.append("co-owner")
    if step.role is Role.RESOLVE and (adds_global or adds_input
                                      or _signature_count(after) > _signature_count(before)):
        # Resolving with the step's own shares and signatures takes a key holder,
        # not a coordinator that resolves from shares already present.
        roles.append(Role.SIGN)
    return tuple(roles), tuple(features)


def txid(tx_hex: str) -> str:
    return Transaction.from_string(tx_hex).txid().hex()


# Provider pool


class Pool:
    """One started client per provider, restarted when a call left it dead."""

    def __init__(self, registry: Registry, log_dir: Path | None = None) -> None:
        self.registry = registry
        self.log_dir = log_dir
        self.clients: dict[str, ProviderClient] = {}
        self.failures: dict[str, Result] = {}

    def get(self, provider_id: str) -> ProviderClient | Result:
        client = self.clients.get(provider_id)
        if client is not None and client.running:
            return client
        entry = self.registry.get(provider_id)
        if not entry.installed:
            return Result("unsupported", error={"class": "not-installed", "message": entry.reason or ""})
        argv, cwd, env = self.registry.launch_argv_env(entry.manifest)
        log = self.log_dir / f"{provider_id}.stderr.log" if self.log_dir is not None else None
        client = ProviderClient(argv, cwd, env, stderr_log=log)
        result = client.start()
        if not result.ok:
            self.failures[provider_id] = result
            return result
        self.clients[provider_id] = client
        return client

    def close(self) -> None:
        for client in self.clients.values():
            client.stop()
        self.clients.clear()


def _error_text(result: Result) -> str:
    error = result.error or {}
    return f"{result.status}: {error.get('class')}: {error.get('message')}"


def _timeout(registry: Registry, provider_id: str) -> int:
    return DEVICE_TIMEOUT if registry.get(provider_id).manifest.kind == "device" else 180


def collect_votes(pool: Pool, judges: Sequence[str], payload: Mapping[str, Any]) -> list[dict]:
    votes = []
    for judge in judges:
        client = pool.get(judge)
        result = client if isinstance(client, Result) else client.call("judge", payload)
        if result.ok:
            output = result.output or {}
            votes.append({"judge": judge, "verdict": output.get("verdict"),
                          "reason": output.get("reason")})
        else:
            votes.append({"judge": judge, "verdict": "error", "reason": _error_text(result)})
    return votes


def _split(votes: Sequence[Mapping[str, Any]]) -> tuple[list[str], list[str]]:
    accepting = [vote["judge"] for vote in votes if vote["verdict"] == "accept"]
    rejecting = [vote["judge"] for vote in votes if vote["verdict"] == "reject"]
    return accepting, rejecting


def split_findings(case_id: str, votes: Sequence[Mapping[str, Any]], expected: str | None,
                   provider: str | None = None, role: str = "judge", hop: int = 1) -> list[Finding]:
    """One ``judge-split`` per judge on the wrong side of a split vote.

    The right side is ``expected`` when the vector fixes it, otherwise the reference
    judge's verdict, otherwise the majority. A split on a provider's output is
    attributed to that provider (``provider``); a split on a vector to the judge.
    """

    accepting, rejecting = _split(votes)
    if not (accepting and rejecting):
        return []
    if expected is None:
        expected = next((v["verdict"] for v in votes if v["judge"] == REFERENCE
                         and v["verdict"] in ("accept", "reject")), None)
    if expected is None:
        expected = "accept" if len(accepting) >= len(rejecting) else "reject"
    agreeing, dissenting = (accepting, rejecting) if expected == "accept" else (rejecting, accepting)
    reasons = {vote["judge"]: vote["reason"] for vote in votes}
    verb = "rejects" if expected == "accept" else "accepts"
    return [Finding("judge-split", provider or judge, role, hop,
                    f"{case_id}: {judge} {verb} ({reasons[judge]}); {', '.join(agreeing)} {expected}",
                    case_id)
            for judge in dissenting]


# Judge tier


def judge_case(kind: str, index: int, vector: Mapping[str, Any], pool: Pool,
               judges: Sequence[str]) -> tuple[dict, list[Finding]]:
    case_id = f"vector-{kind}-{index}"
    task = vector.get("task")
    stage = "finalize" if task == "finalize" else "sign"
    # A `checks` list scopes a vector to some checks. An invalid PSBT must still be rejected
    # by a complete validator, but a valid one may fail checks outside its scope.
    comparable = "checks" not in vector or kind == "invalid"
    expected = ("accept" if kind == "valid" else "reject") if comparable else "not comparable"
    votes = collect_votes(pool, judges, {"psbt": vector["psbt"], "stage": stage})
    for vote in votes:
        if vote["verdict"] == "error":
            vote["agreement"] = "error"
        elif vote["verdict"] not in ("accept", "reject"):
            vote["agreement"] = "n/a"
        elif not comparable:
            vote["agreement"] = "not comparable"
        else:
            vote["agreement"] = "agree" if vote["verdict"] == expected else "disagree"
    found = []
    for vote in votes:
        if vote["verdict"] == "error":
            found.append(Finding("provider-error", vote["judge"], "judge", 1, vote["reason"], case_id))
    found += split_findings(case_id, votes, expected if comparable else None)
    accepting, rejecting = _split(votes)
    if kind == "valid" and comparable and rejecting and not accepting:
        found.append(Finding("all-judges-reject", ",".join(rejecting), "judge", 1,
                             f"{case_id}: every voting judge rejects a valid vector", case_id))
    case = {
        "id": case_id, "seed": None, "spec": None, "kind": kind,
        "label": f"BIP-375 {kind} vector {index}: {_clip(vector['description'])}",
        "description": vector["description"], "task": task, "expected": expected,
        "checks": vector.get("checks"),
        "hops": [{"n": 1, "role": "judge", "operation": "judge", "provider": None, "stage": stage,
                  "status": "ok", "artifact": None, "invariants": {"ok": True, "failures": []},
                  "votes": votes}],
        "final": None,
    }
    return case, found


# Role tier


@dataclass
class _Hop:
    provider: str
    role: Role
    result: str
    status: str
    reason: str | None = None
    differences: tuple[str, ...] = ()
    output: Mapping[str, Any] | None = None


class RoleRunner:
    def __init__(self, pool: Pool, registry: Registry, subjects: Sequence[str],
                 judges: Sequence[str], wallets: Sequence[Mapping[str, str]],
                 artifacts: Path | None = None) -> None:
        self.pool = pool
        self.registry = registry
        self.subjects = subjects
        self.judges = judges
        self.wallets = wallets
        self.artifacts = artifacts
        self.task_operations: dict[str, str] = {}

    def run(self, steps: Sequence[Step]) -> list[tuple[dict, list[Finding]]]:
        results = []
        for position, step in enumerate(steps):
            if step.role is None:
                covered = next((s.id for s in steps[position + 1:] if s.workflow == step.workflow), None)
                results.append(({
                    "id": step.id, "seed": None, "spec": None, "kind": "workflow",
                    "label": step.label, "description": step.vector["description"], "task": step.task,
                    "covered_by": covered, "hops": [], "final": None,
                }, []))
                continue
            results.append(self.step_case(step))
        return results

    def run_tasks(self, steps: Sequence[Step]) -> list[tuple[dict, list[Finding]]]:
        for provider_id in self.subjects:
            manifest = self.registry.get(provider_id).manifest
            if Role.SIGN in manifest.roles:
                self.task_operations[provider_id] = operation_for(Role.SIGN)
            elif Role.RESOLVE in manifest.roles and "resolve-signs" in manifest.features:
                # A sole-owner signer (SeedSigner) only resolves, and its resolve also signs.
                self.task_operations[provider_id] = operation_for(Role.RESOLVE)
        signers = list(self.task_operations)
        results = []
        for step in steps:
            case, found = self.step_case(step, signers, self.sign_task)
            case.update(kind="task", label=f"BIP-375 {step.workflow} vector {step.step_no} ({step.task}): "
                                            f"{_clip(step.vector['description'])}")
            results.append((case, found))
        return results

    def step_case(self, step: Step, subjects: Sequence[str] | None = None,
                  play=None) -> tuple[dict, list[Finding]]:
        hops: list[dict] = []
        found: list[Finding] = []
        for provider_id in self.subjects if subjects is None else subjects:
            hop = (play or self.play)(step, provider_id)
            n = len(hops) + 1
            entry = {"n": n, "role": step.role.value, "operation": operation_for(step.role),
                     "provider": provider_id, "status": hop.status, "result": hop.result,
                     "reason": hop.reason, "differences": list(hop.differences),
                     "artifact": None, "invariants": {"ok": True, "failures": []}, "votes": []}
            if hop.output is not None and "psbt" in hop.output:
                entry["votes"] = hop.output["votes"]
                entry["artifact"] = self._write(step, n, hop, hop.output["psbt"], "psbt")
            elif hop.output is not None and "tx" in hop.output:
                entry["artifact"] = self._write(step, n, hop, hop.output["tx"], "tx")
            if hop.result == "fail":
                if hop.status != "ok":
                    found.append(Finding("provider-error", provider_id, step.role.value, n,
                                         f"{step.id}: {hop.reason}", step.id))
                else:
                    entry["invariants"] = {"ok": False, "failures": [hop.reason]}
                    found.append(Finding("invariant-violation", provider_id, step.role.value, n,
                                         f"{step.id}: {hop.reason}", step.id))
            found += split_findings(step.id, entry["votes"], None, provider_id, step.role.value, n)
            hops.append(entry)
        case = {"id": step.id, "seed": None, "spec": None, "kind": "workflow", "label": step.label,
                "description": step.vector["description"], "task": step.task,
                "hops": hops, "final": None}
        return case, found

    def play(self, step: Step, provider_id: str) -> _Hop:
        role = step.role
        manifest = self.registry.get(provider_id).manifest
        if role not in manifest.roles:
            return _Hop(provider_id, role, "unsupported", "unsupported", f"does not claim {role.value}")
        client = self.pool.get(provider_id)
        if isinstance(client, Result):
            return _Hop(provider_id, role, "fail", client.status, _error_text(client))
        timeout = _timeout(self.registry, provider_id)
        expected = step.vector["expected"]
        try:
            if role is Role.CREATE:
                payload = {"manifest": manifest_from_psbt(base64.b64decode(expected["psbt"]))}
            elif role in (Role.CONTRIBUTE, Role.RESOLVE, Role.SIGN):
                needed_roles, needed_features = step_needs(step)
                missing = [r.value for r in needed_roles if r not in manifest.roles]
                features = client.capabilities.get("features", [])
                missing += [f for f in needed_features if f not in features]
                if missing:
                    return _Hop(provider_id, role, "unsupported", "unsupported",
                                f"needs {', '.join(missing)}")
                reset = client.call("reset", {"mnemonic": step_wallet(step, self.wallets),
                                              "network": "regtest"}, timeout=timeout)
                if not reset.ok:
                    return _Hop(provider_id, role, "fail", reset.status, "reset " + _error_text(reset))
                payload = {"psbt": step.vector["psbt"],
                           "commitment": commitment(base64.b64decode(step.vector["psbt"]))}
            else:
                payload = {"psbt": step.vector["psbt"]}
        except VectorError as exc:
            return _Hop(provider_id, role, "unsupported", "unsupported", str(exc))
        result = client.call(operation_for(role), payload, timeout=timeout)
        if result.status == "unsupported":
            return _Hop(provider_id, role, "unsupported", "unsupported", _error_text(result))
        if not result.ok:
            return _Hop(provider_id, role, "fail", result.status, _error_text(result))
        output = dict(result.output or {})
        if role is Role.EXTRACT:
            return self._extracted(step, provider_id, output)
        return self._judged(step, provider_id, output)

    def sign_task(self, step: Step, provider_id: str) -> _Hop:
        """Sign a ``sign`` or ``fail_sign`` vector holding its wallet: sign the first, refuse the second."""

        client = self.pool.get(provider_id)
        if isinstance(client, Result):
            return _Hop(provider_id, Role.SIGN, "fail", client.status, _error_text(client))
        timeout = _timeout(self.registry, provider_id)
        try:
            mnemonic = step_wallet(step, self.wallets)
        except VectorError:
            # The vector names no key a wallet holds (often its point): hold the first wallet,
            # which also owns the vectors' silent payment keys.
            mnemonic = self.wallets[0]["mnemonic"]
        reset = client.call("reset", {"mnemonic": mnemonic, "network": "regtest"}, timeout=timeout)
        if not reset.ok:
            return _Hop(provider_id, Role.SIGN, "fail", reset.status, "reset " + _error_text(reset))
        raw = base64.b64decode(step.vector["psbt"])
        operation = self.task_operations.get(provider_id, operation_for(Role.SIGN))
        result = client.call(operation, {"psbt": step.vector["psbt"], "commitment": commitment(raw)},
                             timeout=timeout)
        must_sign = step.task == "sign"
        if result.status == "unsupported":
            return _Hop(provider_id, Role.SIGN, "unsupported", "unsupported", _error_text(result))
        if result.status == "rejected":
            if must_sign:
                # `sign` names a valid snapshot, not one every signer must sign as is: one may
                # wait for output scripts, say. Recorded, not failed.
                return _Hop(provider_id, Role.SIGN, "differs", "ok", "refused a valid vector: " + _error_text(result))
            return _Hop(provider_id, Role.SIGN, "pass", "ok", "refused: " + _error_text(result))
        if not result.ok:
            return _Hop(provider_id, Role.SIGN, "fail", result.status, _error_text(result))
        output = dict(result.output or {})
        try:
            signed = _signature_count(parse_psbt(base64.b64decode(output["psbt"]))) > _signature_count(parse_psbt(raw))
        except Exception as exc:  # noqa: BLE001 - an unparseable result is a failure
            return _Hop(provider_id, Role.SIGN, "fail", "ok", f"output does not parse: {exc}")
        output["votes"] = collect_votes(self.pool, self.judges, {"psbt": output["psbt"], "stage": "sign"})
        if not must_sign:
            if signed:
                return _Hop(provider_id, Role.SIGN, "fail", "ok", "signed a vector it must refuse", output=output)
            return _Hop(provider_id, Role.SIGN, "differs", "ok",
                        "returned the PSBT without refusing or signing", output=output)
        reference = next((v for v in output["votes"] if v["judge"] == REFERENCE), None)
        if reference is not None and reference["verdict"] == "reject":
            return _Hop(provider_id, Role.SIGN, "fail", "ok",
                        f"{REFERENCE} rejects the output: {reference['reason']}", output=output)
        return _Hop(provider_id, Role.SIGN, "pass", "ok", None if signed else "added no signature", output=output)

    def _extracted(self, step: Step, provider_id: str, output: dict) -> _Hop:
        tx, want = output.get("tx", ""), step.vector["expected"]["tx"]
        if tx == want:
            return _Hop(provider_id, Role.EXTRACT, "pass", "ok", output=output)
        try:
            same_txid = txid(tx) == txid(want)
        except Exception:  # noqa: BLE001 - an unparseable transaction is a failure
            same_txid = False
        if same_txid:
            return _Hop(provider_id, Role.EXTRACT, "differs", "ok",
                        "same txid, different witness", output=output)
        return _Hop(provider_id, Role.EXTRACT, "fail", "ok",
                    "extracted transaction differs from expected tx", output=output)

    def _judged(self, step: Step, provider_id: str, output: dict) -> _Hop:
        role = step.role
        try:
            differences = tuple(str(d) for d in compare(
                base64.b64decode(step.vector["expected"]["psbt"]), base64.b64decode(output["psbt"])))
        except Exception as exc:  # noqa: BLE001 - an unparseable result is a failure
            return _Hop(provider_id, role, "fail", "ok", f"output does not parse: {exc}")
        output["votes"] = collect_votes(self.pool, self.judges,
                                        {"psbt": output["psbt"], "stage": role.value})
        reference = next((v for v in output["votes"] if v["judge"] == REFERENCE), None)
        verdict = reference["verdict"] if reference is not None else None
        if verdict == "reject":
            return _Hop(provider_id, role, "fail", "ok",
                        f"{REFERENCE} rejects the output: {reference['reason']}", differences, output)
        if not differences:
            return _Hop(provider_id, role, "pass", "ok", output=output)
        if verdict == "accept":
            return _Hop(provider_id, role, "differs", "ok",
                        f"{len(differences)} field difference(s), {REFERENCE} accepts",
                        differences, output)
        return _Hop(provider_id, role, "fail", "ok",
                    f"{len(differences)} field difference(s) and no reference verdict",
                    differences, output)

    def _write(self, step: Step, n: int, hop: _Hop, value: str, suffix: str) -> str | None:
        if self.artifacts is None:
            return None
        path = self.artifacts / step.id / f"{n:02d}-{hop.role.value}-{hop.provider}.{suffix}"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value + "\n")
        return str(path)


# The run


def judges_of(registry: Registry, only: Iterable[str] | None = None) -> list[str]:
    """Installed providers claiming ``judge``, restricted to ``only`` when given."""

    allowed = set(only) if only is not None else None
    return [entry.manifest.id for entry in registry.installed()
            if Role.JUDGE in entry.manifest.roles
            and (allowed is None or entry.manifest.id in allowed)]


def role_subjects(registry: Registry, only: Iterable[str] | None = None) -> list[str]:
    """Installed providers claiming at least one workflow role."""

    allowed = set(only) if only is not None else None
    return [entry.manifest.id for entry in registry.installed()
            if set(entry.manifest.roles) & set(WORKFLOW_ROLES)
            and (allowed is None or entry.manifest.id in allowed)]


def summary_block(path: Path, vectors: Mapping[str, Any], cases: Sequence[Mapping[str, Any]],
                  subjects: Sequence[str], judges: Sequence[str]) -> dict:
    roles: dict[str, dict[str, dict[str, int]]] = {
        provider: {role.value: dict.fromkeys(RESULTS, 0) for role in WORKFLOW_ROLES}
        for provider in subjects
    }
    agreement = {judge: dict.fromkeys(("agree", "disagree", "n/a", "not comparable", "error"), 0)
                 for judge in judges}
    for case in cases:
        for hop in case["hops"]:
            if case["kind"] in ("workflow", "task"):
                roles[hop["provider"]][hop["role"]][hop["result"]] += 1
            else:
                for vote in hop["votes"]:
                    agreement[vote["judge"]][vote["agreement"]] += 1
    return {"path": str(path), "version": vectors.get("version"), "roles": roles, "judges": agreement}


def role_verdicts(block: Mapping[str, Any], entry: ProviderEntry) -> dict[str, str]:
    """For each role the manifest claims: holds, fails or untested."""

    verdicts = {}
    provider = entry.manifest.id
    for role in entry.manifest.roles:
        if role is Role.JUDGE:
            counts = block["judges"].get(provider)
            if counts is None or not (counts["agree"] + counts["disagree"]):
                verdicts[role.value] = "untested"
            else:
                verdicts[role.value] = "fails" if counts["disagree"] or counts["error"] else "holds"
            continue
        counts = block["roles"].get(provider, {}).get(role.value)
        if counts is None or not (counts["pass"] + counts["differs"] + counts["fail"]):
            verdicts[role.value] = "untested"
        else:
            verdicts[role.value] = "fails" if counts["fail"] else "holds"
    return verdicts


def _checkouts(registry: Registry, providers: Iterable[str]) -> dict:
    states = {}
    names = {registry.get(p).manifest.checkout for p in providers} - {None}
    for name in sorted(names):
        checkout = registry.config.checkouts.get(name)
        if checkout is None:
            continue
        try:
            state = inspect_checkout(checkout, allow_dirty=True)
        except InteropError as exc:
            states[name] = {"revision": None, "dirty": None, "error": str(exc)}
        else:
            states[name] = {"revision": state.revision, "dirty": state.dirty}
    return states


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run(registry: Registry, vectors_path: Path, *, subjects: Sequence[str] | None = None,
        judges: Sequence[str] | None = None, judges_only: bool = False,
        rules: Sequence[findings_module.Rule] = (), artifacts_dir: Path | None = None,
        run_id: str | None = None) -> dict:
    """Run the vector tier and return the ``sp-interop.report/1`` report.

    ``subjects`` restricts the role tier (default: every installed provider with a
    workflow role); ``judges`` restricts who votes (default: every installed judge).
    """

    vectors = load_vectors(vectors_path)
    started = _now()
    run_id = run_id or "vectors-" + started.replace("-", "").replace(":", "")
    judges = list(judges) if judges is not None else judges_of(registry)
    subjects = [] if judges_only else (list(subjects) if subjects is not None else role_subjects(registry))
    artifacts = artifacts_dir / run_id if artifacts_dir is not None else None
    if artifacts is not None:
        artifacts.mkdir(parents=True, exist_ok=True)
    pool = Pool(registry, artifacts)
    pairs: list[tuple[dict, list[Finding]]] = []
    try:
        for kind in ("valid", "invalid"):
            for index, vector in enumerate(vectors[kind]):
                pairs.append(judge_case(kind, index, vector, pool, judges))
        if subjects and "wallets" not in vectors:
            print("warning: vectors have no wallets, so the task and role tiers were skipped", file=sys.stderr)
        elif subjects:
            runner = RoleRunner(pool, registry, subjects, judges, vectors["wallets"], artifacts)
            pairs += runner.run_tasks(task_steps(vectors))
            if "workflows" in vectors:
                pairs += runner.run(workflow_steps(vectors))
        providers = {}
        for provider_id, entry in registry.providers.items():
            client = pool.clients.get(provider_id)
            providers[provider_id] = {
                "installed": entry.installed, "kit": entry.manifest.kit,
                "implementation": dict(client.implementation or {}) if client else None,
                "capabilities": dict(client.capabilities or {}) if client else None,
            }
    finally:
        pool.close()
    matches = findings_module.match([f for _, found in pairs for f in found], rules)
    by_case: dict[str, list[dict]] = {}
    for item in matches:
        finding = item.finding
        by_case.setdefault(finding.case_id, []).append({
            "class": finding.cls, "provider": finding.provider, "role": finding.role,
            "hop": finding.hop, "reason": finding.reason,
            "rule": item.rule.id if item.rule is not None else None,
        })
    cases = []
    for case, _ in pairs:
        case["findings"] = by_case.get(case["id"], [])
        case["status"] = "finding" if case["findings"] else "clean"
        cases.append(case)
    full_run = not judges_only and subjects == role_subjects(registry) and judges == judges_of(registry)
    gaps = [{"provider": entry.manifest.id, "reason": entry.reason,
             "roles": [role.value for role in entry.manifest.roles]}
            for entry in registry.providers.values() if not entry.installed]
    report = build_report(
        run_id=run_id, mode="vectors", started=started, finished=_now(), backend="none",
        profile=None, checkouts=_checkouts(registry, [*subjects, *judges]), providers=providers,
        cases=cases, gaps=gaps,
        exit_code=findings_module.exit_code(matches, rules, full_run=full_run), rules=rules,
    )
    report["vectors"] = summary_block(vectors_path, vectors, cases, subjects, judges)
    return report
