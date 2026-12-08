from sp_interop.case import CaseSpec
from sp_interop.coordination import build_manifest
from sp_interop.prevouts import OfflineBackend
from sp_interop.recipients import labeled_spend_pk, recipient
from sp_interop.wallets import input_key, input_script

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


def test_manifest_carries_prevouts_and_input_origins():
    spec = CaseSpec.from_yaml(LEGACY)
    prevouts = OfflineBackend().fund(spec)
    actual = build_manifest(spec, prevouts)
    assert set(actual.keys()) == {
        "network",
        "scan_sk_hex",
        "spend_pubkey_hex",
        "inputs",
        "recipients",
        "fee_rate_sat_per_vb",
    }
    assert actual["network"] == "regtest"
    for index, (item, prevout) in enumerate(zip(actual["inputs"], prevouts)):
        seed_id = spec.participants[index].seed_id
        key = input_key(seed_id, "p2wpkh", index)
        assert item["txid"] == prevout.txid
        assert item["vout"] == prevout.vout
        assert item["prev_tx_hex"] == prevout.parent_tx.hex()
        assert item["script_pubkey_hex"] == input_script(seed_id, "p2wpkh", index).hex()
        assert item["sighash_type"] == 1
        assert item["bip32_derivations"] == [{
            "pubkey_hex": key.pubkey.hex(),
            "master_fingerprint_hex": key.fingerprint.hex(),
            "path": list(key.path),
        }]
    sp_output, plain_output = actual["recipients"]
    assert sp_output["scan_pubkey_hex"] == recipient("recipient-a").scan_pk.hex()
    assert sp_output["spend_pubkey_hex"] == recipient("recipient-a").spend_pk.hex()
    assert plain_output["amount_sat"] == 500
    assert "script_pubkey_hex" in plain_output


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
