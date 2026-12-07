"""SeedSigner provider: BIP-375 sole-owner signer shim.

In upstream SeedSigner (``src/seedsigner/views/psbt_views.py``), silent payment
signing delegates directly to ``embit.silent_payments.SilentPaymentsPSBT.sign_with(root)``
followed by ``PSBTParser.trim(psbt)``.

Current limitation (Phase 3 will add checkout-isolated execution and revision
verification): ``signer_worker.SeedSignerWorker`` imports ``embit`` from the harness
``.venv`` and calls ``psbt.sign_with(root)`` directly rather than launching an isolated
subprocess against the configured ``seedsigner`` checkout. It adds no custom validation
rules and surfaces ``EmbitError`` as ``signer-refused``.

SeedSigner signs as sole owner only, so a co-owned send is out of scope here.
Only ``resolve`` is exposed because ``sign_with`` writes shares, output scripts, and
signatures in one pass (``resolve-signs``). BIP-376 spend is untested, so it is not claimed.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version as package_version
from pathlib import Path

import embit
from embit.base import EmbitError

from sp_interop.adapters.signer_worker import SeedSignerWorker, WorkerRequestError
from sp_interop.core.test_seeds import TEST_MNEMONICS

from ..contract import ProviderRejected, serve
from . import checked_psbt, encode_psbt, hello, implementation

OPERATIONS = ("hello", "reset", "sp-resolve")
# TODO: p2tr-keypath is not exercised against the upstream signer yet.
SCRIPT_TYPES = ("p2wpkh",)
FEATURES = ("global-share", "sighash-default", "resolve-signs")


def _embit_repo(module_file: Path) -> Path | None:
    for parent in module_file.resolve().parents:
        if (parent / ".git").exists() or (parent / ".jj").is_dir():
            return parent
    return None


def _runtime_implementation() -> dict:
    """Report the actual embit runtime executed by SeedSignerWorker, not the seedsigner checkout."""

    loaded = Path(embit.__file__).resolve()
    repo = _embit_repo(loaded)
    try:
        embit_ver = package_version("embit")
    except PackageNotFoundError:
        embit_ver = "unknown"
    return implementation(
        "seedsigner",
        repo,
        version=f"embit-{embit_ver} (harness venv)",
        artifact=loaded,
    )


class SeedSignerProvider:
    def __init__(self) -> None:
        self.worker = SeedSignerWorker()
        self.mnemonic: str | None = None

    def handlers(self) -> dict:
        return {"hello": lambda payload: hello(OPERATIONS, SCRIPT_TYPES, FEATURES),
                "reset": self.reset,
                "sp-resolve": self.resolve}

    def reset(self, payload: dict) -> dict:
        mnemonic = payload.get("mnemonic")
        if mnemonic not in TEST_MNEMONICS.values():
            raise ProviderRejected("unknown-seed", "the signer loads published test mnemonics only")
        self.mnemonic = mnemonic
        return {}

    def resolve(self, payload: dict) -> dict:
        if payload.get("as") == "coordinator":
            raise ProviderRejected("unsupported-coordinator", "a signer is never a coordinator")
        capabilities = self.worker.capabilities()
        if not capabilities.plain_bip375:
            # A missing runtime is this provider failing, not the PSBT being refused.
            raise RuntimeError(
                f"SeedSigner BIP-375 runtime is unavailable: {capabilities.unavailable_reason}")
        raw = checked_psbt(payload)
        if self.mnemonic is None:
            raise ProviderRejected("no-seed", "reset with a mnemonic before signing")
        try:
            result = self.worker.process(
                {"suite": "bip375", "psbt": encode_psbt(raw), "mnemonic": self.mnemonic})
        except WorkerRequestError as exc:
            raise ProviderRejected(exc.code.replace("_", "-"), str(exc)) from None
        except EmbitError as exc:
            # SeedSigner refuses a PSBT by raising embit's SPValidationError.
            raise ProviderRejected("signer-refused", f"{type(exc).__name__}: {exc}") from None
        return {"psbt": result["psbt"]}


def main() -> None:
    serve(SeedSignerProvider().handlers(), _runtime_implementation())


if __name__ == "__main__":
    main()
