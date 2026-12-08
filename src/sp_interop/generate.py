"""Case generation: dimensions, the constraint filter, pairwise rows and coverage gaps.

A row fixes one value per dimension. Slots a row does not use (the second participant
of a one-participant row) are None and form no pairs. The constraint filter keeps only
rows some installed manifest can play, so every pair the covering array reaches is one
that a real case carries. Only the manifests' declared roles and features are read; no
provider process is started.
"""

from __future__ import annotations

import heapq
import itertools
import random
from dataclasses import dataclass, replace
from typing import Any, Mapping

from sp_interop.core.errors import ConfigurationError

from .case import CaseSpec
from .hops import plan
from .manifest import ProviderEntry, ProviderManifest, Registry
from .roles import Role

# The order fixes pair identity and tie-breaks, so keep it stable.
DIMENSIONS = (
    "coordinator", "participants", "signer-1", "signer-2", "resolver", "mode",
    "input-1-type", "input-1-sighash", "input-2-type", "input-2-sighash",
    "outputs", "finalizer", "extractor", "spend",
)
# Dimensions holding a provider id: a row plays the focus provider when one of them is it.
PROVIDER_DIMENSIONS = ("coordinator", "signer-1", "signer-2", "finalizer", "extractor", "spend")
PARTICIPANT_COUNTS = (1, 2)
RESOLVERS = ("last", "first", "coordinator")
MODES = ("per-input", "global")
INPUT_TYPES = ("p2wpkh", "p2tr-keypath")
SIGHASHES = ("all", "default")
OUTPUT_SHAPES = ("sp-1", "sp-1-change", "sp-2", "sp-1-label")
NAMES = ("alice", "bob")
SEED_IDS = ("test-a", "test-b")
INPUT_AMOUNT = 100_000
FEE = 1_000
CHANGE = 10_000
LABEL = 1

Row = dict[str, Any]
Pair = tuple[tuple[str, Any], tuple[str, Any]]


@dataclass(frozen=True)
class Catalog:
    """The installed providers, grouped by the roles they claim."""

    manifests: Mapping[str, ProviderManifest]
    coordinators: tuple[str, ...]
    signers: tuple[str, ...]
    finalizers: tuple[str, ...]
    extractors: tuple[str, ...]
    receivers: tuple[str, ...]
    spenders: tuple[str, ...]

    @classmethod
    def of(cls, registry: Registry) -> "Catalog":
        manifests = {entry.manifest.id: entry.manifest for entry in registry.installed()}

        def claiming(*roles: Role) -> tuple[str, ...]:
            return tuple(sorted(pid for pid, m in manifests.items() if set(roles) & set(m.roles)))

        spenders = tuple(pid for pid in claiming(Role.SPEND) if "bip376" in manifests[pid].features)
        return cls(manifests, claiming(Role.CREATE),
                   claiming(Role.CONTRIBUTE, Role.RESOLVE, Role.SIGN),
                   claiming(Role.FINALIZE), claiming(Role.EXTRACT), claiming(Role.RECEIVE), spenders)

    def claims(self, provider: str, *roles: Role) -> bool:
        return set(roles) <= set(self.manifests[provider].roles)

    def has(self, provider: str, feature: str) -> bool:
        return feature in self.manifests[provider].features


def _axes(catalog: Catalog, count: int) -> list[tuple[str, tuple[Any, ...]]]:
    """Each dimension with its values for a row of ``count`` participants."""

    second = count == 2
    values = {
        "coordinator": catalog.coordinators,
        "participants": (count,),
        "signer-1": catalog.signers,
        "signer-2": catalog.signers if second else (None,),
        "resolver": RESOLVERS,
        "mode": MODES,
        "input-1-type": INPUT_TYPES,
        "input-1-sighash": SIGHASHES,
        "input-2-type": INPUT_TYPES if second else (None,),
        "input-2-sighash": SIGHASHES if second else (None,),
        "outputs": OUTPUT_SHAPES,
        "finalizer": catalog.finalizers,
        "extractor": catalog.extractors,
        "spend": ("none", *catalog.spenders),
    }
    return [(name, values[name]) for name in DIMENSIONS]


def _scheduled(row: Row, catalog: Catalog) -> set[str]:
    """The participants the case's plan gives a contribute or sign hop."""

    return {hop.participant for hop in plan(_spec("row", row, catalog, 0), False)
            if hop.kind == "signer" and hop.phase in ("contribute", "sign")}


