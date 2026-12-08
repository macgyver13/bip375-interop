"""SeedSigner provider: BIP-375 sole-owner signer shim running against the checkout.

Executes upstream SeedSigner code from ``SP_INTEROP_CHECKOUT`` in a dedicated
worker subprocess (``_seedsigner_worker.py``) using the checkout's ``.venv`` when
present. The worker follows ``src/seedsigner/views/psbt_views.py``:
``SilentPaymentsPSBT.parse`` -> ``psbt.sign_with(root)`` -> ``PSBTParser.trim(psbt)``
(which runs ``PSBTParser.validate_sp_export``).

Because ``PSBTParser.trim`` strips input derivations and coordinator fields on
export, this shim combines the trimmed PSBT back onto the sent PSBT before
returning (matching what a coordinator does, and handing back the raw export if
a conflict occurs so the engine's strict merge attributes it to SeedSigner).

SeedSigner signs as sole owner only, so a co-owned send is out of scope here.
Only ``resolve`` is exposed because ``sign_with`` writes shares, output scripts,
and signatures in one pass (``resolve-signs``). BIP-376 spend is untested, so it
is not claimed.
"""

from __future__ import annotations

import base64
import json
import os
import selectors
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

from sp_interop.core.psbt_maps import PsbtMergeError, merge_psbts
from sp_interop.core.test_seeds import TEST_MNEMONICS

from ..contract import ProviderRejected, serve
from . import checked_psbt, checkout_dir, encode_psbt, hello, implementation

OPERATIONS = ("hello", "reset", "sp-resolve")
# TODO: p2tr-keypath is not exercised against the upstream signer yet.
SCRIPT_TYPES = ("p2wpkh",)
FEATURES = ("global-share", "sighash-default", "resolve-signs")
WORKER = Path(__file__).with_name("_seedsigner_worker.py")
WORKER_TIMEOUT = 150.0


class SeedSignerCheckoutWorker:
    """Isolated worker process executing SeedSigner's checkout code, one JSON line per request."""

    def __init__(self, checkout: Path) -> None:
        self.checkout = checkout
        self._home: tempfile.TemporaryDirectory | None = None
        self._process: subprocess.Popen | None = None

    def _python_executable(self) -> str:
        venv_python = self.checkout / ".venv" / "bin" / "python"
        if venv_python.is_file():
            return str(venv_python)
        return sys.executable

    def ask(self, request: dict) -> dict:
        if self._process is None or self._process.poll() is not None:
            self._start()
        process = self._process
        assert process is not None and process.stdin is not None and process.stdout is not None
        try:
            process.stdin.write(json.dumps(request) + "\n")
            process.stdin.flush()
        except OSError as exc:
            self.stop()
            raise RuntimeError(f"SeedSigner worker is gone: {exc}") from None
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            ready = selector.select(WORKER_TIMEOUT)
        line = process.stdout.readline() if ready else ""
        if not line:
            self.stop()
            raise RuntimeError(
                "SeedSigner worker died or timed out"
                if ready
                else f"SeedSigner worker gave no answer in {WORKER_TIMEOUT:.0f}s"
            )
        return json.loads(line)

    def _start(self) -> None:
        self.stop()
        self._home = tempfile.TemporaryDirectory(prefix="sp-interop-seedsigner-")
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": self._home.name,
            "SEEDSIGNER_CHECKOUT": str(self.checkout),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self._process = subprocess.Popen(
            [self._python_executable(), str(WORKER)],
            cwd=self._home.name,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )

    def stop(self) -> None:
        process, self._process = self._process, None
        if process is not None:
            process.kill()
            process.wait()
        home, self._home = self._home, None
        if home is not None:
            home.cleanup()


def combine(sent: bytes, answer: dict) -> bytes:
    """Combine SeedSigner's trimmed PSBT with the sent PSBT, or raise its refusal/crash."""

    outcome, reason = answer.get("outcome"), answer.get("reason", "")
    if outcome == "refused":
        raise ProviderRejected("signer-refused", f"SeedSigner: {reason}")
    if outcome != "signed":
        raise RuntimeError(f"SeedSigner worker: {outcome}: {reason}")
    returned = base64.b64decode(answer["psbt"], validate=True)
    try:
        merged, _ = merge_psbts(sent, returned, "combiner")
    except PsbtMergeError:
        # A conflict is SeedSigner changing a field it was sent: hand back raw export
        # so the engine's strict merge attributes it to SeedSigner.
        return returned
    return merged


class SeedSignerProvider:
    def __init__(self, checkout: Path) -> None:
        self.worker = SeedSignerCheckoutWorker(checkout)
        self.mnemonic: str | None = None
        self.network: str = "regtest"

    def handlers(self) -> dict:
        return {
            "hello": lambda payload: hello(OPERATIONS, SCRIPT_TYPES, FEATURES),
            "reset": self.reset,
            "sp-resolve": self.resolve,
        }

    def reset(self, payload: dict) -> dict:
        mnemonic = payload.get("mnemonic")
        if mnemonic not in TEST_MNEMONICS.values():
            raise ProviderRejected("unknown-seed", "the signer loads published test mnemonics only")
        self.mnemonic = mnemonic
        self.network = str(payload.get("network") or "regtest")
        return {}

    def resolve(self, payload: dict) -> dict:
        if payload.get("as") == "coordinator":
            raise ProviderRejected("unsupported-coordinator", "a signer is never a coordinator")
        raw = checked_psbt(payload)
        if self.mnemonic is None:
            raise ProviderRejected("no-seed", "reset with a mnemonic before signing")
        answer = self.worker.ask({
            "psbt": encode_psbt(raw),
            "mnemonic": self.mnemonic,
            "network": self.network,
        })
        return {"psbt": encode_psbt(combine(raw, answer))}

    def close(self) -> None:
        self.worker.stop()


def main() -> None:
    checkout = checkout_dir()
    if checkout is None:
        raise SystemExit("SP_INTEROP_CHECKOUT must name the SeedSigner checkout")
    provider = SeedSignerProvider(checkout)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        serve(provider.handlers(), implementation("seedsigner", checkout))
    finally:
        provider.close()


if __name__ == "__main__":
    main()
