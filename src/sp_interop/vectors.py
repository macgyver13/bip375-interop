"""Unified BIP-375 vector matrix evaluation (``sp-interop.vector-matrix/1``).

A single task-driven dispatcher evaluates every vector row (``valid``, ``invalid``,
and ``workflow``) across every installed applicable project (judges, coordinators,
signers, finalizers, extractors) and emits one normalized ``Vector x Project`` matrix
matching ``docs/contract.md``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from embit.transaction import Transaction

from sp_interop.core.errors import InteropError
from sp_interop.core.psbt_maps import PsbtEntry, PsbtFormatError, PsbtMap, parse_psbt

from . import findings as findings_module
from .commitment import commitment
from .contract import ProviderClient, Result
from .findings import Finding
from .manifest import ProviderEntry, Registry
from .report import CELL_STATUSES, VECTOR_MATRIX_SCHEMA, validate_vector_matrix
from .roles import Role, operation_for
from .source import source_of

VECTORS_FILE = Path("bip-0375/bip375_test_vectors.json")
REFERENCE = "bip375-reference"
# Checkers of a role's output: the reference decides, psbt-spec explains with rule IDs.
CHECKERS = (REFERENCE, "psbt-spec")
WORKFLOW_ROLES = (Role.CREATE, Role.CONTRIBUTE, Role.RESOLVE, Role.SIGN, Role.FINALIZE, Role.EXTRACT)
VECTOR_ROLES = WORKFLOW_ROLES
# Vector tasks a signer plays: the sign tasks, and parsing the PSBT structure.
SIGNER_TASKS = ("sign", "fail_sign", "deserialize", "fail_deserialize")
SECTIONS = ("valid", "invalid", "workflow")
RESULTS = CELL_STATUSES
DEVICE_TIMEOUT = 300

# PSBT key types this module reads, by map.
_GLOBAL_TX_VERSION, _GLOBAL_TX_MODIFIABLE, _GLOBAL_SHARE, _GLOBAL_DLEQ = 0x02, 0x06, 0x07, 0x08
_IN_NON_WITNESS_UTXO, _IN_REDEEM_SCRIPT, _IN_FINAL_SCRIPTSIG, _IN_FINAL_WITNESS = 0x00, 0x04, 0x07, 0x08
_IN_WITNESS_UTXO, _IN_PARTIAL_SIG, _IN_SIGHASH, _IN_BIP32 = 0x01, 0x02, 0x03, 0x06
_IN_TXID, _IN_VOUT, _IN_SEQUENCE, _IN_TAP_BIP32 = 0x0E, 0x0F, 0x10, 0x16
_IN_TAP_KEY_SIG, _IN_TAP_SCRIPT_SIG, _IN_TAP_INTERNAL_KEY = 0x13, 0x14, 0x17
_IN_SHARE, _IN_DLEQ, _IN_SP_SPEND_BIP32, _IN_SP_TWEAK = 0x1D, 0x1E, 0x1F, 0x20
_OUT_AMOUNT, _OUT_SCRIPT, _OUT_SP_INFO, _OUT_SP_LABEL = 0x03, 0x04, 0x09, 0x0A
# Fields whose value depends on aux randomness (DLEQ proofs, Schnorr signatures):
# compared by presence here and by verification through the reference judge.
_RANDOMIZED = {"global": {_GLOBAL_DLEQ}, "input": {_IN_DLEQ, _IN_TAP_KEY_SIG, _IN_TAP_SCRIPT_SIG}}
_SIGNATURES = (_IN_PARTIAL_SIG, _IN_TAP_KEY_SIG)
# The fields a role's output is compared on: those the silent payment specs (BIP-352,
# BIP-375 and BIP-376) define or depend on, from eligibility and the input hash to shares, proofs,
# signatures and output scripts, plus the tx version and output amounts that fix the
# transaction a create or update role builds. Optional BIP-174/370 fields outside it, such
# as the fallback locktime, may differ between conforming implementations and are not compared.
_SP_FIELDS = {
    "global": {_GLOBAL_TX_VERSION, _GLOBAL_TX_MODIFIABLE, _GLOBAL_SHARE, _GLOBAL_DLEQ},
    "input": {_IN_NON_WITNESS_UTXO, _IN_WITNESS_UTXO, _IN_PARTIAL_SIG, _IN_SIGHASH, _IN_REDEEM_SCRIPT,
              _IN_BIP32, _IN_FINAL_SCRIPTSIG, _IN_FINAL_WITNESS, _IN_TXID, _IN_VOUT, _IN_TAP_KEY_SIG,
              _IN_TAP_SCRIPT_SIG, _IN_TAP_BIP32, _IN_TAP_INTERNAL_KEY, _IN_SHARE, _IN_DLEQ,
              _IN_SP_SPEND_BIP32, _IN_SP_TWEAK},
    "output": {_OUT_AMOUNT, _OUT_SCRIPT, _OUT_SP_INFO, _OUT_SP_LABEL},
}
_SIGHASH_ALL, _SIGHASH_DEFAULT = (1).to_bytes(4, "little"), (0).to_bytes(4, "little")


class VectorError(InteropError):
    """A vector step or file the harness cannot load or express as a provider request."""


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

    Only the silent payment fields (``_SP_FIELDS``) are compared, and field order
    is not significant. Each must be present on both sides with equal values,
    except the randomized fields (DLEQ proofs and Schnorr signatures), which only
    have to be present. Two fields compare by meaning: an absent TX_MODIFIABLE
    is zero, and an absent sighash type is SIGHASH_DEFAULT on a taproot input and
    SIGHASH_ALL on any other.
    """

    want, got = parse_psbt(expected), parse_psbt(actual)
    differences = _compare_map("global", want.globals, got.globals, "global",
                               {bytes([_GLOBAL_TX_MODIFIABLE]): b"\x00"})
    if len(want.inputs) != len(got.inputs):
        differences.append(Difference("inputs", "", "count", str(len(want.inputs)), str(len(got.inputs))))
    for index, (want_map, got_map) in enumerate(zip(want.inputs, got.inputs)):
        sighash = _SIGHASH_DEFAULT if _is_taproot(want_map) else _SIGHASH_ALL
        differences += _compare_map(f"input[{index}]", want_map, got_map, "input",
                                    {bytes([_IN_SIGHASH]): sighash})
    if len(want.outputs) != len(got.outputs):
        differences.append(Difference("outputs", "", "count", str(len(want.outputs)), str(len(got.outputs))))
    for index, (want_map, got_map) in enumerate(zip(want.outputs, got.outputs)):
        differences += _compare_map(f"output[{index}]", want_map, got_map, "output", {})
    return differences


