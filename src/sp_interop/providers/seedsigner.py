"""SeedSigner provider: the upstream BIP-375 software signer, run in process.

SeedSigner's signer is an in-process library (embit's silent payments), so there is no
child to keep warm: this shim calls ``signer_worker.SeedSignerWorker`` directly.
SeedSigner signs as sole owner only, so a co-owned send is out of scope here.

TODO: the worker takes no phase. One call writes the shares, the output scripts and the
signatures, so a contribute or sign hop signs early and the engine's phase contract
reports it. Only a sole-owner resolve-sign hop is a valid use of this shim today.
"""

from __future__ import annotations

from bip375_interop.signer_worker import SeedSignerWorker, WorkerRequestError

from ..contract import ProviderRejected, serve
from . import checked_psbt, checkout_dir, encode_psbt, hello, implementation

OPERATIONS = ("hello", "reset", "sp-contribute", "sp-resolve", "sp-sign", "sp-spend")
# TODO: p2tr-keypath is not exercised against the upstream signer yet.
SCRIPT_TYPES = ("p2wpkh",)
FEATURES = ("global-share", "sighash-default", "bip376")


class SeedSignerProvider:
    def __init__(self) -> None:
        self.worker = SeedSignerWorker()
        self.mnemonic: str | None = None

    def handlers(self) -> dict:
        handlers = {"hello": lambda payload: hello(OPERATIONS, SCRIPT_TYPES, FEATURES),
                    "reset": self.reset}
        for operation in ("sp-contribute", "sp-resolve", "sp-sign", "sp-spend"):
            handlers[operation] = self.process
        return handlers

    def reset(self, payload: dict) -> dict:
        mnemonic = payload.get("mnemonic")
        if not isinstance(mnemonic, str) or not mnemonic:
            raise ProviderRejected("invalid-request", "reset needs a mnemonic")
        self.mnemonic = mnemonic
        return {}

    def process(self, payload: dict) -> dict:
        if payload.get("as") == "coordinator":
            raise ProviderRejected("unsupported-coordinator", "a signer is never a coordinator")
        raw = checked_psbt(payload)
        if self.mnemonic is None:
            raise ProviderRejected("no-seed", "reset with a mnemonic before signing")
        try:
            result = self.worker.process(
                {"suite": "bip375", "psbt": encode_psbt(raw), "mnemonic": self.mnemonic})
        except WorkerRequestError as exc:
            raise ProviderRejected(exc.code.replace("_", "-"), str(exc)) from None
        return {"psbt": result["psbt"]}


def main() -> None:
    serve(SeedSignerProvider().handlers(), implementation(
        "seedsigner", checkout_dir()))


if __name__ == "__main__":
    main()