def reject_reasons(row: Row, catalog: Catalog) -> list[str]:
    """The constraints ``row`` breaks; an empty list means some installed manifests can play it."""

    count = row["participants"]
    reasons = []
    for n in range(1, count + 1):
        signer = row[f"signer-{n}"]
        if row["mode"] == "per-input" and not catalog.has(signer, "per-input-share"):
            reasons.append("per-input-share")
        if count == 2 and not catalog.has(signer, "co-owner"):
            reasons.append("co-owner")
        if row[f"input-{n}-sighash"] == "default":
            if row[f"input-{n}-type"] != "p2tr-keypath":
                reasons.append("sighash-type")
            elif not catalog.has(signer, "sighash-default"):
                reasons.append("sighash-default")
    if row["mode"] == "global":
        if count != 1:
            reasons.append("global-participants")
        elif not catalog.has(row["signer-1"], "global-share"):
            reasons.append("global-share")
    if row["resolver"] == "coordinator":
        if not catalog.claims(row["coordinator"], Role.RESOLVE):
            reasons.append("resolver-coordinator")
    else:
        if row["resolver"] == "first" and count == 1:
            reasons.append("resolver-first")
        index = 1 if row["resolver"] == "first" else count
        # A participant that resolves also signs its own inputs; a keyless coordinator cannot.
        if not catalog.has(row[f"signer-{index}"], "resolve-signs"):
            reasons.append("resolver-participant")
    if row["outputs"] == "sp-1-label" and not catalog.has(row["coordinator"], "label-recipient"):
        reasons.append("label-recipient")
    if row["outputs"] == "sp-2" and not catalog.has(row["coordinator"], "multi-recipient"):
        reasons.append("multi-recipient")
    if row["spend"] != "none" and not any(item["type"] == "silent-payment"
                                          for item in _outputs(row["outputs"], INPUT_AMOUNT)):
        reasons.append("spend-output")
    if not reasons:
        # Building the plan needs a valid case, so only rows the checks above keep get here.
        scheduled = _scheduled(row, catalog)
        for n in range(1, count + 1):
            if NAMES[n - 1] in scheduled and not catalog.claims(row[f"signer-{n}"], Role.CONTRIBUTE, Role.SIGN):
                reasons.append("contribute-sign")
    return reasons


def valid_rows(registry: Registry, focus: str | None = None) -> list[Row]:
    """Every row the constraint filter keeps, in dimension order. With ``focus``, only the
    rows where that provider fills a slot."""

    catalog = Catalog.of(registry)
    rows = []
    for count in PARTICIPANT_COUNTS:
        axes = _axes(catalog, count)
        names = [name for name, _ in axes]
        for values in itertools.product(*(vals for _, vals in axes)):
            row = dict(zip(names, values))
            if focus is not None and focus not in (row[name] for name in PROVIDER_DIMENSIONS):
                continue
            if not reject_reasons(row, catalog):
                rows.append(row)
    return rows


def _pairs(row: Row) -> frozenset[Pair]:
    items = [(name, row[name]) for name in DIMENSIONS if row[name] is not None]
    return frozenset(itertools.combinations(items, 2))


def _names_focus(pair: Pair, focus: str) -> bool:
    return any(name in PROVIDER_DIMENSIONS and value == focus for name, value in pair)


def covering_rows(registry: Registry, focus: str | None = None, seed: int = 0) -> list[Row]:
    """A greedy pairwise covering array over the valid rows.

    Every pair some valid row carries is covered. With ``focus``, only the rows where the
    focus provider plays a slot are kept, and the pairs covered are those naming its values.
    Each step takes the row covering the most uncovered pairs; ties go to the order a
    shuffle seeded by ``seed`` gives, so a seed always yields the same rows.
    """

    if focus is not None and focus not in Catalog.of(registry).manifests:
        raise ConfigurationError(f"provider {focus} is not installed")
    rows = valid_rows(registry, focus)
    if focus is not None and not rows:
        raise ConfigurationError(f"provider {focus} plays no role a generated case can use")
    random.Random(seed).shuffle(rows)
    row_pairs = [_pairs(row) for row in rows]
    everything = set().union(*row_pairs)
    targets = everything if focus is None else {p for p in everything if _names_focus(p, focus)}
    per_row = [pairs & targets for pairs in row_pairs]

    # Lazy greedy: gains only shrink, so a stale heap key is an upper bound and a row
    # whose refreshed key still leads the heap is the true best.
    uncovered = set(targets)
    heap = [(-len(pairs), index) for index, pairs in enumerate(per_row) if pairs]
    heapq.heapify(heap)
    chosen = []
    while uncovered and heap:
        _, index = heapq.heappop(heap)
        gain = len(per_row[index] & uncovered)
        if gain == 0:
            continue
        if heap and (-gain, index) > heap[0]:
            heapq.heappush(heap, (-gain, index))
            continue
        chosen.append(index)
        uncovered -= per_row[index]
    return [rows[index] for index in chosen]


