"""Vector runs against a vectors target, and the impact of one vector set over another.

A vectors target is ``checkout@rev`` in the bips or generator checkout. Its vectors file is
exported and canonicalized (top-level ``task``), and the reference judge runs at a spec
revision: the same bips commit when the vectors come from bips, otherwise ``master@origin``.
Impact is a diff of two ordinary vectors reports, paired by vector description because case
ids are positional and shift when a vector is inserted.
"""

from __future__ import annotations

import hashlib
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import vectors as vector_tier
from .consumer import export_runner, export_vectors, find_flips, run_bips_runner
from .manifest import Registry
from .report import MODE_LABELS
from .revisions import ResolvedRev, parse_target

DEFAULT_SPEC = f"{vector_tier.REFERENCE}@master@origin"
# Statuses that put a provider on the wrong side of a vector.
FAILING = ("disagree", "error", "fail", "differs")


CHECKOUT_NAMES = ("bips", "generator", "bip375-reference", "bip375-test-generator")


def is_target(vectors: str | None) -> bool:
    """``checkout@rev``, or a bare checkout name for its working copy."""
    if vectors is None or Path(vectors).exists():
        return False
    return "@" in vectors or vectors in CHECKOUT_NAMES


def pin_reference(registry: Registry, spec: str, checkout_paths: dict[str, Path],
                  tmp_root: Path) -> tuple[Registry, ResolvedRev]:
    """A registry whose reference checkout is the bips tree at ``spec``."""

    name, _ = parse_target(spec, checkout_paths)
    if name != vector_tier.REFERENCE:
        raise vector_tier.VectorError(f"--spec must name the bips checkout (bips@<rev>), got {spec!r}")
    resolved, tree = export_runner(spec, checkout_paths, tmp_root)
    checkouts = dict(registry.config.checkouts)
    checkouts[vector_tier.REFERENCE] = replace(checkouts[vector_tier.REFERENCE], path=tree)
    return replace(registry, config=replace(registry.config, checkouts=checkouts)), resolved


def run_vectors(registry: Registry, vectors: str | None, *, spec: str | None = None,
                baseline: Mapping[str, Any] | None = None, subjects: Sequence[str] | None = None,
                judges: Sequence[str] | None = None, judges_only: bool = False,
                rules: Sequence = (), artifacts_dir: Path | None = None) -> dict:
    """The vector tier on a path or target, with source, spec and baseline changes recorded."""

    checkout_paths = {name: item.path for name, item in registry.config.checkouts.items()}
    with tempfile.TemporaryDirectory(prefix="vectors_") as tmp:
        tmp_root = Path(tmp)
        source, warnings = None, []
        if is_target(vectors):
            resolved, path, warnings = export_vectors(vectors, checkout_paths, tmp_root)
            source = {"target": vectors, "checkout": resolved.checkout_name, "commit": resolved.commit_id}
            if spec is None:
                spec = (f"{vector_tier.REFERENCE}@{resolved.commit_id}"
                        if resolved.checkout_name == vector_tier.REFERENCE else DEFAULT_SPEC)
        else:
            path = Path(vectors) if vectors else vector_tier.default_path(registry)
        spec_block = None
        if spec is not None:
            registry, spec_rev = pin_reference(registry, spec, checkout_paths, tmp_root)
            spec_block = {"target": spec, "commit": spec_rev.commit_id}
        for warning in warnings:
            print(f"warning: {warning}", file=sys.stderr)
        report = vector_tier.run(registry, path, subjects=subjects, judges=judges,
                                 judges_only=judges_only, rules=rules, artifacts_dir=artifacts_dir)
        digests = psbt_digests(vector_tier.load_vectors(path))
    block = report["vectors"]
    block.update(source=source, spec=spec_block, warnings=warnings, digests=digests)
    if spec_block is not None:
        # The pinned reference ran from a temporary export, so record the spec revision
        # rather than the state of that directory.
        report["checkouts"][vector_tier.REFERENCE] = {
            "revision": spec_block["commit"], "dirty": False, "spec": spec_block["target"]}
    if source is not None:
        report["mode_label"] = f"{MODE_LABELS['vectors']} · {source['target']}"
    if baseline is not None:
        block["changes"] = change_summary(baseline, report)
    return report


