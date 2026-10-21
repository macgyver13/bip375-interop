"""The hop engine: one case from prevouts to receivers, one provider call per hop.

Every hop's output passes the harness invariants (strict additive merge, the old
engine's phase contract, intent binding at creation) and then every judge votes on
the resulting snapshot. A provider error or an invariant failure stops the case and
marks the remaining hops skipped; judge votes never stop it.
"""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from embit.base import EmbitError

from bip375_interop.coordinator import assert_created_inputs, assert_resolution_preserves_signatures
from bip375_interop.engine import _assert_phase_contract
from bip375_interop.errors import InteropError
from bip375_interop.psbt_maps import DiffSummary, PsbtMap, PsbtV2, merge_psbts, parse_psbt, semantic_diff
from bip375_interop.suites import scenario_rounds
from bip375_interop.test_seeds import mnemonic_for
from bip375_interop.verification import VerificationError, require_input_utxos

from . import legacy
from .case import COORDINATOR, CaseSpec
from .commitment import commitment
from .coordination import build_manifest
from .findings import Finding
from .intent import check_created
from .judges import collect, outcome, prevouts_payload, summary
from .manifest import Registry
from .pool import Pool
from .prevouts import PrevoutBackend
from .recipients import recipient
from .roles import Role

TX_VERIFY = "tx-verify"
_OPERATIONS = {"contribute": "sp-contribute", "resolve-sign": "sp-resolve", "sign": "sp-sign"}
_ROLES = {"contribute": "contribute", "resolve-sign": "resolve", "sign": "sign"}
# A provider's output can break the invariant checks in any of these ways; each is
# that provider's invariant violation, not a harness crash.
_INVARIANT_ERRORS = (InteropError, EmbitError, ValueError, KeyError, IndexError)
RESOLVED_EARLY = "resolved-early"
_SP_INFO_KEY = b"\x09"                  # PSBT_OUT_SP_V0_INFO
_SIGNATURE_KEY_TYPES = (0x02, 0x13)     # PSBT_IN_PARTIAL_SIG, PSBT_IN_TAP_KEY_SIG


@dataclass(frozen=True)
class Hop:
    kind: str                  # create | signer | coordinator-resolve | confirm | finalize | extract
    role: str
    operation: str
    provider: str
    stage: str | None          # judge stage of the resulting snapshot; None for extract
    participant: str | None = None
    phase: str | None = None   # old engine phase the diff is checked against



_FINAL_KEYS = (b"\x07", b"\x08")  # PSBT_IN_FINAL_SCRIPTSIG, PSBT_IN_FINAL_SCRIPTWITNESS


def restore_pruned_final_inputs(before: bytes, after: bytes) -> tuple[bytes, list[int]]:
    """Put back the fields a coordinator pruned from inputs that were already finalized.

    BIP-174 lets whoever handles a finalized input drop its now redundant signing
    fields. When the final scriptSig and witness are unchanged that is not a change
    to the signed transaction, so the pruned fields are restored before the confirm
    hop's invariants and merge. Returns the restored PSBT and the input indexes.
    """

    old, new = parse_psbt(before), parse_psbt(after)
    inputs, pruned = [], []
    for index, (was, now) in enumerate(zip(old.inputs, new.inputs)):
        finals = [(was.get(key), now.get(key)) for key in _FINAL_KEYS]
        finalized = any(a is not None for a, _ in finals) and all(a == b for a, b in finals)
        present = {entry.key for entry in now.entries}
        missing = tuple(entry for entry in was.entries if entry.key not in present)
        if finalized and missing:
            inputs.append(PsbtMap(now.entries + missing))
            pruned.append(index)
        else:
            inputs.append(now)
    return PsbtV2(new.globals, tuple(inputs), new.outputs).serialize(), pruned

def _resolves_outputs(produced: bytes, diff: DiffSummary) -> bool:
    """Whether a contribution also added the script of a silent payment output."""

    outputs = parse_psbt(produced).outputs
    return any(change.scope == "output" and change.field == "script"
               and outputs[change.index].get(_SP_INFO_KEY) is not None
               for change in diff.added)


