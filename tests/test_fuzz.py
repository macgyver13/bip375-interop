import itertools
import re

import pytest

from sp_interop.core.errors import ConfigurationError
from sp_interop import fuzz
from sp_interop.case import CaseSpec
from sp_interop.fuzz import shrink, stream, write_pinned

from .test_generate import registry as generate_registry
from .test_hops import TWO

FINDING = ("judge-split", "judge-b", "judge")


def _reg(tmp_path):
    return generate_registry(tmp_path)


def _runner(fails):
    """A fake run: findings whenever ``fails(spec)`` says so."""

    def run(spec):
        findings = [{"class": FINDING[0], "provider": FINDING[1], "role": FINDING[2]}]
        return {"findings": findings if fails(spec) else []}

    return run


def test_same_seed_gives_the_same_case_sequence(tmp_path):
    reg = _reg(tmp_path)
    first = [d.spec.to_yaml() for d in itertools.islice(stream(reg, 7, 0.5), 25)]
    again = [d.spec.to_yaml() for d in itertools.islice(stream(reg, 7, 0.5), 25)]
    other = [d.spec.to_yaml() for d in itertools.islice(stream(reg, 8, 0.5), 25)]
    assert first == again
    assert first != other


def test_case_ids_and_seeds_come_from_the_run(tmp_path):
    cases = [d.spec for d in itertools.islice(stream(_reg(tmp_path), 0x1F, 0), 3)]
    assert [c.case_id for c in cases] == ["fuzz-seed31-1", "fuzz-seed31-2", "fuzz-seed31-3"]
    assert len({c.seed for c in cases}) == 3
    assert all(c.seed < 2 ** 32 for c in cases)


def test_regtest_sample_is_deterministic_and_respects_the_fraction(tmp_path):
    reg = _reg(tmp_path)
    flags = [d.regtest for d in itertools.islice(stream(reg, 3, 0.5), 200)]
    assert flags == [d.regtest for d in itertools.islice(stream(reg, 3, 0.5), 200)]
    assert 60 < sum(flags) < 140
    assert not any(d.regtest for d in itertools.islice(stream(reg, 3, 0.0), 50))
    assert all(d.regtest for d in itertools.islice(stream(reg, 3, 1.0), 50))


def test_drawn_specs_are_valid_rows(tmp_path):
    specs = [d.spec for d in itertools.islice(stream(_reg(tmp_path), 9, 0), 40)]
    for spec in specs:
        assert CaseSpec.from_dict(spec.to_dict()) == spec
        assert re.fullmatch(r"fuzz-seed9-\d+", spec.case_id)


def test_shrink_keeps_the_failing_signature_and_drops_what_does_not_matter(tmp_path):
    spec = CaseSpec.from_yaml(TWO)
    assert len(spec.outputs) == 3
    # Fires whenever there are at least two outputs; two is the smallest such case.
    shrunk = shrink(spec, FINDING, _runner(lambda s: len(s.outputs) >= 2))
    assert len(shrunk.outputs) == 2
    assert len(shrunk.participants) == 1
    assert any(o.type == "silent-payment" for o in shrunk.outputs)


def test_shrink_reaches_a_fixpoint_for_an_always_failing_fault(tmp_path):
    calls = []
    always = _runner(lambda s: True)

    def runner(spec):
        calls.append(spec)
        return always(spec)

    shrunk = shrink(CaseSpec.from_yaml(TWO), FINDING, runner)
    assert [o.type for o in shrunk.outputs] == ["silent-payment"]
    assert len(shrunk.participants) == 1
    assert len(calls) < 20
    # Mode flips must not cycle: every spec is tried once.
    assert len({c.canonical() for c in calls}) == len(calls)


def test_shrink_stops_at_the_attempt_cap(monkeypatch):
    monkeypatch.setattr(fuzz, "SHRINK_ATTEMPTS", 3)
    calls = []

    def runner(spec):
        calls.append(spec)
        return _runner(lambda s: True)(spec)

    shrink(CaseSpec.from_yaml(TWO), FINDING, runner)
    assert len(calls) == 3


def test_shrink_leaves_a_case_alone_when_the_signature_is_gone(tmp_path):
    spec = CaseSpec.from_yaml(TWO)
    assert shrink(spec, FINDING, _runner(lambda s: False)) == spec


def test_write_pinned_writes_a_loadable_case_and_refuses_overwrite(tmp_path):
    spec = CaseSpec.from_dict({**CaseSpec.from_yaml(TWO).to_dict(), "id": "two-way-fuzz"})
    path = tmp_path / "cases" / "pinned" / "two-way-fuzz.yaml"
    write_pinned(path, spec, "fuzz run 20260101T000000Z-abc, case fuzz-seed1-1")
    text = path.read_text()
    assert text.startswith("# Promoted from fuzz run 20260101T000000Z-abc, case fuzz-seed1-1.\n")
    assert CaseSpec.from_yaml(path) == spec
    with pytest.raises(ConfigurationError, match="already exists"):
        write_pinned(path, spec, "again")
    assert path.read_text() == text
