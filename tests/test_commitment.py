import base64
import json

from sp_interop.core.psbt_maps import PsbtEntry, PsbtMap, PsbtV2, parse_psbt
from sp_interop.commitment import commitment

from .local_checkouts import local_checkout

_BIPS = local_checkout("bip375-reference")
_VECTORS = _BIPS / "bip-0375/bip375_test_vectors.json" if _BIPS else None


def _workflow_steps():
    import pytest
    data = json.loads(_VECTORS.read_text())
    if "workflows" not in data:
        pytest.skip("these vectors have no workflows")  # BIP-375 1.2.0
    return [base64.b64decode(step["expected"]["psbt"]) for step in data["workflows"][:5]]


def test_commitment_is_stable_across_one_workflow():
    import pytest
    if _VECTORS is None or not _VECTORS.exists():
        pytest.skip("bips checkout not present")
    steps = _workflow_steps()
    assert len({commitment(step) for step in steps}) == 1


def _with_output_amount(psbt: bytes, amount: int) -> bytes:
    parsed = parse_psbt(psbt)
    output = parsed.outputs[0]
    entries = tuple(
        PsbtEntry(entry.key, amount.to_bytes(8, "little")) if entry.key == b"\x03" else entry
        for entry in output.entries
    )
    return PsbtV2(parsed.globals, parsed.inputs, (PsbtMap(entries), *parsed.outputs[1:])).serialize()


def test_commitment_changes_with_an_amount():
    import pytest
    if _VECTORS is None or not _VECTORS.exists():
        pytest.skip("bips checkout not present")
    first = _workflow_steps()[0]
    assert commitment(first) != commitment(_with_output_amount(first, 1))
