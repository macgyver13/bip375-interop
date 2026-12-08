"""The optional psbt-spec judge: rule IDs pass through, and an absent checkout is skipped."""

from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest

from sp_interop.core.models import HarnessConfig
from sp_interop.manifest import Registry

REPO = Path(__file__).resolve().parents[1]
PSBT_SPEC = Path.home() / "src/psbt-spec"
BINARY = PSBT_SPEC / "rust/target/release/psbt-spec"
VECTORS = Path.home() / "src/bips/bip-0375/bip375_test_vectors.json"


@pytest.fixture
def shim(monkeypatch):
    monkeypatch.setenv("SP_INTEROP_CHECKOUT", str(PSBT_SPEC))
    import sp_interop.providers.psbt_spec as module
    return importlib.reload(module)


class FakeAttribute:
    def __init__(self, answer: dict) -> None:
        self.answer = answer
        self.requests: list[dict] = []

    def ask(self, request: dict) -> dict:
        self.requests.append(request)
        return self.answer


def test_failed_rules_reject_and_pass_through_as_rule_ids(shim):
    attribute = FakeAttribute({"failed": ["GEN-SP-1", "GEN-T-2"], "incomplete": []})
    out = shim.judge(attribute, {"stage": "sign", "psbt": "cHNidP8="})
    assert out == {"verdict": "reject", "reason": "psbt-spec: failed GEN-SP-1, GEN-T-2",
                   "rule_ids": ["GEN-SP-1", "GEN-T-2"]}
    assert attribute.requests == [{"task": "deserialize", "bips": [370, 375, 376], "psbt": "cHNidP8="}]


def test_no_failed_rules_accept_and_name_incomplete_ones(shim):
    out = shim.judge(FakeAttribute({"failed": [], "incomplete": ["GEN-X-1"]}),
                     {"stage": "create", "psbt": "cHNidP8="})
    assert out["verdict"] == "accept"
    assert out["rule_ids"] == []
    assert "incomplete GEN-X-1" in out["reason"]


def test_attribute_error_and_non_psbt_stages(shim):
    assert shim.judge(FakeAttribute({"error": "bad"}), {"stage": "sign", "psbt": "x"})["verdict"] == "error"
    assert shim.judge(FakeAttribute({}), {"stage": "final-tx", "tx": "00"})["verdict"] == "n/a"


def test_absent_checkout_is_not_installed():
    registry = Registry.load(REPO, HarnessConfig(Path("artifacts"), {}))
    entry = registry.get("psbt-spec")
    assert not entry.installed
    assert entry.reason == "checkout psbt-spec not configured"


def test_role_stages_with_input_psbt_invoke_role_tasks(shim):
    for stage in ("contribute", "resolve", "sign"):
        attribute = FakeAttribute({"failed": ["ROLE-S-1"], "incomplete": []})
        out = shim.judge(attribute, {"stage": stage, "psbt": "AFTER", "input_psbt": "BEFORE"})
        assert out == {
            "verdict": "reject",
            "reason": "psbt-spec: failed ROLE-S-1",
            "rule_ids": ["ROLE-S-1"],
        }
        assert attribute.requests == [
            {"task": "sign", "bips": [370, 375, 376], "psbt": "BEFORE", "returned": "AFTER"}
        ]

    fin_attr = FakeAttribute({"failed": [], "incomplete": []})
    fin_out = shim.judge(fin_attr, {"stage": "finalize", "psbt": "AFTER", "input_psbt": "BEFORE"})
    assert fin_out == {
        "verdict": "accept",
        "reason": "psbt-spec: General and Role rules passed",
        "rule_ids": [],
    }
    assert fin_attr.requests == [
        {"task": "finalize", "bips": [370, 375, 376], "psbt": "BEFORE", "returned": "AFTER"}
    ]

    create_attr = FakeAttribute({"failed": [], "incomplete": []})
    create_out = shim.judge(create_attr, {"stage": "create", "psbt": "AFTER", "input_psbt": "BEFORE"})
    assert create_out["verdict"] == "accept"
    assert create_attr.requests == [{"task": "deserialize", "bips": [370, 375, 376], "psbt": "AFTER"}]


@pytest.mark.skipif(not (BINARY.exists() and VECTORS.exists()), reason="psbt-spec binary or bips vectors missing")
def test_real_binary_agrees_with_first_valid_and_invalid_vectors(shim):
    vectors = json.loads(VECTORS.read_text())
    attribute = shim.Attribute()
    valid = shim.judge(attribute, {"stage": "sign", "psbt": vectors["valid"][0]["psbt"]})
    invalid = shim.judge(attribute, {"stage": "sign", "psbt": vectors["invalid"][0]["psbt"]})
    assert valid["verdict"] == "accept"
    assert invalid["verdict"] == "reject"
    assert invalid["rule_ids"] and all(r.startswith(("GEN-", "ROLE-")) for r in invalid["rule_ids"])
