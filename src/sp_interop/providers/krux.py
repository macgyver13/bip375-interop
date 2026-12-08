"""Krux provider: Krux's own PSBT signer, run headless in a worker process.

Krux is third-party firmware code, so it never runs in this process. The shim
(harness python) keeps ``_krux_worker.py`` running as a child under ``python -I -S``
with a scrubbed environment and a temporary home: the worker puts the checkout's
``src`` and vendored embit first on its path and sees none of the harness's packages
or environment. Prior art: silentwitness's Krux adapter (rademenezbtc/silentwitness).

Krux signs in one call: it writes the global ECDH share, its DLEQ proof, every
silent payment output script and its signatures. So every signing operation hands the
PSBT to Krux unchanged, as the Jade shim does, and a contribute hop resolves early.

Known limits, reported as ``rejected`` with an ``unsupported-*`` class naming them
rather than as crashes. The manifest claims neither ``co-owner`` nor ``per-input-share``,
so the generator never plans these cases:

- Krux signs one script type per transaction, so mixed P2WPKH and P2TR inputs are
  refused on load ("mixed inputs in the tx").
- Krux signs a silent payment send only when every eligible input is its own, so it
  cannot take part in a multi-party case. The manifest does not claim ``co-owner``.

Krux exports a trimmed PSBT (no input derivations, no fields the coordinator already
holds). A coordinator combines it with the PSBT it sent, so this shim does the same
before answering, and the engine and the judges see the combined PSBT. The export is
rebuilt from the unsigned transaction, so it carries a zero fallback locktime even when
the sent PSBT had none; BIP-370 reads an absent one as zero, so that one is dropped
before combining. Any other change to a sent field is left for the engine to report.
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
from dataclasses import replace
from pathlib import Path

from sp_interop.core.psbt_maps import PsbtMap, PsbtMergeError, merge_psbts, parse_psbt
from sp_interop.core.test_seeds import TEST_MNEMONICS

from ..contract import ProviderRejected, serve
from . import checked_psbt, checkout_dir, encode_psbt, hello, implementation

OPERATIONS = ("hello", "reset", "sp-contribute", "sp-resolve", "sp-sign")
SCRIPT_TYPES = ("p2wpkh", "p2tr-keypath")
FEATURES = ("global-share", "sighash-default", "resolve-signs")
WORKER = Path(__file__).with_name("_krux_worker.py")
# Pure Python embit computes the DLEQ proofs; stay under the harness's call timeout.
WORKER_TIMEOUT = 150.0
FALLBACK_LOCKTIME = b"\x03"

# Krux refusals that are known limits, not findings: (message fragment, error class).
_LIMITS = (
    ("mixed inputs in the tx", "unsupported-mixed-script-types"),
    ("belong to another", "unsupported-multi-party"),
)


class KruxWorker:
    """The worker child: one JSON line per request, with a timeout."""

    def __init__(self, checkout: Path) -> None:
        self.checkout = checkout
        self._home: tempfile.TemporaryDirectory | None = None
        self._process: subprocess.Popen | None = None

    def ask(self, request: dict) -> dict:
        if self._process is None or self._process.poll() is not None:
            self._start()
        process = self._process
        try:
            process.stdin.write(json.dumps(request) + "\n")
            process.stdin.flush()
        except OSError as exc:
            self.stop()
            raise RuntimeError(f"Krux worker is gone: {exc}") from None
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            ready = selector.select(WORKER_TIMEOUT)
        line = process.stdout.readline() if ready else ""
        if not line:
            self.stop()
            raise RuntimeError("Krux worker died or timed out" if ready
                               else f"Krux worker gave no answer in {WORKER_TIMEOUT:.0f}s")
        return json.loads(line)

    def _start(self) -> None:
        self.stop()
        self._home = tempfile.TemporaryDirectory(prefix="sp-interop-krux-")
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": self._home.name,
               "KRUX_CHECKOUT": str(self.checkout), "PYTHONDONTWRITEBYTECODE": "1"}
        self._process = subprocess.Popen(
            [sys.executable, "-I", "-S", str(WORKER)], cwd=self._home.name, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, start_new_session=True,
        )

    def stop(self) -> None:
        process, self._process = self._process, None
        if process is not None:
            process.kill()
            process.wait()
        home, self._home = self._home, None
        if home is not None:
            home.cleanup()


class KruxProvider:
    def __init__(self, checkout: Path) -> None:
        self.worker = KruxWorker(checkout)
        self.mnemonic: str | None = None

    def handlers(self) -> dict:
        handlers = {"hello": lambda payload: hello(OPERATIONS, SCRIPT_TYPES, FEATURES),
                    "reset": self.reset}
        for operation in ("sp-contribute", "sp-resolve", "sp-sign"):
            handlers[operation] = self.sign
        return handlers

    def reset(self, payload: dict) -> dict:
        mnemonic = payload.get("mnemonic")
        if mnemonic not in TEST_MNEMONICS.values():
            raise ProviderRejected("unknown-seed", "the signer loads published test mnemonics only")
        self.mnemonic = mnemonic
        return {}

    def sign(self, payload: dict) -> dict:
        if payload.get("as") == "coordinator":
            raise ProviderRejected("unsupported-coordinator", "a signer is never a coordinator")
        raw = checked_psbt(payload)
        if self.mnemonic is None:
            raise ProviderRejected("no-seed", "reset with a mnemonic before signing")
        answer = self.worker.ask({"psbt": encode_psbt(raw), "mnemonic": self.mnemonic})
        return {"psbt": encode_psbt(combine(raw, answer))}

    def close(self) -> None:
        self.worker.stop()


def combine(sent: bytes, answer: dict) -> bytes:
    """Krux's signed PSBT combined with the one it was sent, or the worker's refusal."""

    outcome, reason = answer.get("outcome"), answer.get("reason", "")
    if outcome == "refused":
        cls = next((cls for fragment, cls in _LIMITS if fragment in reason), "device-rejected")
        raise ProviderRejected(cls, f"Krux: {reason}")
    if outcome != "signed":
        raise RuntimeError(f"Krux worker: {outcome}: {reason}")
    returned = base64.b64decode(answer["psbt"], validate=True)
    if parse_psbt(sent).globals.get(FALLBACK_LOCKTIME) is None:
        exported = parse_psbt(returned)
        if exported.globals.get(FALLBACK_LOCKTIME) == bytes(4):
            kept = tuple(e for e in exported.globals.entries if e.key != FALLBACK_LOCKTIME)
            returned = replace(exported, globals=PsbtMap(kept)).serialize()
    try:
        merged, _ = merge_psbts(sent, returned, "combiner")
    except PsbtMergeError:
        # A conflict is Krux changing a field it was sent: hand back what Krux
        # returned, so the engine's own merge reports it against Krux.
        return returned
    return merged


def main() -> None:
    checkout = checkout_dir()
    if checkout is None:
        raise SystemExit("SP_INTEROP_CHECKOUT must name the Krux checkout")
    provider = KruxProvider(checkout)
    # ProviderClient.stop sends SIGTERM; exit through the finally below so the
    # worker is stopped too.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        serve(provider.handlers(), implementation("krux", checkout))
    finally:
        provider.close()


if __name__ == "__main__":
    main()
