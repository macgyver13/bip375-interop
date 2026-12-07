"""Seeded fuzz: random valid cases, shrinking of failures, and promotion to pinned cases.

One run seed fixes the whole sequence. Each case draws a valid row (the constraint filter
already applied) and a regtest decision from one ``random.Random(seed)``. A case's own
``seed`` derives from the run seed and its number, and its spec goes into the report, so a
single case replays without the run.
"""

from __future__ import annotations

import hashlib
import itertools
import random
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

from sp_interop.core.errors import ConfigurationError

from .case import CaseSpec
from .generate import Row, row_spec, valid_rows
from .manifest import Registry
from .prevouts import PrevoutBackend, backend_for

SHRINK_ATTEMPTS = 20
OFFLINE = "offline"
REGTEST = "regtest"

Signature = tuple[str, str, str]


@dataclass(frozen=True)
class Drawn:
    spec: CaseSpec
    regtest: bool


def case_seed(run_seed: int, n: int) -> int:
    return int.from_bytes(hashlib.sha256(f"{run_seed}:{n}".encode()).digest()[:4], "big")


def draw(registry: Registry, rng: random.Random, *, run_seed: int, n: int,
         rows: list[Row] | None = None) -> CaseSpec:
    """Case ``n`` of the run: one valid row from ``rng``, as a spec with id ``fuzz-seed<seed>-<n>``."""

    if rows is None:
        rows = valid_rows(registry)
    if not rows:
        raise ConfigurationError("no installed providers can play a valid fuzz case")
    row = rows[rng.randrange(len(rows))]
    return row_spec(f"fuzz-seed{run_seed}-{n}", row, registry, case_seed(run_seed, n))


def stream(registry: Registry, seed: int, sample: float) -> Iterator[Drawn]:
    """Every case of the run, in order. Each case runs on regtest with probability
    ``sample``, decided by the same rng that draws the row."""

    rows = valid_rows(registry)
    rng = random.Random(seed)
    for n in itertools.count(1):
        spec = draw(registry, rng, run_seed=seed, n=n, rows=rows)
        yield Drawn(spec, rng.random() < sample)


def signatures(case: Mapping[str, Any]) -> frozenset[Signature]:
    return frozenset((f["class"], f["provider"], f["role"]) for f in case["findings"])


def _valid(spec: CaseSpec) -> bool:
    try:
        CaseSpec.from_dict(spec.to_dict())
    except ConfigurationError:
        return False
    return True


def _candidates(spec: CaseSpec) -> Iterator[CaseSpec]:
    """Each one-step reduction of ``spec``, most drastic kinds first. Invalid ones are
    left for the caller to skip."""

    silent = sum(1 for output in spec.outputs if output.type == "silent-payment")
    for n, output in enumerate(spec.outputs):
        if output.type == "silent-payment" and silent == 1:
            continue
        yield replace(spec, outputs=spec.outputs[:n] + spec.outputs[n + 1:])
    for n, item in enumerate(spec.inputs):
        rest = spec.inputs[:n] + spec.inputs[n + 1:]
        if any(other.owner == item.owner for other in rest):
            yield replace(spec, inputs=rest)
    if len(spec.participants) > 1:
        for participant in spec.participants:
            kept = tuple(p for p in spec.participants if p.name != participant.name)
            heir = kept[0].name
            inputs = tuple(replace(i, owner=heir) if i.owner == participant.name else i
                           for i in spec.inputs)
            resolver = kept[-1].name if spec.resolver == participant.name else spec.resolver
            yield replace(spec, participants=kept, inputs=inputs, resolver=resolver)
    last = spec.participants[-1].name
    if spec.resolver != last:
        yield replace(spec, resolver=last)
    mode = "global" if spec.contribution_mode == "per-input" else "per-input"
    yield replace(spec, contribution_mode=mode)


def shrink(spec: CaseSpec, failing_signature: Signature,
           runner: Callable[[CaseSpec], Mapping[str, Any]]) -> CaseSpec:
    """Greedy reduction: keep the first one-step reduction whose run still shows
    ``failing_signature`` (class, provider, role), and repeat until a full pass keeps none
    or SHRINK_ATTEMPTS runs are spent. Each trial gets its own id, ``<case>-shrink-N``, so its
    artifacts do not overwrite the original's."""

    base = spec.case_id
    current, attempts, improved = spec, 0, True
    seen = {spec.canonical()}
    while improved and attempts < SHRINK_ATTEMPTS:
        improved = False
        for candidate in _candidates(current):
            if attempts == SHRINK_ATTEMPTS:
                break
            # Mode flips would otherwise undo each other forever; a spec is tried once.
            if candidate.canonical() in seen or not _valid(candidate):
                continue
            seen.add(candidate.canonical())
            attempts += 1
            trial = replace(candidate, id=f"{base}-shrink-{attempts}")
            if failing_signature in signatures(runner(trial)):
                current, improved = trial, True
                break
    return current


class Backends:
    """Prevout backends by name. Each is built on first use (regtest starts bitcoind) and
    all are closed together."""

    def __init__(self, config: Path | None) -> None:
        self._config = config
        self._made: dict[str, PrevoutBackend] = {}

    def get(self, name: str) -> PrevoutBackend:
        if name not in self._made:
            self._made[name] = backend_for(name, self._config)
        return self._made[name]

    def close(self) -> None:
        made, self._made = self._made, {}
        for backend in made.values():
            backend.close()


def write_pinned(path: Path, spec: CaseSpec, source: str) -> Path:
    """Write ``spec`` as a pinned case with a comment naming ``source``. Refuses to
    overwrite an existing file."""

    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x") as handle:
            handle.write(f"# Promoted from {source}.\n" + spec.to_yaml())
    except FileExistsError as exc:
        raise ConfigurationError(f"{path} already exists; pick another --name") from exc
    return path
