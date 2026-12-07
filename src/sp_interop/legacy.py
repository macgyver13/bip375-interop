"""CaseSpec as an old ``Scenario`` so the old round planner and checks run unchanged."""

from __future__ import annotations

from sp_interop.core.models import Scenario, SignerSpec

from .case import CaseSpec

# The old package names a BIP-86 key path input plain "p2tr".
_INPUT_TYPES = {"p2wpkh": "p2wpkh", "p2tr-keypath": "p2tr"}


def scenario(spec: CaseSpec) -> Scenario:
    """Build the Scenario directly: ``Scenario.from_dict`` would restrict the
    coordinator and extractor to the old harness's fixed sets.

    TODO: ``suites.scenario_rounds`` always gives resolve-sign to the last
    participant, so a ``resolver`` naming another participant (or the
    coordinator) is not reflected in the rounds; the hop engine (M1) must handle it.
    TODO: old ``verification`` only knows the pubkey-only recipients, so its
    intent checks and ``coordinator.prepare_manifest`` reject ``rcpt-1`` /
    ``rcpt-2`` outputs and labels; M1 needs a v2 recipient lookup for those.
    """

    return Scenario(
        name=spec.case_id,
        # BIP-376 spends ran under the old bip375 suite too.
        suite="bip375",
        network=spec.network,
        signers=tuple(SignerSpec(p.name, p.provider, p.seed_id) for p in spec.participants),
        suite_config={"contribution_mode": spec.contribution_mode},
        inputs=tuple(
            {"owner": i.owner, "type": _INPUT_TYPES[i.type], "amount_sat": i.amount_sat,
             "sighash": i.sighash}
            for i in spec.inputs
        ),
        outputs=tuple(
            {"type": o.type, "amount_sat": o.amount_sat}
            | ({"recipient_id": o.recipient} if o.recipient is not None else {})
            for o in spec.outputs
        ),
        coordinator=spec.coordinator,
        extractor=spec.extractor,
    )
