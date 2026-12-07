"""Judge shim over embit's silent payments code.

Delegates strictly to upstream ``SilentPaymentsPSBT.parse()`` and
``psbt.validate_sp()``. Any BIP-375 check not performed by upstream embit
surfaces honestly as an ``accept`` verdict rather than being masked by
harness-owned validation logic.
"""

from __future__ import annotations

import base64
import os
import sys
from importlib.metadata import PackageNotFoundError, version as package_version
from pathlib import Path


def _prefer_configured_checkout() -> Path | None:
    configured = os.environ.get("SP_INTEROP_CHECKOUT")
    if not configured:
        return None
    checkout = Path(configured).expanduser()
    for candidate in (checkout / "src", checkout):
        if (candidate / "embit" / "__init__.py").is_file():
            text = str(candidate)
            if text not in sys.path:
                sys.path.insert(0, text)
            break
    return checkout


_CONFIGURED_CHECKOUT = _prefer_configured_checkout()

import embit  # noqa: E402
from embit.base import EmbitError  # noqa: E402
from embit.silent_payments import SilentPaymentsPSBT  # noqa: E402

from sp_interop.providers._judge import PSBT_STAGES, _git_head, implementation, serve_judge  # noqa: E402


def _loaded_repo(module_file: Path, configured: Path | None) -> tuple[Path | None, bool]:
    """Return ``(repo_root, inside_configured_checkout)`` for the actually imported embit."""

    resolved = module_file.resolve()
    inside_configured = False
    if configured is not None:
        try:
            resolved.relative_to(configured.resolve())
            inside_configured = True
        except ValueError:
            inside_configured = False
    for parent in resolved.parents:
        if (parent / ".git").exists() or (parent / ".jj").is_dir():
            return parent, inside_configured
    if inside_configured and configured is not None:
        return configured.resolve(), True
    return None, False


def _embit_implementation() -> dict:
    loaded_file = Path(embit.__file__).resolve()
    repo, inside_configured = _loaded_repo(loaded_file, _CONFIGURED_CHECKOUT)
    try:
        ver = package_version("embit")
    except PackageNotFoundError:
        ver = "unknown"
    # Never allow SP_INTEROP_SOURCE_REVISION to spoof a mismatched venv package.
    rev = _git_head(repo) if repo is not None else None
    if rev is None and inside_configured:
        rev = os.environ.get("SP_INTEROP_SOURCE_REVISION") or None
    block = implementation("embit", ver, loaded_file, repo)
    block["sourceRevision"] = rev
    return block


def _judge_psbt(text: str) -> tuple[bool, str]:
    try:
        psbt = SilentPaymentsPSBT.parse(base64.b64decode(text, validate=True))
    except Exception as exc:  # noqa: BLE001 - a PSBT that does not parse is a rejection
        return False, f"embit: PSBT does not parse: {exc}"
    try:
        psbt.validate_sp()
    except EmbitError as exc:
        return False, f"embit: {exc}"
    return True, "embit: SilentPaymentsPSBT.parse and validate_sp passed"


if __name__ == "__main__":
    serve_judge(
        _judge_psbt,
        _embit_implementation(),
        PSBT_STAGES,
    )
