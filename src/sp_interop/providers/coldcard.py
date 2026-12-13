"""Coldcard simulator provider.

The simulator and ckcc-protocol live in the firmware checkout's own ``ENV`` venv,
so this shim (harness python) keeps the existing ``coldcard_psbt_worker`` running
as a child, exactly as ``ColdcardAdapter.plan_worker`` launches it. The child owns
the simulator, so it stays warm across requests until a reset changes the seed.
Every signing operation hands the PSBT to the device unchanged: the device decides
from the PSBT's content whether to contribute shares, resolve or sign.
"""

from __future__ import annotations

import signal
import sys
import tempfile
from pathlib import Path

from sp_interop.adapters.coldcard import ColdcardAdapter
from sp_interop.core.test_seeds import TEST_MNEMONICS
from sp_interop.core.worker import WorkerClient, WorkerProtocolError

from ..contract import ProviderRejected, serve
from . import checked_psbt, checkout_dir, encode_psbt, hello, implementation

OPERATIONS = ("hello", "reset", "sp-contribute", "sp-resolve", "sp-sign", "sp-spend")
SCRIPT_TYPES = ("p2wpkh", "p2tr-keypath")
FEATURES = ("global-share", "per-input-share", "co-owner", "sighash-default", "bip376",
            "resolve-signs")
_PHASES = {"sp-contribute": "contribute", "sp-resolve": "resolve-sign", "sp-sign": "sign",
           "sp-spend": "spend"}


class ColdcardProvider:
    def __init__(self, checkout: Path) -> None:
        self.checkout = checkout
        self.client: WorkerClient | None = None
        self.seed_id: str | None = None
        self._instance = tempfile.TemporaryDirectory(prefix="sp-interop-coldcard-")

    def handlers(self) -> dict:
        handlers = {"hello": lambda payload: hello(OPERATIONS, SCRIPT_TYPES, FEATURES),
                    "reset": self.reset}
        for operation, phase in _PHASES.items():
            handlers[operation] = lambda payload, phase=phase: self.process(payload, phase)
        return handlers

    def reset(self, payload: dict) -> dict:
        mnemonic = payload.get("mnemonic")
        seed_id = next((key for key, value in TEST_MNEMONICS.items() if value == mnemonic), None)
        if seed_id is None:
            raise ProviderRejected("unknown-seed", "the simulator loads published test mnemonics only")
        if seed_id == self.seed_id and self.client is not None:
            return {}
        # The worker cannot change the simulator's seed, so a new seed is a new simulator.
        self.close()
        plan = ColdcardAdapter(self.checkout).plan_worker()
        client = WorkerClient(plan.argv, cwd=plan.cwd, env=plan.env)
        try:
            client.start("bip375", seed_id, Path(self._instance.name) / seed_id)
        except Exception as exc:  # noqa: BLE001 - a dead simulator is a crash with its reason
            raise RuntimeError(f"Coldcard worker did not start: {exc}") from None
        self.client, self.seed_id = client, seed_id
        return {}

    def process(self, payload: dict, phase: str) -> dict:
        if payload.get("as") == "coordinator":
            raise ProviderRejected("unsupported-coordinator", "a device is never a coordinator")
        raw = checked_psbt(payload)
        if self.client is None:
            raise ProviderRejected("no-seed", "reset with a mnemonic before signing")
        try:
            result = self.client.process_psbt(raw, phase)
        except WorkerProtocolError as exc:
            if exc.code == "coldcard_signing_failed":
                raise ProviderRejected("device-rejected", str(exc)) from None
            # A simulator that never answered refused nothing: report it as a crash
            raise RuntimeError(f"Coldcard did not answer: {exc}") from None
        output = {"psbt": encode_psbt(result.psbt)}
        if result.story is not None:
            output["story"] = dict(result.story)
        return output

    def close(self) -> None:
        client, self.client, self.seed_id = self.client, None, None
        if client is not None:
            client.stop()


def main() -> None:
    checkout = checkout_dir()
    if checkout is None:
        raise SystemExit("SP_INTEROP_CHECKOUT must name the coldcard-firmware checkout")
    provider = ColdcardProvider(checkout)
    # ProviderClient.stop sends SIGTERM; exit through the finally below so the
    # worker (in its own session) and its simulator are stopped too.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        serve(provider.handlers(), implementation(
            "coldcard", checkout, artifact=checkout / "unix" / "coldcard-mpy"))
    finally:
        provider.close()


if __name__ == "__main__":
    main()
