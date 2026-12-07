"""Run report: the ``sp-interop.interop-run/1`` JSON the GUI and CLI share, plus an HTML view."""

from __future__ import annotations

import json
import re
from collections import Counter
from html import escape
from pathlib import Path
from typing import Any, Mapping, Sequence

from sp_interop.core.errors import ConfigurationError

from .findings import Rule
from .hops import HARNESS

INTEROP_RUN_SCHEMA = "sp-interop.interop-run/1"
LEGACY_REPORT_SCHEMA = "sp-interop.report/1"
SCHEMA = INTEROP_RUN_SCHEMA
VECTOR_MATRIX_SCHEMA = "sp-interop.vector-matrix/1"
CELL_STATUSES = ("pass", "fail", "differs", "unsupported", "error")
VECTOR_MATRIX_TOP_LEVEL = (
    "schema", "run_id", "started", "finished", "source", "spec", "projects",
    "vectors", "summary", "comparison", "coverage_gaps", "exit_code",
)
MODE_LABELS = {
    "case": "Single case", "run": "Single case", "gate": "Project gate (pairwise)",
    "vectors": "BIP-375 vectors", "fuzz": "Random fuzz", "replay": "Replay",
}
GRID_ROLES = ("create", "contribute", "resolve", "sign", "finalize", "extract", "spend")
KINDS = ("clean", "known", "stopped", "new")
INTEROP_RUN_TOP_LEVEL = (
    "schema", "run_id", "mode", "started", "finished", "backend", "projects",
    "cases", "overview", "coverage_gaps", "fuzz", "replay_of", "summary", "exit_code",
)
LEGACY_TOP_LEVEL = (
    "schema", "run_id", "mode", "started", "finished", "backend", "profile", "checkouts",
    "providers", "cases", "coverage", "summary", "exit_code",
)
TOP_LEVEL = INTEROP_RUN_TOP_LEVEL
CASE_STATUSES = ("clean", "finding", "error")


def summarize(
    cases: Sequence[Mapping[str, Any]],
    not_run: Sequence[str] = (),
) -> dict[str, Any]:
    """Counts cases by status and findings by whether a rule matched them."""

    findings = [f for case in cases for f in case.get("findings", [])]
    return {
        "cases": len(cases),
        "clean": sum(1 for case in cases if case["status"] == "clean"),
        "known": sum(1 for f in findings if f.get("rule")),
        "unmatched": sum(1 for f in findings if not f.get("rule")),
        "errors": sum(1 for case in cases if case["status"] == "error"),
        "not_run": list(not_run),
    }


