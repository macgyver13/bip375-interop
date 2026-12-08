"""Markdown assessment exporter for ``sp-interop.vector-matrix/1`` reports.

Produces concise GitHub-Flavored Markdown compliance tables, non-passing findings,
and comparison summaries suitable for BIP pull requests and upstream issues.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from sp_interop.core.errors import ConfigurationError

from .vectors import cell_project

_NON_PASSING = ("fail", "error", "differs")


def _cell_escape(value: Any, *, limit: int | None = None) -> str:
    text = "" if value is None else str(value)
    text = " ".join(text.splitlines()).strip()
    if limit is not None and len(text) > limit:
        text = text[:limit - 3] + "..."
    return text.replace("|", "\\|")


def _short_commit(commit: str | None) -> str:
    if not commit:
        return "n/a"
    return commit[:12]


def _source_label(source: Mapping[str, Any] | None) -> str:
    if not source:
        return "unknown"
    target = source.get("target") or source.get("path") or "unknown"
    parts = [f"`{target}`"]
    if source.get("commit"):
        parts.append(f"commit `{_short_commit(source['commit'])}`")
    if source.get("version"):
        parts.append(f"version `{source['version']}`")
    return ", ".join(parts)


def _spec_label(spec: Mapping[str, Any] | None) -> str | None:
    if not spec:
        return None
    target = spec.get("target") or "unknown"
    if spec.get("commit"):
        return f"`{target}` (commit `{_short_commit(spec['commit'])}`)"
    return f"`{target}`"


def _side_label(side: Mapping[str, Any]) -> str:
    source = side.get("source") or {}
    target = source.get("target") or "unknown"
    parts = [f"`{target}`"]
    if source.get("commit"):
        parts.append(f"`{_short_commit(source['commit'])}`")
    if side.get("run_id"):
        parts.append(f"run `{side['run_id']}`")
    return " ".join(parts)


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(["---"] * len(headers)) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(row) + " |")
    return lines


def _comparison_lines(comparison: Mapping[str, Any], *, heading_level: int = 2) -> list[str]:
    h = "#" * heading_level
    sub = "#" * (heading_level + 1)
    lines: list[str] = [
        f"{h} Comparison",
        "",
        f"- **Dimension:** `{comparison.get('dimension', 'vectors')}`",
        f"- **Before:** {_side_label(comparison.get('before') or {})}",
        f"- **After:** {_side_label(comparison.get('after') or {})}",
    ]
    totals = comparison.get("totals") or {}
    lines += [
        "",
        *_table(
            ("Regressions", "Improvements", "Shifts", "Added", "Removed", "Persisting Failures"),
            [(
                str(totals.get("regressions", 0)),
                str(totals.get("improvements", 0)),
                str(totals.get("shifts", 0)),
                str(totals.get("added", 0)),
                str(totals.get("removed", 0)),
                str(totals.get("persisting_failures", 0)),
            )],
        ),
    ]

    changes = comparison.get("cell_changes") or []
    for title, kind in (
        ("Regressions", "regression"),
        ("Improvements", "improvement"),
        ("Shifts", "shift"),
    ):
        group = [c for c in changes if c.get("classification") == kind]
        if not group:
            continue
        rows = [
            (
                _cell_escape(f"[{c['section']}] {c['description']}"),
                _cell_escape(f"{c['project']}:{c['role']}"),
                f"`{c['before_status']}` -> `{c['after_status']}`",
                _cell_escape(c.get("after_reason") or c.get("before_reason") or "", limit=140),
            )
            for c in group
        ]
        lines += [
            "",
            f"{sub} {title}",
            "",
            *_table(("Vector", "Project / Role", "Transition", "Reason"), rows),
        ]

    added = comparison.get("vectors_added") or []
    removed = comparison.get("vectors_removed") or []
    if added:
        lines += ["", f"{sub} Added Vectors", ""]
        lines += [f"- `[{item['section']}]` {_cell_escape(item['description'])}" for item in added]
    if removed:
        lines += ["", f"{sub} Removed Vectors", ""]
        lines += [f"- `[{item['section']}]` {_cell_escape(item['description'])}" for item in removed]

    persisting = comparison.get("persisting_failures") or []
    if persisting:
        rows = [
            (
                _cell_escape(f"[{p['section']}] {p['description']}"),
                _cell_escape(f"{p['project']}:{p['role']}"),
                f"`{p['status']}`",
                _cell_escape(p.get("reason") or "", limit=140),
            )
            for p in persisting
        ]
        lines += [
            "",
            f"{sub} Persisting Failures",
            "",
            *_table(("Vector", "Project / Role", "Status", "Reason"), rows),
        ]

    regenerated = comparison.get("psbt_changed_unchanged_status") or []
    if regenerated:
        lines += ["", f"{sub} Regenerated Vectors (Unchanged Status)", ""]
        for item in regenerated[:20]:
            lines.append(f"- `[{item['section']}]` {_cell_escape(item['description'])}")
        if len(regenerated) > 20:
            lines.append(f"- ... and {len(regenerated) - 20} more")

    return lines


def render_comparison_markdown(comparison: Mapping[str, Any]) -> str:
    """Render a standalone Markdown report for a unified ``comparison`` block."""

    lines = ["# BIP-375 Vector Comparison", ""]
    # Strip the redundant "## Comparison" header when rendering standalone.
    body = _comparison_lines(comparison, heading_level=2)
    lines.extend(body[2:])
    return "\n".join(lines).rstrip() + "\n"


def _render_single_vector(report: Mapping[str, Any], vector_id: str) -> str:
    row = next(
        (v for v in report.get("vectors", []) if v.get("id") == vector_id or v.get("key") == vector_id),
        None,
    )
    if row is None:
        raise ConfigurationError(f"vector {vector_id!r} not found in report {report.get('run_id')}")

    lines = [
        f"# Vector `{row['id']}`",
        "",
        f"- **Run ID:** `{report.get('run_id')}`",
        f"- **Key:** `{row['key']}`",
        f"- **Section:** `{row['section']}`",
        f"- **Task:** `{row.get('task') or 'none'}`",
        f"- **Expected:** `{row.get('expected')}`",
        f"- **Description:** {_cell_escape(row['description'])}",
    ]
    if row.get("psbt_sha256"):
        lines.append(f"- **PSBT SHA-256:** `{row['psbt_sha256']}`")
    if row.get("rule_ids"):
        lines.append("- **Rule IDs:** " + ", ".join(f"`{r}`" for r in row["rule_ids"]))

    cells = row.get("cells") or {}
    lines += ["", "## Cells", ""]
    if not cells:
        lines.append("No cells evaluated for this vector.")
    else:
        table_rows = []
        for cell_key, cell in cells.items():
            pid = cell_project(cell_key)
            table_rows.append((
                _cell_escape(pid),
                f"`{cell['role']}`",
                f"`{cell['operation']}`",
                f"`{cell['status']}`",
                f"`{cell['finding_rule']}`" if cell.get("finding_rule") else "-",
                _cell_escape(cell.get("reason") or "", limit=180),
            ))
        lines += _table(("Project", "Role", "Operation", "Status", "Rule", "Reason"), table_rows)

        for cell_key, cell in cells.items():
            diffs = cell.get("differences") or []
            if diffs:
                lines += ["", f"### Differences ({cell_key})", ""]
                lines += [f"- `{_cell_escape(d)}`" for d in diffs]

    return "\n".join(lines).rstrip() + "\n"


def render_markdown(report: Mapping[str, Any], *, vector_id: str | None = None) -> str:
    """Render a ``sp-interop.vector-matrix/1`` report as GitHub-Flavored Markdown."""

    if vector_id is not None:
        return _render_single_vector(report, vector_id)

    summary = report.get("summary") or {}
    by_section = summary.get("by_section") or {}
    section_text = ", ".join(
        f"{name}: {by_section.get(name, 0)}" for name in ("valid", "invalid", "workflow")
    )

    lines = [
        "# BIP-375 Vector Matrix Assessment",
        "",
        f"- **Run ID:** `{report.get('run_id')}`",
        f"- **Source:** {_source_label(report.get('source'))}",
    ]
    spec_text = _spec_label(report.get("spec"))
    if spec_text is not None:
        lines.append(f"- **Spec:** {spec_text}")
    lines += [
        f"- **Vectors:** {summary.get('total_vectors', len(report.get('vectors', [])))} ({section_text})",
        f"- **Exit Code:** `{report.get('exit_code')}`",
    ]
    warnings = (report.get("source") or {}).get("warnings") or []
    for warning in warnings:
        lines.append(f"- **Warning:** {_cell_escape(warning)}")

    by_project = summary.get("by_project") or {}
    lines += ["", "## Summary", ""]
    if not by_project:
        lines.append("No projects evaluated.")
    else:
        rows = [
            (
                _cell_escape(pid),
                str(counts.get("pass", 0)),
                str(counts.get("fail", 0)),
                str(counts.get("differs", 0)),
                str(counts.get("unsupported", 0)),
                str(counts.get("error", 0)),
            )
            for pid, counts in by_project.items()
        ]
        lines += _table(("Project", "Pass", "Fail", "Differs", "Unsupported", "Error"), rows)

    by_project_role = summary.get("by_project_role") or {}
    show_role_breakdown = any(len(roles) > 1 for roles in by_project_role.values()) or (
        len({role for roles in by_project_role.values() for role in roles}) > 1
    )
    if show_role_breakdown:
        role_rows = [
            (
                _cell_escape(pid),
                f"`{role}`",
                str(counts.get("pass", 0)),
                str(counts.get("fail", 0)),
                str(counts.get("differs", 0)),
                str(counts.get("unsupported", 0)),
                str(counts.get("error", 0)),
            )
            for pid, roles in by_project_role.items()
            for role, counts in roles.items()
        ]
        if role_rows:
            lines += [
                "",
                "### Role Breakdown",
                "",
                *_table(("Project", "Role", "Pass", "Fail", "Differs", "Unsupported", "Error"), role_rows),
            ]

    findings_rows: list[tuple[str, str, str, str, str]] = []
    for vector in report.get("vectors") or []:
        section_task = vector["section"]
        if vector.get("task"):
            section_task = f"{section_task} / {vector['task']}"
        for cell_key, cell in (vector.get("cells") or {}).items():
            if cell.get("status") not in _NON_PASSING:
                continue
            pid = cell_project(cell_key)
            reason = cell.get("reason") or ""
            if cell.get("finding_rule"):
                reason = f"[{cell['finding_rule']}] {reason}".strip()
            findings_rows.append((
                _cell_escape(f"{vector['id']} ({vector['description']})", limit=80),
                _cell_escape(section_task),
                _cell_escape(f"{pid}:{cell['role']}"),
                f"`{cell['status']}`",
                _cell_escape(reason, limit=140),
            ))

    lines += ["", "## Non-Passing Findings", ""]
    if findings_rows:
        lines += _table(("Vector", "Section / Task", "Project / Role", "Status", "Reason"), findings_rows)
    else:
        lines.append("All evaluated cells passed.")

    comparison = report.get("comparison")
    if isinstance(comparison, Mapping):
        lines += [""] + _comparison_lines(comparison, heading_level=2)

    return "\n".join(lines).rstrip() + "\n"
