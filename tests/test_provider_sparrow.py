import base64

from sp_interop.core.psbt_maps import parse_psbt
from sp_interop.case import CaseSpec
from sp_interop.coordination import build_manifest
from sp_interop.prevouts import OfflineBackend
from sp_interop.recipients import sp_info

ONE_INPUT = """
seed: 3
participants: [{name: coldcard-a, provider: coldcard, seed_id: test-a}]
coordinator: sparrow
resolver: coldcard-a
finalizer: spdk
extractor: spdk
inputs: [{owner: coldcard-a, type: p2wpkh, amount_sat: 100000}]
outputs: [{type: silent-payment, recipient: rcpt-1, amount_sat: 99000}]
"""


def _manifest():
    spec = CaseSpec.from_yaml(ONE_INPUT)
    return build_manifest(spec, OfflineBackend().fund(spec))


def test_hello_reports_honest_drongo_roles(start_provider):
    client = start_provider("sparrow")
    assert set(client.capabilities["roles"]) == {"create", "judge"}
    assert client.implementation["name"] == "sparrow"


def test_sp_create_builds_the_silent_payment_output(start_provider):
    client = start_provider("sparrow")
    result = client.call("sp-create", {"manifest": _manifest()})
    assert result.ok, result.error
    psbt = parse_psbt(base64.b64decode(result.output["psbt"]))
    assert len(psbt.inputs) == 1
    assert psbt.outputs[0].get(b"\x09") == sp_info("rcpt-1", None)


def test_judge_delegates_to_drongo(start_provider):
    client = start_provider("sparrow")
    created = client.call("sp-create", {"manifest": _manifest()})
    assert created.ok, created.error

    # Drongo validates an unfinalized PSBT's silent payment fields only against a wallet's keys.
    verdict = client.call("judge", {"psbt": created.output["psbt"], "stage": "create"})
    assert verdict.ok, verdict.error
    assert verdict.output["verdict"] == "n/a"
    assert "drongo:" in verdict.output["reason"]

    bad = client.call("judge", {"psbt": base64.b64encode(b"not-a-psbt").decode(), "stage": "sign"})
    assert bad.ok, bad.error
    assert bad.output["verdict"] == "reject"
    assert "drongo:" in bad.output["reason"]

    tx_only = client.call("judge", {"tx": "00", "stage": "final-tx"})
    assert tx_only.ok, tx_only.error
    assert tx_only.output["verdict"] == "n/a"