def _is_taproot(item: PsbtMap) -> bool:
    if item.get(bytes([_IN_TAP_INTERNAL_KEY])) is not None:
        return True
    utxo = item.get(bytes([_IN_WITNESS_UTXO]))
    if utxo is not None:
        # amount (8 bytes), then a 34-byte script: OP_1 PUSH32 <output key>
        return len(utxo) == 43 and utxo[8:11] == b"\x22\x51\x20"
    # Without WITNESS_UTXO the spent output's script is in the previous transaction.
    prev, vout = item.get(bytes([_IN_NON_WITNESS_UTXO])), item.get(bytes([_IN_VOUT]))
    if prev is None or vout is None:
        return False
    script = Transaction.parse(prev).vout[int.from_bytes(vout, "little")].script_pubkey.data
    return len(script) == 34 and script[:2] == b"\x51\x20"


def _compare_map(scope: str, want: PsbtMap, got: PsbtMap, kind: str,
                 implied: Mapping[bytes, bytes]) -> list[Difference]:
    """Differences in one map's silent payment fields; ``implied`` gives the value an absent field means."""
    fields = _SP_FIELDS[kind]
    randomized = _RANDOMIZED.get(kind, set())

    def present(item: PsbtMap) -> dict[bytes, PsbtEntry]:
        out = {entry.key: entry for entry in item.entries if entry.key_type in fields}
        for key, value in implied.items():
            out.setdefault(key, PsbtEntry(key, value))
        return out

    want_fields, got_fields = present(want), present(got)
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
    if not isinstance(vectors, dict):
        raise VectorError(f"vectors file {path} must contain a JSON object")
    hoist_task(vectors)
    if any("task" not in vector for section in ("valid", "invalid") for vector in vectors.get(section, [])):
        raise VectorError(f"vectors file {path} is version {vectors.get('version', 'unknown')}; "
                          "sp-interop needs 1.2.0 or later, where every vector has a task")
    return vectors


def psbt_sha256(vector: Mapping[str, Any]) -> str:
    """Deterministic SHA-256 over a vector's input PSBT and expected PSBT/tx."""

    expected = vector.get("expected") or {}
    text = "\n".join((vector.get("psbt", ""), expected.get("psbt", ""), expected.get("tx", "")))
    return hashlib.sha256(text.encode()).hexdigest()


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
    for vector in vectors.get("workflows", []):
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
    result describes: every input's outpoint, UTXO, previous transaction when present,
    sequence and derivations, and every output's amount and SP info or script."""

    psbt = parse_psbt(raw)
    if psbt.globals.get(b"\x03") is not None:
        raise VectorError("the coordinator manifest has no fallback locktime field")
    inputs = []
    for index, item in enumerate(psbt.inputs):
        utxo = item.get(bytes([_IN_WITNESS_UTXO]))
        if utxo is None:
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
        prev_tx = item.get(bytes([_IN_NON_WITNESS_UTXO]))
        if prev_tx is not None:
            inp["prev_tx_hex"] = prev_tx.hex()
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

    return _owning_wallet(step, wallets, _held_inputs(step))


def sign_wallet(step: Step, wallets: Sequence[Mapping[str, str]]) -> str:
    """Mnemonic a signer holds for a sign task.

    A vector that discloses no key still names its inputs' wallet in their derivations, which is
    how Coldcard's own vector test picks its seed. A vector whose keys no wallet holds (often its
    point) gets the first wallet, which also owns the vectors' silent payment keys. So does a
    vector whose PSBT does not parse.
    """

    try:
        held = _held_inputs(step) or range(len(parse_psbt(base64.b64decode(step.vector["psbt"])).inputs))
        return _owning_wallet(step, wallets, held)
    except (VectorError, PsbtFormatError):
        return wallets[0]["mnemonic"]


