from sp_interop import legacy
from sp_interop.case import CaseSpec
from sp_interop.coordination import build_manifest
from sp_interop.core.suites import Round, scenario_rounds
from sp_interop.prevouts import OfflineBackend
from sp_interop.wallets import input_key, input_script

TWO_SIGNERS = """
seed: 7
participants:
  - {name: coldcard-a, provider: coldcard, seed_id: test-a}
  - {name: jade-b, provider: jade, seed_id: test-b}
coordinator: btclib
finalizer: spdk
extractor: spdk
inputs:
  - {owner: coldcard-a, type: p2wpkh, amount_sat: 60000}
  - {owner: jade-b, type: p2tr-keypath, amount_sat: 50000, sighash: default}
outputs:
  - {type: silent-payment, recipient: recipient-a, amount_sat: 100000}
  - {type: p2tr, amount_sat: 500}
"""


def test_input_scripts_match_manifest_and_derivation_paths():
    spec = CaseSpec.from_yaml(TWO_SIGNERS)
    manifest = build_manifest(spec, OfflineBackend().fund(spec))
    assert [item["script_pubkey_hex"] for item in manifest["inputs"]] == [
        input_script("test-a", "p2wpkh", 0).hex(),
        input_script("test-b", "p2tr-keypath", 1).hex(),
    ]
    origin = manifest["inputs"][0]["bip32_derivations"][0]
    key = input_key("test-a", "p2wpkh", 0)
    assert origin["pubkey_hex"] == key.pubkey.hex()
    assert origin["master_fingerprint_hex"] == key.fingerprint.hex()
    assert origin["path"] == list(key.path)
    assert key.path == (84 | 0x80000000, 1 | 0x80000000, 0 | 0x80000000, 0, 0)
    taproot_key = input_key("test-b", "p2tr-keypath", 1)
    assert taproot_key.path == (86 | 0x80000000, 1 | 0x80000000, 0 | 0x80000000, 0, 1)


def test_two_participant_per_input_rounds():
    scenario = legacy.scenario(CaseSpec.from_yaml(TWO_SIGNERS))
    assert scenario.name == CaseSpec.from_yaml(TWO_SIGNERS).case_id
    assert scenario.inputs[1]["type"] == "p2tr"
    assert scenario.outputs[0]["recipient_id"] == "recipient-a"
    assert scenario_rounds(scenario) == (
        Round("contribute", ("coldcard-a",)),
        Round("resolve-sign", ("jade-b",)),
        Round("sign", ("coldcard-a",)),
    )


def test_single_participant_global_round():
    text = TWO_SIGNERS.replace("  - {name: jade-b, provider: jade, seed_id: test-b}\n", "")
    text = text.replace("owner: jade-b", "owner: coldcard-a") + "contribution_mode: global\n"
    scenario = legacy.scenario(CaseSpec.from_yaml(text))
    assert scenario_rounds(scenario) == (Round("resolve-sign", ("coldcard-a",)),)
