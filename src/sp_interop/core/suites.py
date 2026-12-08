"""Suite models and round planning for BIP-375 interoperability."""

from __future__ import annotations

from dataclasses import dataclass, fields
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping, TypeAlias

from .errors import CapabilityError, ConfigurationError
from .models import Scenario


@dataclass(frozen=True)
class Round:
    name: str
    signers: tuple[str, ...]


class SuiteName(str, Enum):
    """Stable suite names accepted in harness configuration."""

    BIP375 = "bip375"


@dataclass(frozen=True)
class Bip375Config:
    """Configuration for a plain BIP-375 signer interoperability run."""

    contribution_mode: str = "per-input"
    redundant_sign_round: bool = False

    def validate(self) -> None:
        if self.contribution_mode not in {"global", "per-input"}:
            raise ConfigurationError(
                "bip375 contribution_mode must be global or per-input"
            )


SuiteConfig: TypeAlias = Bip375Config


@dataclass(frozen=True)
class SuiteDefinition:
    """Registry entry for one stable suite name."""

    name: SuiteName
    config_type: type[SuiteConfig]
    supported: bool

    def rounds(self, signer_names: tuple[str, ...]) -> tuple[tuple[str, tuple[str, ...]], ...]:
        """Return protocol phases without coupling them to a device transport."""
        if not self.supported:
            raise CapabilityError(f"suite {self.name.value!r} is not supported")
        if self.name is SuiteName.BIP375:
            return (("contribute", signer_names), ("sign", signer_names))
        raise CapabilityError(f"suite {self.name.value!r} is not supported")

    def validate(self, scenario: Scenario) -> SuiteConfig:
        """Validate suite identity, suite config, and signer cardinality."""

        if scenario.suite != self.name.value:
            raise ConfigurationError(
                f"scenario suite {scenario.suite!r} does not match {self.name.value!r}"
            )
        if not self.supported:
            raise CapabilityError(f"suite {self.name.value!r} is not supported")
        if not scenario.signers:
            raise ConfigurationError(f"{self.name.value} requires at least one signer")
        if self.name is SuiteName.BIP375:
            mode = scenario.suite_config.get("contribution_mode", "per-input")
            if mode == "global" and len(scenario.signers) != 1:
                raise ConfigurationError(
                    "bip375 global contribution mode requires exactly one signer"
                )
        return parse_suite_config(self.name, scenario.suite_config)


_SUITES = {
    SuiteName.BIP375: SuiteDefinition(SuiteName.BIP375, Bip375Config, True),
}

SUITES: Mapping[SuiteName, SuiteDefinition] = MappingProxyType(_SUITES)


def get_suite(name: str | SuiteName) -> SuiteDefinition:
    """Return a registered suite."""

    suite_name = _parse_suite_name(name)
    return SUITES[suite_name]


def parse_suite_config(
    name: str | SuiteName, values: Mapping[str, Any] | None = None
) -> SuiteConfig:
    """Construct and validate the typed config for a supported suite."""

    definition = get_suite(name)
    if not definition.supported:
        raise CapabilityError(f"suite {definition.name.value!r} is not supported")
    raw_values = dict(values or {})
    allowed = {field.name for field in fields(definition.config_type)}
    unknown = sorted(raw_values.keys() - allowed)
    if unknown:
        joined = ", ".join(unknown)
        raise ConfigurationError(
            f"suite {definition.name.value!r} has unknown config field(s): {joined}"
        )

    config = definition.config_type(**raw_values)
    validate_suite_config(config)
    return config


def validate_suite_config(config: SuiteConfig) -> None:
    """Validate a suite config instance."""

    if not isinstance(config, Bip375Config):
        raise ConfigurationError(
            f"unrecognized suite config type: {type(config).__name__}"
        )
    config.validate()


def _parse_suite_name(name: str | SuiteName) -> SuiteName:
    if isinstance(name, SuiteName):
        return name
    try:
        return SuiteName(name)
    except (TypeError, ValueError) as exc:
        raise ConfigurationError(f"unknown suite: {name!r}") from exc


def scenario_rounds(scenario: Scenario) -> tuple[Round, ...]:
    """Build the signer schedule required by a validated scenario."""
    definition = get_suite(scenario.suite)
    definition.validate(scenario)
    names = tuple(signer.name for signer in scenario.signers)
    mode = scenario.suite_config.get("contribution_mode", "per-input")
    # The contribute/resolve-sign/sign dance collects every owner's ECDH share
    # before a Silent Payment output can be resolved (BIP-375 send). A scenario
    # with no such output (for example BIP-376 spend inputs settling to a plain
    # P2WPKH/P2TR destination) has nothing to collect, so each signer only needs
    # one pass; a second "sign" round would hand a signer an already-fully-signed
    # PSBT (Coldcard rejects that as "completely signed already").
    needs_sp_output_contribution = any(
        item.get("type") == "silent-payment" for item in scenario.outputs
    )
    redundant = scenario.suite_config.get("redundant_sign_round", False)
    if mode == "global" or len(names) == 1 or not needs_sp_output_contribution:
        rounds = (Round("resolve-sign", names),)
    else:
        rounds = (
            Round("contribute", names[:-1]),
            Round("resolve-sign", names[-1:]),
            Round("sign", names[:-1]),
        )
    if redundant:
        # A second pass on an already-complete PSBT, deliberately named apart
        # from "sign" so `_assert_phase_contract` does not require a fresh
        # signature from it: whether a device accepts or rejects re-signing a
        # fully-signed PSBT is itself the thing under test, and both answers
        # are spec-legal.
        rounds = rounds + (Round("redundant-sign", names),)
    return rounds
