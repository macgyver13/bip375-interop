"""Fake psbt-lab adapter for the bridge tests: ``psbt-lab.adapter/0.2`` over JSON lines.

Declares native-parse, roundtrip and extract. Native-parse rejects bytes without the
PSBT magic. Extract always reports extract.not_finalized, or extract.failed when the mode
is extract-failed. FAKE_PSBTLAB_MODE picks a fault:

  drop-tx-modifiable  roundtrip drops the global tx_modifiable field
  add-empty-script    roundtrip adds an empty script to outputs that carry only silent payment info
  reject-unresolved   native-parse refuses outputs that carry silent payment info without a script
  extract-failed      extract reports extract.failed instead of extract.not_finalized
"""

import base64
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from sp_interop.core.psbt_maps import PSBT_MAGIC, PsbtEntry, PsbtMap, PsbtV2, parse_psbt  # noqa: E402

PROTOCOL = "psbt-lab.adapter/0.2"
IDENTITY = {"name": "fake-wallet", "version": "1.0.0", "sourceRevision": "fake-wallet-test",
            "artifactDigest": "sha256:" + "0" * 64}
CAPABILITIES = {"operations": ["hello", "native-parse", "roundtrip", "extract"], "roles": ["parser"],
                "psbtVersions": [2], "scriptTypes": ["p2wpkh"], "features": []}


def reply(request_id, status, body):
    message = {"protocol": PROTOCOL, "id": request_id, "status": status, "implementation": IDENTITY}
    message["output" if status == "ok" else "error"] = body
    return message


def has_unresolved(raw):
    return any(out.get(b"\x09") is not None and out.get(b"\x04") is None
               for out in parse_psbt(raw).outputs)


def faulty_roundtrip(psbt, mode):
    if mode == "drop-tx-modifiable":
        globals_map = PsbtMap(tuple(entry for entry in psbt.globals.entries if entry.key != b"\x06"))
        return PsbtV2(globals_map, psbt.inputs, psbt.outputs).serialize()
    if mode == "add-empty-script":
        outputs = tuple(
            output if output.get(b"\x04") is not None
            else PsbtMap((*output.entries, PsbtEntry(b"\x04", b"")))
            for output in psbt.outputs
        )
        return PsbtV2(psbt.globals, psbt.inputs, outputs).serialize()
    return psbt.serialize()


def handle(request):
    request_id, operation = request.get("id"), request.get("operation")
    payload = request.get("payload") or {}
    if operation == "hello":
        return reply(request_id, "ok", CAPABILITIES)
    if operation not in ("native-parse", "roundtrip", "extract"):
        return reply(request_id, "unsupported", {"class": "unsupported-operation",
                                                  "message": f"unsupported operation {operation}"})
    raw = base64.b64decode(payload.get("psbt", ""))
    if not raw.startswith(PSBT_MAGIC):
        return reply(request_id, "rejected", {"class": "psbt.native_parse_failed",
                                              "message": "fake parser rejected the bytes"})
    if operation == "native-parse":
        if os.environ.get("FAKE_PSBTLAB_MODE") == "reject-unresolved" and has_unresolved(raw):
            return reply(request_id, "rejected", {"class": "psbt.native_parse_failed",
                                                  "message": "fake parser refuses unresolved outputs"})
        return reply(request_id, "ok", {"nativeParser": "fake-wallet"})
    if operation == "extract":
        failed = os.environ.get("FAKE_PSBTLAB_MODE") == "extract-failed"
        cls = "extract.failed" if failed else "extract.not_finalized"
        return reply(request_id, "rejected", {"class": cls, "message": "fake PSBT is not finalized"})
    output = faulty_roundtrip(parse_psbt(raw), os.environ.get("FAKE_PSBTLAB_MODE"))
    return reply(request_id, "ok", {"psbt": base64.b64encode(output).decode("ascii")})


for line in sys.stdin:
    if line.strip():
        sys.stdout.write(json.dumps(handle(json.loads(line)), separators=(",", ":")) + "\n")
        sys.stdout.flush()
