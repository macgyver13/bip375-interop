from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .errors import ConfigurationError


# Independent implementations that re-check a run's PSBTs without signing.
# Opt-in per scenario, ``check --exhaustive``, or the ``check --release`` profile.
KNOWN_VALIDATORS = ("caravan", "spdk", "btclib")
KNOWN_COORDINATORS = ("spdk", "btclib", "caravan", "sparrow")


def independent_validators(scenario: Scenario) -> tuple[str, ...]:
    if scenario.coordinator == "sparrow":
        return ("spdk", "btclib")
    return tuple(name for name in KNOWN_VALIDATORS if name != scenario.coordinator)


@dataclass(frozen=True)
class Checkout:
    name: str
    path: Path
    revision: str | None = None
    vcs: str | None = None


@dataclass(frozen=True)
class HarnessConfig:
    artifact_root: Path
    checkouts: Mapping[str, Checkout]
    allow_dirty: bool = False
    # Suites a profile's `check` runs; None means every suite.
    suites: tuple[str, ...] | None = None


@dataclass(frozen=True)
class SignerSpec:
    name: str
    backend: str
    seed_id: str

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "SignerSpec":
        missing = {"name", "backend", "seed_id"} - value.keys()
        if missing:
            raise ConfigurationError(f"signer missing fields: {', '.join(sorted(missing))}")
        return cls(*(str(value[k]) for k in ("name", "backend", "seed_id")))


@dataclass(frozen=True)
class Scenario:
    name: str
    suite: str
    network: str
    signers: tuple[SignerSpec, ...]
    suite_config: Mapping[str, Any] = field(default_factory=dict)
    inputs: tuple[Mapping[str, Any], ...] = ()
    outputs: tuple[Mapping[str, Any], ...] = ()
    merge_policy: str = "strict"
    verification: str = "full"
    expect_warning: bool = False
    validators: tuple[str, ...] = ()
    provenance: Mapping[str, Any] = field(default_factory=dict)
    coordinator: str | None = None
    extractor: str | None = None

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "Scenario":
        missing = {"name", "suite", "network", "signers"} - value.keys()
        if missing:
            raise ConfigurationError(f"scenario missing fields: {', '.join(sorted(missing))}")
        signers = tuple(SignerSpec.from_dict(item) for item in value["signers"])
        if not signers:
            raise ConfigurationError("scenario requires at least one signer")
        names = [signer.name for signer in signers]
        if len(names) != len(set(names)):
            raise ConfigurationError("signer names must be unique")
        merge_policy = str(value.get("merge_policy", "strict"))
        if merge_policy not in ("strict", "combiner"):
            raise ConfigurationError(f"merge_policy must be strict or combiner, got {merge_policy!r}")
        verification = str(value.get("verification", "full"))
        if verification not in ("full", "structural"):
            raise ConfigurationError(f"verification must be full or structural, got {verification!r}")
        coordinator = value.get("coordinator")
        extractor = value.get("extractor")
        if coordinator is not None:
            if coordinator not in KNOWN_COORDINATORS or value["suite"] != "bip375":
                raise ConfigurationError("coordinator must name a supported BIP-375 coordinator")
            if not value.get("inputs") or not value.get("outputs"):
                raise ConfigurationError("coordinator scenarios must declare inputs and outputs")
            extractor = extractor or ("btclib" if coordinator == "spdk" else "spdk")
            if extractor not in {"spdk", "btclib"} or extractor == coordinator:
                raise ConfigurationError("coordinator extractor must be an independent spdk or btclib implementation")
        elif extractor is not None:
            raise ConfigurationError("extractor requires a coordinator")
        defaults = ()
        if coordinator:
            defaults = ("spdk", "btclib") if coordinator == "sparrow" else tuple(
                name for name in KNOWN_VALIDATORS if name != coordinator
            )
        validators = tuple(str(item) for item in value.get("validators", defaults))
        if coordinator in validators:
            raise ConfigurationError("a coordinator cannot validate its own run")
        unknown = sorted(set(validators) - set(KNOWN_VALIDATORS))
        if unknown:
            raise ConfigurationError(f"unknown validators: {', '.join(unknown)}")
        if validators and value["suite"] != "bip375":
            raise ConfigurationError("validators currently apply to the bip375 suite only")
        return cls(
            coordinator=coordinator, extractor=extractor,
            name=str(value["name"]), suite=str(value["suite"]),
            network=str(value["network"]), signers=signers,
            suite_config=dict(value.get("suite_config", {})),
            inputs=tuple(value.get("inputs", ())), outputs=tuple(value.get("outputs", ())),
            merge_policy=merge_policy, verification=verification,
            expect_warning=bool(value.get("expect_warning", False)),
            validators=validators,
            provenance=dict(value.get("provenance", value.get("suite_config", {}).get("provenance", {}))),
        )
