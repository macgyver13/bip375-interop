"""The psbt-lab bridge shim, driven through ProviderClient against a fake psbt-lab adapter."""

import base64
import json
import sys
from pathlib import Path

import pytest

from sp_interop.contract import ProviderClient

REPO = Path(__file__).resolve().parents[2]
FAKE_ADAPTER = Path(__file__).with_name("fake_psbtlab_adapter.py")
FAKE_IDENTITY = {"name": "fake-wallet", "version": "1.0.0", "sourceRevision": "fake-wallet-test",
                 "artifactDigest": "sha256:" + "0" * 64}


def compact(value: int) -> bytes:
    assert value < 0xFD
    return bytes([value])


def psbt_map(entries) -> bytes:
    return b"".join(compact(len(k)) + k + compact(len(v)) + v for k, v in entries) + b"\x00"


def psbt(*, globals_extra=(), unresolved=False) -> bytes:
    """A one-input, one-output PSBTv2; the output is silent-payment-only when unresolved."""

    globals_map = [(b"\xfb", (2).to_bytes(4, "little")), (b"\x02", (2).to_bytes(4, "little")),
                   (b"\x04", compact(1)), (b"\x05", compact(1)), *globals_extra]
    input_map = [(b"\x0e", b"\x11" * 32), (b"\x0f", (3).to_bytes(4, "little"))]
    if unresolved:
        output_info = (b"\x09", b"\x02" + b"\x22" * 32 + b"\x03" + b"\x33" * 32)
    else:
        output_info = (b"\x04", bytes.fromhex("225120") + b"\x22" * 32)
    output_map = [(b"\x03", (50_000).to_bytes(8, "little")), output_info]
    return b"psbt\xff" + psbt_map(globals_map) + psbt_map(input_map) + psbt_map(output_map)