def resolver_last(spec: CaseSpec) -> CaseSpec:
    """``spec`` with its resolver moved to the end of the participants: the old round
    planner gives resolve-sign to the last participant."""

    if spec.resolver == COORDINATOR:
        return spec
    others = tuple(p for p in spec.participants if p.name != spec.resolver)
    last = tuple(p for p in spec.participants if p.name == spec.resolver)
    return replace(spec, participants=others + last)


def plan(spec: CaseSpec, coordinator_confirms: bool) -> tuple[Hop, ...]:
    """The case's hops in order. ``coordinator_confirms``: the coordinator claims
    ``resolve`` and confirms a participant's resolution after signing."""

    providers = {p.name: p.provider for p in spec.participants}

    def signer(phase: str, name: str) -> Hop:
        return Hop("signer", _ROLES[phase], _OPERATIONS[phase], providers[name],
                   _ROLES[phase], name, phase)

    hops = [Hop("create", Role.CREATE.value, "sp-create", spec.coordinator, "create")]
    if spec.resolver == COORDINATOR:
        # TODO: a case with no silent payment output has nothing to contribute.
        names = [p.name for p in spec.participants]
        hops += [signer("contribute", name) for name in names]
        hops.append(Hop("coordinator-resolve", Role.RESOLVE.value, "sp-resolve", spec.coordinator,
                        "resolve", None, "resolve-sign"))
        hops += [signer("sign", name) for name in names]
    else:
        for round_spec in scenario_rounds(legacy.scenario(resolver_last(spec))):
            hops += [signer(round_spec.name, name) for name in round_spec.signers]
        if coordinator_confirms:
            hops.append(Hop("confirm", Role.RESOLVE.value, "sp-resolve", spec.coordinator,
                            "resolve"))
    hops.append(Hop("finalize", Role.FINALIZE.value, "finalize", spec.finalizer, "finalize"))
    hops.append(Hop("extract", Role.EXTRACT.value, "extract", spec.extractor, None))
    return tuple(hops)


def judge_ids(spec: CaseSpec, registry: Registry, override: Sequence[str] | None = None) -> tuple[str, ...]:
    """The case's hop judges: an explicit list, else every installed provider that
    claims ``judge`` except tx-verify, which only judges the final transaction."""

    if override is not None:
        return tuple(override)
    if not isinstance(spec.judges, str):
        return spec.judges
    return tuple(provider_id for provider_id, entry in registry.providers.items()
                 if entry.installed and Role.JUDGE in entry.manifest.roles
                 and provider_id != TX_VERIFY)


