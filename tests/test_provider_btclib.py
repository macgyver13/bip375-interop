import base64

from sp_interop.core.psbt_maps import parse_psbt
from sp_interop.commitment import commitment
from sp_interop.recipients import recipient

from .shim_cases import btclib_send, prevouts_for, sp_output


def test_hello_reports_capabilities_and_implementation(start_provider):
    client = start_provider("btclib")
    capabilities = client.capabilities
    assert set(capabilities["roles"]) == {
        "create", "contribute", "resolve", "sign", "finalize", "extract", "judge", "receive"}
    assert capabilities["psbtVersions"] == [2]
    assert capabilities["scriptTypes"] == ["p2wpkh", "p2tr-keypath"]
    implementation = client.implementation
    assert implementation["name"] == "btclib-wallet"
    assert implementation["version"]
    assert len(implementation["sourceRevision"]) == 40
    assert implementation["artifactDigest"].startswith("sha256:")


def test_single_owner_send_end_to_end(start_provider):
    client = start_provider("btclib")
    steps = btclib_send(client, [sp_output("recipient-a", 99_000)])
    created = parse_psbt(base64.b64decode(steps["create"]))
    assert created.outputs[0].get(b"\x09") is not None
    # The commitment holds from creation through signing.
    assert commitment(base64.b64decode(steps["sp-sign"])) == commitment(created)
    resolved = parse_psbt(base64.b64decode(steps["sp-resolve"]))
    assert resolved.outputs[0].get(b"\x04").startswith(b"\x51\x20")
    assert bytes.fromhex(steps["tx"])

    for stage, psbt in (("final", steps["sp-sign"]), ("create", steps["create"])):
        result = client.call("judge", {"psbt": psbt, "stage": stage})
        assert result.ok and result.output["verdict"] == "accept", (stage, result.output)
    result = client.call("judge", {"tx": steps["tx"], "stage": "final-tx"})
    assert result.output["verdict"] == "n/a"


def test_commitment_mismatch_is_rejected(start_provider):
    client = start_provider("btclib")
    steps = btclib_send(client, [sp_output("recipient-a", 99_000)])
    for operation in ("sp-contribute", "sp-resolve", "sp-sign"):
        result = client.call(operation, {"psbt": steps["create"], "commitment": "00" * 32})
        assert result.status == "rejected"
        assert result.error["class"] == "commitment-mismatch"


def test_judge_rejects_a_tampered_output_script(start_provider):
    client = start_provider("btclib")
    steps = btclib_send(client, [sp_output("recipient-a", 99_000)])
    raw = base64.b64decode(steps["sp-resolve"])
    script = parse_psbt(raw).outputs[0].get(b"\x04")
    tampered = raw.replace(script, script[:-1] + bytes([script[-1] ^ 1]))
    result = client.call("judge", {"psbt": base64.b64encode(tampered).decode(), "stage": "resolve"})
    assert result.output["verdict"] == "reject"


def test_scan_finds_plain_and_labeled_outputs(start_provider):
    client = start_provider("btclib")
    steps = btclib_send(client, [sp_output("rcpt-1", 60_000), sp_output("rcpt-1", 39_000, label=3),
                                 sp_output("recipient-a", 500)])
    rcpt = recipient("rcpt-1")
    payload = {"tx": steps["tx"], "prevouts": prevouts_for(steps["tx"]), "recipients": [
        {"id": "rcpt-1", "scan_sk": rcpt.scan_sk.hex(), "spend_pk": rcpt.spend_pk.hex(),
         "labels": [3]}]}
    result = client.call("scan", payload)
    assert result.ok, result.error
    found = sorted(result.output["found"], key=lambda item: item["vout"])
    assert found == [{"recipient": "rcpt-1", "vout": 0, "amount_sat": 60_000},
                     {"recipient": "rcpt-1", "vout": 1, "amount_sat": 39_000, "label": 3}]


def test_coordinator_resolve_needs_no_seed(start_provider):
    signer = start_provider("btclib")
    steps = btclib_send(signer, [sp_output("recipient-a", 99_000)])
    shared = base64.b64decode(steps["sp-contribute"])
    assert parse_psbt(shared).outputs[0].get(b"\x04") is None
    # A fresh process that was never reset has no seed, yet resolves from the shares.
    coordinator = start_provider("btclib")
    result = coordinator.call("sp-resolve", {
        "psbt": steps["sp-contribute"], "commitment": commitment(shared), "as": "coordinator"})
    assert result.ok, result.error
    resolved = parse_psbt(base64.b64decode(result.output["psbt"]))
    assert resolved.outputs[0].get(b"\x04").startswith(b"\x51\x20")


P2TR_SINGLE = """
seed: 7
participants:
  - {name: taproot-a, provider: coldcard, seed_id: test-a}
coordinator: btclib
finalizer: spdk
extractor: spdk
inputs:
  - {owner: taproot-a, type: p2tr-keypath, amount_sat: 60000, sighash: default}
outputs:
  - {type: silent-payment, recipient: recipient-a, amount_sat: 59000}
"""


def test_create_keeps_taproot_key_origin(start_provider):
    from embit.silent_payments import SilentPaymentsPSBT

    from sp_interop.core.invariants import assert_created_inputs
    from sp_interop.case import CaseSpec
    from sp_interop.coordination import build_manifest
    from sp_interop.prevouts import OfflineBackend
    from sp_interop.wallets import input_key

    client = start_provider("btclib")
    spec = CaseSpec.from_yaml(P2TR_SINGLE)
    manifest = build_manifest(spec, OfflineBackend().fund(spec))
    result = client.call("sp-create", {"manifest": manifest})
    assert result.ok, result.error
    raw = base64.b64decode(result.output["psbt"])
    assert_created_inputs(manifest, raw)

    key = input_key("test-a", "p2tr-keypath", 0)
    origins = SilentPaymentsPSBT.parse(raw).inputs[0].taproot_bip32_derivations
    ((pubkey, (leaves, origin)),) = origins.items()
    assert pubkey.xonly() == key.pubkey[1:]
    assert leaves == []
    assert origin.fingerprint == key.fingerprint
    assert list(origin.derivation) == list(key.path)
