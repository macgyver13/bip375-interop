"""Convert the old bip375 scenario catalog into pinned v2 case specs.

``python -m sp_interop.pinned scenarios/ cases/pinned/`` writes one case per
convertible scenario, named after the old scenario, and a SKIPPED.md listing the
rest with their reasons.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import yaml

from sp_interop.core.errors import ConfigurationError

from .case import CaseSpec

PINNED_SEED = 0x5F3A91C2
BACKEND_PROVIDERS = {"coldcard": "coldcard", "jade": "jade", "seedsigner": "seedsigner", "btclib": "btclib"}
INPUT_TYPES = {"p2wpkh": "p2wpkh", "p2tr": "p2tr-keypath"}
PLAIN_OUTPUT_TYPES = ("p2wpkh", "p2tr")
OVERRIDES = ("redundant_sign_round", "merge_policy", "verification")
DEFAULT_COORDINATOR = "btclib"
DEFAULT_EXTRACTOR = "spdk"
RECEIVERS = ("spdk", "btclib")
HEADER = "# Generated from scenarios/{name}.yaml by sp_interop.pinned. Do not edit by hand.\n"


@dataclass(frozen=True)
class Skip:
    reason: str


def convert(scenario_path: Path) -> CaseSpec | Skip:
    value = yaml.safe_load(scenario_path.read_text())
    suite_config = value.get("suite_config") or {}
    if value["suite"] in ("musig2-sp", "frost-sp"):
        return Skip(f"M6: the {value['suite']} suite is not on the v2 role engine yet")
    inputs = value.get("inputs") or []
    if any(item["type"] == "sp-spend" for item in inputs):
        return Skip("M4: BIP-376 spend (sp-spend input); spendability is not a v2 hop yet")
    overrides = [key for key in OVERRIDES if key in value or key in suite_config]
    if overrides:
        return Skip(f"uses {', '.join(overrides)}, which has no v2 equivalent yet")
    for signer in value["signers"]:
        if signer["backend"] not in BACKEND_PROVIDERS:
            return Skip(f"no v2 provider for backend {signer['backend']}")
    for item in inputs:
        if item["type"] not in INPUT_TYPES:
            return Skip(f"no v2 input type for {item['type']}")
    for item in value["outputs"]:
        if item["type"] not in ("silent-payment", *PLAIN_OUTPUT_TYPES):
            return Skip(f"no v2 output type for {item['type']}")

    names = [signer["name"] for signer in value["signers"]]
    extractor = value.get("extractor") or DEFAULT_EXTRACTOR
    spec: dict[str, Any] = {
        "id": value["name"],
        "seed": PINNED_SEED,
        "suite": "bip375",
        "network": value["network"],
        "participants": [{"name": signer["name"], "provider": BACKEND_PROVIDERS[signer["backend"]],
                          "seed_id": signer["seed_id"]} for signer in value["signers"]],
        "coordinator": value.get("coordinator") or DEFAULT_COORDINATOR,
        "resolver": names[-1],
        "finalizer": extractor,
        "extractor": extractor,
        "receivers": list(RECEIVERS),
        "judges": "all",
        "contribution_mode": suite_config.get("contribution_mode", "per-input"),
        "inputs": [_input(item) for item in inputs],
        "outputs": [_output(item) for item in value["outputs"]],
    }
    try:
        return CaseSpec.from_dict(spec)
    except ConfigurationError as exc:
        return Skip(f"v2 spec rejected: {exc}")


def _input(item: Mapping[str, Any]) -> dict[str, Any]:
    return {"owner": item["owner"], "type": INPUT_TYPES[item["type"]],
            "amount_sat": item["amount_sat"], "sighash": item.get("sighash", "all")}


def _output(item: Mapping[str, Any]) -> dict[str, Any]:
    if item["type"] == "silent-payment":
        return {"type": "silent-payment", "recipient": item["recipient_id"],
                "label": item.get("label"), "amount_sat": item["amount_sat"]}
    return {"type": item["type"], "amount_sat": item["amount_sat"]}


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python -m sp_interop.pinned SCENARIOS_DIR OUT_DIR", file=sys.stderr)
        return 2
    scenarios, out = Path(argv[0]), Path(argv[1])
    out.mkdir(parents=True, exist_ok=True)
    skipped = []
    for path in sorted(scenarios.glob("*.yaml")):
        result = convert(path)
        if isinstance(result, Skip):
            skipped.append((path.stem, result.reason))
            continue
        (out / f"{result.case_id}.yaml").write_text(HEADER.format(name=path.stem) + result.to_yaml())
        print(f"wrote {out / (result.case_id + '.yaml')}")
    lines = ["# Skipped scenarios", "", "| Old scenario | Reason |", "|---|---|"]
    lines += [f"| {name} | {reason} |" for name, reason in skipped]
    (out / "SKIPPED.md").write_text("\n".join(lines) + "\n")
    print(f"skipped {len(skipped)} scenarios, see {out / 'SKIPPED.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