def psbt_digests(vectors: Mapping[str, Any]) -> dict[str, str]:
    """``section:description`` -> sha256 of the vector's PSBTs (and expected tx), so a later
    diff can tell a regenerated vector from an unchanged one."""

    digests = {}
    for section in ("valid", "invalid", "workflows"):
        kind = "workflow" if section == "workflows" else section
        for vector in vectors.get(section, []):
            expected = vector.get("expected") or {}
            text = "\n".join((vector.get("psbt", ""), expected.get("psbt", ""), expected.get("tx", "")))
            digests[f"{kind}:{vector['description']}"] = hashlib.sha256(text.encode()).hexdigest()
    return digests


def _statuses(report: Mapping[str, Any]) -> dict[tuple[str, str], dict[str, tuple[str, str]]]:
    """(section, description) -> subject -> (status, reason). A subject is a judge for the
    valid and invalid sections, and provider:role for a workflow step."""

    statuses = {}
    for case in report["cases"]:
        if case["kind"] in ("workflow", "task"):
            subjects = {f"{hop['provider']}:{hop['role']}": (hop["result"], hop.get("reason") or "")
                        for hop in case["hops"]}
        else:
            votes = case["hops"][0]["votes"] if case["hops"] else []
            subjects = {vote["judge"]: (vote["agreement"], vote["reason"]) for vote in votes}
        statuses[(case["kind"], case["description"])] = subjects
    return statuses


