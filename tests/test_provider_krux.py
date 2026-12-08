import base64

import pytest

from sp_interop.core.psbt_maps import PsbtEntry, PsbtMap, PsbtV2, parse_psbt
from sp_interop.core.test_seeds import mnemonic_for
from sp_interop.commitment import commitment
from sp_interop.contract import ProviderRejected
from sp_interop.providers.krux import FALLBACK_LOCKTIME, combine

from .shim_cases import AMOUNT, TXID, single_owner_manifest, sp_output

DERIVATION = b"\x06" + b"\x02" * 33


def _psbt(globals_extra=(), input_entries=((DERIVATION, b"path"),)) -> bytes:
    """A one-input, one-output PSBTv2 with only the transaction fields and ``input_entries``."""

    globals_map = PsbtMap((PsbtEntry(b"\xfb", (2).to_bytes(4, "little")),
                           PsbtEntry(b"\x02", (2).to_bytes(4, "little")),
                           PsbtEntry(b"\x04", b"\x01"), PsbtEntry(b"\x05", b"\x01"),
                           *(PsbtEntry(k, v) for k, v in globals_extra)))
    inputs = (PsbtMap((PsbtEntry(b"\x0e", bytes.fromhex(TXID)), PsbtEntry(b"\x0f", bytes(4)),
                       *(PsbtEntry(k, v) for k, v in input_entries))),)
    outputs = (PsbtMap((PsbtEntry(b"\x03", AMOUNT.to_bytes(8, "little")),
                        PsbtEntry(b"\x04", b"\x00\x14" + bytes(20)))),)
    return PsbtV2(globals_map, inputs, outputs).serialize()


def _signed(raw: bytes) -> dict:
    return {"outcome": "signed", "reason": "", "psbt": base64.b64encode(raw).decode()}


def test_a_trimmed_export_is_combined_with_the_sent_psbt():
    sent = _psbt()
    trimmed = _psbt(input_entries=((b"\x02" + b"\x03" * 33, b"sig"),))

    inputs = parse_psbt(combine(sent, _signed(trimmed))).inputs[0]

    assert inputs.get(DERIVATION) == b"path"
    assert inputs.get(b"\x02" + b"\x03" * 33) == b"sig"


def test_a_zero_fallback_locktime_the_sender_left_out_is_dropped():
    sent = _psbt()
    exported = _psbt(globals_extra=((FALLBACK_LOCKTIME, bytes(4)),), input_entries=())

    combined = combine(sent, _signed(exported))

    assert parse_psbt(combined).globals.get(FALLBACK_LOCKTIME) is None
    assert commitment(combined) == commitment(sent)


def test_a_changed_transaction_field_is_left_for_the_engine():
    exported = _psbt(globals_extra=((FALLBACK_LOCKTIME, (7).to_bytes(4, "little")),))

    assert combine(_psbt(), _signed(exported)) == exported


@pytest.mark.parametrize("reason, cls", [
    ("Invalid PSBT: mixed inputs in the tx", "unsupported-mixed-script-types"),
    ("Invalid PSBT: Silent Payment signing failed: input(s) [1] belong to another signer",
     "unsupported-multi-party"),
    ("Input 0 has non-standard sighash type: 0x02", "device-rejected"),
])
def test_a_refusal_is_rejected_with_its_class(reason, cls):
    with pytest.raises(ProviderRejected) as raised:
        combine(_psbt(), {"outcome": "refused", "reason": reason, "psbt": None})
    assert raised.value.cls == cls
    assert reason in str(raised.value)


def test_a_worker_crash_is_a_crash_not_a_refusal():
    with pytest.raises(RuntimeError, match="KeyError"):
        combine(_psbt(), {"outcome": "crashed", "reason": "KeyError: 'x' @ psbt.py:1", "psbt": None})