def _held_inputs(step: Step) -> list[int]:
    """Indexes of the inputs whose private keys the vector discloses."""

    return [held["input_index"] for held in (step.vector.get("supplementary") or {}).get("inputs", [])
            if held.get("private_key")]


def _owning_wallet(step: Step, wallets: Sequence[Mapping[str, str]], indexes: Iterable[int]) -> str:
    """Mnemonic of the one vector wallet the derivations of these inputs name."""

    psbt = parse_psbt(base64.b64decode(step.vector["psbt"]))
    by_fingerprint = {wallet["fingerprint"]: wallet["mnemonic"] for wallet in wallets}
    owners = set()
    for index in indexes:
        item = psbt.inputs[index]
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
    """The vectors a signer plays, as signer steps."""

    return [Step(f"vector-{kind}-{index}-sign", kind, vector, Role.SIGN, 0, index)
            for kind in ("valid", "invalid") for index, vector in enumerate(vectors.get(kind, []))
            if vector.get("task") in SIGNER_TASKS]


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
    held = [inp for inp in (step.vector.get("supplementary") or {}).get("inputs", []) if inp.get("private_key")]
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
            votes.append({
                "judge": judge,
                "verdict": output.get("verdict"),
                "reason": output.get("reason"),
                "rule_ids": list(output.get("rule_ids") or ()),
            })
        else:
            votes.append({
                "judge": judge,
                "verdict": "error",
                "reason": _error_text(result),
                "rule_ids": [],
            })
    return votes


def _vote_rule_ids(votes: Sequence[Mapping[str, Any]]) -> list[str]:
    return list(dict.fromkeys(r for v in votes for r in (v.get("rule_ids") or ())))


# Provider selection helpers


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


def vector_subjects(registry: Registry, only: Iterable[str] | None = None,
                    roles: Iterable[Role] | None = None) -> list[str]:
    """Installed providers claiming at least one vector-applicable role."""

    allowed = set(only) if only is not None else None
    wanted_roles = set(roles) if roles is not None else set(VECTOR_ROLES)
    result = []
    for entry in registry.installed():
        pid = entry.manifest.id
        if allowed is not None and pid not in allowed:
            continue
        provider_roles = set(entry.manifest.roles)
        # A sole-owner resolve-signs provider (SeedSigner) participates in Role.SIGN task vectors.
        if Role.RESOLVE in provider_roles and "resolve-signs" in entry.manifest.features:
            provider_roles.add(Role.SIGN)
        if provider_roles & wanted_roles:
            result.append(pid)
    return result


def _sign_operation(entry: ProviderEntry) -> str | None:
    """Operation a provider uses for ``sign`` / ``fail_sign`` task vectors, or None."""

    if Role.SIGN in entry.manifest.roles:
        return operation_for(Role.SIGN)
    if Role.RESOLVE in entry.manifest.roles and "resolve-signs" in entry.manifest.features:
        return operation_for(Role.RESOLVE)
    return None


def _cell(status: str, role: str, operation: str, reason: str | None = None, *,
          differences: Sequence[str] = (), artifact: str | None = None,
          votes: Sequence[Mapping[str, Any]] = (), rule_ids: Sequence[str] = (),
          finding_rule: str | None = None) -> dict[str, Any]:
    return {
        "status": status,
        "role": role,
        "operation": operation,
        "reason": reason,
        "differences": list(differences),
        "artifact": artifact,
        "votes": [dict(v) for v in votes],
        "rule_ids": list(rule_ids),
        "finding_rule": finding_rule,
    }


def cell_project(cell_key: str) -> str:
    """Extract the project id from a matrix cell key (``<project>`` or ``<project>:<role>``)."""

    return cell_key.split(":", 1)[0]


# Unified task-driven dispatcher


@dataclass(frozen=True)
class _RowSpec:
    id: str
    key: str
    section: str
    index: int
    vector: Mapping[str, Any]
    step: Step | None = None
    covered_by: str | None = None