def encoded(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def make_client(tmp_path, adapter_id, adapter_entry=None, name="adapters.json"):
    """A ProviderClient running the shim against one psbt-lab manifest holding ``adapter_entry``."""

    manifest = tmp_path / name
    adapters = [] if adapter_entry is None else [adapter_entry]
    manifest.write_text(json.dumps({"schema": "psbt-lab.adapters/0.1", "adapters": adapters}))
    return ProviderClient(
        [sys.executable, "-m", "sp_interop.providers.psbtlab"], REPO,
        {"PYTHONPATH": str(REPO / "src"), "SP_PSBTLAB_MANIFEST": str(manifest),
         "SP_PSBTLAB_ADAPTER": adapter_id},
        stderr_log=tmp_path / f"{adapter_id}.stderr.log",
    )


def fake_entry(adapter_id="fake-wallet", mode="", expected=None):
    return {"id": adapter_id, "command": sys.executable, "args": [str(FAKE_ADAPTER)],
            "timeoutMs": 10000, "env": {"FAKE_PSBTLAB_MODE": mode},
            "expected": expected or FAKE_IDENTITY}


@pytest.fixture
def bridge(tmp_path):
    """Start the shim for one fake adapter; each call gets its own psbt-lab manifest."""

    clients = []

    def start(adapter_id="fake-wallet", mode=""):
        client = make_client(tmp_path, adapter_id, fake_entry(adapter_id, mode),
                             name=f"{adapter_id}-{mode or 'plain'}.json")
        clients.append(client)
        result = client.start()
        assert result.ok, result.error
        return client

    yield start
    for client in clients:
        client.stop()


def test_hello_exposes_only_judge_and_the_adapter_identity(bridge):
    client = bridge()
    assert client.capabilities["operations"] == ["hello", "judge"]
    assert client.capabilities["roles"] == ["judge"]
    assert client.implementation["name"] == "fake-wallet"
    assert client.implementation["artifactDigest"] == FAKE_IDENTITY["artifactDigest"]


def test_hello_refuses_an_adapter_that_differs_from_its_manifest(tmp_path):
    entry = fake_entry(expected={**FAKE_IDENTITY, "name": "other-wallet"})
    result = make_client(tmp_path, "fake-wallet", entry).start()
    assert not result.ok
    assert result.error["class"] == "AdapterCrash"
    assert "manifest expects 'other-wallet'" in result.error["message"]


def test_hello_reports_an_adapter_missing_from_its_manifest(tmp_path):
    result = make_client(tmp_path, "missing").start()
    assert not result.ok
    assert result.error["class"] == "AdapterCrash"
    assert "does not declare adapter 'missing'" in result.error["message"]


def test_a_clean_parse_and_roundtrip_is_not_a_bip375_verdict(bridge):
    client = bridge()
    result = client.call("judge", {"stage": "contribute", "psbt": encoded(psbt())})
    assert result.ok, result.error
    assert result.output == {"verdict": "n/a",
                             "reason": "parses and roundtrips; no BIP-375 semantic check"}


def test_added_fields_are_not_a_reject_and_are_named(bridge):
    client = bridge(mode="add-empty-script")
    result = client.call("judge", {"stage": "resolve", "psbt": encoded(psbt(unresolved=True))})
    assert result.ok, result.error
    assert result.output["verdict"] == "n/a"
    assert "output 0 script added" in result.output["reason"]
    assert "no BIP-375 semantic check" in result.output["reason"]


def test_libwally_refusing_unresolved_outputs_carries_the_known_label(bridge):
    client = bridge(adapter_id="libwally", mode="reject-unresolved")
    result = client.call("judge", {"stage": "resolve", "psbt": encoded(psbt(unresolved=True))})
    assert result.ok, result.error
    assert result.output["verdict"] == "reject"
    assert result.output["reason"].endswith("(known behaviour libwally-rejects-unresolved)")


def test_native_parse_rejection_carries_the_adapter_class_and_message(bridge):
    client = bridge()
    result = client.call("judge", {"stage": "create", "psbt": encoded(b"not a psbt")})
    assert result.ok, result.error
    assert result.output["verdict"] == "reject"
    assert result.output["reason"] == (
        "fake-wallet: native-parse rejected with psbt.native_parse_failed: "
        "fake parser rejected the bytes")


def test_roundtrip_drop_rejects_and_names_the_field(bridge):
    client = bridge(mode="drop-tx-modifiable")
    result = client.call("judge", {"stage": "sign",
                                   "psbt": encoded(psbt(globals_extra=[(b"\x06", b"\x00")]))})
    assert result.ok, result.error
    assert result.output["verdict"] == "reject"
    assert "global tx_modifiable removed" in result.output["reason"]
    assert "not a known roundtrip change" in result.output["reason"]


def test_roundtrip_change_names_the_known_behaviour(bridge):
    client = bridge(adapter_id="rust-psbt-v2", mode="add-empty-script")
    result = client.call("judge", {"stage": "resolve", "psbt": encoded(psbt(unresolved=True))})
    assert result.ok, result.error
    assert result.output["verdict"] == "reject"
    assert "output 0 script added" in result.output["reason"]
    assert "known behaviour rust-psbt-v2-adds-empty-script" in result.output["reason"]


def test_finalize_stage_skips_extraction_of_an_unfinalized_psbt(bridge):
    client = bridge()
    result = client.call("judge", {"stage": "finalize", "psbt": encoded(psbt())})
    assert result.ok, result.error
    assert result.output == {"verdict": "n/a",
                             "reason": "parses and roundtrips; no BIP-375 semantic check"}


def test_finalize_stage_rejects_a_real_extraction_failure(bridge):
    client = bridge(mode="extract-failed")
    result = client.call("judge", {"stage": "finalize", "psbt": encoded(psbt())})
    assert result.ok, result.error
    assert result.output == {
        "verdict": "reject",
        "reason": "fake-wallet: extract rejected with extract.failed: fake PSBT is not finalized",
    }


def test_stages_outside_the_psbt_lifecycle_are_not_judged(bridge):
    client = bridge()
    result = client.call("judge", {"stage": "final-tx", "tx": "00", "prevouts": []})
    assert result.ok, result.error
    assert result.output["verdict"] == "n/a"


def test_a_psbt_the_harness_cannot_read_is_a_roundtrip_rejection_not_a_crash():
    from sp_interop.providers.psbtlab import Bridge

    unreadable = b"psbt\xff\x00"
    verdict_kind, reason = Bridge({})._roundtrip_verdict(unreadable, {"psbt": encoded(unreadable)})
    assert verdict_kind == "reject"
    assert reason.startswith(": roundtrip cannot be compared: ")


def test_libwally_refusal_of_an_unreadable_psbt_is_not_labelled_or_crashed():
    from sp_interop.providers.psbtlab import Bridge

    bridge = Bridge({"SP_PSBTLAB_ADAPTER": "libwally"})
    refusal = {"status": "rejected", "error": {"class": "psbt.native_parse_failed", "message": "bad"}}
    reason = bridge._native_refusal("native-parse", refusal, b"psbt\xff\x00")
    assert reason == "libwally: native-parse rejected with psbt.native_parse_failed: bad"