def _outputs(shape: str, budget: int) -> list[dict[str, Any]]:
    def silent(recipient: str, amount: int, label: int | None = None) -> dict[str, Any]:
        return {"type": "silent-payment", "recipient": recipient, "label": label,
                "amount_sat": amount}

    if shape == "sp-1":
        return [silent("rcpt-1", budget)]
    if shape == "sp-1-change":
        return [silent("rcpt-1", budget - CHANGE), {"type": "p2wpkh", "amount_sat": CHANGE}]
    if shape == "sp-2":
        first = budget // 2
        return [silent("rcpt-1", first), silent("rcpt-2", budget - first)]
    return [silent("rcpt-1", budget, LABEL)]


def _spec(case_id: str, row: Row, catalog: Catalog, seed: int) -> CaseSpec:
    count = row["participants"]
    resolver = {"first": NAMES[0], "last": NAMES[count - 1], "coordinator": "coordinator"}
    outputs = _outputs(row["outputs"], INPUT_AMOUNT * count - FEE)
    # Spending the smallest silent payment output, less a fee, keeps every found output spendable.
    spend = None
    if row["spend"] != "none":
        smallest = min(item["amount_sat"] for item in outputs if item["type"] == "silent-payment")
        spend = {"provider": row["spend"], "outputs": [{"type": "p2wpkh", "amount_sat": smallest - FEE}]}
    return CaseSpec.from_dict({
        "id": case_id,
        "seed": seed,
        "participants": [{"name": NAMES[n], "provider": row[f"signer-{n + 1}"],
                          "seed_id": SEED_IDS[n]} for n in range(count)],
        "coordinator": row["coordinator"],
        "resolver": resolver[row["resolver"]],
        "finalizer": row["finalizer"],
        "extractor": row["extractor"],
        "receivers": list(catalog.receivers),
        "contribution_mode": row["mode"],
        "inputs": [{"owner": NAMES[n], "type": row[f"input-{n + 1}-type"],
                    "amount_sat": INPUT_AMOUNT, "sighash": row[f"input-{n + 1}-sighash"]}
                   for n in range(count)],
        "outputs": outputs,
        "spend": spend,
    })


def pairwise(registry: Registry, focus: str | None = None, seed: int = 0) -> list[CaseSpec]:
    """The covering rows as case specs, ids ``pairwise-1`` onward in generation order."""

    catalog = Catalog.of(registry)
    return [_spec(f"pairwise-{n}", row, catalog, seed)
            for n, row in enumerate(covering_rows(registry, focus, seed), 1)]


def coverage_gaps(registry: Registry, focus: str, seed: int = 0) -> list[dict[str, Any]]:
    """Providers declared in ``providers/`` but not installed, with the extra pairwise rows
    each would add to ``focus``'s gate if it were installed."""

    base = len(covering_rows(registry, focus, seed))
    gaps = []
    for provider_id, entry in registry.providers.items():
        if entry.installed:
            continue
        providers = {**registry.providers, provider_id: ProviderEntry(entry.manifest, True, None)}
        grown = len(covering_rows(replace(registry, providers=providers), focus, seed))
        gaps.append({"provider": provider_id, "reason": entry.reason, "would_add": grown - base})
    return gaps


def row_spec(case_id: str, row: Row, registry: Registry, seed: int = 0) -> CaseSpec:
    """The case spec a valid row describes, the same conversion ``pairwise`` applies."""

    return _spec(case_id, row, Catalog.of(registry), seed)