def _normalize_projects(
    providers: Mapping[str, Mapping[str, Any]],
    projects: Mapping[str, Mapping[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    if projects is not None:
        return {pid: dict(meta) for pid, meta in projects.items()}
    result: dict[str, dict[str, Any]] = {}
    for pid, info in providers.items():
        raw_impl = info.get("implementation")
        impl = None
        if isinstance(raw_impl, Mapping):
            impl = {
                "name": raw_impl.get("name"),
                "version": raw_impl.get("version"),
                "source_revision": raw_impl.get("sourceRevision") or raw_impl.get("source_revision"),
                "artifact_digest": raw_impl.get("artifactDigest") or raw_impl.get("artifact_digest"),
            }
        result[pid] = {
            "installed": info.get("installed", True),
            "kit": info.get("kit", False),
            "implementation": impl,
            "checkout": info.get("checkout"),
            "capabilities": info.get("capabilities"),
            "missing_roles": list(info.get("missing_roles", ())),
        }
    return result


def build_report(
    *,
    run_id: str,
    mode: str,
    started: str,
    finished: str,
    backend: str,
    profile: str | None,
    checkouts: Mapping[str, Mapping[str, Any]],
    providers: Mapping[str, Mapping[str, Any]],
    cases: Sequence[Mapping[str, Any]],
    gaps: Sequence[Mapping[str, Any]] = (),
    exit_code: int,
    rules: Sequence[Rule] = (),
    projects: Mapping[str, Mapping[str, Any]] | None = None,
    not_run: Sequence[str] = (),
    fuzz: Mapping[str, Any] | None = None,
    replay_of: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    labelled = []
    for case in cases:
        item = dict(case, label=case_label(case))
        if "ground_truth" not in item and "final" in item:
            item["ground_truth"] = item["final"]
        item.setdefault("shrunk", None)
        labelled.append(item)
    gap_list = list(gaps)
    report: dict[str, Any] = {
        "schema": INTEROP_RUN_SCHEMA,
        "run_id": run_id,
        "mode": mode,
        "mode_label": MODE_LABELS.get(mode, mode),
        "started": started,
        "finished": finished,
        "backend": backend,
        "profile": profile,
        "projects": _normalize_projects(providers, projects),
        "checkouts": dict(checkouts),
        "providers": dict(providers),
        "cases": labelled,
        "coverage_gaps": gap_list,
        "coverage": {"gaps": gap_list},
        "fuzz": dict(fuzz) if fuzz is not None else None,
        "replay_of": dict(replay_of) if replay_of is not None else None,
        "summary": summarize(labelled, not_run=not_run),
        "exit_code": exit_code,
    }
    report["overview"] = build_overview(report, rules)
    validate_report(report)
    return report


def case_label(case: Mapping[str, Any]) -> str:
    """The case's own label (vector and workflow cases carry one), else a line built from its spec."""

    if case.get("label"):
        return case["label"]
    spec = case.get("spec")
    if not spec:
        return case["id"]
    providers = {p["name"]: p["provider"] for p in spec["participants"]}
    coordinator = spec["coordinator"]
    parts = [f"{coordinator} creates"]
    if spec["resolver"] == "coordinator":
        parts.append(f"{coordinator} resolves")
    else:
        parts.append(f"{providers[spec['resolver']]} resolves and signs")
    if spec["finalizer"] == spec["extractor"]:
        parts.append(f"{spec['finalizer']} finalizes and extracts")
    else:
        parts.append(f"{spec['finalizer']} finalizes")
        parts.append(f"{spec['extractor']} extracts")
    if spec.get("spend"):
        parts.append(f"{spec['spend']['provider']} spends")
    inputs = len(spec["inputs"])
    silent = sum(1 for o in spec["outputs"] if o["type"] == "silent-payment")
    plain = len(spec["outputs"]) - silent
    tail = f"{inputs} input{'s' if inputs != 1 else ''} \u2192 {silent} silent payment{'s' if silent != 1 else ''}"
    if plain:
        tail += f", {plain} plain output{'s' if plain != 1 else ''}"
    parts.append(tail)
    return " \u00b7 ".join(parts)


def build_overview(report: Mapping[str, Any], rules: Sequence[Rule] = ()) -> dict[str, Any]:
    """The precomputed overview the GUI and the HTML header read: verdict, case buckets,
    ground-truth counts, root causes and the provider x role grid."""

    cases = report["cases"]
    by_id = {rule.id: rule for rule in rules}
    entries = [(case, item) for case in cases for item in case.get("findings", [])]
    buckets = Counter(_case_bucket(case) for case in cases)
    return {
        "verdict": "new" if any(_kind(case, item) == "new" for case, item in entries) else "explained",
        "cases": {"total": len(cases), **{kind: buckets.get(kind, 0) for kind in KINDS}},
        "ground_truth": _ground_truth(report),
        "causes": _causes(entries, by_id),
        "grid": _grid(cases, entries),
    }


def _case_bucket(case: Mapping[str, Any]) -> str:
    findings = case.get("findings", [])
    if any(not item.get("rule") for item in findings):
        return "new"
    if case["status"] == "error":
        return "stopped"
    return "known" if findings else "clean"


def _kind(case: Mapping[str, Any], item: Mapping[str, Any]) -> str:
    if not item.get("rule"):
        return "new"
    return "stopped" if case["status"] == "error" else "known"


def _ground_truth(report: Mapping[str, Any]) -> dict[str, int]:
    finals = [
        case.get("ground_truth") or case.get("final")
        for case in report["cases"]
        if case.get("ground_truth") or case.get("final")
    ]
    script = [final.get("script") or {} for final in finals]
    receivers = [r for final in finals for r in final.get("receivers", []) if r.get("expected", 0) > 0]
    spends = [final.get("spend") or {} for final in finals]
    return {
        "script_valid": sum(1 for s in script if s.get("verdict") == "valid"),
        "script_total": sum(1 for s in script if s.get("verdict") in ("valid", "invalid")),
        "found": sum(r.get("found", 0) for r in receivers),
        "found_expected": sum(r["expected"] for r in receivers),
        "stopped": sum(1 for s in script if s.get("verdict") == "skipped"),
        "spent": sum(1 for s in spends if s.get("verdict") == "spent"),
        "spend_attempted": sum(1 for s in spends if s.get("verdict") not in (None, "n/a")),
        "mempool": sum(1 for final in finals if final.get("mempool") is True),
        "mined": sum(1 for final in finals if final.get("mined") is True),
        "regtest_cases": sum(1 for case in report["cases"]
                             if case.get("backend", report["backend"]) == "regtest"),
    }


def _causes(entries: Sequence[tuple[Mapping[str, Any], Mapping[str, Any]]],
            by_id: Mapping[str, Rule]) -> list[dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    for case, item in entries:
        rule = by_id.get(item["rule"]) if item.get("rule") else None
        text = _normalize(item["reason"], case["id"])
        dissenter, verb = _dissent(text)
        if item.get("rule"):
            key = item["rule"]
        elif dissenter and item["role"] == "judge":
            # A vector judge's reason carries per-vector detail and the judges that voted:
            # group by who dissents, which way, and on which kind of vector.
            key = f"{item['class']}|{dissenter}|{verb}|{case.get('kind')}"
        else:
            key = f"{item['class']}|{dissenter or item['provider']}|{text[:80]}"
        group = groups.get(key)
        if group is None:
            group = groups[key] = {
                "key": key, "status": rule.status if rule else ("known" if item.get("rule") else "new"),
                "stops_cases": False, "rule": item.get("rule") or None,
                "title": _title(rule, item, dissenter, verb, case.get("kind")),
                "detail": (rule.detail if rule and rule.detail else text),
                "cases": [], "findings": 0, "where": Counter(),
            }
        if case["id"] not in group["cases"]:
            group["cases"].append(case["id"])
        group["findings"] += 1
        group["stops_cases"] = group["stops_cases"] or case["status"] == "error"
        group["where"][(item["provider"], item["role"])] += 1
    causes = []
    for group in groups.values():
        where = group.pop("where")
        group["where"] = [{"provider": p, "role": r, "count": n} for (p, r), n in where.items()]
        causes.append(group)
    causes.sort(key=lambda c: (c["status"] != "new", -len(c["cases"]), c["key"]))
    return causes


def _title(rule: Rule | None, item: Mapping[str, Any], dissenter: str | None, verb: str | None,
           kind: str | None = None) -> str:
    if rule is not None:
        return rule.title or rule.id.replace("-", " ")
    if dissenter and item["role"] == "judge":
        if kind in ("valid", "invalid"):
            return f"{dissenter} {verb} {kind} vectors"
        return f"{dissenter} {verb} where the other judges {'reject' if verb == 'accepts' else 'accept'}"
    if dissenter:
        return f"{dissenter} {verb} {item['provider']} {item['role']} output"
    return f"{item['provider']} {item['class']} at {item['role']}"


def _normalize(reason: str, case_id: str) -> str:
    text = reason[len(case_id) + 2:] if reason.startswith(case_id + ": ") else reason
    return re.sub(r"\b(input|output) \d+", r"\1 N", text)


def _dissent(text: str) -> tuple[str | None, str | None]:
    found = re.match(r"(\S+) (rejects|accepts)\b", text)
    return (found.group(1), found.group(2)) if found else (None, None)


def _grid(cases: Sequence[Mapping[str, Any]],
          entries: Sequence[tuple[Mapping[str, Any], Mapping[str, Any]]]) -> dict[str, Any]:
    played: dict[str, set[str]] = {}
    for case in cases:
        for hop in case.get("hops", []):
            provider, role = hop.get("provider"), hop.get("role")
            if provider in (None, HARNESS) or role not in GRID_ROLES:
                continue
            played.setdefault(provider, set()).add(role)
    kinds: dict[tuple[str, str], list[str]] = {}
    for case, item in entries:
        kinds.setdefault((item["provider"], item["role"]), []).append(_kind(case, item))
    rows = []
    for provider, roles in played.items():
        cells = []
        for role in GRID_ROLES:
            if role not in roles:
                cells.append({"role": role, "kind": "none", "count": 0})
                continue
            found = kinds.get((provider, role), [])
            worst = max(found, key=KINDS.index) if found else "clean"
            cells.append({"role": role, "kind": worst, "count": len(found)})
        rows.append({"provider": provider, "cells": cells})
    return {"roles": list(GRID_ROLES), "rows": rows}


def validate_report(report: Mapping[str, Any]) -> None:
    schema = report.get("schema")
    if schema == INTEROP_RUN_SCHEMA:
        required = INTEROP_RUN_TOP_LEVEL
    elif schema == LEGACY_REPORT_SCHEMA:
        required = LEGACY_TOP_LEVEL
    else:
        raise ConfigurationError(
            f"report schema must be {INTEROP_RUN_SCHEMA} (or legacy {LEGACY_REPORT_SCHEMA})"
        )
    for name in required:
        if name not in report:
            raise ConfigurationError(f"report is missing {name}")
    for case in report["cases"]:
        if case.get("status") not in CASE_STATUSES:
            raise ConfigurationError(f"case {case.get('id')}: status must be one of {CASE_STATUSES}")


def write_report(directory: Path, report: Mapping[str, Any]) -> tuple[Path, Path]:
    validate_report(report)
    directory.mkdir(parents=True, exist_ok=True)
    json_path = directory / "report.json"
    html_path = directory / "report.html"
    json_path.write_text(json.dumps(report, indent=2) + "\n")
    html_path.write_text(render_html(report))
    return json_path, html_path


def validate_vector_matrix(report: Mapping[str, Any]) -> None:
    if report.get("schema") != VECTOR_MATRIX_SCHEMA:
        raise ConfigurationError(f"vector matrix schema must be {VECTOR_MATRIX_SCHEMA}")
    for name in VECTOR_MATRIX_TOP_LEVEL:
        if name not in report:
            raise ConfigurationError(f"vector matrix report is missing {name}")
    for vector in report["vectors"]:
        for field in ("id", "key", "section", "description", "cells"):
            if field not in vector:
                raise ConfigurationError(f"vector row {vector.get('id')} is missing {field}")
        for cell_key, cell in vector["cells"].items():
            if cell.get("status") not in CELL_STATUSES:
                raise ConfigurationError(
                    f"vector {vector['id']} cell {cell_key}: status must be one of {CELL_STATUSES}"
                )


def write_vector_matrix(directory: Path, report: Mapping[str, Any]) -> Path:
    validate_vector_matrix(report)
    directory.mkdir(parents=True, exist_ok=True)
    json_path = directory / "report.json"
    json_path.write_text(json.dumps(report, indent=2) + "\n")
    return json_path


_STYLE = """
body { background: #1B1B1B; color: #DCDCDC; font: 14px/1.4 system-ui, sans-serif; margin: 16px; }
section { background: #202020; border: 1px solid #3C3C3C; border-radius: 4px; padding: 8px 12px; margin: 12px 0; }
table { border-collapse: collapse; margin: 6px 0; }
th, td { border: 1px solid #3C3C3C; padding: 3px 8px; text-align: left; vertical-align: top; }
th { color: #8C8C8C; font-weight: normal; }
h1, h2, h3 { font-weight: 600; margin: 6px 0; }
a { color: #5AAAFF; }
.muted { color: #8C8C8C; }
.warn { color: #FF8F00; }
::selection { background: #005C80; }
.banner { border-left: 4px solid; padding: 8px 12px; margin: 12px 0; font-size: 16px; }
.banner.explained { border-color: #4CAF50; color: #4CAF50; }
.banner.new { border-color: #E05A5A; color: #E05A5A; }
.bar { display: flex; height: 14px; background: #2A2A2A; border-radius: 3px; overflow: hidden; }
.seg { display: block; height: 100%; }
.seg.clean, .swatch.clean { background: #4CAF50; }
.seg.known, .swatch.known { background: #5AAAFF; }
.seg.stopped, .swatch.stopped { background: #FF8F00; }
.seg.new, .swatch.new { background: #E05A5A; }
.swatch { display: inline-block; width: 12px; height: 12px; border-radius: 2px; margin: 0 4px 0 10px; vertical-align: middle; }
.swatch.none { background: #2A2A2A; }
.badge { display: inline-block; padding: 0 6px; border-radius: 3px; font-size: 12px; color: #1B1B1B; }
.badge.new { background: #E05A5A; }
.badge.known { background: #5AAAFF; }
.badge.upstream-reported { background: #B38BFF; }
.badge.wontfix { background: #8C8C8C; }
.cell { text-align: center; min-width: 40px; }
.cell.none { color: #5C5C5C; }
.cell.clean { background: #1E3A24; }
.cell.known { background: #1C2E44; }
.cell.stopped { background: #4A3510; }
.cell.new { background: #5A1E1E; }
"""


def render_html(report: Mapping[str, Any]) -> str:
    """Self-contained page: inline CSS only, no scripts, no external requests."""

    summary = report["summary"]
    parts = [
        "<!doctype html><html><head><meta charset='utf-8'>",
        f"<title>sp-interop {_e(report['run_id'])}</title><style>{_STYLE}</style></head><body>",
        f"<h1>sp-interop run {_e(report['run_id'])}</h1>",
        f"<p class='muted'>{_e(report.get('mode_label', report['mode']))}, backend {_e(report['backend'])}, "
        f"{_e(report['started'])} to {_e(report['finished'])}, exit code {_e(report['exit_code'])}</p>",
        _overview_html(report["overview"]),
        "<section><h2>Summary</h2>",
        _table(["cases", "clean", "known", "unmatched", "errors"],
               [[summary[k] for k in ("cases", "clean", "known", "unmatched", "errors")]]),
        "</section>",
    ]
    for case in report["cases"]:
        parts.append(_case_html(case))
    gaps = report.get("coverage_gaps")
    if gaps is None:
        gaps = (report.get("coverage") or {}).get("gaps", [])
    if gaps:
        parts.append("<section><h2>Coverage gaps</h2>")
        # Case-generating runs say how many pairwise cases a provider would add;
        # the vector tier says which roles it would test.
        parts.append(_table(["provider", "reason", "would add"],
                            [[g.get("provider"), g.get("reason"),
                              f"{g['would_add']} pairwise cases" if "would_add" in g
                              else ", ".join(g.get("roles", []))] for g in gaps]))
        parts.append("</section>")
    parts.append("</body></html>\n")
    return "".join(parts)


def _overview_html(overview: Mapping[str, Any]) -> str:
    verdict = overview["verdict"]
    text = ("Verdict: explained, every finding matches a known rule" if verdict == "explained"
            else "Verdict: new findings, at least one finding has no rule")
    gt = overview["ground_truth"]
    ground = (
        f"Ground truth: script valid in {gt['script_valid']} of {gt['script_total']} checked cases, "
        f"{gt['stopped']} stopped before a final transaction. Receivers found {gt['found']} of "
        f"{gt['found_expected']} expected outputs. Spends: {gt['spent']} spent of "
        f"{gt['spend_attempted']} attempted. Mempool accepted {gt['mempool']}, mined {gt['mined']}, "
        f"regtest cases {gt['regtest_cases']}."
    )
    return "".join([
        "<section class='overview'><h2>Overview</h2>",
        f"<div class='banner {verdict}'>{_e(text)}</div>",
        _case_bar(overview["cases"]),
        f"<p>{_e(ground)}</p>",
        "<h3>Root causes</h3>",
        _causes_html(overview["causes"]),
        "<h3>Provider by role</h3>",
        _grid_html(overview["grid"]),
        "</section>",
    ])


def _case_bar(cases: Mapping[str, Any]) -> str:
    total = cases["total"]
    segments = "".join(
        f"<span class='seg {kind}' style='width:{100 * cases[kind] / total if total else 0:.2f}%' "
        f"title='{kind}: {cases[kind]}'></span>"
        for kind in KINDS
    )
    legend = ", ".join(f"{cases[kind]} {kind}" for kind in KINDS)
    return (f"<div class='bar'>{segments}</div>"
            f"<p class='muted'>{total} cases: {legend}</p>")


def _causes_html(causes: Sequence[Mapping[str, Any]]) -> str:
    if not causes:
        return "<p class='muted'>No findings.</p>"
    rows = []
    for cause in causes:
        stops = " <span class='muted'>stops case</span>" if cause["stops_cases"] else ""
        rule = f"<br><span class='muted'>{_e(cause['rule'])}</span>" if cause["rule"] else ""
        links = ", ".join(f"<a href='#case-{_e(cid)}'>{_e(cid)}</a>" for cid in cause["cases"])
        where = ", ".join(f"{w['provider']} {w['role']} x{w['count']}" for w in cause["where"])
        rows.append([
            _Raw(f"<span class='badge {_e(cause['status'])}'>{_e(cause['status'])}</span>"),
            _Raw(f"<b>{_e(cause['title'])}</b>{stops}{rule}"),
            cause["detail"],
            _Raw(links),
            cause["findings"],
            where,
        ])
    return _table(["status", "cause", "detail", "cases", "findings", "where"], rows)


def _grid_html(grid: Mapping[str, Any]) -> str:
    head = "".join(f"<th>{_e(role)}</th>" for role in grid["roles"])
    body = []
    for row in grid["rows"]:
        cells = []
        for cell in row["cells"]:
            text = "-" if cell["kind"] == "none" else str(cell["count"])
            tip = f"{cell['role']}: {cell['kind']}, {cell['count']} findings"
            cells.append(f"<td class='cell {cell['kind']}' title='{_e(tip)}'>{text}</td>")
        body.append(f"<tr><th>{_e(row['provider'])}</th>{''.join(cells)}</tr>")
    legend = "".join(f"<span class='swatch {kind}'></span>{kind}" for kind in ("none", "clean", "known", "stopped", "new"))
    return (f"<table><tr><th>provider</th>{head}</tr>{''.join(body)}</table>"
            f"<p class='muted'>Cells count findings at that role. {legend}</p>")


def _case_html(case: Mapping[str, Any]) -> str:
    status = case["status"]
    css = "" if status == "clean" else " class='warn'"
    parts = [f"<section id='case-{_e(case['id'])}'><h2>{_e(case['id'])} <span{css}>{_e(status)}</span></h2>",
             f"<p>{_e(case.get('label', case['id']))}</p>",
             f"<p class='muted'>seed {_e(case.get('seed'))}</p>"]
    hops = case.get("hops", [])
    judges = sorted({vote["judge"] for hop in hops for vote in hop.get("votes", [])})
    rows = []
    for hop in hops:
        invariants = hop.get("invariants", {})
        failed = invariants.get("failures", [])
        votes = {vote["judge"]: vote for vote in hop.get("votes", [])}
        rows.append([
            hop.get("n"), hop.get("role"), hop.get("provider"), _Raw(_status(hop.get("status"))),
            _Raw(_status("ok") if invariants.get("ok", True) else _status("; ".join(failed), True)),
            *(_Raw(_vote(votes.get(judge))) for judge in judges),
        ])
    parts.append("<h3>Hops</h3>")
    parts.append(_table(["#", "role", "provider", "status", "invariants", *judges], rows))
    final = case.get("ground_truth") or case.get("final") or {}
    if final:
        script = final.get("script") or {}
        rows = [["script", script.get("verdict"), script.get("reason")]]
        for receiver in final.get("receivers", []):
            rows.append([f"receiver {receiver.get('provider')}", receiver.get("verdict"),
                         f"found {receiver.get('found')} of expected {receiver.get('expected')}"
                         + (f": {receiver['reason']}" if receiver.get("reason") else "")])
        for name in ("mempool", "mined", "spend"):
            if final.get(name) is not None:
                rows.append([name, final[name], ""])
        parts.append("<h3>Final transaction</h3>")
        parts.append(_table(["check", "verdict", "detail"], rows))
    findings = case.get("findings", [])
    if findings:
        parts.append("<h3>Findings</h3>")
        parts.append(_table(
            ["class", "provider", "role", "hop", "reason", "rule"],
            [[f.get("class"), f.get("provider"), f.get("role"), f.get("hop"), f.get("reason"),
              _Raw(_e(f["rule"]) if f.get("rule") else "<span class='warn'>unmatched</span>")]
             for f in findings],
        ))
    parts.append("</section>")
    return "".join(parts)


class _Raw(str):
    """Cell content that is already HTML."""


def _e(value: Any) -> str:
    return escape("" if value is None else str(value))


def _status(text: Any, bad: bool | None = None) -> str:
    if bad is None:
        bad = text not in ("ok", "skipped", None)
    return f"<span class='warn'>{_e(text)}</span>" if bad else _e(text)


def _vote(vote: Mapping[str, Any] | None) -> str:
    if vote is None:
        return "<span class='muted'>-</span>"
    verdict = vote.get("verdict")
    css = {"reject": "warn", "n/a": "muted"}.get(verdict)
    label = f"<span class='{css}'>{_e(verdict)}</span>" if css else _e(verdict)
    return f"<span title='{_e(vote.get('reason'))}'>{label}</span>"


def _table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    head = "".join(f"<th>{_e(h)}</th>" for h in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{cell if isinstance(cell, _Raw) else _e(cell)}</td>" for cell in row) + "</tr>"
        for row in rows
    )
    return f"<table><tr>{head}</tr>{body}</table>"