def _manifest(owners):
    """A coordinator manifest with one input per ``(seed_id, script type)`` in ``owners``."""

    from sp_interop.wallets import input_key, input_script

    manifest = single_owner_manifest([sp_output("rcpt-1", 2 * AMOUNT - 1_000)])
    inputs = []
    for index, (seed_id, kind) in enumerate(owners):
        key = input_key(seed_id, kind, index)
        derivation = {"pubkey_hex": key.pubkey.hex(), "master_fingerprint_hex": key.fingerprint.hex(),
                      "path": list(key.path)}
        item = {"txid": TXID, "vout": index, "amount_sat": AMOUNT,
                "script_pubkey_hex": input_script(seed_id, kind, index).hex(),
                "sequence": 0xFFFFFFFE, "sighash_type": 1,
                "bip32_derivations": [derivation] if kind == "p2wpkh" else []}
        if kind == "p2tr-keypath":
            item["taproot_internal_key_hex"] = key.pubkey[1:].hex()
            item["taproot_bip32_derivations"] = [derivation]
        inputs.append(item)
    manifest["inputs"] = inputs
    return manifest


def _created(start_provider, manifest):
    btclib = start_provider("btclib")
    result = btclib.call("sp-create", {"manifest": manifest})
    assert result.ok, result.error
    return btclib, result.output["psbt"]


def _signing(start_provider, seed_id="test-a"):
    client = start_provider("krux")
    assert client.call("reset", {"mnemonic": mnemonic_for(seed_id), "network": "regtest"}).ok
    return client


def test_hello_reports_a_sole_owner_signer(start_provider):
    client = start_provider("krux")
    assert set(client.capabilities["roles"]) == {"contribute", "resolve", "sign"}
    assert set(client.capabilities["features"]) == {"global-share", "sighash-default", "resolve-signs"}
    assert client.implementation["name"] == "krux"
    assert len(client.implementation["sourceRevision"]) == 40


def test_commitment_and_seed_are_checked_before_krux(start_provider):
    _, psbt = _created(start_provider, single_owner_manifest([sp_output("rcpt-1", 99_000)]))
    client = start_provider("krux")
    result = client.call("sp-sign", {"psbt": psbt, "commitment": "00" * 32})
    assert result.error["class"] == "commitment-mismatch"
    result = client.call("sp-sign", {"psbt": psbt, "commitment": commitment(base64.b64decode(psbt))})
    assert result.error["class"] == "no-seed"
    result = client.call("sp-resolve", {"psbt": psbt, "commitment": commitment(base64.b64decode(psbt)),
                                        "as": "coordinator"})
    assert result.error["class"] == "unsupported-coordinator"
    result = client.call("reset", {"mnemonic": "not a test seed", "network": "regtest"})
    assert result.error["class"] == "unknown-seed"


def test_single_owner_resolve_sign_in_the_worker(start_provider):
    btclib, psbt = _created(start_provider, single_owner_manifest([sp_output("rcpt-1", 99_000)]))
    client = _signing(start_provider)
    result = client.call("sp-resolve", {"psbt": psbt, "commitment": commitment(base64.b64decode(psbt))})
    assert result.ok, result.error
    signed = parse_psbt(base64.b64decode(result.output["psbt"]))
    # Combined: the input derivation Krux trims is back.
    assert any(entry.key_type == 0x06 for entry in signed.inputs[0].entries)
    verdict = btclib.call("judge", {"psbt": result.output["psbt"], "stage": "final"})
    assert verdict.output["verdict"] == "accept", verdict.output


@pytest.mark.parametrize("owners, cls", [
    ((("test-a", "p2wpkh"), ("test-b", "p2wpkh")), "unsupported-multi-party"),
    ((("test-a", "p2wpkh"), ("test-a", "p2tr-keypath")), "unsupported-mixed-script-types"),
])
def test_known_limits_are_rejected_not_crashed(start_provider, owners, cls):
    _, psbt = _created(start_provider, _manifest(owners))
    client = _signing(start_provider)
    result = client.call("sp-resolve", {"psbt": psbt, "commitment": commitment(base64.b64decode(psbt))})
    assert result.status == "rejected", result.error
    assert result.error["class"] == cls