class VectorDispatcher:
    """Single task-driven dispatcher evaluating every vector row across all applicable projects."""

    def __init__(
        self,
        pool: Pool,
        registry: Registry,
        projects: Sequence[str],
        *,
        roles: Iterable[Role] | None = None,
        workflow_projects: Sequence[str] | None = None,
        eval_judges: Sequence[str] | None = None,
        wallets: Sequence[Mapping[str, str]] = (),
        artifacts: Path | None = None,
        progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.pool = pool
        self.registry = registry
        self.projects = list(dict.fromkeys(projects))
        self.workflow_projects = set(workflow_projects) if workflow_projects is not None else set(self.projects)
        self.active_roles = set(roles) if roles is not None else set(VECTOR_ROLES)
        # Checkers of the provider outputs on role steps.
        if eval_judges is not None:
            self.eval_judges = list(dict.fromkeys(eval_judges))
        else:
            self.eval_judges = [p for p in CHECKERS if p in registry.providers and registry.get(p).installed]
        self.wallets = list(wallets)
        self.artifacts = artifacts
        self.progress = progress

    def _emit_cell(self, vector_id: str, project_id: str, cell: Mapping[str, Any]) -> None:
        if self.progress is not None:
            self.progress({
                "event": "cell_done",
                "ts": _now(),
                "vector_id": vector_id,
                "project": project_id,
                "role": cell["role"],
                "status": cell["status"],
            })

    def evaluate_row(self, row: _RowSpec) -> dict[str, Any]:
        if row.section == "workflow":
            return self._evaluate_workflow_row(row)
        return self._evaluate_static_row(row)

    def _evaluate_static_row(self, row: _RowSpec) -> dict[str, Any]:
        """Run the vector through the role its task names, in every project that plays it."""

        vector = row.vector
        task = vector.get("task")
        expected = "accept" if row.section == "valid" else "reject"
        role = {"finalize": Role.FINALIZE, "fail_extract": Role.EXTRACT}.get(task, Role.SIGN)
        step = Step(f"vector-{row.section}-{row.index}-{role.value}", row.section, vector, role, 0, row.index)

        cells: dict[str, dict[str, Any]] = {}
        for pid in self.projects:
            entry = self.registry.get(pid)
            if pid not in self.workflow_projects or role not in self.active_roles:
                continue
            if role is Role.SIGN and task in SIGNER_TASKS and self.wallets and _sign_operation(entry) is not None:
                cell = self._eval_sign_task(step, pid, row.id)
            elif role is Role.FINALIZE and role in entry.manifest.roles:
                cell = self._eval_workflow_step(step, pid, row.id)
            elif role is Role.EXTRACT and role in entry.manifest.roles:
                cell = self._eval_fail_extract(step, pid)
            else:
                continue
            cells[pid] = cell
            self._emit_cell(row.id, pid, cell)

        return {
            "id": row.id,
            "key": row.key,
            "section": row.section,
            "index": row.index,
            "description": vector["description"],
            "task": task,
            "expected": expected,
            "checks": vector.get("checks"),
            "workflow": None,
            "psbt_sha256": psbt_sha256(vector),
            "rule_ids": list(dict.fromkeys(r for c in cells.values() for r in c["rule_ids"])),
            "cells": cells,
        }

    def _evaluate_workflow_row(self, row: _RowSpec) -> dict[str, Any]:
        step = row.step
        assert step is not None
        vector = row.vector
        workflow_meta = {
            "name": step.workflow,
            "workflow_no": step.workflow_no,
            "step_no": step.step_no,
            "step_id": step.id,
            "role": step.role.value if step.role is not None else None,
            "covered_by": row.covered_by,
        }
        if step.role is None:
            return {
                "id": row.id,
                "key": row.key,
                "section": "workflow",
                "index": row.index,
                "description": vector["description"],
                "task": step.task,
                "expected": "covered",
                "checks": vector.get("checks"),
                "workflow": workflow_meta,
                "psbt_sha256": psbt_sha256(vector),
                "rule_ids": [],
                "cells": {},
            }

        cells: dict[str, dict[str, Any]] = {}
        if step.role in self.active_roles and self.wallets:
            workflow_projects = [
                pid for pid in self.projects
                if pid in self.workflow_projects and set(self.registry.get(pid).manifest.roles) & set(WORKFLOW_ROLES)
            ]
            for pid in workflow_projects:
                cell = self._eval_workflow_step(step, pid, row.id)
                cells[pid] = cell
                self._emit_cell(row.id, pid, cell)

        return {
            "id": row.id,
            "key": row.key,
            "section": "workflow",
            "index": row.index,
            "description": vector["description"],
            "task": step.task,
            "expected": "match",
            "checks": vector.get("checks"),
            "workflow": workflow_meta,
            "psbt_sha256": psbt_sha256(vector),
            "rule_ids": list(dict.fromkeys(r for c in cells.values() for r in c["rule_ids"])),
            "cells": cells,
        }

    def _eval_sign_task(self, step: Step, provider_id: str, row_id: str) -> dict[str, Any]:
        entry = self.registry.get(provider_id)
        operation = _sign_operation(entry) or operation_for(Role.SIGN)
        client = self.pool.get(provider_id)
        if isinstance(client, Result):
            status = "unsupported" if client.status == "unsupported" else "error"
            return _cell(status, "sign", operation, _error_text(client))
        timeout = _timeout(self.registry, provider_id)
        reset = client.call("reset", {"mnemonic": sign_wallet(step, self.wallets), "network": "regtest"},
                            timeout=timeout)
        if not reset.ok:
            return _cell("error", "sign", operation, "reset " + _error_text(reset))
        raw = base64.b64decode(step.vector["psbt"])
        try:
            committed = commitment(raw)
        except PsbtFormatError as exc:
            # TODO: the provider shims check the commitment with the harness's own parser, which
            # refuses this PSBT before the project sees it. Its parser stays untested until a
            # structure vector can reach the project without a commitment.
            return _cell("unsupported", "sign", operation, f"the harness cannot parse this PSBT: {exc}")
        result = client.call(operation, {"psbt": step.vector["psbt"], "commitment": committed},
                             timeout=timeout)
        must_refuse = step.task.startswith("fail_")
        if result.status == "unsupported":
            return _cell("unsupported", "sign", operation, _error_text(result))
        if result.status == "rejected":
            if must_refuse:
                return _cell("pass", "sign", operation, "refused: " + _error_text(result))
            if step.task == "deserialize":
                return _cell("differs", "sign", operation,
                             "refused, so whether it parsed is unknown: " + _error_text(result))
            return _cell("differs", "sign", operation, "refused a valid vector: " + _error_text(result))
        if not result.ok:
            return _cell("error", "sign", operation, _error_text(result))
        output = dict(result.output or {})
        try:
            signed = _signature_count(parse_psbt(base64.b64decode(output["psbt"]))) > _signature_count(parse_psbt(raw))
        except Exception as exc:  # noqa: BLE001 - an unparseable result is a failure
            return _cell("fail", "sign", operation, f"output does not parse: {exc}")
        votes = collect_votes(
            self.pool,
            self.eval_judges,
            {"psbt": output["psbt"], "input_psbt": step.vector["psbt"], "stage": "sign", "vector": step.vector},
        )
        rule_ids = _vote_rule_ids(votes)
        artifact = self._write(row_id, "sign", provider_id, output["psbt"], "psbt")
        if step.task == "fail_deserialize":
            return _cell("fail", "sign", operation, "parsed a PSBT it must reject",
                         artifact=artifact, votes=votes, rule_ids=rule_ids)
        if must_refuse:
            if signed:
                return _cell("fail", "sign", operation, "signed a vector it must refuse",
                             artifact=artifact, votes=votes, rule_ids=rule_ids)
            return _cell("differs", "sign", operation, "returned the PSBT without refusing or signing",
                         artifact=artifact, votes=votes, rule_ids=rule_ids)
        reference = next((v for v in votes if v["judge"] == REFERENCE), None)
        if reference is not None and reference["verdict"] == "reject":
            return _cell("fail", "sign", operation, f"{REFERENCE} rejects the output: {reference['reason']}",
                         artifact=artifact, votes=votes, rule_ids=rule_ids)
        return _cell("pass", "sign", operation, None if signed else "added no signature",
                     artifact=artifact, votes=votes, rule_ids=rule_ids)

    def _eval_workflow_step(self, step: Step, provider_id: str, row_id: str) -> dict[str, Any]:
        role = step.role
        assert role is not None
        op = operation_for(role)
        manifest = self.registry.get(provider_id).manifest
        if role not in manifest.roles:
            return _cell("unsupported", role.value, op, f"does not claim {role.value}")
        client = self.pool.get(provider_id)
        if isinstance(client, Result):
            status = "unsupported" if client.status == "unsupported" else "error"
            return _cell(status, role.value, op, _error_text(client))
        timeout = _timeout(self.registry, provider_id)
        expected = step.vector.get("expected") or {}
        try:
            if role is Role.CREATE:
                payload = {"manifest": manifest_from_psbt(base64.b64decode(expected["psbt"]))}
            elif role in (Role.CONTRIBUTE, Role.RESOLVE, Role.SIGN):
                needed_roles, needed_features = step_needs(step)
                missing = [r.value for r in needed_roles if r not in manifest.roles]
                features = client.capabilities.get("features", [])
                missing += [f for f in needed_features if f not in features]
                if missing:
                    return _cell("unsupported", role.value, op, f"needs {', '.join(missing)}")
                reset = client.call("reset", {"mnemonic": step_wallet(step, self.wallets),
                                              "network": "regtest"}, timeout=timeout)
                if not reset.ok:
                    return _cell("error", role.value, op, "reset " + _error_text(reset))
                payload = {"psbt": step.vector["psbt"],
                           "commitment": commitment(base64.b64decode(step.vector["psbt"]))}
            else:
                payload = {"psbt": step.vector["psbt"]}
        except VectorError as exc:
            return _cell("unsupported", role.value, op, str(exc))

        result = client.call(op, payload, timeout=timeout)
        if result.status == "unsupported":
            return _cell("unsupported", role.value, op, _error_text(result))
        if result.status == "rejected":
            return _cell("fail", role.value, op, _error_text(result))
        if not result.ok:
            return _cell("error", role.value, op, _error_text(result))
        output = dict(result.output or {})
        if role is Role.EXTRACT:
            return self._eval_extracted(step, provider_id, row_id, output)
        return self._eval_psbt_output(step, provider_id, row_id, output)

    def _eval_fail_extract(self, step: Step, provider_id: str) -> dict[str, Any]:
        op = operation_for(Role.EXTRACT)
        client = self.pool.get(provider_id)
        result = client if isinstance(client, Result) else client.call(
            op, {"psbt": step.vector["psbt"]}, timeout=_timeout(self.registry, provider_id))
        if result.status == "unsupported":
            return _cell("unsupported", "extract", op, _error_text(result))
        if result.status == "rejected":
            return _cell("pass", "extract", op, "refused: " + _error_text(result))
        if not result.ok:
            return _cell("error", "extract", op, _error_text(result))
        return _cell("fail", "extract", op, "extracted a transaction from a PSBT it must refuse")

    def _eval_extracted(self, step: Step, provider_id: str, row_id: str, output: dict) -> dict[str, Any]:
        op = operation_for(Role.EXTRACT)
        tx, want = output.get("tx", ""), step.vector["expected"]["tx"]
        artifact = self._write(row_id, "extract", provider_id, tx, "tx") if tx else None
        if tx == want:
            return _cell("pass", "extract", op, artifact=artifact)
        try:
            same_txid = txid(tx) == txid(want)
        except Exception:  # noqa: BLE001 - an unparseable transaction is a failure
            same_txid = False
        if same_txid:
            return _cell("differs", "extract", op, "same txid, different witness", artifact=artifact)
        return _cell("fail", "extract", op, "extracted transaction differs from expected tx", artifact=artifact)

    def _eval_psbt_output(self, step: Step, provider_id: str, row_id: str, output: dict) -> dict[str, Any]:
        role = step.role
        assert role is not None
        op = operation_for(role)
        if "expected" not in step.vector:
            return self._eval_unexpected_finalize(step, provider_id, row_id, output)
        try:
            differences = [str(d) for d in compare(
                base64.b64decode(step.vector["expected"]["psbt"]), base64.b64decode(output["psbt"]))]
        except Exception as exc:  # noqa: BLE001 - an unparseable result is a failure
            return _cell("fail", role.value, op, f"output does not parse: {exc}")
        judge_payload: dict[str, Any] = {"psbt": output["psbt"], "stage": role.value}
        if role in (Role.CONTRIBUTE, Role.RESOLVE, Role.SIGN, Role.FINALIZE) and "psbt" in step.vector:
            judge_payload["input_psbt"] = step.vector["psbt"]
        judge_payload["vector"] = step.vector
        votes = collect_votes(self.pool, self.eval_judges, judge_payload)
        rule_ids = _vote_rule_ids(votes)
        artifact = self._write(row_id, role.value, provider_id, output["psbt"], "psbt")
        reference = next((v for v in votes if v["judge"] == REFERENCE), None)
        verdict = reference["verdict"] if reference is not None else None
        if verdict == "reject":
            return _cell("fail", role.value, op, f"{REFERENCE} rejects the output: {reference['reason']}",
                         differences=differences, artifact=artifact, votes=votes, rule_ids=rule_ids)
        if not differences:
            return _cell("pass", role.value, op, artifact=artifact, votes=votes, rule_ids=rule_ids)
        if verdict == "accept":
            return _cell("differs", role.value, op,
                         f"{len(differences)} field difference(s), {REFERENCE} accepts",
                         differences=differences, artifact=artifact, votes=votes, rule_ids=rule_ids)
        return _cell("fail", role.value, op,
                     f"{len(differences)} field difference(s) and no reference verdict",
                     differences=differences, artifact=artifact, votes=votes, rule_ids=rule_ids)

    def _eval_unexpected_finalize(self, step: Step, provider_id: str, row_id: str, output: dict) -> dict[str, Any]:
        """Score a finalize vector with no expected output (1.2.0) by whether every input is final.

        The 1.2.0 reference checks a PSBT before finalization, so its verdict on the finalized
        output means nothing: it fails once the Finalizer drops the BIP32 derivations.
        """
        op = operation_for(Role.FINALIZE)
        try:
            inputs = parse_psbt(base64.b64decode(output["psbt"])).inputs
        except Exception as exc:  # noqa: BLE001 - an unparseable result is a failure
            return _cell("fail", "finalize", op, f"output does not parse: {exc}")
        artifact = self._write(row_id, "finalize", provider_id, output["psbt"], "psbt")
        open_inputs = [i for i, item in enumerate(inputs)
                       if not (item.get(bytes([_IN_FINAL_SCRIPTSIG])) or item.get(bytes([_IN_FINAL_WITNESS])))]
        if open_inputs:
            return _cell("fail", "finalize", op, f"input(s) {open_inputs} not finalized", artifact=artifact)
        return _cell("pass", "finalize", op, "finalized every input; the vector has no expected output",
                     artifact=artifact)

    def _write(self, row_id: str, role: str, provider_id: str, value: str, suffix: str) -> str | None:
        if self.artifacts is None:
            return None
        safe_row = row_id.replace(":", "-")
        path = self.artifacts / safe_row / f"{role}-{provider_id}.{suffix}"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value + "\n")
        return str(path)


