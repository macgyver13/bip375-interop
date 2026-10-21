"""Run report: the ``sp-interop.report/1`` JSON the GUI reads, plus an HTML view."""

from __future__ import annotations

import json
from html import escape
from pathlib import Path
from typing import Any, Mapping, Sequence

from bip375_interop.errors import ConfigurationError

SCHEMA = "sp-interop.report/1"
TOP_LEVEL = (
    "schema", "run_id", "mode", "started", "finished", "backend", "profile", "checkouts",
    "providers", "cases", "coverage", "summary", "exit_code",
)
CASE_STATUSES = ("clean", "finding", "error")


def summarize(cases: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Counts cases by status and findings by whether a rule matched them."""

    findings = [f for case in cases for f in case.get("findings", [])]
    return {
        "cases": len(cases),
        "clean": sum(1 for case in cases if case["status"] == "clean"),
        "known": sum(1 for f in findings if f.get("rule")),
        "unmatched": sum(1 for f in findings if not f.get("rule")),
        "errors": sum(1 for case in cases if case["status"] == "error"),
    }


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
) -> dict[str, Any]:
    report = {
        "schema": SCHEMA, "run_id": run_id, "mode": mode, "started": started,
        "finished": finished, "backend": backend, "profile": profile,
        "checkouts": dict(checkouts), "providers": dict(providers), "cases": list(cases),
        "coverage": {"gaps": list(gaps)}, "summary": summarize(cases), "exit_code": exit_code,
    }
    validate_report(report)
    return report


def validate_report(report: Mapping[str, Any]) -> None:
    if report.get("schema") != SCHEMA:
        raise ConfigurationError(f"report schema must be {SCHEMA}")
    for name in TOP_LEVEL:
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
"""


def render_html(report: Mapping[str, Any]) -> str:
    """Self-contained page: inline CSS only, no scripts, no external requests."""

    summary = report["summary"]
    parts = [
        "<!doctype html><html><head><meta charset='utf-8'>",
        f"<title>sp-interop {_e(report['run_id'])}</title><style>{_STYLE}</style></head><body>",
        f"<h1>sp-interop run {_e(report['run_id'])}</h1>",
        f"<p class='muted'>{_e(report['mode'])}, backend {_e(report['backend'])}, "
        f"{_e(report['started'])} to {_e(report['finished'])}, exit code {_e(report['exit_code'])}</p>",
        "<section><h2>Summary</h2>",
        _table(["cases", "clean", "known", "unmatched", "errors"],
               [[summary[k] for k in ("cases", "clean", "known", "unmatched", "errors")]]),
        "</section>",
    ]
    for case in report["cases"]:
        parts.append(_case_html(case))
    gaps = report["coverage"].get("gaps", [])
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


def _case_html(case: Mapping[str, Any]) -> str:
    status = case["status"]
    css = "" if status == "clean" else " class='warn'"
    parts = [f"<section><h2>{_e(case['id'])} <span{css}>{_e(status)}</span></h2>",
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
    final = case.get("final") or {}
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
