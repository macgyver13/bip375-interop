"""Findings, the rules file that classifies them, and the run's exit code."""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

import yaml

from sp_interop.core.errors import ConfigurationError

CLASSES = (
    "judge-split", "all-judges-reject", "provider-error", "invariant-violation",
    "consensus-reject", "receiver-miss", "spend-fail",
)
RULE_STATUSES = ("known", "upstream-reported", "wontfix")
_RULE_FIELDS = {"id", "class", "provider", "role", "reason", "status", "reference", "title", "detail"}


@dataclass(frozen=True)
class Finding:
    cls: str
    provider: str
    role: str
    hop: int | None
    reason: str
    case_id: str


@dataclass(frozen=True)
class Rule:
    id: str
    cls: str
    status: str
    provider: str = "*"                # fnmatch pattern
    role: str | None = None            # None matches every role
    reason: str | None = None          # regex searched in the finding's reason
    reference: str | None = None
    title: str | None = None           # plain-language name for the report overview
    detail: str | None = None          # what the finding is, in a sentence or two

    def matches(self, finding: Finding) -> bool:
        return (
            finding.cls == self.cls
            and fnmatch.fnmatchcase(finding.provider, self.provider)
            and (self.role is None or finding.role == self.role)
            and (self.reason is None or re.search(self.reason, finding.reason) is not None)
        )


@dataclass(frozen=True)
class Match:
    finding: Finding
    rule: Rule | None


def load_rules(path: Path) -> tuple[Rule, ...]:
    try:
        value = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigurationError(f"failed to read {path}: {exc}") from exc
    if not isinstance(value, dict) or not isinstance(value.get("rules", []), list):
        raise ConfigurationError(f"{path} must contain a rules list")
    rules = tuple(_rule(path, n, item) for n, item in enumerate(value.get("rules") or []))
    ids = [rule.id for rule in rules]
    if len(ids) != len(set(ids)):
        raise ConfigurationError(f"{path}: rule ids must be unique")
    return rules


def _rule(path: Path, n: int, item: Any) -> Rule:
    where = f"{path}: rules[{n}]"
    if not isinstance(item, dict):
        raise ConfigurationError(f"{where} must be a mapping")
    for name in sorted(set(item) - _RULE_FIELDS):
        raise ConfigurationError(f"{where}.{name}: unknown field")
    for name in ("id", "class", "status"):
        if not isinstance(item.get(name), str) or not item[name]:
            raise ConfigurationError(f"{where}.{name}: missing field")
    if item["class"] not in CLASSES:
        raise ConfigurationError(f"{where}.class: must be one of {', '.join(CLASSES)}")
    if item["status"] not in RULE_STATUSES:
        raise ConfigurationError(f"{where}.status: must be one of {', '.join(RULE_STATUSES)}")
    reason = item.get("reason")
    if reason is not None:
        try:
            re.compile(reason)
        except (re.error, TypeError) as exc:
            raise ConfigurationError(f"{where}.reason: invalid regex: {exc}") from exc
    return Rule(item["id"], item["class"], item["status"], str(item.get("provider", "*")),
                item.get("role"), reason, item.get("reference"), item.get("title"),
                item.get("detail"))


def match(findings: Iterable[Finding], rules: Sequence[Rule]) -> tuple[Match, ...]:
    """Pair each finding with the first rule that matches it, or None."""

    return tuple(
        Match(finding, next((rule for rule in rules if rule.matches(finding)), None))
        for finding in findings
    )


def fixed_rules(matches: Sequence[Match], rules: Sequence[Rule]) -> tuple[Rule, ...]:
    """Rules no finding matched; in a full run these are reported FIXED."""

    used = {item.rule.id for item in matches if item.rule is not None}
    return tuple(rule for rule in rules if rule.id not in used)


def exit_code(matches: Sequence[Match], rules: Sequence[Rule], *, full_run: bool,
              setup_failed: bool = False) -> int:
    """0 when every finding matches a rule, 1 for an unmatched finding or (full runs
    only) a rule whose finding disappeared, 2 for a setup failure."""

    if setup_failed:
        return 2
    if any(item.rule is None for item in matches):
        return 1
    if full_run and fixed_rules(matches, rules):
        return 1
    return 0
