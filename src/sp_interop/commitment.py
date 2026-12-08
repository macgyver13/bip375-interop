"""Run-scoped commitment to a case's intended transaction.

A signing provider refuses a PSBT whose commitment differs from the one the
harness hands it. The unsigned transaction cannot serve: a Silent Payment
output has no script until it is resolved. The commitment therefore covers
what is fixed from creation on: version, fallback locktime, every outpoint
and sequence, and every output's amount plus its silent payment information
when present, otherwise its script.
"""

from __future__ import annotations

import hashlib

from sp_interop.core.psbt_maps import PsbtV2, parse_psbt

_FINAL_SEQUENCE = b"\xff\xff\xff\xff"


def commitment(psbt: bytes | PsbtV2) -> str:
    parsed = parse_psbt(psbt) if isinstance(psbt, bytes) else psbt
    data = bytearray(b"sp-interop/commitment/1")
    data += parsed.globals.get(b"\x02") or b""
    data += parsed.globals.get(b"\x03") or b"\x00\x00\x00\x00"
    for item in parsed.inputs:
        data += item.get(b"\x0e") + item.get(b"\x0f")
        data += item.get(b"\x10") or _FINAL_SEQUENCE
    for item in parsed.outputs:
        data += item.get(b"\x03")
        sp_info = item.get(b"\x09")
        destination = b"\x09" + sp_info if sp_info is not None else b"\x04" + (item.get(b"\x04") or b"")
        data += len(destination).to_bytes(2, "big") + destination
    return hashlib.sha256(bytes(data)).hexdigest()
