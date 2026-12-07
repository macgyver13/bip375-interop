"""interop export-finding --format bip-vector builds a candidate vector from a case's finding."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from sp_interop.cli import bip_vector_entry
from sp_interop.core.errors import ConfigurationError

PSBT_1 = b"psbt\xff\x01"
PSBT_2 = b"psbt\xff\x02"


def _vote(judge: str, verdict: str) -> dict:
    return {"judge": judge, "verdict": verdict, "reason": "", "rule_ids": []}


def _case(findings: list[dict], hop2_votes: list[dict]) -> dict:
    return {
        "id": "c1",
        "hops": [
            {"n": 1, "role": "create", "provider": "btclib", "artifact": "01-create-btclib.psbt",
             "votes": [_vote("bip375-reference", "accept")]},
            {"n": 2, "role": "sign", "provider": "jade", "artifact": "02-sign-jade.psbt",
             "votes": hop2_votes},
        ],
        "findings": findings,
    }


@pytest.fixture
def case_dir(tmp_path: Path) -> Path:
    (tmp_path / "01-create-btclib.psbt").write_bytes(PSBT_1)
    (tmp_path / "02-sign-jade.psbt").write_bytes(PSBT_2)
    return tmp_path


def test_judge_split_exports_the_judged_psbt_as_fail_deserialize(case_dir):
    finding = {"class": "judge-split", "hop": 2, "reason": "bip375-reference rejects: x"}
    case = _case([finding], [_vote("bip375-reference", "reject"), _vote("btclib", "accept")])
    report = {"run_id": "r1", "providers": {
        "bip375-reference": {"implementation": {"sourceRevision": "abc123"}}}}
    entry = bip_vector_entry(report, case, case_dir)
    assert entry["task"] == "fail_deserialize"
    assert entry["supplementary"]["interop"]["reference_revision"] == "abc123"
    assert base64.b64decode(entry["psbt"]) == PSBT_2
    assert entry["description"] == "judge-split: bip375-reference rejects: x"
    assert entry["supplementary"]["interop"]["run_id"] == "r1"
    assert entry["supplementary"]["interop"]["hop"] == 2


def test_provider_error_exports_the_input_psbt_for_its_role(case_dir):
    finding = {"class": "provider-error", "hop": 2, "reason": "rejected: device-rejected"}
    entry = bip_vector_entry({"run_id": "r1"}, _case([finding], []), case_dir)
    assert entry["task"] == "sign"
    assert base64.b64decode(entry["psbt"]) == PSBT_1


def test_no_reference_vote_leaves_the_task_to_the_author(case_dir):
    finding = {"class": "judge-split", "hop": 2, "reason": "x"}
    case = _case([finding], [_vote("btclib", "reject"), _vote("spdk", "accept")])
    assert bip_vector_entry({"run_id": "r1"}, case, case_dir)["task"] is None


def test_case_without_an_exportable_finding_is_an_error(case_dir):
    finding = {"class": "provider-error", "hop": 1, "reason": "create-refused"}
    with pytest.raises(ConfigurationError):
        bip_vector_entry({"run_id": "r1"}, _case([finding], []), case_dir)

