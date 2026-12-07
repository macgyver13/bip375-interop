import pytest

from sp_interop.core.errors import ConfigurationError
from sp_interop.core.models import Scenario, SignerSpec
from sp_interop.core.suites import (
    SUITES,
    Bip375Config,
    SuiteName,
    get_suite,
    parse_suite_config,
)


def scenario(
    suite: str,
    *,
    signer_count: int = 1,
    suite_config: dict[str, object] | None = None,
) -> Scenario:
    return Scenario(
        name="test",
        suite=suite,
        network="regtest",
        signers=tuple(
            SignerSpec(name=f"signer-{index}", backend="test", seed_id=str(index))
            for index in range(signer_count)
        ),
        suite_config=suite_config or {},
    )


def test_registry_contains_stable_suite_names() -> None:
    assert set(SUITES) == {SuiteName.BIP375}
    assert SUITES[SuiteName.BIP375].supported is True


def test_bip375_defaults() -> None:
    assert parse_suite_config("bip375") == Bip375Config()


@pytest.mark.parametrize("signer_count", [1, 2, 5])
def test_bip375_accepts_one_or_more_signers(signer_count: int) -> None:
    assert get_suite("bip375").validate(
        scenario("bip375", signer_count=signer_count)
    ) == Bip375Config()


def test_bip375_rejects_an_empty_directly_constructed_roster() -> None:
    with pytest.raises(ConfigurationError, match="at least one"):
        get_suite("bip375").validate(scenario("bip375", signer_count=0))


def test_unknown_config_fields_are_rejected() -> None:
    with pytest.raises(ConfigurationError, match="unknown config field"):
        parse_suite_config("bip375", {"threshold": 1})


def test_unknown_suite_is_rejected() -> None:
    with pytest.raises(ConfigurationError, match="unknown suite"):
        get_suite("unknown")
    with pytest.raises(ConfigurationError, match="unknown suite"):
        get_suite("musig2-sp")


def test_definition_rejects_a_scenario_for_another_suite() -> None:
    with pytest.raises(ConfigurationError, match="does not match"):
        get_suite("bip375").validate(scenario("musig2-sp", signer_count=2))
