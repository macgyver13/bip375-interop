"""Judge votes on one hop's snapshot, and what a set of votes amounts to."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Sequence

from .prevouts import Prevout

if TYPE_CHECKING:
    from .pool import Pool

# Judge stages are the role that produced the snapshot, plus the extracted transaction.
STAGES = ("create", "contribute", "resolve", "sign", "finalize", "final-tx")
VERDICTS = ("accept", "reject", "n/a")


@dataclass(frozen=True)
class Vote:
    judge: str
    verdict: str                       # accept | reject | n/a | error
    reason: str
    rule_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "judge": self.judge,
            "verdict": self.verdict,
            "reason": self.reason,
            "rule_ids": list(self.rule_ids),
        }


def prevouts_payload(prevouts: Sequence[Prevout]) -> list[dict[str, Any]]:
    """Prevouts as the ``judge`` and ``scan`` operations take them."""

    return [{"txid": p.txid, "vout": p.vout, "amount_sat": p.amount_sat,
             "script_pubkey": p.script_pubkey.hex()} for p in prevouts]


def collect(
    pool: "Pool",
    judge_ids: Sequence[str],
    stage: str,
    psbt: bytes | None = None,
    tx: bytes | None = None,
    prevouts: Sequence[Prevout] | None = None,
    input_psbt: bytes | None = None,
) -> list[Vote]:
    """Ask every judge about one snapshot. A judge that fails votes ``error``."""

    if stage not in STAGES:
        raise ValueError(f"unknown judge stage {stage!r}")
    payload: dict[str, Any] = {"stage": stage}
    if psbt is not None:
        payload["psbt"] = base64.b64encode(psbt).decode()
    if input_psbt is not None:
        payload["input_psbt"] = base64.b64encode(input_psbt).decode()
    if tx is not None:
        payload["tx"] = tx.hex()
    if prevouts is not None:
        payload["prevouts"] = prevouts_payload(prevouts)
    votes = []
    for judge in judge_ids:
        result = pool.call(judge, "judge", payload)
        if not result.ok:
            error = result.error or {}
            votes.append(Vote(judge, "error", f"{result.status}: {error.get('message')}"))
            continue
        verdict = result.output.get("verdict")
        if verdict not in VERDICTS:
            votes.append(Vote(judge, "error", f"judge returned verdict {verdict!r}"))
            continue
        votes.append(Vote(judge, verdict, str(result.output.get("reason") or ""),
                          tuple(result.output.get("rule_ids") or ())))
    return votes


def outcome(votes: Sequence[Vote]) -> str | None:
    """``judge-split``, ``all-judges-reject``, or None when the votes are quiet.

    ``n/a`` and ``error`` votes are left out of both.
    """

    verdicts = {vote.verdict for vote in votes} & {"accept", "reject"}
    if verdicts == {"accept", "reject"}:
        return "judge-split"
    if verdicts == {"reject"}:
        return "all-judges-reject"
    return None


def summary(votes: Sequence[Vote]) -> str:
    """Finding reason: each rejecting judge with its reason, then who accepted."""

    rejects = [f"{vote.judge} rejects: {vote.reason}" for vote in votes if vote.verdict == "reject"]
    accepts = [vote.judge for vote in votes if vote.verdict == "accept"]
    return "; ".join(rejects + ([f"accepted by {', '.join(accepts)}"] if accepts else []))
