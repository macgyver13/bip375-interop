"""SeedSigner provider: the upstream BIP-375 software signer, run in process.

SeedSigner's signer is an in-process library (embit's silent payments), so there is no
child to keep warm: this shim calls ``signer_worker.SeedSignerWorker`` directly.
SeedSigner signs as sole owner only, so a co-owned send is out of scope here.

Only resolve is exposed. The worker writes the shares, the output scripts and the
signatures in one call, so a contribute or sign hop would sign early and fail the
engine's phase contract. BIP-376 spend is untested, so it is not claimed.
"""

from __future__ import annotations

from embit.base import EmbitError

from bip375_interop.signer_worker import SeedSignerWorker, WorkerRequestError
from bip375_interop.test_seeds import TEST_MNEMONICS

from ..contract import ProviderRejected, serve
from . import checked_psbt, checkout_dir, encode_psbt, hello, implementation

OPERATIONS = ("hello", "reset", "sp-resolve")
# TODO: p2tr-keypath is not exercised against the upstream signer yet.
SCRIPT_TYPES = ("p2wpkh",)
FEATURES = ("global-share", "sighash-default", "resolve-signs")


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
    serve(SeedSignerProvider().handlers(), implementation(
        "seedsigner", checkout_dir()))


if __name__ == "__main__":
    main()
