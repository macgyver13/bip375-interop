from pathlib import Path

import pytest

from sp_interop.case import CaseSpec

PINNED = Path(__file__).resolve().parents[2] / "cases" / "pinned"
CASES = sorted(PINNED.glob("*.yaml"))


def test_pinned_cases_exist():
    assert len(CASES) == 23


@pytest.mark.parametrize("path", CASES, ids=lambda path: path.stem)
def test_pinned_case_loads(path):
    spec = CaseSpec.from_yaml(path)
    assert spec.case_id == path.stem
    assert spec.seed == 0x5F3A91C2