def diff_reports(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[dict]:
    """Every subject whose status on a vector changed, including vectors added or removed."""

    old, new = _statuses(before), _statuses(after)
    changes = []
    for key in sorted(set(old) | set(new)):
        was, now = old.get(key, {}), new.get(key, {})
        for subject in sorted(set(was) | set(now)):
            before_status = was.get(subject, ("missing", ""))[0]
            after_status, reason = now.get(subject, ("missing", ""))
            if before_status != after_status:
                changes.append({"section": key[0], "description": key[1], "subject": subject,
                                "before": before_status, "after": after_status, "reason": reason})
    return changes


def change_summary(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict:
    """The ``vectors.changes`` block: status changes, vectors added and removed, wrong-side
    statuses that persist, and vectors whose PSBT changed without any status change."""

    old, new = _statuses(before), _statuses(after)
    items = diff_reports(before, after)
    changed = {(item["section"], item["description"]) for item in items}
    shared = sorted(set(old) & set(new))
    persisting = [
        {"section": key[0], "description": key[1], "subject": subject,
         "status": new[key][subject][0], "reason": new[key][subject][1]}
        for key in shared for subject in sorted(set(old[key]) & set(new[key]))
        if new[key][subject][0] in FAILING and old[key][subject][0] == new[key][subject][0]
    ]
    old_digests = before["vectors"].get("digests") or {}
    new_digests = after["vectors"].get("digests") or {}
    psbt_changed = [
        {"section": key[0], "description": key[1]} for key in shared
        if key not in changed and f"{key[0]}:{key[1]}" in old_digests
        and old_digests[f"{key[0]}:{key[1]}"] != new_digests.get(f"{key[0]}:{key[1]}")
    ]
    as_entries = lambda keys: [{"section": k[0], "description": k[1]} for k in sorted(keys)]
    return {"baseline": before["run_id"], "items": items,
            "added": as_entries(set(new) - set(old)), "removed": as_entries(set(old) - set(new)),
            "persisting": persisting, "psbt_changed": psbt_changed}


def notable(change: Mapping[str, Any]) -> bool:
    """A subject now on the wrong side of a vector, or one whose settled status moved.

    A new vector that a subject handles correctly, or skips, is not news.
    """

    if change["after"] in FAILING:
        return True
    return "missing" not in (change["before"], change["after"])


def vector_impact(registry: Registry, before: str, after: str, *, spec: str | None = None,
                  judges: Sequence[str] | None = None, judges_only: bool = False,
                  runner: str | None = None, nest_task: bool = False, rules: Sequence = (),
                  artifacts_dir: Path | None = None) -> tuple[dict, dict, dict | None]:
    """Run the vector tier on both targets (the second against the first as baseline), and
    optionally one bips runner revision on both vector sets."""

    options = dict(spec=spec, judges=judges, judges_only=judges_only, rules=rules,
                   artifacts_dir=artifacts_dir)
    before_report = run_vectors(registry, before, **options)
    after_report = run_vectors(registry, after, baseline=before_report, **options)
    runner_block = None
    if runner is not None:
        checkout_paths = {name: item.path for name, item in registry.config.checkouts.items()}
        with tempfile.TemporaryDirectory(prefix="vector_impact_") as tmp:
            tmp_root = Path(tmp)
            runner_rev, runner_dir = export_runner(runner, checkout_paths, tmp_root)
            _, before_file, _ = export_vectors(before, checkout_paths, tmp_root, nest_task)
            _, after_file, _ = export_vectors(after, checkout_paths, tmp_root, nest_task)
            old = run_bips_runner(runner_dir, before_file)
            new = run_bips_runner(runner_dir, after_file)
        runner_block = {
            "target": runner, "commit": runner_rev.commit_id,
            "passed": [sum(r.status == "pass" for r in old.values()),
                       sum(r.status == "pass" for r in new.values())],
            "flips": [vars(flip) for flip in find_flips(old, new)],
        }
    return before_report, after_report, runner_block


def _label(report: Mapping[str, Any]) -> str:
    block = report["vectors"]
    source = block.get("source")
    name = f"{source['target']} ({source['commit'][:8]})" if source else block["path"]
    return f"{name}, run {report['run_id']}"


def render(before: Mapping[str, Any], after: Mapping[str, Any], runner: Mapping[str, Any] | None = None) -> str:
    """Plain-text impact: judge counts, workflow role counts, then the notable changes."""

    old, new = before["vectors"], after["vectors"]
    lines = [f"Before: {_label(before)}", f"After:  {_label(after)}"]
    for block, side in ((old, "before"), (new, "after")):
        if block.get("spec"):
            lines.append(f"Spec ({side}): {block['spec']['target']} ({block['spec']['commit'][:8]})")
    lines += [f"warning: {warning}" for warning in old.get("warnings", []) + new.get("warnings", [])]
    columns = ("agree", "disagree", "not comparable", "n/a", "error")
    lines += ["", "Judge".ljust(18) + "".join(c.rjust(16) for c in columns)]
    for judge, counts in new["judges"].items():
        was = old["judges"].get(judge, {})
        lines.append(judge.ljust(18) + "".join(f"{was.get(c, 0)} -> {counts[c]}".rjust(16) for c in columns))
    roles = [(provider, role, counts) for provider, by_role in new["roles"].items()
             for role, counts in by_role.items() if any(counts.values())]
    if roles:
        lines += ["", "Workflow role".ljust(26) + "".join(r.rjust(14) for r in vector_tier.RESULTS)]
        for provider, role, counts in roles:
            was = old["roles"].get(provider, {}).get(role, {})
            lines.append(f"{provider}:{role}".ljust(26)
                         + "".join(f"{was.get(r, 0)} -> {counts[r]}".rjust(14) for r in vector_tier.RESULTS))
    changes = [c for c in (new.get("changes") or {}).get("items", []) if notable(c)]
    for subject in sorted({c["subject"] for c in changes}):
        mine = [c for c in changes if c["subject"] == subject]
        errors = [c for c in mine if c["after"] == "error"]
        lines += ["", f"{subject}:"]
        if errors:
            lines.append(f"  {len(errors)} vectors errored: "
                         f"{(errors[0]['reason'].strip().splitlines() or [''])[-1][:160]}")
        for c in mine:
            if c["after"] == "error":
                continue
            lines.append(f"  * [{c['section']}] {c['description']}")
            detail = f" ({c['reason']})" if c["after"] in FAILING and c["reason"] else ""
            lines.append(f"      {c['before']} -> {c['after']}{detail}")
    summary = new.get("changes") or {}
    for title, key in (("Added vectors", "added"), ("Removed vectors", "removed")):
        if summary.get(key):
            lines += ["", f"{title}:"] + [f"  * [{e['section']}] {e['description']}" for e in summary[key]]
    persisting = summary.get("persisting") or []
    if persisting:
        lines += ["", "Still on the wrong side (unchanged):"]
        for entry in persisting:
            reason = f" ({entry['reason'][:120]})" if entry["reason"] else ""
            lines.append(f"  * {entry['subject']} [{entry['section']}] {entry['description']}: "
                         f"{entry['status']}{reason}")
    regenerated = summary.get("psbt_changed") or []
    if regenerated:
        lines += ["", f"{len(regenerated)} vectors have a new PSBT and no status change:"]
        lines += [f"  * [{e['section']}] {e['description']}" for e in regenerated[:10]]
        if len(regenerated) > 10:
            lines.append(f"  and {len(regenerated) - 10} more")
    if runner:
        lines += ["", f"Runner {runner['target']} ({runner['commit'][:8]}): "
                      f"{runner['passed'][0]} -> {runner['passed'][1]} passed"]
        for flip in runner["flips"]:
            lines.append(f"  * [{flip['kind']}] {flip['description']}: "
                         f"{flip['before_status']} -> {flip['after_status']}")
    return "\n".join(lines)
