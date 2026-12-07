import base64

import pytest

from sp_interop.core.test_seeds import mnemonic_for
from sp_interop.commitment import commitment
from sp_interop.recipients import recipient

from .shim_cases import btclib_send, prevouts_for, single_owner_manifest, sp_output


def test_hello_reports_capabilities_and_implementation(start_provider):
    client = start_provider("spdk")
    assert set(client.capabilities["roles"]) == {
        "create", "resolve", "finalize", "extract", "judge", "receive"}
    assert client.implementation["name"] == "spdk"
    assert len(client.implementation["sourceRevision"]) == 40
    assert client.implementation["artifactDigest"].startswith("sha256:")


def test_spdk_coordinates_a_btclib_signed_send(start_provider):
    spdk, btclib = start_provider("spdk"), start_provider("btclib")
    assert btclib.call("reset", {"mnemonic": mnemonic_for("test-a"), "network": "regtest"}).ok
    result = spdk.call("sp-create", {"manifest": single_owner_manifest([sp_output("recipient-a", 99_000)])})
    assert result.ok, result.error
    psbt = result.output["psbt"]
    expected = commitment(base64.b64decode(psbt))
    assert spdk.call("judge", {"psbt": psbt, "stage": "create"}).output["verdict"] == "n/a"

    psbt = btclib.call("sp-contribute", {"psbt": psbt, "commitment": expected}).output["psbt"]
    result = spdk.call("sp-resolve", {"psbt": psbt, "commitment": expected})
    assert result.ok, result.error
    result = btclib.call("sp-sign", {"psbt": result.output["psbt"], "commitment": expected})
    assert result.ok, result.error
    signed = result.output["psbt"]

    assert spdk.call("judge", {"psbt": signed, "stage": "final"}).output["verdict"] == "accept"
    finalized = spdk.call("finalize", {"psbt": signed})
    assert finalized.ok, finalized.error
    extracted = spdk.call("extract", {"psbt": finalized.output["psbt"]})
    assert extracted.ok, extracted.error
    assert btclib.call("extract", {"psbt": signed}).output["tx"] == extracted.output["tx"]


def test_commitment_mismatch_is_rejected(start_provider):
    spdk = start_provider("spdk")
    psbt = spdk.call("sp-create", {"manifest": single_owner_manifest([sp_output("recipient-a", 99_000)])})
    result = spdk.call("sp-resolve", {"psbt": psbt.output["psbt"], "commitment": "00" * 32})
    assert result.status == "rejected"
    assert result.error["class"] == "commitment-mismatch"


def test_scan_finds_plain_and_labeled_outputs(start_provider):
    spdk, btclib = start_provider("spdk"), start_provider("btclib")
    steps = btclib_send(btclib, [sp_output("rcpt-1", 60_000), sp_output("rcpt-1", 39_000, label=3)])
    rcpt = recipient("rcpt-1")
    payload = {"tx": steps["tx"], "prevouts": prevouts_for(steps["tx"]), "recipients": [
        {"id": "rcpt-1", "scan_sk": rcpt.scan_sk.hex(), "spend_pk": rcpt.spend_pk.hex(),
         "labels": [3]}]}
    result = spdk.call("scan", payload)
    if not result.ok and "no scan subcommand" in result.error["message"]:
        pytest.skip("spdk-cli scan is not built")
    assert result.ok, result.error
    found = sorted(result.output["found"], key=lambda item: item["vout"])
    assert found == [{"recipient": "rcpt-1", "vout": 0, "amount_sat": 60_000},
                     {"recipient": "rcpt-1", "vout": 1, "amount_sat": 39_000, "label": 3}]


def test_identity_reads_git_and_local_revisions_from_the_lockfile(tmp_path):
    from sp_interop.providers.spdk import built_revisions

    lock = tmp_path / "Cargo.lock"
    lock.write_text('''[[package]]
name = "psbt"
version = "0.1.0"
source = "git+https://github.com/macgyver13/spdk.git?rev=7df4615a#7df4615a63d87b1f6fab43390c92d2cbbad1a31a"

[[package]]
name = "psbt-v2"
version = "0.3.0"
''')
    assert built_revisions(lock) == {"spdk": "7df4615a63d87b1f6fab43390c92d2cbbad1a31a", "rust-psbt": "local"}