# Summary, findings matching, and project metadata


def _build_rows(
    vectors: Mapping[str, Any],
    *,
    sections: set[str],
    tasks: set[str] | None,
    include_workflows: bool,
) -> list[_RowSpec]:
    rows: list[_RowSpec] = []
    for section in ("valid", "invalid"):
        if section not in sections:
            continue
        for index, vector in enumerate(vectors.get(section, [])):
            if tasks is not None and vector.get("task") not in tasks:
                continue
            rows.append(_RowSpec(
                id=f"{section}:{index}",
                key=f"{section}:{vector['description']}",
                section=section,
                index=index,
                vector=vector,
            ))
    if "workflow" in sections and include_workflows and "workflows" in vectors:
        steps = workflow_steps(vectors)
        for index, step in enumerate(steps):
            if tasks is not None and step.task not in tasks:
                continue
            covered_by = None
            if step.role is None:
                covered_by = next((s.id for s in steps[index + 1:] if s.workflow == step.workflow), None)
            rows.append(_RowSpec(
                id=f"workflow:{index}",
                key=f"workflow:{step.vector['description']}",
                section="workflow",
                index=index,
                vector=step.vector,
                step=step,
                covered_by=covered_by,
            ))
    return rows


def _match_cell_rule(
    row: Mapping[str, Any],
    project_id: str,
    cell: Mapping[str, Any],
    rules: Sequence[findings_module.Rule],
) -> str | None:
    if not rules or cell["status"] not in ("fail", "error"):
        return None
    reason = cell.get("reason") or ""
    role = cell["role"]
    candidates: list[Finding] = []
    if cell["status"] == "error":
        candidates.append(Finding("provider-error", project_id, role, 1, reason, row["id"]))
    else:
        candidates.append(Finding("provider-error", project_id, role, 1, reason, row["id"]))
        candidates.append(Finding("invariant-violation", project_id, role, 1, reason, row["id"]))
    for finding in candidates:
        for rule in rules:
            if rule.matches(finding):
                return rule.id
    return None


