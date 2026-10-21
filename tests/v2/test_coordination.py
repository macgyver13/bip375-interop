from bip375_interop.coordinator import prepare_manifest
from sp_interop import legacy
from sp_interop.case import CaseSpec
from sp_interop.coordination import build_manifest
from sp_interop.prevouts import OfflineBackend
from sp_interop.recipients import labeled_spend_pk, recipient
from sp_interop.wallets import input_key

LEGACY = """
seed: 7
participants:
  - {name: coldcard-a, provider: coldcard, seed_id: test-a}
  - {name: jade-b, provider: jade, seed_id: test-b}
coordinator: btclib
finalizer: spdk
extractor: spdk
inputs:
  - {owner: coldcard-a, type: p2wpkh, amount_sat: 60000}
  - {owner: jade-b, type: p2wpkh, amount_sat: 50000}
outputs:
  - {type: silent-payment, recipient: recipient-a, amount_sat: 99000}
  - {type: p2wpkh, amount_sat: 500}
"""

V2 = """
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
  - {type: silent-payment, recipient: rcpt-1, label: 3, amount_sat: 99000}
  - {type: p2tr, amount_sat: 500}
"""

PREVOUT_FIELDS = ("txid", "vout", "prev_tx_hex")


def _without_prevouts(manifest):
    inputs = [{k: v for k, v in item.items() if k not in PREVOUT_FIELDS}
              for item in manifest["inputs"]]
    return {**manifest, "inputs": inputs}


def test_manifest_matches_prepare_manifest_except_prevouts():
    spec = CaseSpec.from_yaml(LEGACY)
    prevouts = OfflineBackend().fund(spec)
    _, expected = prepare_manifest(legacy.scenario(spec))
    actual = build_manifest(spec, prevouts)
    assert _without_prevouts(actual) == _without_prevouts(expected)
    assert actual.keys() == expected.keys()
    for item, prevout in zip(actual["inputs"], prevouts):
        assert item["txid"] == prevout.txid
        assert item["vout"] == prevout.vout
        assert item["prev_tx_hex"] == prevout.parent_tx.hex()


def test_v2_manifest_uses_labeled_spend_key_and_taproot_fields():
    spec = CaseSpec.from_yaml(V2)
    manifest = build_manifest(spec, OfflineBackend().fund(spec))
    sp_output, plain_output = manifest["recipients"]
    assert sp_output["scan_pubkey_hex"] == recipient("rcpt-1").scan_pk.hex()
    assert sp_output["spend_pubkey_hex"] == labeled_spend_pk("rcpt-1", 3).hex()
    assert sp_output["spend_pubkey_hex"] != recipient("rcpt-1").spend_pk.hex()
    assert "script_pubkey_hex" in plain_output

    taproot = manifest["inputs"][1]
    key = input_key("test-b", "p2tr-keypath", 1)
    assert taproot["bip32_derivations"] == []
    assert taproot["taproot_internal_key_hex"] == key.pubkey[1:].hex()
    assert taproot["taproot_bip32_derivations"][0]["pubkey_hex"] == key.pubkey.hex()
    assert taproot["sighash_type"] == 0
