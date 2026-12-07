import base64

from sp_interop.core.psbt_maps import parse_psbt
from sp_interop.case import CaseSpec
from sp_interop.coordination import build_manifest
from sp_interop.prevouts import OfflineBackend
from sp_interop.recipients import sp_info

ONE_INPUT = """
seed: 3
participants: [{name: coldcard-a, provider: coldcard, seed_id: test-a}]
coordinator: caravan
resolver: coldcard-a
finalizer: spdk
extractor: spdk
inputs: [{owner: coldcard-a, type: p2wpkh, amount_sat: 100000}]
outputs: [{type: silent-payment, recipient: rcpt-1, amount_sat: 99000}]
"""


def _manifest():
    spec = CaseSpec.from_yaml(ONE_INPUT)
    return build_manifest(spec, OfflineBackend().fund(spec))


def test_hello_reports_coordinator_and_judge_roles(start_provider):
    client = start_provider("caravan")
    assert set(client.capabilities["roles"]) == {"create", "resolve", "judge"}
    assert client.implementation["name"] == "caravan-psbt"


def test_sp_create_builds_the_silent_payment_output(start_provider):
    client = start_provider("caravan")
    result = client.call("sp-create", {"manifest": _manifest()})
    assert result.ok, result.error
    psbt = parse_psbt(base64.b64decode(result.output["psbt"]))
    assert len(psbt.inputs) == 1
    assert psbt.outputs[0].get(b"\x09") == sp_info("rcpt-1", None)


def test_sp_resolve_rejects_a_commitment_mismatch(start_provider):
    client = start_provider("caravan")
    created = client.call("sp-create", {"manifest": _manifest()})
    assert created.ok, created.error
    result = client.call("sp-resolve", {"psbt": created.output["psbt"], "commitment": "00" * 32,
                                        "as": "coordinator"})
    assert result.status == "rejected"
    assert result.error["class"] == "commitment-mismatch"