def _build_summary(rows: Sequence[Mapping[str, Any]], projects: Sequence[str]) -> dict[str, Any]:
    by_section = {section: 0 for section in SECTIONS}
    by_project: dict[str, dict[str, int]] = {
        pid: dict.fromkeys(CELL_STATUSES, 0) for pid in projects
    }
    by_project_role: dict[str, dict[str, dict[str, int]]] = {}
    unmatched = 0
    for row in rows:
        section = row["section"]
        if section in by_section:
            by_section[section] += 1
        for cell_key, cell in row["cells"].items():
            pid = cell_project(cell_key)
            role = cell["role"]
            status = cell["status"]
            by_project.setdefault(pid, dict.fromkeys(CELL_STATUSES, 0))[status] += 1
            by_project_role.setdefault(pid, {}).setdefault(role, dict.fromkeys(CELL_STATUSES, 0))[status] += 1
            if status in ("fail", "error") and cell.get("finding_rule") is None:
                unmatched += 1
    return {
        "total_vectors": len(rows),
        "by_section": by_section,
        "by_project": by_project,
        "by_project_role": by_project_role,
        "unmatched_findings": unmatched,
    }


def _project_metadata(
    registry: Registry,
    pool: Pool,
    project_ids: Sequence[str],
) -> dict[str, dict[str, Any]]:
    projects: dict[str, dict[str, Any]] = {}
    for pid in project_ids:
        entry = registry.get(pid)
        client = pool.clients.get(pid)
        raw_impl = dict(client.implementation or {}) if client else None
        impl = None
        if raw_impl is not None:
            impl = {
                "name": raw_impl.get("name"),
                "version": raw_impl.get("version"),
                "source_revision": raw_impl.get("sourceRevision") or raw_impl.get("source_revision"),
                "artifact_digest": raw_impl.get("artifactDigest") or raw_impl.get("artifact_digest"),
            }
        src = source_of(registry, entry, raw_impl)
        checkout_block = None
        if entry.manifest.checkout is not None:
            checkout_block = {
                "name": entry.manifest.checkout,
                "path": src["path"],
                "head_revision": src["revision"],
                "jj_working_copy": src["jj_working_copy"],
                "dirty": src["dirty"],
                "stale": src["stale"],
            }
        projects[pid] = {
            "id": pid,
            "name": entry.manifest.name,
            "kind": entry.manifest.kind,
            "installed": entry.installed,
            "roles": [r.value for r in entry.manifest.roles],
            "features": list(entry.manifest.features),
            "implementation": impl,
            "checkout": checkout_block,
        }
    return projects


