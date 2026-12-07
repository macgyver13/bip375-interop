"""Tests enforcing the Thin Provider Honesty Contract (docs/contract.md section 5)."""

from __future__ import annotations

import base64
from pathlib import Path

from embit.silent_payments import SilentPaymentsPSBT

from sp_interop.providers import embit as embit_provider

REPO = Path(__file__).resolve().parents[1]


def test_embit_provider_has_no_harness_validation_helpers():
    removed = (
        "_input_pubkey",
        "_sum_points",
        "_scan_key_failure",
        "_sp_failure",
        "_signature_failure",
    )
    for name in removed:
        assert not hasattr(embit_provider, name), f"harness helper {name} must not exist in embit.py"


def test_embit_judge_delegates_strictly_to_upstream_parse_and_validate_sp(monkeypatch):
    calls: list[str] = []

    class _FakePsbt:
        def validate_sp(self) -> None:
            calls.append("validate_sp")

    def fake_parse(raw: bytes) -> _FakePsbt:
        calls.append("parse")
        assert raw == b"psbt-bytes"
        return _FakePsbt()

    monkeypatch.setattr(SilentPaymentsPSBT, "parse", staticmethod(fake_parse))
    accepted, reason = embit_provider._judge_psbt(base64.b64encode(b"psbt-bytes").decode())
    assert accepted is True
    assert calls == ["parse", "validate_sp"]
    assert "validate_sp" in reason


def test_embit_judge_surfaces_upstream_validation_error(monkeypatch):
    from embit.base import EmbitError

    class _FakePsbt:
        def validate_sp(self) -> None:
            raise EmbitError("upstream rule violation")

    monkeypatch.setattr(SilentPaymentsPSBT, "parse", staticmethod(lambda raw: _FakePsbt()))
    accepted, reason = embit_provider._judge_psbt(base64.b64encode(b"psbt-bytes").decode())
    assert accepted is False
    assert reason == "embit: upstream rule violation"


def test_btclib_coordinator_has_no_harness_precondition_guard():
    source = (REPO / "src" / "sp_interop" / "adapters" / "btclib_coordinator.py").read_text()
    assert "precondition failed" not in source
    assert "set_output_scripts(psbt)" in source


def test_spdk_cli_has_no_musig2_output_check_bypass():
    source = (REPO / "spdk-cli" / "src" / "main.rs").read_text()
    assert "SkipSpOutputCheck" not in source
    assert "is_musig2" not in source


def test_spdk_coordinator_has_no_harness_precondition_or_precommit_guards():
    source = (REPO / "spdk-coordinator" / "src" / "main.rs").read_text()
    assert "precondition failed" not in source
    assert "derive_sp_output_scripts" not in source
    assert "commit_sp_outputs" in source


def test_sparrow_coordinator_has_no_harness_resolve_math():
    java_source = (
        REPO / "sparrow-coordinator/src/main/java/com/sparrowwallet/coordinator/Main.java"
    ).read_text()
    assert "BIP0352/SharedSecret" not in java_source
    assert "getDeclaredField(\"modifiable\")" not in java_source
    assert "private static void resolve(" not in java_source
    assert "private static void judge(" in java_source

    yaml_text = (REPO / "providers/sparrow.yaml").read_text()
    assert "resolve" not in yaml_text.split("roles:", 1)[1]
    assert "judge" in yaml_text.split("roles:", 1)[1]
