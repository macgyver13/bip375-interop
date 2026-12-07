"""Consumer test execution, matrix runs, and flip analysis."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from sp_interop.core.config import load_config
from sp_interop.core.errors import InteropError

from .revisions import ResolvedRev, changed_files, export_tree, parse_target, resolve_revision
from .vectors import hoist_task


class ConsumerTestError(InteropError):
    """Consumer test execution error."""


@dataclass(frozen=True)
class VectorResult:
    description: str
    kind: str  # "valid" or "invalid"
    status: str  # "pass" or "fail"
    error: str | None = None


@dataclass(frozen=True)
class RunOutcome:
    runner_target: str
    vectors_target: str
    total: int
    passed: int
    failed: int
    results: dict[str, VectorResult]  # key: description


@dataclass(frozen=True)
class Flip:
    description: str
    kind: str
    before_status: str
    after_status: str
    before_error: str | None
    after_error: str | None


GENERATOR = "bip375-test-generator"
GENERATOR_SOURCES = ("test_generator.py", "generator_utils.py", "psbt_backend.py", "test_configs/")


def canonicalize_vectors_file(vectors_file: Path, nest_task: bool = False) -> int:
    """Rewrite vectors_file with every `task` at the top level; return how many were nested.

    ``nest_task`` also copies each valid and invalid vector's task into `supplementary`, for
    runners that predate the top-level field. Callers pass an ephemeral exported copy.
    """
    data = json.loads(vectors_file.read_text())
    nested = hoist_task(data)
    if nest_task:
        for section in ("valid", "invalid"):
            for vector in data.get(section, []):
                if "task" in vector:
                    vector.setdefault("supplementary", {})["task"] = vector["task"]
    vectors_file.write_text(json.dumps(data, indent=2))
    return nested


def run_bips_runner(runner_tree: Path, vectors_file: Path) -> dict[str, VectorResult]:
    """Execute bip-0375/test_runner.py in runner_tree against vectors_file with -v."""
    runner_script = runner_tree / "bip-0375" / "test_runner.py"
    if not runner_script.is_file():
        raise ConsumerTestError(f"bips runner script not found at {runner_script}")

    with open(vectors_file, "r") as f:
        vdata = json.load(f)

    cmd = [sys.executable, str(runner_script), "-f", str(vectors_file), "-v"]
    res = subprocess.run(cmd, cwd=runner_script.parent, capture_output=True, text=True)

    lines = res.stdout.splitlines()
    results: dict[str, VectorResult] = {}
    current_desc: str | None = None
    section: str = ""

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("Invalid PSBTs:"):
            section = "invalid"
            continue
        elif stripped.startswith("Valid PSBTs:"):
            section = "valid"
            continue
        elif (
            stripped.startswith("Summary:")
            or stripped.startswith("Description:")
            or stripped.startswith("Version:")
        ):
            continue

        if line.startswith("  "):
            if current_desc is not None:
                if section == "invalid":
                    if stripped.startswith("ERROR:"):
                        results[current_desc] = VectorResult(
                            current_desc, "invalid", "fail", stripped[len("ERROR:"):].strip()
                        )
                    else:
                        results[current_desc] = VectorResult(
                            current_desc, "invalid", "pass", stripped
                        )
                elif section == "valid":
                    if stripped.startswith("ERROR:"):
                        results[current_desc] = VectorResult(
                            current_desc, "valid", "fail", stripped[len("ERROR:"):].strip()
                        )
                    else:
                        results[current_desc] = VectorResult(
                            current_desc, "valid", "pass"
                        )
                current_desc = None
        else:
            current_desc = stripped

    return results


def find_flips(before: dict[str, VectorResult], after: dict[str, VectorResult]) -> list[Flip]:
    """Find vectors that flipped status between before and after, or were added/removed."""
    flips: list[Flip] = []
    all_descs = sorted(set(before.keys()) | set(after.keys()))
    for desc in all_descs:
        res_before = before.get(desc)
        res_after = after.get(desc)
        kind = (res_after or res_before).kind if (res_after or res_before) else "unknown"
        status_before = res_before.status if res_before else "missing"
        status_after = res_after.status if res_after else "missing"
        if status_before != status_after:
            flips.append(
                Flip(
                    description=desc,
                    kind=kind,
                    before_status=status_before,
                    after_status=status_after,
                    before_error=res_before.error if res_before else None,
                    after_error=res_after.error if res_after else None,
                )
            )
    return flips


def export_runner(
    target: str, checkout_paths: dict[str, Path], tmp_root: Path
) -> tuple[ResolvedRev, Path]:
    """Export a 'checkout@rev' runner target under tmp_root; return its tree."""
    cname, rev = parse_target(target, checkout_paths)
    resolved = resolve_revision(checkout_paths[cname], rev, cname)
    export_dir = tmp_root / f"runner_{resolved.checkout_name}_{resolved.commit_id[:12]}"
    if not export_dir.exists():
        export_tree(resolved, export_dir)
    return resolved, export_dir


def export_vectors(
    target: str, checkout_paths: dict[str, Path], tmp_root: Path, nest_task: bool = False
) -> tuple[ResolvedRev, Path, list[str]]:
    """Export a 'checkout@rev' target under tmp_root.

    Returns the resolved revision, its canonicalized vectors file, and warnings about the
    file's layout or a generator commit whose vectors were not regenerated.
    """
    cname, rev = parse_target(target, checkout_paths)
    resolved = resolve_revision(checkout_paths[cname], rev, cname)
    export_dir = tmp_root / f"vectors_{resolved.checkout_name}_{resolved.commit_id[:12]}"
    if not export_dir.exists():
        export_tree(resolved, export_dir)
    vfile = export_dir / "bip375_test_vectors.json"
    if not vfile.is_file():
        vfile = export_dir / "bip-0375" / "bip375_test_vectors.json"
    if not vfile.is_file():
        raise ConsumerTestError(f"bip375_test_vectors.json not found in exported tree {export_dir}")
    warnings = []
    nested = canonicalize_vectors_file(vfile, nest_task)
    if nested:
        warnings.append(f"{target}: {nested} vectors nest `task` under `supplementary`; "
                        f"the top-level `task` is canonical")
    if cname == GENERATOR:
        changed = changed_files(resolved)
        if "bip375_test_vectors.json" not in changed and any(
                path.startswith(GENERATOR_SOURCES) for path in changed):
            warnings.append(f"{target}: changes the generator but not bip375_test_vectors.json; "
                            f"the vectors may be stale (run `just gen`)")
    return resolved, vfile, warnings


def run_evaluation(
    runner_targets: Sequence[str],
    vector_targets: Sequence[str],
    config_path: Path = Path("interop.yaml"),
    nest_task: bool = False,
) -> tuple[dict[tuple[str, str], RunOutcome], list[tuple[str, str, str, list[Flip]]]]:
    """Evaluate runners against vectors across all (runner, vector) pairs.

    Returns:
      grid: mapping (runner_target, vector_target) -> RunOutcome
      flips_list: list of (dimension, label_before, label_after, flips)
    """
    config = load_config(config_path)
    checkout_paths = {k: v.path for k, v in config.checkouts.items()}

    # Resolve all runners and vectors
    resolved_runners: dict[str, tuple[ResolvedRev, Path]] = {}
    resolved_vectors: dict[str, tuple[ResolvedRev, Path]] = {}

    outcomes: dict[tuple[str, str], RunOutcome] = {}
    flips_list: list[tuple[str, str, str, list[Flip]]] = []

    with tempfile.TemporaryDirectory(prefix="consumer_test_") as tmp_root_str:
        tmp_root = Path(tmp_root_str)

        # Export runners
        for r_target in runner_targets:
            resolved_runners[r_target] = export_runner(r_target, checkout_paths, tmp_root)

        # Export vectors
        for v_target in vector_targets:
            resolved, vfile, warnings = export_vectors(v_target, checkout_paths, tmp_root, nest_task)
            for warning in warnings:
                print(f"warning: {warning}", file=sys.stderr)
            resolved_vectors[v_target] = (resolved, vfile)

        # Run matrix
        for r_target in runner_targets:
            _, runner_dir = resolved_runners[r_target]
            for v_target in vector_targets:
                _, vfile = resolved_vectors[v_target]
                results = run_bips_runner(runner_dir, vfile)
                passed = sum(1 for r in results.values() if r.status == "pass")
                failed = sum(1 for r in results.values() if r.status == "fail")
                outcome = RunOutcome(
                    runner_target=r_target,
                    vectors_target=v_target,
                    total=len(results),
                    passed=passed,
                    failed=failed,
                    results=results,
                )
                outcomes[(r_target, v_target)] = outcome

    # Compute flips along runner changes (holding vectors constant)
    if len(runner_targets) > 1:
        for v_target in vector_targets:
            for i in range(len(runner_targets) - 1):
                r_before = runner_targets[i]
                r_after = runner_targets[i + 1]
                flips = find_flips(
                    outcomes[(r_before, v_target)].results,
                    outcomes[(r_after, v_target)].results,
                )
                flips_list.append(
                    ("runner", f"{r_before} -> {r_after} (vectors {v_target})", "", flips)
                )

    # Compute flips along vector changes (holding runners constant)
    if len(vector_targets) > 1:
        for r_target in runner_targets:
            for i in range(len(vector_targets) - 1):
                v_before = vector_targets[i]
                v_after = vector_targets[i + 1]
                flips = find_flips(
                    outcomes[(r_target, v_before)].results,
                    outcomes[(r_target, v_after)].results,
                )
                flips_list.append(
                    ("vectors", f"{v_before} -> {v_after} (runner {r_target})", "", flips)
                )

    return outcomes, flips_list