def role_verdicts(report: Mapping[str, Any], entry: ProviderEntry) -> dict[str, str]:
    """``holds``, ``fails`` or ``untested`` for each role the manifest claims or the report scored.

    A role can be scored without being claimed: SeedSigner plays sign vectors through resolve.
    """

    verdicts: dict[str, str] = {}
    provider = entry.manifest.id
    by_role = report.get("summary", {}).get("by_project_role", {}).get(provider, {})
    for role in dict.fromkeys([*(r.value for r in entry.manifest.roles), *by_role]):
        counts = by_role.get(role)
        if counts is None or not (counts["pass"] + counts["differs"] + counts["fail"] + counts["error"]):
            verdicts[role] = "untested"
        else:
            verdicts[role] = "fails" if (counts["fail"] or counts["error"]) else "holds"
    return verdicts


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_roles(roles: Sequence[Role | str] | None, *, judges_only: bool = False) -> set[Role]:
    if judges_only:
        return {Role.JUDGE}
    if roles is None:
        return set(VECTOR_ROLES)
    parsed: set[Role] = set()
    for item in roles:
        if isinstance(item, Role):
            parsed.add(item)
        else:
            try:
                parsed.add(Role(item))
            except ValueError as exc:
                raise VectorError(f"unknown role {item!r}") from exc
    return parsed


