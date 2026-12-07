from pathlib import Path

import pytest

from sp_interop.core.errors import ConfigurationError
from sp_interop.findings import Finding, exit_code, fixed_rules, load_rules, match

RULES = """
rules:
  - id: btclib-sighash-default
    class: judge-split
    provider: btclib
    role: sign
    reason: SIGHASH_DEFAULT
    status: known
    reference: docs/runbook.md
  - id: libwally-unresolved
    class: all-judges-reject
    provider: "libwally*"
    status: upstream-reported
"""


def _finding(cls="judge-split", provider="btclib", role="sign", reason="rejects SIGHASH_DEFAULT here"):
    return Finding(cls, provider, role, 3, reason, "c-0000000000")


def test_rule_matching(tmp_path):
    path = tmp_path / "findings.yaml"
    path.write_text(RULES)
    rules = load_rules(path)
    first, second = rules
    assert first.matches(_finding())
    assert not first.matches(_finding(role="resolve"))
    assert not first.matches(_finding(reason="other reason"))
    assert not first.matches(_finding(provider="btclib-2"))
    assert second.matches(_finding("all-judges-reject", "libwally-0.9", "create", "anything"))
    assert not second.matches(_finding("judge-split", "libwally-0.9"))

    matched = match([_finding(), _finding(provider="spdk")], rules)
    assert [item.rule.id if item.rule else None for item in matched] == ["btclib-sighash-default", None]
    assert fixed_rules(matched, rules) == (second,)


def test_exit_codes(tmp_path):
    path = tmp_path / "findings.yaml"
    path.write_text(RULES)
    rules = load_rules(path)
    known = match([_finding()], rules)
    unmatched = match([_finding(), _finding(provider="spdk")], rules)
    assert exit_code(known, rules, full_run=False) == 0
    # The libwally rule's finding disappeared: FIXED, which a full run reports.
    assert exit_code(known, rules, full_run=True) == 1
    assert exit_code(known, rules[:1], full_run=True) == 0
    assert exit_code(unmatched, rules, full_run=False) == 1
    assert exit_code((), (), full_run=True) == 0
    assert exit_code(known, rules, full_run=False, setup_failed=True) == 2


@pytest.mark.parametrize("text,field", [
    ("rules:\n  - {id: a, class: nope, status: known}\n", "class"),
    ("rules:\n  - {id: a, class: judge-split, status: maybe}\n", "status"),
    ("rules:\n  - {id: a, class: judge-split, status: known, reason: '('}\n", "reason"),
    ("rules:\n  - {class: judge-split, status: known}\n", "id"),
    ("rules:\n  - {id: a, class: judge-split, status: known, color: red}\n", "color"),
])
def test_rule_validation(tmp_path, text, field):
    path = tmp_path / "findings.yaml"
    path.write_text(text)
    with pytest.raises(ConfigurationError, match=rf"rules\[0\]\.{field}"):
        load_rules(path)


def test_duplicate_rule_ids(tmp_path):
    path = tmp_path / "findings.yaml"
    path.write_text("rules:\n  - {id: a, class: judge-split, status: known}\n"
                    "  - {id: a, class: spend-fail, status: known}\n")
    with pytest.raises(ConfigurationError, match="unique"):
        load_rules(path)


BRIDGE_LABELS = {
    "psbtlab-libwally": ("libwally-rejects-unresolved", "libwally-drops-zero-tx-modifiable",
                         "libwally-drops-taproot-sighash-all", "libwally-drops-taproot-sighash-default"),
    "psbtlab-rust-psbt-v2": ("rust-psbt-v2-adds-empty-script",),
}


@pytest.mark.parametrize("provider,label", [
    (provider, label) for provider, labels in BRIDGE_LABELS.items() for label in labels
])
def test_every_label_the_bridge_emits_matches_a_known_rule(provider, label):
    rules = load_rules(Path(__file__).resolve().parents[2] / "findings.yaml")
    finding = Finding("judge-split", provider, "judge", 1,
                      f"{provider}: rejects (roundtrip changed x (known behaviour {label}))", "c")
    [matched] = match([finding], rules)
    assert matched.rule is not None and matched.rule.status == "known"
