"""Compare a run's report with a published matrix: the outcome of each shared case, and the
provider x role grid of the local run."""

from __future__ import annotations

from typing import Any, Mapping

from .roles import Role

# Best first: a grid cell shows the worst thing its hops and findings did.
CELLS = ("clean", "known", "split", "fail")


def outcome(case: Mapping[str, Any]) -> dict[str, Any]:
    """A case's status and the distinct (class, provider) pairs of its findings.

    Rule matches are left out: a finding a rule covers is still the same outcome.
    """

    pairs = sorted({(finding["class"], finding["provider"]) for finding in case["findings"]})
    return {"status": case["status"],
            "findings": [{"class": cls, "provider": provider} for cls, provider in pairs]}


def compare(local: Mapping[str, Any], published: Mapping[str, Any]) -> dict[str, Any]:
    local_cases = {case["id"]: case for case in local["cases"]}
    published_cases = {case["id"]: case for case in published["cases"]}
    shared = []
    for case_id, case in local_cases.items():
        if case_id not in published_cases:
            continue
        mine, theirs = outcome(case), outcome(published_cases[case_id])
        if mine == theirs:
            shared.append({"id": case_id, "outcome": "same"})
        else:
            shared.append({"id": case_id, "outcome": "different", "local": mine, "published": theirs})
    different = sum(1 for item in shared if item["outcome"] == "different")
    return {
        "local_run": local["run_id"],
        "published_run": published["run_id"],
        "shared": shared,
        "same": len(shared) - different,
        "different": different,
        "local_only": len(local_cases) - len(shared),
        "published_only": len(published_cases) - len(shared),
        "matrix": matrix(local),
    }


def matrix(report: Mapping[str, Any]) -> dict[str, Any]:
    """Provider x role outcomes of one report. A blank cell is a role the provider did not play."""

    grid: dict[tuple[str, str], str] = {}

    def note(provider: str, role: str, cell: str) -> None:
        key = (provider, role)
        if key not in grid or CELLS.index(cell) > CELLS.index(grid[key]):
            grid[key] = cell

    for case in report["cases"]:
        for hop in case["hops"]:
            if hop["status"] != "skipped":
                note(hop["provider"], hop["role"], "clean" if hop["status"] == "ok" else "fail")
        for finding in case["findings"]:
            note(finding["provider"], finding["role"], _finding_cell(finding))

    providers = sorted({provider for provider, _ in grid})
    roles = [role.value for role in Role if any(played == role.value for _, played in grid)]
    return {
        "providers": providers,
        "roles": roles,
        "cells": {provider: {role: grid.get((provider, role), "") for role in roles}
                  for provider in providers},
    }


def _finding_cell(finding: Mapping[str, Any]) -> str:
    if finding.get("rule"):
        return "known"
    return "split" if finding["class"] == "judge-split" else "fail"


def render_text(result: Mapping[str, Any]) -> str:
    lines = [f"local {result['local_run']} against published {result['published_run']}"]
    for item in result["shared"]:
        if item["outcome"] == "same":
            lines.append(f"  same       {item['id']}")
        else:
            lines.append(f"  different  {item['id']}")
            lines.append(f"    local:     {_describe(item['local'])}")
            lines.append(f"    published: {_describe(item['published'])}")
    lines.append(
        f"{len(result['shared'])} shared: {result['same']} same, {result['different']} different; "
        f"{result['local_only']} local only, {result['published_only']} published only"
    )
    lines.append("")
    lines.append("provider x role (local run):")
    lines.extend(_grid(result["matrix"]))
    return "\n".join(lines)


def _describe(item: Mapping[str, Any]) -> str:
    if not item["findings"]:
        return item["status"]
    found = ", ".join(f"{finding['class']} by {finding['provider']}" for finding in item["findings"])
    return f"{item['status']}: {found}"


def _grid(grid: Mapping[str, Any]) -> list[str]:
    if not grid["roles"]:
        return ["  no cells: the local run has no hops or findings"]
    label = max(len("provider"), *(len(provider) for provider in grid["providers"]))
    width = max(len(text) for text in (*grid["roles"], *CELLS))
    lines = ["provider".ljust(label) + "".join(f"  {role:<{width}}" for role in grid["roles"])]
    for provider in grid["providers"]:
        row = grid["cells"][provider]
        lines.append(provider.ljust(label)
                     + "".join(f"  {row[role]:<{width}}" for role in grid["roles"]))
    return [line.rstrip() for line in lines]