def run_case(
    spec: CaseSpec,
    registry: Registry,
    backend: PrevoutBackend,
    artifacts_dir: Path,
    pool: Pool,
    progress: Callable[[dict], None] | None = None,
    judges: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Run one case and return its entry in the report's ``cases`` list."""

    return _CaseRun(spec, registry, backend, artifacts_dir / spec.case_id, pool,
                    progress, judge_ids(spec, registry, judges)).run()


class _CaseRun:
    def __init__(self, spec, registry, backend, directory, pool, progress, judges) -> None:
        self.spec = spec
        self.registry = registry
        self.backend = backend
        self.dir = directory
        self.pool = pool
        self.progress = progress
        self.judges = judges
        self.seeds = {p.name: p.seed_id for p in spec.participants}
        self.scenario = legacy.scenario(resolver_last(spec))
        self.findings: list[Finding] = []
        self.loaded: dict[str, str] = {}    # provider -> seed loaded by reset in this case
        self.resolved_early: set[str] = set()   # participants whose contribute hop resolved outputs
        self.stopped = False
        self.current: bytes | None = None
        self.commitment: str | None = None
        self.tx: bytes | None = None

    def run(self) -> dict[str, Any]:
        spec = self.spec
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "case.yaml").write_text(spec.to_yaml())
        self.prevouts = self.backend.fund(spec)
        (self.dir / "prevouts.json").write_text(json.dumps(
            [{**item, "parent_tx": p.parent_tx.hex()}
             for item, p in zip(prevouts_payload(self.prevouts), self.prevouts)], indent=2) + "\n")
        self.manifest = build_manifest(spec, self.prevouts)
        confirms = spec.resolver != COORDINATOR and self.pool.claims(spec.coordinator, "sp-resolve")
        hops = []
        for n, hop in enumerate(plan(spec, confirms), 1):
            if hop.kind == "coordinator-resolve" and self.resolved_early:
                # A participant already resolved the outputs, so this resolve only confirms.
                hop = replace(hop, kind="confirm")
            record = {"n": n, "role": hop.role, "operation": hop.operation, "provider": hop.provider,
                      "status": "skipped", "artifact": None,
                      "invariants": {"ok": True, "failures": []}, "votes": []}
            if hop.participant is not None:
                record["participant"] = hop.participant
            hops.append(record)
            if self._signed_while_resolving(hop):
                record["reason"] = "signed while resolving early"
            elif not self.stopped:
                self._hop(n, hop, record)
            self._emit({"event": "hop", "case": spec.case_id, "n": n, "role": hop.role,
                        "operation": hop.operation, "provider": hop.provider,
                        "status": record["status"], "invariants_ok": record["invariants"]["ok"]})
        final = self._final(len(hops))
        errored = any(f.cls == "provider-error" for f in self.findings)
        status = "error" if errored else "finding" if self.findings else "clean"
        case = {
            "id": spec.case_id, "seed": spec.seed, "spec": spec.to_dict(), "status": status,
            "hops": hops, "final": final,
            "findings": [{"class": f.cls, "provider": f.provider, "role": f.role, "hop": f.hop,
                          "reason": f.reason, "rule": None} for f in self.findings],
        }
        (self.dir / "case.json").write_text(json.dumps(case, indent=2) + "\n")
        self._emit({"event": "case", "case": spec.case_id, "status": status,
                    "findings": len(self.findings)})
        return case

    def _hop(self, n: int, hop: Hop, record: dict[str, Any]) -> None:
        if hop.kind == "signer" and not self._load_seed(n, hop, record):
            return
        result = self.pool.call(hop.provider, hop.operation, self._payload(hop))
        record["status"] = result.status
        if not result.ok:
            error = result.error or {}
            self._stop("provider-error", hop.provider, hop.role, n,
                       f"{result.status}: {error.get('class')}: {error.get('message')}")
            return
        try:
            if hop.kind == "extract":
                produced = bytes.fromhex(result.output["tx"])
            else:
                produced = base64.b64decode(result.output["psbt"], validate=True)
        except (KeyError, TypeError, ValueError, binascii.Error) as exc:
            record["status"] = "malformed"
            self._stop("provider-error", hop.provider, hop.role, n, f"malformed output: {exc!r}")
            return
        if hop.kind == "extract":
            record["artifact"] = "final.tx"
            (self.dir / "final.tx").write_text(produced.hex() + "\n")
        else:
            record["artifact"] = f"{n:02d}-{hop.role}-{hop.provider}.psbt"
            (self.dir / record["artifact"]).write_bytes(produced)
        try:
            self._check(n, hop, produced, record)
        except _INVARIANT_ERRORS as exc:
            record["invariants"] = {"ok": False, "failures": [str(exc)]}
            self._stop("invariant-violation", hop.provider, hop.role, n, str(exc))
            return
        if hop.stage is None:
            return
        # A hop that resolved early leaves a snapshot with resolved outputs, so judge it as resolve.
        stage = "resolve" if record.get("note") == RESOLVED_EARLY else hop.stage
        votes = collect(self.pool, self.judges, stage, psbt=self.current)
        record["votes"] = [vote.to_dict() for vote in votes]
        (self.dir / f"{n:02d}-{hop.role}-{hop.provider}.votes.json").write_text(
            json.dumps(record["votes"], indent=2) + "\n")
        cls = outcome(votes)
        if cls is not None:
            self.findings.append(Finding(cls, hop.provider, hop.role, n, summary(votes),
                                         self.spec.case_id))

    def _load_seed(self, n: int, hop: Hop, record: dict[str, Any]) -> bool:
        """``reset`` the provider with the participant's seed unless it holds it already."""

        seed = self.seeds[hop.participant]
        if self.loaded.get(hop.provider) == seed:
            return True
        result = self.pool.reset(hop.provider, mnemonic_for(seed), self.spec.network)
        if not result.ok:
            record["status"] = result.status
            error = result.error or {}
            self._stop("provider-error", hop.provider, hop.role, n,
                       f"reset {result.status}: {error.get('class')}: {error.get('message')}")
            return False
        self.loaded[hop.provider] = seed
        return True

    def _payload(self, hop: Hop) -> dict[str, Any]:
        if hop.kind == "create":
            return {"manifest": self.manifest}
        psbt = base64.b64encode(self.current).decode()
        if hop.kind in ("finalize", "extract"):
            return {"psbt": psbt}
        if hop.kind in ("coordinator-resolve", "confirm"):
            return {"psbt": psbt, "commitment": self.commitment, "as": "coordinator"}
        return {"psbt": psbt, "commitment": self.commitment}

    def _signed_while_resolving(self, hop: Hop) -> bool:
        """Whether a sign hop is skipped: its participant resolved early and signed every owned input."""

        if hop.kind != "signer" or hop.phase != "sign" or hop.participant not in self.resolved_early:
            return False
        psbt = parse_psbt(self.current)
        owned = [index for index, item in enumerate(self.spec.inputs) if item.owner == hop.participant]
        return all(any(entry.key_type in _SIGNATURE_KEY_TYPES for entry in psbt.inputs[index].entries)
                   for index in owned)

    def _check(self, n: int, hop: Hop, produced: bytes, record: dict[str, Any]) -> None:
        """Run the hop's invariants and advance the case's current PSBT."""

        if hop.kind == "create":
            require_input_utxos(produced)
            assert_created_inputs(self.manifest, produced)
            check_created(self.spec, self.prevouts, produced)
            self.current = produced
            self.commitment = commitment(produced)
            return
        if hop.kind == "extract":
            self.tx = produced
            return
        diff = semantic_diff(self.current, produced)
        (self.dir / f"{n:02d}-{hop.role}-{hop.provider}.diff.json").write_text(json.dumps(
            {name: [asdict(change) for change in getattr(diff, name)]
             for name in ("added", "removed", "modified")}, indent=2) + "\n")
        if hop.kind == "finalize":
            # A finalizer legitimately drops signing fields, so no additive merge here;
            # what it must keep is the committed transaction.
            if commitment(produced) != self.commitment:
                raise VerificationError("finalizer changed the committed transaction")
            self.current = produced
            return
        if hop.kind == "confirm":
            produced, pruned = restore_pruned_final_inputs(self.current, produced)
            if pruned:
                record["note"] = "pruned finalized inputs " + ", ".join(map(str, pruned))
            assert_resolution_preserves_signatures(self.current, produced)
        merged, _ = merge_psbts(self.current, produced, "strict")
        if hop.kind == "signer":
            phase = hop.phase
            if phase == "contribute" and _resolves_outputs(produced, diff):
                phase = "resolve-sign"
                self.resolved_early.add(hop.participant)
                record["note"] = RESOLVED_EARLY
            _assert_phase_contract(self.scenario, phase, hop.participant, diff)
        elif hop.kind == "coordinator-resolve":
            # The coordinator owns no input: under resolve-sign that allows output
            # scripts (and a global share) and rejects any signature.
            _assert_phase_contract(self.scenario, hop.phase, COORDINATOR, diff)
        self.current = merged

    def _final(self, extract_n: int) -> dict[str, Any]:
        final: dict[str, Any] = {"script": {"verdict": "skipped", "reason": "case stopped"},
                                 "receivers": [], "mempool": None, "mined": None, "spend": None}
        if self.stopped:
            return final
        extractor = self.spec.extractor
        entry = self.registry.providers.get(TX_VERIFY)
        if entry is None or not entry.installed:
            final["script"] = {"verdict": "n/a", "reason": f"{TX_VERIFY} is not installed"}
        else:
            vote = collect(self.pool, [TX_VERIFY], "final-tx", tx=self.tx, prevouts=self.prevouts)[0]
            verdict = {"accept": "valid", "reject": "invalid"}.get(vote.verdict, vote.verdict)
            final["script"] = {"verdict": verdict, "reason": vote.reason}
            if vote.verdict == "reject":
                self._finding("consensus-reject", extractor, Role.EXTRACT.value, extract_n, vote.reason)
            elif vote.verdict == "error":
                self._finding("provider-error", TX_VERIFY, Role.JUDGE.value, None, vote.reason)
        final["receivers"] = [self._scan(provider) for provider in self.spec.receivers]
        chain = self.backend.settle(self.tx, self.prevouts)
        final["mempool"], final["mined"] = chain.mempool, chain.mined
        if chain.mempool is False:
            self._finding("consensus-reject", extractor, Role.EXTRACT.value, extract_n,
                          f"mempool rejected: {chain.reason}")
        return final

    def _scan(self, provider: str) -> dict[str, Any]:
        expected = [(item.recipient, vout, item.amount_sat)
                    for vout, item in enumerate(self.spec.outputs)
                    if item.type == "silent-payment" and recipient(item.recipient).scannable]
        verdict = {"provider": provider, "found": 0, "expected": len(expected)}
        if not expected:
            return {**verdict, "verdict": "n/a", "reason": "no scannable silent payment output"}
        labels: dict[str, set[int]] = {}
        for item in self.spec.outputs:
            if item.type == "silent-payment" and recipient(item.recipient).scannable:
                labels.setdefault(item.recipient, set()).update(
                    () if item.label is None else (item.label,))
        recipients = [{"id": rid, "scan_sk": recipient(rid).scan_sk.hex(),
                       "spend_pk": recipient(rid).spend_pk.hex(), "labels": sorted(used)}
                      for rid, used in labels.items()]
        result = self.pool.call(provider, "scan", {
            "tx": self.tx.hex(), "prevouts": prevouts_payload(self.prevouts),
            "recipients": recipients})
        if not result.ok:
            error = result.error or {}
            reason = f"{result.status}: {error.get('class')}: {error.get('message')}"
            self._finding("provider-error", provider, Role.RECEIVE.value, None, reason)
            return {**verdict, "verdict": "error", "reason": reason}
        found = {(item.get("recipient"), item.get("vout"), item.get("amount_sat"))
                 for item in result.output.get("found", []) if isinstance(item, Mapping)}
        missed = [item for item in expected if item not in found]
        verdict["found"] = len(expected) - len(missed)
        if not missed:
            return {**verdict, "verdict": "found", "reason": ""}
        reason = "missed " + ", ".join(f"{rid} vout {vout} ({amount} sat)" for rid, vout, amount in missed)
        self._finding("receiver-miss", provider, Role.RECEIVE.value, None, reason)
        return {**verdict, "verdict": "missed", "reason": reason}

    def _finding(self, cls: str, provider: str, role: str, hop: int | None, reason: str) -> None:
        self.findings.append(Finding(cls, provider, role, hop, reason, self.spec.case_id))

    def _stop(self, cls: str, provider: str, role: str, hop: int, reason: str) -> None:
        self._finding(cls, provider, role, hop, reason)
        self.stopped = True

    def _emit(self, event: dict[str, Any]) -> None:
        if self.progress is not None:
            self.progress(event)
