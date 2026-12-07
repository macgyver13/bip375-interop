"""Unified vector target resolution, comparison engine, and text rendering.

Handles ``checkout@rev`` vector targets, ``--spec`` pinning, and unified diffs
between any two ``sp-interop.vector-matrix/1`` reports (or legacy
``sp-interop.report/1`` vector reports), always pairing rows by stable
``key = "{section}:{description}"`` rather than positional index.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from sp_interop.core.errors import ConfigurationError

from . import vectors as vector_tier
from .consumer import export_runner, export_vectors, find_flips, run_bips_runner
from .manifest import ProviderEntry, Registry
from .report import (
    CELL_STATUSES,
    LEGACY_REPORT_SCHEMA as LEGACY_SCHEMA,
    VECTOR_MATRIX_SCHEMA,
    validate_report,
    validate_vector_matrix,
    write_vector_matrix,
)
from .revisions import ResolvedRev, export_tree, parse_target, resolve_revision
from .roles import Role

DEFAULT_SPEC = f"{vector_tier.REFERENCE}@master@origin"
FAILING_STATUSES = ("fail", "error")
CHECKOUT_NAMES = ("bips", "generator", "bip375-reference", "bip375-test-generator")
COMPILED_PROVIDERS = frozenset({"coldcard", "jade", "sparrow", "spdk"})

_LEGACY_AGREEMENT_MAP = {
    "agree": "pass",
    "disagree": "fail",
    "n/a": "unsupported",
    "not comparable": "differs",
    "error": "error",
}


def is_target(vectors: str | None) -> bool:
    """``checkout@rev``, or a bare checkout name for its working copy."""

    if vectors is None or Path(vectors).exists():
        return False
    return "@" in vectors or vectors in CHECKOUT_NAMES


def is_report_file(value: str | Path | None) -> bool:
    """True when ``value`` is an existing JSON file containing a saved sp-interop report."""

    if value is None:
        return False
    path = Path(value)
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return False
    return isinstance(data, dict) and data.get("schema") in (VECTOR_MATRIX_SCHEMA, LEGACY_SCHEMA)


def load_vector_report(path: Path) -> dict[str, Any]:
    """Load and validate a ``sp-interop.vector-matrix/1`` or legacy vector ``sp-interop.report/1``."""

    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigurationError(f"failed to read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigurationError(f"{path} must contain a JSON object")
    schema = data.get("schema")
    if schema == VECTOR_MATRIX_SCHEMA:
        validate_vector_matrix(data)
        return data
    if schema == LEGACY_SCHEMA:
        validate_report(data)
        if data.get("mode") != "vectors":
            raise ConfigurationError(f"{path} is a {data.get('mode')} report, not a vectors report")
        return data
    raise ConfigurationError(f"{path}: unsupported report schema {schema!r}")


def pin_reference(
    registry: Registry,
    spec: str,
    checkout_paths: dict[str, Path],
    tmp_root: Path,
) -> tuple[Registry, ResolvedRev]:
    """A registry whose reference checkout is the bips tree at ``spec``."""

    name, _ = parse_target(spec, checkout_paths)
    if name != vector_tier.REFERENCE:
        raise vector_tier.VectorError(f"--spec must name the bips checkout (bips@<rev>), got {spec!r}")
    resolved, tree = export_runner(spec, checkout_paths, tmp_root)
    checkouts = dict(registry.config.checkouts)
    checkouts[vector_tier.REFERENCE] = replace(checkouts[vector_tier.REFERENCE], path=tree)
    return replace(registry, config=replace(registry.config, checkouts=checkouts)), resolved


def parse_provider_target(target: str, registry: Registry) -> tuple[str, str]:
    """Parse ``ID@REV`` for ``--compare-provider`` and validate that ephemeral comparison is supported."""

    if "@" not in target:
        raise ConfigurationError(
            f"--compare-provider must have the form ID@REV (e.g. embit@HEAD~1), got {target!r}"
        )
    raw_id, rev = target.split("@", 1)
    raw_id, rev = raw_id.strip(), rev.strip()
    if not raw_id or not rev:
        raise ConfigurationError(
            f"--compare-provider must have the form ID@REV (e.g. embit@HEAD~1), got {target!r}"
        )
    provider_id = vector_tier.REFERENCE if raw_id == "bips" else raw_id
    entry = registry.get(provider_id)
    if provider_id in COMPILED_PROVIDERS:
        raise ConfigurationError(
            f"provider {provider_id!r} requires a compiled build and cannot be evaluated from an "
            f"ephemeral revision export; use 'sp-interop projects switch {provider_id} {rev} --build' "
            "and 'sp-interop vectors diff' instead"
        )
    if provider_id == "seedsigner":
        raise ConfigurationError(
            "provider 'seedsigner' currently executes embit from the harness venv rather than "
            "seedsigner checkout code; use '--compare-provider embit@<rev>' instead"
        )
    if not entry.installed:
        raise ConfigurationError(f"provider {provider_id!r} is not installed: {entry.reason}")
    checkout_name = entry.manifest.checkout
    if checkout_name is None or checkout_name not in registry.config.checkouts:
        raise ConfigurationError(f"provider {provider_id!r} has no configured repository checkout")
    return provider_id, rev


def _prepare_ephemeral_provider(provider_id: str, orig_path: Path, export_dir: Path, resolved: ResolvedRev) -> None:
    """Attach non-tracked runtime dependencies (venv/submodules) to an ephemeral provider export."""

    if provider_id == "btclib":
        venv = orig_path / ".venv"
        target_venv = export_dir / ".venv"
        if venv.exists() and not target_venv.exists():
            target_venv.symlink_to(venv.resolve())
    elif provider_id == "krux":
        vendored = export_dir / "vendor" / "embit" / "src" / "embit" / "silent_payments" / "psbt.py"
        if not vendored.is_file():
            orig_vendor = orig_path / "vendor" / "embit"
            if orig_vendor.is_dir():
                sub_dir = export_dir / "vendor" / "embit"
                # Export the submodule commit recorded at resolved.commit_id if reachable, else symlink.
                tree_out = subprocess.run(
                    ["git", "-C", str(orig_path), "ls-tree", resolved.commit_id, "vendor/embit"],
                    capture_output=True, text=True, check=False,
                )
                sub_commit = None
                if tree_out.returncode == 0 and tree_out.stdout.strip():
                    parts = tree_out.stdout.strip().split()
                    if len(parts) >= 3:
                        sub_commit = parts[2]
                exported_sub = False
                if sub_commit:
                    try:
                        sub_rev = resolve_revision(orig_vendor, sub_commit, "krux/vendor/embit")
                        export_tree(sub_rev, sub_dir)
                        exported_sub = True
                    except Exception:  # noqa: BLE001
                        exported_sub = False
                if not exported_sub:
                    if sub_dir.is_dir():
                        try:
                            sub_dir.rmdir()
                        except OSError:
                            pass
                    if not sub_dir.exists():
                        sub_dir.parent.mkdir(parents=True, exist_ok=True)
                        sub_dir.symlink_to(orig_vendor.resolve())
    elif provider_id == "caravan":
        dist = export_dir / "packages" / "caravan-psbt" / "dist" / "index.js"
        if not dist.is_file():
            raise ConfigurationError(
                f"provider 'caravan' requires compiled packages/caravan-psbt/dist/index.js "
                f"(not tracked in git at {resolved.revision_spec}); use "
                f"'sp-interop projects switch caravan {resolved.revision_spec} --build' "
                "and 'sp-interop vectors diff' instead"
            )


def pin_provider(
    registry: Registry,
    provider_id: str,
    rev: str,
    tmp_root: Path,
) -> tuple[Registry, ResolvedRev]:
    """Return a registry with ``provider_id`` pointing at an ephemeral export of ``rev``."""

    entry = registry.get(provider_id)
    checkout_name = entry.manifest.checkout
    assert checkout_name is not None
    orig_checkout = registry.config.checkouts[checkout_name]
    resolved = resolve_revision(orig_checkout.path, rev, checkout_name)
    export_dir = tmp_root / f"provider_{provider_id}_{resolved.commit_id[:12]}"
    if not export_dir.exists():
        export_tree(resolved, export_dir)
    _prepare_ephemeral_provider(provider_id, orig_checkout.path, export_dir, resolved)

    checkouts = dict(registry.config.checkouts)
    checkouts[checkout_name] = replace(orig_checkout, path=export_dir)
    new_env = dict(entry.manifest.launch.env)
    new_env["SP_INTEROP_SOURCE_REVISION"] = resolved.commit_id
    new_launch = replace(entry.manifest.launch, env=new_env)
    new_manifest = replace(entry.manifest, launch=new_launch)
    new_providers = dict(registry.providers)
    new_providers[provider_id] = ProviderEntry(new_manifest, True, None)
    new_registry = replace(
        registry,
        config=replace(registry.config, checkouts=checkouts),
        providers=new_providers,
    )
    return new_registry, resolved


def psbt_digests(vectors: Mapping[str, Any]) -> dict[str, str]:
    """``section:description`` -> sha256 of the vector's PSBTs (and expected tx)."""

    digests = {}
    for section in ("valid", "invalid", "workflows"):
        kind = "workflow" if section == "workflows" else section
        for vector in vectors.get(section, []):
            expected = vector.get("expected") or {}
            text = "\n".join((vector.get("psbt", ""), expected.get("psbt", ""), expected.get("tx", "")))
            digests[f"{kind}:{vector['description']}"] = hashlib.sha256(text.encode()).hexdigest()
    return digests


