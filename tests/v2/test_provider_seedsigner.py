import base64

from bip375_interop.test_seeds import mnemonic_for
from sp_interop.commitment import commitment

from .shim_cases import single_owner_manifest, sp_output


def _created(start_provider):
    btclib = start_provider("btclib")
    result = btclib.call("sp-create", {"manifest": single_owner_manifest([sp_output("recipient-a", 99_000)])})
    assert result.ok, result.error
    return btclib, result.output["psbt"]


def test_hello_reports_the_sole_owner_features(start_provider):
    client = start_provider("seedsigner")
    assert set(client.capabilities["roles"]) == {"contribute", "resolve", "sign", "spend"}
    assert set(client.capabilities["features"]) == {"global-share", "sighash-default", "bip376"}
    assert client.implementation["name"] == "seedsigner"
    assert len(client.implementation["sourceRevision"]) == 40


def test_commitment_is_checked_before_signing(start_provider):
    _, psbt = _created(start_provider)
    client = start_provider("seedsigner")
    for operation in ("sp-contribute", "sp-resolve", "sp-sign", "sp-spend"):
        result = client.call(operation, {"psbt": psbt, "commitment": "00" * 32})
        assert result.status == "rejected"
        assert result.error["class"] == "commitment-mismatch"
    result = client.call("sp-resolve", {"psbt": psbt, "commitment": commitment(base64.b64decode(psbt))})
    assert result.error["class"] == "no-seed"


def test_a_coordinator_payload_is_refused(start_provider):
    _, psbt = _created(start_provider)
    client = start_provider("seedsigner")
    result = client.call("sp-resolve", {"psbt": psbt, "commitment": commitment(base64.b64decode(psbt)),
                                        "as": "coordinator"})
    assert result.status == "rejected"
    assert result.error["class"] == "unsupported-coordinator"


def test_reset_needs_a_mnemonic(start_provider):
    client = start_provider("seedsigner")
    result = client.call("reset", {"mnemonic": "", "network": "regtest"})
    assert result.status == "rejected"
    assert result.error["class"] == "invalid-request"


def test_single_owner_resolve_sign_in_process(start_provider):
    btclib, psbt = _created(start_provider)
    client = start_provider("seedsigner")
    assert client.call("reset", {"mnemonic": mnemonic_for("test-a"), "network": "regtest"}).ok
    result = client.call("sp-resolve", {"psbt": psbt, "commitment": commitment(base64.b64decode(psbt))})
    assert result.ok, result.error
    verdict = btclib.call("judge", {"psbt": result.output["psbt"], "stage": "final"})
    assert verdict.output["verdict"] == "accept", verdict.output
