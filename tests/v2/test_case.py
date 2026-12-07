import re

import pytest

from sp_interop.core.errors import ConfigurationError
from sp_interop.case import CaseSpec

PINNED_ID = "c-bc82b9bbe5"

SPEC = """
seed: 0x5f3a91c2
suite: bip375
network: regtest
participants:
  - {name: coldcard-a, provider: coldcard, seed_id: test-a}
coordinator: btclib
resolver: coldcard-a
finalizer: spdk
extractor: spdk
receivers: [spdk, btclib]
judges: all
contribution_mode: per-input
inputs:
  - {owner: coldcard-a, type: p2wpkh, amount_sat: 100000, sighash: all}
outputs:
  - {type: silent-payment, recipient: rcpt-1, label: null, amount_sat: 99000}
  - {type: p2wpkh, amount_sat: 500}
"""

MINIMAL = """
seed: 1597673922
participants: [{name: coldcard-a, provider: coldcard, seed_id: test-a}]
coordinator: btclib
finalizer: spdk
extractor: spdk
receivers: [spdk, btclib]
inputs: [{owner: coldcard-a, type: p2wpkh, amount_sat: 100000}]
outputs:
  - {type: silent-payment, recipient: rcpt-1, amount_sat: 99000}
  - {type: p2wpkh, amount_sat: 500}
"""


def test_parse_and_roundtrip():
    spec = CaseSpec.from_yaml(SPEC)
    assert spec.seed == 0x5F3A91C2
    assert spec.participants[0].provider == "coldcard"
    assert spec.outputs[0].recipient == "rcpt-1"
    assert CaseSpec.from_yaml(spec.to_yaml()) == spec


def test_default_id_is_stable_and_ignores_spelled_out_defaults():
    spec = CaseSpec.from_yaml(SPEC)
    assert spec.case_id.startswith("c-") and len(spec.case_id) == 12
    assert CaseSpec.from_yaml(MINIMAL).case_id == spec.case_id
    # Pinned so a change to the canonical form is a deliberate decision.
    assert spec.case_id == PINNED_ID


def test_explicit_id_is_not_part_of_the_canonical_form():
    spec = CaseSpec.from_yaml("id: pairwise-1\n" + SPEC)
    assert spec.case_id == "pairwise-1"
    assert spec.canonical() == CaseSpec.from_yaml(SPEC).canonical()
    assert b"pairwise-1" not in spec.canonical()


def test_any_change_changes_the_id():
    base = CaseSpec.from_yaml(SPEC).case_id
    assert CaseSpec.from_yaml(SPEC.replace("99000", "98000")).case_id != base
    assert CaseSpec.from_yaml(SPEC.replace("0x5f3a91c2", "0x5f3a91c3")).case_id != base


@pytest.mark.parametrize("old,new,field", [
    ("seed: 0x5f3a91c2", "seed: -1", "seed"),
    ("suite: bip375", "suite: bip999", "suite"),
    ("seed_id: test-a", "seed_id: my-real-wallet", "participants[0].seed_id"),
    ("resolver: coldcard-a", "resolver: nobody", "resolver"),
    ("owner: coldcard-a", "owner: nobody", "inputs[0].owner"),
    ("type: p2wpkh, amount_sat: 100000", "type: p2pkh, amount_sat: 100000", "inputs[0].type"),
    ("amount_sat: 100000, sighash: all", "amount_sat: 100000, sighash: default", "inputs[0].sighash"),
    ("recipient: rcpt-1", "recipient: rcpt-9", "outputs[0].recipient"),
    ("label: null", "label: -1", "outputs[0].label"),
    ("judges: all", "judges: some", "judges"),
    ("amount_sat: 99000", "amount_sat: 99500", "outputs"),
    ("extractor: spdk", "extractor: spdk\nbogus: 1", "bogus"),
    ("contribution_mode: per-input", "contribution_mode: sometimes", "contribution_mode"),
])
def test_validation_names_the_field(old, new, field):
    assert old in SPEC
    with pytest.raises(ConfigurationError, match=re.escape(f"case {field}:")):
        CaseSpec.from_yaml(SPEC.replace(old, new))


def test_label_needs_a_scannable_recipient():
    spec = CaseSpec.from_yaml(SPEC.replace("label: null", "label: 3"))
    assert spec.outputs[0].label == 3
    with pytest.raises(ConfigurationError, match="outputs\\[0\\].label"):
        CaseSpec.from_yaml(SPEC.replace("rcpt-1, label: null", "recipient-a, label: 3"))


def test_global_mode_needs_one_participant():
    two = SPEC.replace(
        "  - {name: coldcard-a, provider: coldcard, seed_id: test-a}",
        "  - {name: coldcard-a, provider: coldcard, seed_id: test-a}\n"
        "  - {name: jade-b, provider: jade, seed_id: test-b}",
    ).replace("per-input", "global")
    with pytest.raises(ConfigurationError, match="contribution_mode"):
        CaseSpec.from_yaml(two)


SPENT = SPEC + """spend:
  provider: coldcard
  outputs:
    - {type: p2wpkh, amount_sat: 98000}
"""


def test_spend_block_round_trips_and_is_part_of_the_id():
    spec = CaseSpec.from_yaml(SPENT)
    assert spec.spend.provider == "coldcard"
    assert spec.spend.outputs[0].type == "p2wpkh" and spec.spend.outputs[0].amount_sat == 98000
    assert CaseSpec.from_yaml(spec.to_yaml()) == spec
    assert spec.to_dict()["spend"]["provider"] == "coldcard"
    assert "spend" not in CaseSpec.from_yaml(SPEC).to_dict()
    assert spec.case_id != CaseSpec.from_yaml(SPEC).case_id


@pytest.mark.parametrize("old,new,field", [
    ("amount_sat: 98000}", "type: silent-payment, recipient: rcpt-1, amount_sat: 98000}",
     "spend.outputs"),
    ("amount_sat: 98000}", "amount_sat: 99000}", "spend.outputs"),
    ("  provider: coldcard\n  outputs:", "  provider: Coldcard\n  outputs:", "spend.provider"),
    ("  provider: coldcard\n  outputs:", "  provider: coldcard\n  bogus: 1\n  outputs:", "spend.bogus"),
    ("  outputs:\n    - {type: p2wpkh, amount_sat: 98000}\n", "", "spend.outputs"),
])
def test_spend_validation_names_the_field(old, new, field):
    assert old in SPENT
    with pytest.raises(ConfigurationError, match=re.escape(f"case {field}:")):
        CaseSpec.from_yaml(SPENT.replace(old, new))


def test_spend_needs_a_silent_payment_output_to_a_scannable_recipient():
    without = SPENT.replace("  - {type: silent-payment, recipient: rcpt-1, label: null, amount_sat: 99000}\n",
                            "  - {type: p2wpkh, amount_sat: 99000}\n")
    with pytest.raises(ConfigurationError, match="case spend: needs a silent payment output"):
        CaseSpec.from_yaml(without)
