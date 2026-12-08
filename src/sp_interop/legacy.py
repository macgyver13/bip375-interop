"""CaseSpec as a ``Scenario`` so the round planner (``suites``) and invariant checks can run it."""

from __future__ import annotations

from sp_interop.core.models import Scenario, SignerSpec

from .case import CaseSpec

# The Scenario model names a BIP-86 key path input plain "p2tr".
_INPUT_TYPES = {"p2wpkh": "p2wpkh", "p2tr-keypath": "p2tr"}


def scenario(spec: CaseSpec) -> Scenario:
    """Build the Scenario directly: ``Scenario.from_dict`` would restrict the
    coordinator and extractor to fixed sets.

    ``suites.scenario_rounds`` always gives resolve-sign to the last
    participant, so a ``resolver`` naming another participant (or the
    coordinator) is not reflected in the rounds; the hop engine handles it with ``resolver_last``.
    TODO: ``verification`` only knows the pubkey-only recipients, so its
    intent checks and ``coordinator.prepare_manifest`` reject ``rcpt-1`` /
    ``rcpt-2`` outputs and labels.
    """

    return Scenario(
        name=spec.case_id,
        # BIP-376 spends run under the bip375 suite too.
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
