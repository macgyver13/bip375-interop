import pytest

from sp_interop.core.errors import ConfigurationError
from sp_interop.core.invariants import recipient_keys
from sp_interop.recipients import known_recipient_ids, labeled_spend_pk, recipient, sp_info


def test_rcpt_1_keys_are_pinned():
    item = recipient("rcpt-1")
    assert item.scannable
    assert item.scan_pk.hex() == "0357ab766d6d23064ccd4cf55f4866731e2e2bcc0e01976ed51674b77c45edbde6"
    assert item.spend_pk.hex() == "03c3d2e95722a8d9691614089614c7c5587b61fb2036273f64ec254f4785a5fba2"


def test_rcpt_2_keys_are_pinned():
    item = recipient("rcpt-2")
    assert item.scan_pk.hex() == "0272996cd737f44ffc4aa999ed60659717600adf59af14147ae116561bcd1e634e"
    assert item.spend_pk.hex() == "03cc9d2ffba4f235332f9daccd32685c2fd7af49983db795d1899d32c9ec1b6dd1"


def test_scan_key_matches_its_pubkey():
    from embit import ec

    item = recipient("rcpt-1")
    assert ec.PrivateKey(item.scan_sk).get_public_key().sec() == item.scan_pk


def test_label_tweak():
    from embit import ec
    from embit.hashes import tagged_hash
    from embit.util import secp256k1

    # B_m = B_spend + hash_BIP0352/Label(b_scan || ser32(m)) * G
    item = recipient("rcpt-1")
    tweak = tagged_hash("BIP0352/Label", item.scan_sk + (7).to_bytes(4, "big"))
    tweak_point = ec.PrivateKey(tweak).get_public_key()
    combined = secp256k1.ec_pubkey_combine(
        secp256k1.ec_pubkey_parse(item.spend_pk), secp256k1.ec_pubkey_parse(tweak_point.sec()),
    )
    assert labeled_spend_pk("rcpt-1", 7) == secp256k1.ec_pubkey_serialize(combined)
    assert sp_info("rcpt-1", 7) == item.scan_pk + labeled_spend_pk("rcpt-1", 7)
    assert sp_info("rcpt-1") == item.scan_pk + item.spend_pk


def test_legacy_recipients_are_pubkey_only():
    assert set(known_recipient_ids()) == {"rcpt-1", "rcpt-2", "recipient-a", "recipient-b"}
    item = recipient("recipient-a")
    assert not item.scannable
    assert (item.scan_pk, item.spend_pk) == recipient_keys("recipient-a")
    with pytest.raises(ConfigurationError):
        sp_info("recipient-a", 1)
    with pytest.raises(ConfigurationError):
        recipient("rcpt-9")
