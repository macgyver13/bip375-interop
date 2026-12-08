"""Provider shims: one JSONL provider per implementation, run as ``python -m``.

Every shim answers through ``sp_interop.contract.serve``. These helpers stay on
the stdlib and ``sp_interop.core.psbt_maps`` because the btclib shim runs under
btclib-wallet's own venv, which has neither PyYAML nor embit.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
import subprocess
from pathlib import Path
from typing import Any, Iterable, Mapping

from sp_interop.core.psbt_maps import parse_psbt

from ..commitment import commitment
from ..contract import ProviderRejected
from ..roles import roles_from_operations

# Set by the manifest (``env: {SP_INTEROP_CHECKOUT: "{checkout}"}``) so a shim can
# report the revision of the implementation it wraps.
CHECKOUT_ENV = "SP_INTEROP_CHECKOUT"

# PSBT_IN_PARTIAL_SIG, PSBT_IN_FINAL_SCRIPTSIG, PSBT_IN_FINAL_SCRIPTWITNESS,
# PSBT_IN_TAP_KEY_SIG.
_SIGNED_INPUT_KEYS = (0x02, 0x07, 0x08, 0x13)


def checkout_dir() -> Path | None:
    value = os.environ.get(CHECKOUT_ENV)
    return Path(value).expanduser() if value else None


def git(directory: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(["git", "-C", str(directory), *args],
                                capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def file_digest(path: Path) -> str | None:
    try:
        return "sha256:" + hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def implementation(name: str, checkout: Path | None, version: str | None = None,
                   artifact: Path | None = None) -> dict[str, Any]:
    """The envelope's implementation block; version falls back to ``git describe``."""

    rev = git(checkout, "rev-parse", "HEAD") if checkout is not None else None
    if rev is None:
        rev = os.environ.get("SP_INTEROP_SOURCE_REVISION") or None
    if version is None and checkout is not None:
        version = git(checkout, "describe", "--tags", "--always", "--dirty") or (rev[:12] if rev else None)
    return {
        "name": name,
        "version": version,
        "sourceRevision": rev,
        "artifactDigest": file_digest(artifact) if artifact is not None else None,
    }


def hello(operations: Iterable[str], script_types: Iterable[str],
          features: Iterable[str]) -> dict[str, Any]:
    operations = list(operations)
    return {"capabilities": {
        "operations": operations,
        "roles": [role.value for role in roles_from_operations(operations)],
        "psbtVersions": [2],
        "scriptTypes": list(script_types),
        "features": list(features),
    }}


def decode_psbt(payload: Mapping[str, Any]) -> bytes:
    value = payload.get("psbt")
    if not isinstance(value, str) or not value:
        raise ProviderRejected("invalid-request", "psbt must be a non-empty base64 string")
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ProviderRejected("invalid-psbt", f"psbt is not base64: {exc}") from None


def encode_psbt(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def checked_psbt(payload: Mapping[str, Any]) -> bytes:
    """The payload's PSBT, refused unless it carries the commitment it was sent with."""

    raw = decode_psbt(payload)
    try:
        actual = commitment(raw)
    except Exception as exc:  # noqa: BLE001 - an unparseable PSBT is refused, not a crash
        raise ProviderRejected("invalid-psbt", f"cannot compute the PSBT's commitment: {exc}") from None
    expected = payload.get("commitment")
    if expected != actual:
        raise ProviderRejected("commitment-mismatch",
                               f"PSBT commits to {actual}, request expected {expected}")
    return raw


def fully_signed(raw: bytes) -> bool:
    """Every input carries a signature or a final script."""

    inputs = parse_psbt(raw).inputs
    return bool(inputs) and all(
        any(entry.key_type in _SIGNED_INPUT_KEYS for entry in item.entries) for item in inputs
    )


def verdict(value: str, reason: str) -> dict[str, str]:
    return {"verdict": value, "reason": reason}