def classify_change(before_status: str, after_status: str) -> tuple[str, bool]:
    """Classify a ``(before_status, after_status)`` transition per ``docs/contract.md``.

    Returns ``(classification, notable)`` where ``classification`` is one of
    ``regression``, ``improvement``, ``shift``, ``added``, or ``removed``.
    """

    if before_status == "missing":
        if after_status in FAILING_STATUSES:
            return "regression", True
        return "added", after_status == "differs"
    if after_status == "missing":
        return "removed", False

    # Both sides present and statuses differ.
    if (
        (before_status in ("pass", "differs", "unsupported") and after_status in FAILING_STATUSES)
        or (before_status == "pass" and after_status == "differs")
        or (before_status == "fail" and after_status == "error")
    ):
        return "regression", True

    if (
        (before_status in ("fail", "error", "differs") and after_status == "pass")
        or (before_status == "error" and after_status in ("fail", "differs", "unsupported"))
        or (before_status == "fail" and after_status in ("differs", "unsupported"))
    ):
        return "improvement", True

    return "shift", True


def _normalize_report_rows(
    report: Mapping[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Normalize a ``VectorMatrix`` or legacy ``sp-interop.report/1`` report into:

    - ``rows``: ``vector_key -> {section, description, psbt_sha256, cells: {(project, role): (status, reason)}}``
    - ``project_revisions``: ``project_id -> short revision``
    """

    rows: dict[str, dict[str, Any]] = {}
    revs: dict[str, str] = {}

    if report.get("schema") == VECTOR_MATRIX_SCHEMA or (
        "vectors" in report and isinstance(report["vectors"], list)
    ):
        for vector in report["vectors"]:
            key = vector["key"]
            cell_map: dict[tuple[str, str], tuple[str, str]] = {}
            for cell_key, cell in vector.get("cells", {}).items():
                pid = vector_tier.cell_project(cell_key)
                role = cell["role"]
                cell_map[(pid, role)] = (cell["status"], cell.get("reason") or "")
            rows[key] = {
                "section": vector["section"],
                "description": vector["description"],
                "psbt_sha256": vector.get("psbt_sha256"),
                "cells": cell_map,
            }
        for pid, meta in (report.get("projects") or {}).items():
            impl = meta.get("implementation") or {}
            checkout = meta.get("checkout") or {}
            rev = impl.get("source_revision") or checkout.get("head_revision")
            if rev:
                revs[pid] = rev[:8]
        return rows, revs

    # Legacy sp-interop.report/1 normalization
    digests = (report.get("vectors") or {}).get("digests") or {}
    for case in report.get("cases", []):
        section = case["kind"]
        description = case["description"]
        key = f"{section}:{description}"
        row = rows.setdefault(key, {
            "section": section,
            "description": description,
            "psbt_sha256": digests.get(key),
            "cells": {},
        })
        if section in ("workflow", "task"):
            for hop in case.get("hops", []):
                status = hop["result"]
                if status not in CELL_STATUSES:
                    status = "error" if hop.get("status") not in ("ok", "unsupported") else "fail"
                row["cells"][(hop["provider"], hop["role"])] = (status, hop.get("reason") or "")
        else:
            votes = case["hops"][0]["votes"] if case.get("hops") else []
            for vote in votes:
                status = _LEGACY_AGREEMENT_MAP.get(vote["agreement"], "error")
                row["cells"][(vote["judge"], "judge")] = (status, vote.get("reason") or "")
    for pid, meta in (report.get("providers") or {}).items():
        impl = (meta or {}).get("implementation") or {}
        rev = impl.get("sourceRevision") or impl.get("source_revision")
        if rev:
            revs[pid] = rev[:8]
    return rows, revs


def _side_metadata(report: Mapping[str, Any], project_revisions: Mapping[str, str]) -> dict[str, Any]:
    if report.get("schema") == VECTOR_MATRIX_SCHEMA or isinstance(report.get("source"), dict):
        source = report.get("source") or {}
        spec = report.get("spec")
        source_meta = {
            "target": source.get("target") or source.get("path"),
            "commit": source.get("commit"),
        }
        spec_meta = (
            {"target": spec.get("target"), "commit": spec.get("commit")}
            if isinstance(spec, Mapping) else None
        )
    else:
        vec = report.get("vectors") or {}
        src = vec.get("source") or {}
        spec = vec.get("spec")
        source_meta = {
            "target": src.get("target") or vec.get("path"),
            "commit": src.get("commit"),
        }
        spec_meta = (
            {"target": spec.get("target"), "commit": spec.get("commit")}
            if isinstance(spec, Mapping) else None
        )
    return {
        "run_id": report.get("run_id"),
        "source": source_meta,
        "spec": spec_meta,
        "project_revisions": dict(sorted(project_revisions.items())),
    }


def _infer_dimension(before_meta: Mapping[str, Any], after_meta: Mapping[str, Any]) -> str:
    sources_differ = before_meta["source"] != after_meta["source"]
    revs_differ = before_meta["project_revisions"] != after_meta["project_revisions"]
    if sources_differ and not revs_differ:
        return "vectors"
    if revs_differ and not sources_differ:
        return "project"
    if sources_differ and revs_differ:
        return "mixed"
    return "vectors"


def diff_matrices(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    *,
    dimension: str | None = None,
) -> dict[str, Any]:
    """Compute the unified ``comparison`` block between two vector reports.

    Rows are paired strictly by ``key = "{section}:{description}"`` and cells by
    ``(project, role)``, never by positional array index.
    """

    old_rows, old_revs = _normalize_report_rows(before)
    new_rows, new_revs = _normalize_report_rows(after)
    before_meta = _side_metadata(before, old_revs)
    after_meta = _side_metadata(after, new_revs)
    dim = dimension or _infer_dimension(before_meta, after_meta)

    old_keys = set(old_rows)
    new_keys = set(new_rows)
    shared_keys = sorted(old_keys & new_keys)
    added_keys = sorted(new_keys - old_keys)
    removed_keys = sorted(old_keys - new_keys)

    cell_changes: list[dict[str, Any]] = []
    changed_vector_keys: set[str] = set()

    for key in sorted(old_keys | new_keys):
        was_row = old_rows.get(key)
        now_row = new_rows.get(key)
        ref_row = now_row or was_row
        assert ref_row is not None
        was_cells = was_row["cells"] if was_row else {}
        now_cells = now_row["cells"] if now_row else {}
        for project, role in sorted(set(was_cells) | set(now_cells)):
            b_status, b_reason = was_cells.get((project, role), ("missing", ""))
            a_status, a_reason = now_cells.get((project, role), ("missing", ""))
            if b_status == a_status:
                continue
            classification, is_notable = classify_change(b_status, a_status)
            cell_changes.append({
                "vector_key": key,
                "section": ref_row["section"],
                "description": ref_row["description"],
                "project": project,
                "role": role,
                "before_status": b_status,
                "after_status": a_status,
                "before_reason": b_reason,
                "after_reason": a_reason,
                "classification": classification,
                "notable": is_notable,
            })
            changed_vector_keys.add(key)

    persisting_failures: list[dict[str, Any]] = []
    psbt_changed: list[dict[str, Any]] = []
    for key in shared_keys:
        was_row, now_row = old_rows[key], new_rows[key]
        for project, role in sorted(set(was_row["cells"]) & set(now_row["cells"])):
            b_status, _ = was_row["cells"][(project, role)]
            a_status, a_reason = now_row["cells"][(project, role)]
            if b_status == a_status and a_status in FAILING_STATUSES:
                persisting_failures.append({
                    "vector_key": key,
                    "section": now_row["section"],
                    "description": now_row["description"],
                    "project": project,
                    "role": role,
                    "status": a_status,
                    "reason": a_reason,
                })
        if (
            key not in changed_vector_keys
            and was_row.get("psbt_sha256")
            and now_row.get("psbt_sha256")
            and was_row["psbt_sha256"] != now_row["psbt_sha256"]
        ):
            psbt_changed.append({
                "key": key,
                "section": now_row["section"],
                "description": now_row["description"],
            })

    vectors_added = [
        {"key": k, "section": new_rows[k]["section"], "description": new_rows[k]["description"]}
        for k in added_keys
    ]
    vectors_removed = [
        {"key": k, "section": old_rows[k]["section"], "description": old_rows[k]["description"]}
        for k in removed_keys
    ]
    totals = {
        "regressions": sum(1 for c in cell_changes if c["classification"] == "regression"),
        "improvements": sum(1 for c in cell_changes if c["classification"] == "improvement"),
        "shifts": sum(1 for c in cell_changes if c["classification"] == "shift"),
        "added": len(vectors_added),
        "removed": len(vectors_removed),
        "persisting_failures": len(persisting_failures),
    }

    return {
        "dimension": dim,
        "before": before_meta,
        "after": after_meta,
        "cell_changes": cell_changes,
        "vectors_added": vectors_added,
        "vectors_removed": vectors_removed,
        "psbt_changed_unchanged_status": psbt_changed,
        "persisting_failures": persisting_failures,
        "totals": totals,
    }


# Compatibility wrappers around diff_matrices


def diff_reports(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return ``cell_changes`` from ``diff_matrices``."""

    return diff_matrices(before, after)["cell_changes"]


def change_summary(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    """Alias for ``diff_matrices``."""

    return diff_matrices(before, after)


def notable(change: Mapping[str, Any]) -> bool:
    """Whether a ``cell_changes`` item is notable."""

    if "notable" in change:
        return bool(change["notable"])
    _, is_notable = classify_change(
        change.get("before_status", change.get("before", "missing")),
        change.get("after_status", change.get("after", "missing")),
    )
    return is_notable


def _run_single(
    registry: Registry,
    vectors: str | None,
    *,
    providers: Sequence[str] | None = None,
    roles: Sequence[Role | str] | None = None,
    sections: Sequence[str] | None = None,
    tasks: Sequence[str] | None = None,
    spec: str | None = None,
    subjects: Sequence[str] | None = None,
    judges: Sequence[str] | None = None,
    judges_only: bool = False,
    rules: Sequence = (),
    artifacts_dir: Path | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
    preserve_reference: bool = False,
    vector_checkout_paths: dict[str, Path] | None = None,
) -> dict[str, Any]:
    checkout_paths = (
        dict(vector_checkout_paths)
        if vector_checkout_paths is not None
        else {name: item.path for name, item in registry.config.checkouts.items()}
    )
    with tempfile.TemporaryDirectory(prefix="vectors_") as tmp:
        tmp_root = Path(tmp)
        source_kind = "file"
        source_target: str | None = None
        source_checkout: str | None = None
        source_commit: str | None = None
        warnings: list[str] = []
        if is_target(vectors):
            assert vectors is not None
            resolved, path, warnings = export_vectors(vectors, checkout_paths, tmp_root)
            source_kind = "target"
            source_target = vectors
            source_checkout = resolved.checkout_name
            source_commit = resolved.commit_id
            if spec is None and not preserve_reference:
                spec = (
                    f"{vector_tier.REFERENCE}@{resolved.commit_id}"
                    if resolved.checkout_name == vector_tier.REFERENCE
                    else DEFAULT_SPEC
                )
        else:
            path = Path(vectors) if vectors else vector_tier.default_path(registry)
            if not path.is_file():
                raise vector_tier.VectorError(f"vectors file does not exist: {path}")
        spec_block = None
        run_registry = registry
        if spec is not None and not preserve_reference:
            run_registry, spec_rev = pin_reference(registry, spec, checkout_paths, tmp_root)
            spec_block = {"target": spec, "commit": spec_rev.commit_id}
        for warning in warnings:
            print(f"warning: {warning}", file=sys.stderr)
        report = vector_tier.run(
            run_registry,
            path,
            providers=providers,
            roles=roles,
            sections=sections,
            tasks=tasks,
            subjects=subjects,
            judges=judges,
            judges_only=judges_only,
            rules=rules,
            artifacts_dir=artifacts_dir,
            progress=progress,
        )
    report["source"].update({
        "kind": source_kind,
        "path": str(path),
        "target": source_target,
        "checkout": source_checkout,
        "commit": source_commit,
        "warnings": warnings,
    })
    report["spec"] = spec_block
    if spec_block is not None and vector_tier.REFERENCE in report["projects"]:
        checkout_meta = report["projects"][vector_tier.REFERENCE].get("checkout")
        if checkout_meta is not None:
            checkout_meta["head_revision"] = spec_block["commit"]
            checkout_meta["dirty"] = False
    validate_vector_matrix(report)
    return report


def run_vectors(
    registry: Registry,
    vectors: str | None,
    *,
    providers: Sequence[str] | None = None,
    roles: Sequence[Role | str] | None = None,
    sections: Sequence[str] | None = None,
    tasks: Sequence[str] | None = None,
    spec: str | None = None,
    compare: str | Path | None = None,
    compare_provider: str | None = None,
    baseline: Mapping[str, Any] | None = None,
    subjects: Sequence[str] | None = None,
    judges: Sequence[str] | None = None,
    judges_only: bool = False,
    rules: Sequence = (),
    artifacts_dir: Path | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Run the unified vector matrix on a path or target, optionally comparing against
    a baseline report, vector file/target, or another revision of one provider."""

    if compare_provider is not None and (compare is not None or baseline is not None):
        raise ConfigurationError("cannot combine --compare with --compare-provider")

    before_report: Mapping[str, Any] | None = baseline
    dimension: str | None = None
    effective_providers = list(providers) if providers is not None else None

    if compare_provider is not None:
        provider_id, rev = parse_provider_target(compare_provider, registry)
        dimension = "project"
        if effective_providers is None:
            effective_providers = [provider_id]
        elif provider_id not in effective_providers:
            effective_providers.append(provider_id)
        orig_checkout_paths = {name: item.path for name, item in registry.config.checkouts.items()}
        with tempfile.TemporaryDirectory(prefix="compare_provider_") as tmp:
            pinned_registry, resolved = pin_provider(registry, provider_id, rev, Path(tmp))
            before_report = _run_single(
                pinned_registry,
                vectors,
                providers=effective_providers,
                roles=roles,
                sections=sections,
                tasks=tasks,
                spec=spec,
                subjects=subjects,
                judges=judges,
                judges_only=judges_only,
                rules=rules,
                artifacts_dir=artifacts_dir,
                preserve_reference=(provider_id == vector_tier.REFERENCE),
                vector_checkout_paths=orig_checkout_paths,
            )
        if provider_id in before_report.get("projects", {}):
            proj_meta = before_report["projects"][provider_id]
            if isinstance(proj_meta.get("checkout"), dict):
                proj_meta["checkout"]["head_revision"] = resolved.commit_id
                proj_meta["checkout"]["dirty"] = False
            if isinstance(proj_meta.get("implementation"), dict) and not proj_meta["implementation"].get("source_revision"):
                proj_meta["implementation"]["source_revision"] = resolved.commit_id
        if artifacts_dir is not None:
            write_vector_matrix(artifacts_dir / before_report["run_id"], before_report)
    elif before_report is None and compare is not None:
        if is_report_file(compare):
            before_report = load_vector_report(Path(compare))
        else:
            before_report = _run_single(
                registry,
                str(compare),
                providers=effective_providers,
                roles=roles,
                sections=sections,
                tasks=tasks,
                spec=spec,
                subjects=subjects,
                judges=judges,
                judges_only=judges_only,
                rules=rules,
                artifacts_dir=artifacts_dir,
            )
            if artifacts_dir is not None:
                write_vector_matrix(artifacts_dir / before_report["run_id"], before_report)

    report = _run_single(
        registry,
        vectors,
        providers=effective_providers,
        roles=roles,
        sections=sections,
        tasks=tasks,
        spec=spec,
        subjects=subjects,
        judges=judges,
        judges_only=judges_only,
        rules=rules,
        artifacts_dir=artifacts_dir,
        progress=progress,
    )

    if before_report is not None:
        comparison = diff_matrices(before_report, report, dimension=dimension)
        report["comparison"] = comparison
        if comparison["totals"]["regressions"] > 0:
            report["exit_code"] = 1
        validate_vector_matrix(report)
    return report


def vector_impact(
    registry: Registry,
    before: str,
    after: str,
    *,
    spec: str | None = None,
    providers: Sequence[str] | None = None,
    roles: Sequence[Role | str] | None = None,
    judges: Sequence[str] | None = None,
    judges_only: bool = False,
    runner: str | None = None,
    nest_task: bool = False,
    rules: Sequence = (),
    artifacts_dir: Path | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    """Run the unified vector matrix on both targets and optionally one bips runner."""

    options: dict[str, Any] = dict(
        spec=spec,
        providers=providers,
        roles=roles,
        judges=judges,
        judges_only=judges_only,
        rules=rules,
        artifacts_dir=artifacts_dir,
    )
    before_report = run_vectors(registry, before, **options)
    after_report = run_vectors(registry, after, baseline=before_report, progress=progress, **options)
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
            "target": runner,
            "commit": runner_rev.commit_id,
            "passed": [
                sum(r.status == "pass" for r in old.values()),
                sum(r.status == "pass" for r in new.values()),
            ],
            "flips": [vars(flip) for flip in find_flips(old, new)],
        }
    return before_report, after_report, runner_block


def _label(meta: Mapping[str, Any]) -> str:
    source = meta.get("source") or {}
    target = source.get("target") or "unknown"
    commit = source.get("commit")
    name = f"{target} ({commit[:8]})" if commit else str(target)
    run_id = meta.get("run_id") or "unknown"
    return f"{name}, run {run_id}"


def render(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    runner: Mapping[str, Any] | None = None,
) -> str:
    """Plain-text comparison view over two vector reports."""

    comparison = after.get("comparison") if isinstance(after.get("comparison"), Mapping) else None
    if comparison is None:
        comparison = diff_matrices(before, after)

    lines = [
        f"Before: {_label(comparison['before'])}",
        f"After:  {_label(comparison['after'])}",
        f"Dimension: {comparison['dimension']}",
    ]
    for side in ("before", "after"):
        spec = comparison[side].get("spec")
        if spec:
            commit = f" ({spec['commit'][:8]})" if spec.get("commit") else ""
            lines.append(f"Spec ({side}): {spec.get('target')}{commit}")

    totals = comparison["totals"]
    lines.append(
        "Totals: "
        f"regressions={totals['regressions']}, improvements={totals['improvements']}, "
        f"shifts={totals['shifts']}, added={totals['added']}, removed={totals['removed']}, "
        f"persisting_failures={totals['persisting_failures']}"
    )

    if after.get("schema") == VECTOR_MATRIX_SCHEMA and before.get("schema") == VECTOR_MATRIX_SCHEMA:
        old_proj = before.get("summary", {}).get("by_project", {})
        new_proj = after.get("summary", {}).get("by_project", {})
        lines += ["", "Project".ljust(20) + "".join(c.rjust(14) for c in CELL_STATUSES)]
        for pid in sorted(set(old_proj) | set(new_proj)):
            was = old_proj.get(pid, {})
            now = new_proj.get(pid, {})
            lines.append(
                pid.ljust(20)
                + "".join(f"{was.get(c, 0)} -> {now.get(c, 0)}".rjust(14) for c in CELL_STATUSES)
            )

    notable_changes = [c for c in comparison["cell_changes"] if c["notable"]]
    by_subject: dict[str, list[dict[str, Any]]] = {}
    for change in notable_changes:
        subject = f"{change['project']}:{change['role']}"
        by_subject.setdefault(subject, []).append(change)
    for subject in sorted(by_subject):
        mine = by_subject[subject]
        errors = [c for c in mine if c["after_status"] == "error"]
        lines += ["", f"{subject}:"]
        if errors:
            tail = (errors[0]["after_reason"].strip().splitlines() or [""])[-1][:160]
            lines.append(f"  {len(errors)} vectors errored: {tail}")
        for c in mine:
            if c["after_status"] == "error":
                continue
            lines.append(f"  * [{c['section']}] {c['description']} ({c['classification']})")
            detail = (
                f" ({c['after_reason']})"
                if c["after_status"] in (*FAILING_STATUSES, "differs") and c["after_reason"]
                else ""
            )
            lines.append(f"      {c['before_status']} -> {c['after_status']}{detail}")

    for title, key in (("Added vectors", "vectors_added"), ("Removed vectors", "vectors_removed")):
        items = comparison.get(key) or []
        if items:
            lines += ["", f"{title}:"] + [f"  * [{e['section']}] {e['description']}" for e in items]

    persisting = comparison.get("persisting_failures") or []
    if persisting:
        lines += ["", "Persisting failures (unchanged):"]
        for entry in persisting:
            reason = f" ({entry['reason'][:120]})" if entry["reason"] else ""
            lines.append(
                f"  * {entry['project']}:{entry['role']} [{entry['section']}] "
                f"{entry['description']}: {entry['status']}{reason}"
            )

    regenerated = comparison.get("psbt_changed_unchanged_status") or []
    if regenerated:
        lines += ["", f"{len(regenerated)} vectors have a new PSBT and no status change:"]
        lines += [f"  * [{e['section']}] {e['description']}" for e in regenerated[:10]]
        if len(regenerated) > 10:
            lines.append(f"  and {len(regenerated) - 10} more")

    if runner:
        lines += [
            "",
            f"Runner {runner['target']} ({runner['commit'][:8]}): "
            f"{runner['passed'][0]} -> {runner['passed'][1]} passed",
        ]
        for flip in runner["flips"]:
            lines.append(
                f"  * [{flip['kind']}] {flip['description']}: "
                f"{flip['before_status']} -> {flip['after_status']}"
            )
    return "\n".join(lines)
