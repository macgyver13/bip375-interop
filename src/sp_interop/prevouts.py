"""Prevout backends: where a case's inputs come from.

``offline`` builds one deterministic parent transaction per case and never touches a
chain. ``regtest`` funds the inputs from a throwaway bitcoind, so each parent is a
mined transaction and ``settle`` reports what the mempool and a block made of the case
transaction.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol, Sequence

import yaml
from embit.networks import NETWORKS
from embit.script import Script
from embit.transaction import Transaction, TransactionInput, TransactionOutput

from sp_interop.core.errors import ConfigurationError, InteropError

from .case import CaseSpec
from .wallets import input_script

SATS_PER_BTC = 100_000_000
_WALLET = "sp-interop"
_MATURE_BLOCKS = 101
_READY_TIMEOUT = 60
_STOP_TIMEOUT = 30


class RegtestError(InteropError):
    """bitcoind did not start, or answered an RPC with an error."""


@dataclass(frozen=True)
class Prevout:
    txid: str                      # display-order hex
    vout: int
    amount_sat: int
    script_pubkey: bytes
    parent_tx: bytes               # non-witness serialization of the parent


@dataclass(frozen=True)
class ChainVerdict:
    mempool: bool | None
    mined: bool | None
    reason: str


class PrevoutBackend(Protocol):
    name: str

    def fund(self, spec: CaseSpec) -> tuple[Prevout, ...]: ...

    def settle(self, tx: bytes, prevouts: Sequence[Prevout]) -> ChainVerdict: ...

    def close(self) -> None: ...


def backend_for(name: str, config: Path | None = None) -> PrevoutBackend:
    """``offline``, or ``regtest`` with bitcoind from the ``bitcoind`` key of the harness
    config (interop.yaml) when present, else the ``BITCOIND`` environment variable."""

    if name == "offline":
        return OfflineBackend()
    if name == "regtest":
        return RegtestBackend(_bitcoind_path(config))
    raise ConfigurationError(f"unknown prevout backend {name!r}, expected offline or regtest")


def _bitcoind_path(config: Path | None) -> Path:
    configured = None
    if config is not None and config.exists():
        loaded = yaml.safe_load(config.read_text()) or {}
        configured = loaded.get("bitcoind") if isinstance(loaded, dict) else None
    value = configured or os.environ.get("BITCOIND")
    if not value:
        raise ConfigurationError("regtest needs bitcoind: set `bitcoind` in interop.yaml or BITCOIND")
    path = Path(value).expanduser()
    if not path.is_file():
        raise ConfigurationError(f"bitcoind not found at {path}")
    return path


def _case_inputs(spec: CaseSpec) -> list[tuple[bytes, int]]:
    """Script and amount of every case input, in input order."""

    seeds = {p.name: p.seed_id for p in spec.participants}
    return [(input_script(seeds[item.owner], item.type, index), item.amount_sat)
            for index, item in enumerate(spec.inputs)]


def _display_txid(raw: bytes) -> str:
    return hashlib.sha256(hashlib.sha256(raw).digest()).digest()[::-1].hex()


def _without_witness(raw: bytes) -> bytes:
    """Non-witness serialization, the form a PSBT non_witness_utxo carries."""

    tx = Transaction.parse(raw)
    vin = [TransactionInput(i.txid, i.vout, i.script_sig, i.sequence) for i in tx.vin]
    return Transaction(version=tx.version, vin=vin, vout=tx.vout, locktime=tx.locktime).serialize()


def output_prevout(tx: bytes, vout: int) -> Prevout:
    """Output ``vout`` of ``tx`` as the prevout a spend uses. The transaction is its own
    parent, which holds offline and on regtest, where it is already mined."""

    parent = _without_witness(tx)
    output = Transaction.parse(tx).vout[vout]
    return Prevout(_display_txid(parent), vout, output.value, output.script_pubkey.data, parent)


class OfflineBackend:
    """One deterministic parent per case; ``settle`` has no chain to ask."""

    name = "offline"

    def fund(self, spec: CaseSpec) -> tuple[Prevout, ...]:
        outputs = _case_inputs(spec)
        spend = hashlib.sha256(b"sp-interop" + spec.canonical()).digest()
        parent = Transaction(
            vin=[TransactionInput(spend, 0)],
            vout=[TransactionOutput(amount, Script(script)) for script, amount in outputs],
        ).serialize()
        txid = _display_txid(parent)
        return tuple(Prevout(txid, vout, amount, script, parent)
                     for vout, (script, amount) in enumerate(outputs))

    def settle(self, tx: bytes, prevouts: Sequence[Prevout]) -> ChainVerdict:
        return ChainVerdict(mempool=None, mined=None, reason="offline")

    def close(self) -> None:
        """Nothing to stop."""


class RegtestBackend:
    """Funds case inputs from a bitcoind started on a temporary datadir."""

    name = "regtest"

    def __init__(self, bitcoind: Path):
        self._datadir = Path(tempfile.mkdtemp(prefix="sp-interop-regtest-"))
        self._cookie = self._datadir / ".cookie"
        self._rpc_port = _free_port()
        self._process: subprocess.Popen | None = None
        try:
            self._process = subprocess.Popen(
                [str(bitcoind), "-regtest", f"-datadir={self._datadir}",
                 f"-rpccookiefile={self._cookie}", f"-rpcport={self._rpc_port}",
                 f"-port={_free_port()}", "-rpcbind=127.0.0.1", "-rpcallowip=127.0.0.1",
                 "-fallbackfee=0.0002", "-txindex"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            self._wait_ready()
            self.rpc("createwallet", [_WALLET])
            self._address = self.rpc("getnewaddress", wallet=True)
            self.rpc("generatetoaddress", [_MATURE_BLOCKS, self._address])
        except BaseException:
            self.close()
            raise

    def rpc(self, method: str, params: list[Any] | None = None, wallet: bool = False) -> Any:
        url = f"http://127.0.0.1:{self._rpc_port}" + (f"/wallet/{_WALLET}" if wallet else "")
        body = json.dumps({"jsonrpc": "1.0", "id": "sp-interop", "method": method,
                           "params": params or []}).encode()
        try:
            auth = base64.b64encode(self._cookie.read_text().strip().encode()).decode()
            request = urllib.request.Request(url, body, {
                "Content-Type": "application/json", "Authorization": f"Basic {auth}"})
            try:
                with urllib.request.urlopen(request, timeout=120) as response:
                    reply = json.loads(response.read())
            except urllib.error.HTTPError as exc:
                # bitcoind reports RPC errors as HTTP 500 with a JSON body
                reply = json.loads(exc.read())
        except (OSError, ValueError) as exc:
            raise RegtestError(f"rpc {method} failed: {exc}") from exc
        if reply.get("error"):
            raise RegtestError(f"rpc {method}: {reply['error']['message']}")
        return reply["result"]

    def fund(self, spec: CaseSpec) -> tuple[Prevout, ...]:
        inputs = _case_inputs(spec)
        amounts = {Script(script).address(NETWORKS["regtest"]): float(Decimal(amount) / SATS_PER_BTC)
                   for script, amount in inputs}
        txid = self.rpc("sendmany", ["", amounts], wallet=True)
        self.rpc("generatetoaddress", [1, self._address])
        raw = bytes.fromhex(self.rpc("getrawtransaction", [txid]))
        parent = _without_witness(raw)
        # sendmany does not keep the order of the outputs it was given, so match by script
        outputs = Transaction.parse(raw).vout
        prevouts = []
        for script, amount in inputs:
            vout = next((n for n, out in enumerate(outputs)
                         if out.script_pubkey.data == script and out.value == amount), None)
            if vout is None:
                raise RegtestError(f"funding transaction {txid} has no output for {script.hex()}")
            prevouts.append(Prevout(txid, vout, amount, script, parent))
        return tuple(prevouts)

    def settle(self, tx: bytes, prevouts: Sequence[Prevout]) -> ChainVerdict:
        accepted = self.rpc("testmempoolaccept", [[tx.hex()]])[0]
        if not accepted["allowed"]:
            return ChainVerdict(mempool=False, mined=None,
                                reason=accepted.get("reject-reason", "rejected"))
        txid = self.rpc("sendrawtransaction", [tx.hex()])
        self.rpc("generatetoaddress", [1, self._address])
        mined = self.rpc("getrawtransaction", [txid, True]).get("confirmations", 0) > 0
        return ChainVerdict(mempool=True, mined=mined,
                            reason="" if mined else "accepted to mempool but not mined")

    def close(self) -> None:
        if self._process is not None and self._process.poll() is None:
            try:
                self.rpc("stop")
                self._process.wait(_STOP_TIMEOUT)
            except (RegtestError, subprocess.TimeoutExpired):
                self._process.kill()
                self._process.wait()
        shutil.rmtree(self._datadir, ignore_errors=True)

    def _wait_ready(self) -> None:
        deadline = time.monotonic() + _READY_TIMEOUT
        while True:
            if self._process.poll() is not None:
                raise RegtestError(f"bitcoind exited with status {self._process.returncode}")
            try:
                self.rpc("getblockchaininfo")
                return
            except RegtestError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.2)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
