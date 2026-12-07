import base64

import pytest

from sp_interop.core.test_seeds import mnemonic_for
from sp_interop.commitment import commitment

from .shim_cases import single_owner_manifest, sp_output


def _created(start_provider):
    btclib = start_provider("btclib")
    result = btclib.call("sp-create", {"manifest": single_owner_manifest([sp_output("recipient-a", 99_000)])})
    assert result.ok, result.error
    return btclib, result.output["psbt"]


def test_unbuilt_qemu_image_keeps_jade_uninstalled(registry):
    entry = registry.get("jade")
    assert "build/qemu_efuse.bin" in entry.manifest.requires
    build = registry.config.checkouts["jade"].path
    missing = [name for name in entry.manifest.requires if not (build / name).exists()]
    if not missing:
        pytest.skip("the Jade QEMU images are built in this checkout")
    assert not entry.installed
    assert entry.reason == f"not built: {build / missing[0]} is missing"


def test_hello_reports_the_jade_capabilities(start_provider):
    client = start_provider("jade")
    assert set(client.capabilities["roles"]) == {"contribute", "resolve", "sign", "spend"}
    assert client.implementation["name"] == "jade"
    assert len(client.implementation["sourceRevision"]) == 40


@pytest.mark.device
def test_commitment_is_checked_before_the_device(start_provider):
    _, psbt = _created(start_provider)
    client = start_provider("jade")
    for operation in ("sp-contribute", "sp-resolve", "sp-sign", "sp-spend"):
        result = client.call(operation, {"psbt": psbt, "commitment": "00" * 32})
        assert result.status == "rejected"
        assert result.error["class"] == "commitment-mismatch"
    result = client.call("sp-resolve", {"psbt": psbt, "commitment": commitment(base64.b64decode(psbt))})
    assert result.error["class"] == "no-seed"


@pytest.mark.device
def test_a_coordinator_payload_is_refused(start_provider):
    _, psbt = _created(start_provider)
    client = start_provider("jade")
    result = client.call("sp-resolve", {"psbt": psbt, "commitment": commitment(base64.b64decode(psbt)),
                                        "as": "coordinator"})
    assert result.status == "rejected"
    assert result.error["class"] == "unsupported-coordinator"


@pytest.mark.device
def test_reset_refuses_an_unpublished_mnemonic(start_provider):
    client = start_provider("jade")
    result = client.call("reset", {"mnemonic": "not a test seed", "network": "regtest"})
    assert result.status == "rejected"
    assert result.error["class"] == "unknown-seed"


@pytest.mark.device
def test_single_owner_resolve_sign_on_the_device(start_provider):
    btclib, psbt = _created(start_provider)
    client = start_provider("jade")
    assert client.call("reset", {"mnemonic": mnemonic_for("test-a"), "network": "regtest"}).ok
    result = client.call("sp-resolve", {"psbt": psbt, "commitment": commitment(base64.b64decode(psbt))},
                         timeout=300)
    assert result.ok, result.error
    verdict = btclib.call("judge", {"psbt": result.output["psbt"], "stage": "final"})
    assert verdict.output["verdict"] == "accept", verdict.output
