"""Case specs: one complete send, from creation to receivers, as YAML or a dataclass."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import yaml

from sp_interop.core.errors import ConfigurationError
from sp_interop.core.test_seeds import TEST_MNEMONICS

from .recipients import MAX_LABEL, known_recipient_ids, recipient
from .roles import Role

SUITES = ("bip375", "bip376")
NETWORKS = ("regtest",)
CONTRIBUTION_MODES = ("per-input", "global")
INPUT_TYPES = ("p2wpkh", "p2tr-keypath")
PLAIN_OUTPUT_TYPES = ("p2wpkh", "p2tr")
SIGHASHES = ("all", "default")
COORDINATOR = "coordinator"
_NAME = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_CASE_FIELDS = {
    "id", "seed", "suite", "network", "participants", "coordinator", "resolver",
    "finalizer", "extractor", "receivers", "judges", "contribution_mode", "inputs", "outputs",
    "spend",
}


def _fail(where: str, message: str) -> ConfigurationError:
    return ConfigurationError(f"case {where}: {message}")


def _fields(where: str, value: Any, required: set[str], allowed: set[str]) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise _fail(where, "must be a mapping")
    for name in sorted(set(value) - allowed):
        raise _fail(f"{where}.{name}" if where else name, "unknown field")
    for name in sorted(required - set(value)):
        raise _fail(f"{where}.{name}" if where else name, "missing field")
    return value


def _name(where: str, value: Any) -> str:
    if not isinstance(value, str) or not _NAME.match(value):
        raise _fail(where, "must be a lowercase kebab name")
    return value


def _amount(where: str, value: Any) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise _fail(where, "must be a positive integer")
    return value


@dataclass(frozen=True)
class Participant:
    name: str
    provider: str
    seed_id: str


@dataclass(frozen=True)
class InputSpec:
    owner: str
    type: str
    amount_sat: int
    sighash: str = "all"


@dataclass(frozen=True)
class OutputSpec:
    type: str
    amount_sat: int
    recipient: str | None = None
    label: int | None = None


@dataclass(frozen=True)
class Spend:
    """A BIP-376 spend of the first received silent payment output, by ``provider``."""

    provider: str
    outputs: tuple[OutputSpec, ...]


@dataclass(frozen=True)
class CaseSpec:
    seed: int
    participants: tuple[Participant, ...]
    coordinator: str
    resolver: str
    finalizer: str
    extractor: str
    inputs: tuple[InputSpec, ...]
    outputs: tuple[OutputSpec, ...]
    suite: str = "bip375"
    network: str = "regtest"
    receivers: tuple[str, ...] = ()
    judges: str | tuple[str, ...] = "all"
    contribution_mode: str = "per-input"
    id: str | None = None
    spend: Spend | None = None

    @property
    def case_id(self) -> str:
        """The explicit id, else "c-" plus the first 10 hex of the canonical sha256."""

        return self.id or "c-" + hashlib.sha256(self.canonical()).hexdigest()[:10]

    def to_dict(self) -> dict[str, Any]:
        value: dict[str, Any] = {} if self.id is None else {"id": self.id}
        value.update({
            "seed": self.seed, "suite": self.suite, "network": self.network,
            "participants": [{"name": p.name, "provider": p.provider, "seed_id": p.seed_id}
                             for p in self.participants],
            "coordinator": self.coordinator, "resolver": self.resolver,
            "finalizer": self.finalizer, "extractor": self.extractor,
            "receivers": list(self.receivers),
            "judges": self.judges if isinstance(self.judges, str) else list(self.judges),
            "contribution_mode": self.contribution_mode,
            "inputs": [{"owner": i.owner, "type": i.type, "amount_sat": i.amount_sat,
                        "sighash": i.sighash} for i in self.inputs],
            "outputs": [_output_dict(o) for o in self.outputs],
        })
        if self.spend is not None:
            value["spend"] = {"provider": self.spend.provider,
                              "outputs": [_output_dict(o) for o in self.spend.outputs]}
        return value

    def canonical(self) -> bytes:
        """Sorted-key JSON of the spec without ``id``; defaults are always spelled out."""

        value = self.to_dict()
        value.pop("id", None)
        return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()

    def to_yaml(self) -> str:
        return yaml.safe_dump(self.to_dict(), sort_keys=False)

    @classmethod
    def from_yaml(cls, text_or_path: str | Path) -> "CaseSpec":
        text = text_or_path.read_text() if isinstance(text_or_path, Path) else text_or_path
        try:
            value = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ConfigurationError(f"case spec is not valid YAML: {exc}") from exc
        return cls.from_dict(value)

    @classmethod
    def from_dict(cls, value: Any) -> "CaseSpec":
        value = _fields("", value, {"seed", "participants", "coordinator", "finalizer",
                                    "extractor", "inputs", "outputs"}, _CASE_FIELDS)
        case_id = value.get("id")
        if case_id is not None:
            _name("id", case_id)
        seed = value["seed"]
        if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0:
            raise _fail("seed", "must be a non-negative integer")
        suite = value.get("suite", "bip375")
        if suite not in SUITES:
            raise _fail("suite", f"must be one of {', '.join(SUITES)}")
        network = value.get("network", "regtest")
        if network not in NETWORKS:
            raise _fail("network", f"must be one of {', '.join(NETWORKS)}")
        participants = _participants(value["participants"])
        names = tuple(p.name for p in participants)
        resolver = value.get("resolver", names[-1])
        if resolver != COORDINATOR and resolver not in names:
            raise _fail("resolver", "must name a participant or 'coordinator'")
        mode = value.get("contribution_mode", "per-input")
        if mode not in CONTRIBUTION_MODES:
            raise _fail("contribution_mode", f"must be one of {', '.join(CONTRIBUTION_MODES)}")
        if mode == "global" and len(participants) != 1:
            raise _fail("contribution_mode", "global requires exactly one participant")
        receivers = value.get("receivers", [])
        if not isinstance(receivers, list):
            raise _fail("receivers", "must be a list of provider ids")
        judges = value.get("judges", "all")
        if judges != "all":
            if not isinstance(judges, list):
                raise _fail("judges", "must be 'all' or a list of provider ids")
            judges = tuple(_name(f"judges[{n}]", item) for n, item in enumerate(judges))
        inputs = _inputs(value["inputs"], set(names))
        outputs = _outputs(value["outputs"])
        if sum(i.amount_sat for i in inputs) <= sum(o.amount_sat for o in outputs):
            raise _fail("outputs", "must leave a positive transaction fee")
        spend = _spend(value.get("spend"), outputs)
        return cls(
            id=case_id, seed=seed, suite=suite, network=network, participants=participants,
            coordinator=_name("coordinator", value["coordinator"]), resolver=resolver,
            finalizer=_name("finalizer", value["finalizer"]),
            extractor=_name("extractor", value["extractor"]),
            receivers=tuple(_name(f"receivers[{n}]", item) for n, item in enumerate(receivers)),
            judges=judges, contribution_mode=mode, inputs=inputs, outputs=outputs, spend=spend,
        )


def _output_dict(output: OutputSpec) -> dict[str, Any]:
    value: dict[str, Any] = {"type": output.type}
    if output.type == "silent-payment":
        value.update(recipient=output.recipient, label=output.label)
    value["amount_sat"] = output.amount_sat
    return value


def _participants(value: Any) -> tuple[Participant, ...]:
    if not isinstance(value, list) or not value:
        raise _fail("participants", "must be a non-empty list")
    result = []
    for n, item in enumerate(value):
        where = f"participants[{n}]"
        item = _fields(where, item, {"name", "provider", "seed_id"},
                       {"name", "provider", "seed_id"})
        if item["seed_id"] not in TEST_MNEMONICS:
            raise _fail(f"{where}.seed_id", "must name a published test seed")
        if item["name"] == COORDINATOR:
            raise _fail(f"{where}.name", "'coordinator' is reserved")
        result.append(Participant(_name(f"{where}.name", item["name"]),
                                  _name(f"{where}.provider", item["provider"]),
                                  item["seed_id"]))
    if len({p.name for p in result}) != len(result):
        raise _fail("participants", "names must be unique")
    return tuple(result)


def _inputs(value: Any, owners: set[str]) -> tuple[InputSpec, ...]:
    if not isinstance(value, list) or not value:
        raise _fail("inputs", "must be a non-empty list")
    result = []
    for n, item in enumerate(value):
        where = f"inputs[{n}]"
        item = _fields(where, item, {"owner", "type", "amount_sat"},
                       {"owner", "type", "amount_sat", "sighash"})
        if item["owner"] not in owners:
            raise _fail(f"{where}.owner", "must name a participant")
        if item["type"] not in INPUT_TYPES:
            raise _fail(f"{where}.type", f"must be one of {', '.join(INPUT_TYPES)}")
        sighash = item.get("sighash", "all")
        if sighash not in SIGHASHES or (item["type"] == "p2wpkh" and sighash != "all"):
            raise _fail(f"{where}.sighash", "must be all (p2wpkh) or all/default (p2tr-keypath)")
        result.append(InputSpec(item["owner"], item["type"],
                                _amount(f"{where}.amount_sat", item["amount_sat"]), sighash))
    return tuple(result)


def _spend(value: Any, outputs: tuple[OutputSpec, ...]) -> Spend | None:
    if value is None:
        return None
    value = _fields("spend", value, {"provider", "outputs"}, {"provider", "outputs"})
    provider = _name("spend.provider", value["provider"])
    spend_outputs = _outputs(value["outputs"], "spend.outputs")
    if any(item.type == "silent-payment" for item in spend_outputs):
        raise _fail("spend.outputs", "must be plain p2wpkh or p2tr outputs: a spend cannot create "
                                     "a silent payment output yet")
    scannable = [item.amount_sat for item in outputs
                 if item.type == "silent-payment" and recipient(item.recipient).scannable]
    if not scannable:
        raise _fail("spend", "needs a silent payment output to a scannable recipient")
    if sum(item.amount_sat for item in spend_outputs) >= min(scannable):
        raise _fail("spend.outputs", "must leave a positive fee below the smallest silent payment output")
    return Spend(provider, spend_outputs)


def _outputs(value: Any, where_list: str = "outputs") -> tuple[OutputSpec, ...]:
    if not isinstance(value, list) or not value:
        raise _fail(where_list, "must be a non-empty list")
    result = []
    for n, item in enumerate(value):
        where = f"{where_list}[{n}]"
        item = _fields(where, item, {"type", "amount_sat"},
                       {"type", "amount_sat", "recipient", "label"})
        amount = _amount(f"{where}.amount_sat", item["amount_sat"])
        kind = item["type"]
        if kind in PLAIN_OUTPUT_TYPES:
            for name in ("recipient", "label"):
                if item.get(name) is not None:
                    raise _fail(f"{where}.{name}", "only applies to a silent-payment output")
            result.append(OutputSpec(kind, amount))
            continue
        if kind != "silent-payment":
            raise _fail(f"{where}.type",
                        f"must be silent-payment or one of {', '.join(PLAIN_OUTPUT_TYPES)}")
        recipient_id = item.get("recipient")
        if recipient_id not in known_recipient_ids():
            raise _fail(f"{where}.recipient", f"must be one of {', '.join(known_recipient_ids())}")
        label = item.get("label")
        if label is not None:
            if not isinstance(label, int) or isinstance(label, bool) or not 0 <= label <= MAX_LABEL:
                raise _fail(f"{where}.label", f"must be null or an integer in [0, {MAX_LABEL}]")
            if not recipient(recipient_id).scannable:
                raise _fail(f"{where}.label", f"{recipient_id} has no scan key to label with")
        result.append(OutputSpec(kind, amount, recipient_id, label))
    return tuple(result)


_ADHOC_NAMES = ("alice", "bob", "carol", "dave")
_ADHOC_SEEDS = ("test-a", "test-b", "test-c", "jade-single")
_ADHOC_INPUT_SAT = 100_000
_ADHOC_FEE_SAT = 1_000


def _default_provider_for(registry: Any, role: Role, preferred: Sequence[str]) -> str | None:
    if registry is None:
        return preferred[0] if preferred else None
    for provider_id in preferred:
        entry = registry.providers.get(provider_id)
        if entry is not None and entry.installed and role in entry.manifest.roles:
            return provider_id
    installed = sorted(
        entry.manifest.id for entry in registry.installed()
        if role in entry.manifest.roles
    )
    return installed[0] if installed else (preferred[0] if preferred else None)


def build_adhoc_case_spec(
    *,
    coordinator: str,
    signers: Sequence[str],
    resolver: str | None = None,
    finalizer: str | None = None,
    extractor: str | None = None,
    receivers: Sequence[str] | None = None,
    spend: str | None = None,
    judges: str | Sequence[str] = "all",
    input_type: str = "p2wpkh",
    sighash: str = "all",
    mode: str = "per-input",
    seed: int = 0,
    registry: Any = None,
) -> CaseSpec:
    """Build a validated CaseSpec from ad-hoc role-chain flags."""

    signer_list = list(signers)
    if not signer_list:
        raise ConfigurationError("ad-hoc case requires at least one --signer")
    if len(signer_list) > len(_ADHOC_SEEDS):
        raise ConfigurationError(f"ad-hoc case supports at most {len(_ADHOC_SEEDS)} signers")
    participants = [
        {"name": _ADHOC_NAMES[i], "provider": provider_id, "seed_id": _ADHOC_SEEDS[i]}
        for i, provider_id in enumerate(signer_list)
    ]
    resolved_finalizer = finalizer or _default_provider_for(registry, Role.FINALIZE, (coordinator,))
    resolved_extractor = extractor or _default_provider_for(
        registry, Role.EXTRACT, (resolved_finalizer, coordinator) if resolved_finalizer else (coordinator,),
    )
    if receivers is not None:
        resolved_receivers = list(receivers)
    elif registry is not None:
        resolved_receivers = sorted(
            entry.manifest.id for entry in registry.installed()
            if Role.RECEIVE in entry.manifest.roles
        )
    else:
        resolved_receivers = []
    sp_amount = _ADHOC_INPUT_SAT * len(signer_list) - _ADHOC_FEE_SAT
    inputs = [
        {"owner": p["name"], "type": input_type, "amount_sat": _ADHOC_INPUT_SAT, "sighash": sighash}
        for p in participants
    ]
    outputs = [{"type": "silent-payment", "recipient": "rcpt-1", "amount_sat": sp_amount}]
    payload: dict[str, Any] = {
        "seed": seed,
        "suite": "bip376" if spend is not None else "bip375",
        "participants": participants,
        "coordinator": coordinator,
        "resolver": resolver if resolver is not None else participants[-1]["name"],
        "finalizer": resolved_finalizer,
        "extractor": resolved_extractor,
        "receivers": resolved_receivers,
        "judges": judges if isinstance(judges, str) else list(judges),
        "contribution_mode": mode,
        "inputs": inputs,
        "outputs": outputs,
    }
    if spend is not None:
        payload["spend"] = {
            "provider": spend,
            "outputs": [{"type": "p2wpkh", "amount_sat": sp_amount - _ADHOC_FEE_SAT}],
        }
    return CaseSpec.from_dict(payload)
