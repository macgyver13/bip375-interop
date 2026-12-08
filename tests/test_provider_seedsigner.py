import base64
import json
import subprocess
from pathlib import Path

from sp_interop.core.test_seeds import mnemonic_for
from sp_interop.commitment import commitment
from sp_interop.contract import _answer, request
from sp_interop.providers.seedsigner import SeedSignerProvider

from .shim_cases import single_owner_manifest, sp_output


def _created(start_provider):
    btclib = start_provider("btclib")
    result = btclib.call("sp-create", {"manifest": single_owner_manifest([sp_output("recipient-a", 99_000)])})
    assert result.ok, result.error
    return btclib, result.output["psbt"]


def test_hello_reports_the_sole_owner_resolve_only(start_provider, registry):
    client = start_provider("seedsigner")
    assert set(client.capabilities["roles"]) == {"resolve"}
    assert set(client.capabilities["features"]) == {"global-share", "sighash-default", "resolve-signs"}
    assert client.implementation["name"] == "seedsigner"
    expected_rev = subprocess.check_output(
        ["git", "-C", str(registry.config.checkouts["seedsigner"].path), "rev-parse", "HEAD"],
        text=True,
    ).strip()
    assert client.implementation["sourceRevision"] == expected_rev


def test_commitment_is_checked_before_signing(start_provider):
    _, psbt = _created(start_provider)
    client = start_provider("seedsigner")
    result = client.call("sp-resolve", {"psbt": psbt, "commitment": "00" * 32})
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


def test_reset_refuses_an_unpublished_mnemonic(start_provider):
    client = start_provider("seedsigner")
    result = client.call("reset", {"mnemonic": "not a test seed", "network": "regtest"})
    assert result.status == "rejected"
    assert result.error["class"] == "unknown-seed"


def test_a_missing_runtime_is_a_crash_not_a_refusal(tmp_path: Path):
    class CrashingWorker:
        def ask(self, _request):
            return {"outcome": "crashed", "reason": "ImportError: No module named 'embit'", "psbt": None}

        def stop(self):
            pass

    from sp_interop.core.psbt_maps import PsbtEntry, PsbtMap, PsbtV2

    raw = PsbtV2(
        globals=PsbtMap((
            PsbtEntry(b"\x02", (2).to_bytes(4, "little")),
            PsbtEntry(b"\x04", b"\x01"),
            PsbtEntry(b"\x05", b"\x01"),
            PsbtEntry(b"\xfb", (2).to_bytes(4, "little")),
        )),
        inputs=(PsbtMap((
            PsbtEntry(b"\x0e", b"\x11" * 32),
            PsbtEntry(b"\x0f", (0).to_bytes(4, "little")),
        )),),
        outputs=(PsbtMap((
            PsbtEntry(b"\x03", (1000).to_bytes(8, "little")),
            PsbtEntry(b"\x04", b"\x51\x20" + b"\x22" * 32),
        )),),
    ).serialize()
    provider = SeedSignerProvider(tmp_path)
    provider.worker = CrashingWorker()
    provider.mnemonic = mnemonic_for("test-a")
    line = json.dumps(request("1", "sp-resolve", {
        "psbt": base64.b64encode(raw).decode(),
        "commitment": commitment(raw),
    }))
    answer = _answer(line, provider.handlers(), {"name": "seedsigner"})
    assert answer["status"] == "crashed"
    assert "ImportError" in answer["error"]["message"]


def test_single_owner_resolve_sign_in_process(start_provider):
    btclib, psbt = _created(start_provider)
    client = start_provider("seedsigner")
    assert client.call("reset", {"mnemonic": mnemonic_for("test-a"), "network": "regtest"}).ok
    result = client.call("sp-resolve", {"psbt": psbt, "commitment": commitment(base64.b64decode(psbt))})
    assert result.ok, result.error
    verdict = btclib.call("judge", {"psbt": result.output["psbt"], "stage": "final"})
    assert verdict.output["verdict"] == "accept", verdict.output