def _normalize_sections(sections: Sequence[str] | None) -> set[str]:
    if sections is None:
        return set(SECTIONS)
    normalized: set[str] = set()
    for item in sections:
        key = "workflow" if item == "workflows" else item
        if key not in SECTIONS:
            raise VectorError(f"unknown section {item!r}; expected one of {', '.join(SECTIONS)}")
        normalized.add(key)
    return normalized


def run(
    registry: Registry,
    vectors_path: Path,
    *,
    providers: Sequence[str] | None = None,
    roles: Sequence[Role | str] | None = None,
    sections: Sequence[str] | None = None,
    tasks: Sequence[str] | None = None,
    subjects: Sequence[str] | None = None,
    judges: Sequence[str] | None = None,
    judges_only: bool = False,
    rules: Sequence[findings_module.Rule] = (),
    artifacts_dir: Path | None = None,
    run_id: str | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Run the unified task-driven vector dispatcher and return ``sp-interop.vector-matrix/1``.

    ``providers`` selects which projects to evaluate (default: every installed provider
    with a vector-applicable role). ``roles`` restricts which roles run (default: all).
    Legacy keyword arguments ``subjects``, ``judges``, and ``judges_only`` remain accepted
    for callers such as ``provider-check``.
    """

    vectors = load_vectors(vectors_path)
    started = _now()
    run_id = run_id or ("vectors-" + started.replace("-", "").replace(":", "") + "-" + secrets.token_hex(3))
    active_roles = _normalize_roles(roles, judges_only=judges_only)
    active_sections = _normalize_sections(sections)
    active_tasks = set(tasks) if tasks is not None else None

    judge_projects: list[str] | None = None
    workflow_projects: list[str] | None = None
    if providers is not None:
        for pid in providers:
            registry.get(pid)
        selected = vector_subjects(registry, only=providers, roles=active_roles)
        eval_judges = None
    elif subjects is not None or judges is not None:
        judge_projects = list(judges) if judges is not None else judges_of(registry)
        workflow_projects = [] if judges_only else (
            list(subjects) if subjects is not None else role_subjects(registry)
        )
        selected = list(dict.fromkeys([*judge_projects, *workflow_projects]))
        eval_judges = judge_projects
    else:
        selected = vector_subjects(registry, roles=active_roles)
        eval_judges = None

    has_wallets = "wallets" in vectors
    effective_workflow = workflow_projects if workflow_projects is not None else selected
    has_workflow_subjects = any(
        set(registry.get(pid).manifest.roles) & set(WORKFLOW_ROLES) for pid in effective_workflow
    )
    want_workflow_roles = bool(active_roles & set(WORKFLOW_ROLES))
    if not has_wallets and has_workflow_subjects and want_workflow_roles:
        print("warning: vectors have no wallets, so the task and role tiers were skipped", file=sys.stderr)

    include_workflows = (
        has_wallets
        and want_workflow_roles
        and (has_workflow_subjects or (sections is not None and "workflow" in active_sections))
    )
    row_specs = _build_rows(
        vectors,
        sections=active_sections,
        tasks=active_tasks,
        include_workflows=include_workflows,
    )

    if progress is not None:
        progress({
            "event": "run_start",
            "ts": _now(),
            "workflow": "vectors",
            "run_id": run_id,
            "total": len(row_specs),
        })

    artifacts = artifacts_dir / run_id if artifacts_dir is not None else None
    if artifacts is not None:
        artifacts.mkdir(parents=True, exist_ok=True)

    pool = Pool(registry, artifacts)
    rows: list[dict[str, Any]] = []
    try:
        dispatcher = VectorDispatcher(
            pool,
            registry,
            selected,
            roles=active_roles,
            workflow_projects=workflow_projects,
            eval_judges=eval_judges,
            wallets=vectors.get("wallets", ()),
            artifacts=artifacts,
            progress=progress,
        )
        for row_spec in row_specs:
            row = dispatcher.evaluate_row(row_spec)
            for cell_key, cell in row["cells"].items():
                pid = cell_project(cell_key)
                cell["finding_rule"] = _match_cell_rule(row, pid, cell, rules)
            rows.append(row)
        projects_meta = _project_metadata(registry, pool, selected)
    finally:
        pool.close()

    summary = _build_summary(rows, selected)
    gaps = [
        {"provider": entry.manifest.id, "reason": entry.reason,
         "roles": [role.value for role in entry.manifest.roles]}
        for entry in registry.providers.values() if not entry.installed
    ]
    exit_code = 1 if summary["unmatched_findings"] > 0 else 0
    report: dict[str, Any] = {
        "schema": VECTOR_MATRIX_SCHEMA,
        "run_id": run_id,
        "started": started,
        "finished": _now(),
        "source": {
            "kind": "file",
            "path": str(vectors_path),
            "target": None,
            "checkout": None,
            "commit": None,
            "version": vectors.get("version"),
            "warnings": [],
        },
        "spec": None,
        "projects": projects_meta,
        "vectors": rows,
        "summary": summary,
        "comparison": None,
        "coverage_gaps": gaps,
        "exit_code": exit_code,
    }
    validate_vector_matrix(report)
    return report
