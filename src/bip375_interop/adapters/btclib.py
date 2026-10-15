"""Adapter for btclib-wallet as a BIP-375 software signer and an independent validator.

btclib-wallet is a pure-Python wallet library with its own PSBTv2 parser,
Finalizer and Extractor. Its Extractor runs BIP-375's checks and recomputes
every silent payment output script from the ECDH shares, so like spdk it
needs a fully signed PSBT and only checks ``final.psbt``.

btclib-wallet is installed editable into a venv inside its own checkout
(``.venv``, which its .gitignore covers), so its dependencies stay out of
the harness's venv. ``btclib_validate.py`` (in this package) runs in that
venv, and so does the signer worker (``signer_worker.BtclibWorker``), which
signs plain BIP-375 sends only.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Sequence

from bip375_interop.adapters.base import (
    AdapterCapabilities, CommandPlan, Runner, execute_plan, require_checkout,
)
from bip375_interop.errors import InteropError

_SCRIPT = Path(__file__).resolve().parents[1] / "btclib_validate.py"
_COORDINATOR_SCRIPT = Path(__file__).resolve().parents[1] / "btclib_coordinator.py"


class BtclibCoordinatorError(InteropError):
    """btclib-coordinator failed during creation, resolution, or finalization."""



class BtclibValidationError(InteropError):
    """btclib-wallet rejected at least one PSBT snapshot."""


class BtclibAdapter:
    backend = "btclib"
    capabilities = AdapterCapabilities(plain_bip375=True, musig2_sp=False)
    snapshot_glob = "final.psbt"

    def __init__(self, checkout_dir: str | Path, *, runner: Runner = subprocess.run) -> None:
        self.checkout_dir = Path(checkout_dir).resolve()
        require_checkout(self.checkout_dir, ("pyproject.toml", "src/btclib_wallet/psbt/psbt.py"))
        self.python = self.checkout_dir / ".venv/bin/python"
        self._runner = runner

    def plan_build(self) -> tuple[CommandPlan, ...]:
        return (
            CommandPlan("btclib-venv", (sys.executable, "-m", "venv", ".venv"), self.checkout_dir),
            CommandPlan(
                "btclib-install",
                (str(self.python), "-m", "pip", "install", "-q", "-e", ".[secp256k1]"),
                self.checkout_dir,
            ),
        )

    def plan_worker(self) -> CommandPlan:
        """A persistent JSON-lines signer worker in btclib-wallet's venv."""

        harness_src = Path(__file__).resolve().parents[2]
        return CommandPlan(
            "btclib-jsonl-worker",
            (str(self.python), "-u", "-m", "bip375_interop.signer_worker", "--backend", "btclib"),
            self.checkout_dir,
            {"PYTHONPATH": str(harness_src)},
        )

    def plan_validate(self, psbt_paths: Sequence[Path]) -> CommandPlan:
        return CommandPlan(
            "btclib-validate",
            (str(self.python), "-I", str(_SCRIPT), *(str(path) for path in psbt_paths)),
            self.checkout_dir,
        )

    def plan_extract(self, in_path: Path, finalized_path: Path, tx_path: Path) -> CommandPlan:
        return CommandPlan(
            "btclib-extract",
            (
                str(self.python),
                "-I",
                str(_SCRIPT),
                "--finalized-psbt",
                str(finalized_path.resolve()),
                "--raw-tx",
                str(tx_path.resolve()),
                str(in_path.resolve()),
            ),
            self.checkout_dir,
        )

    def extract(self, in_path: Path, finalized_path: Path, tx_path: Path) -> dict:
        """Independently finalize, verify and write the PSBT and transaction."""

        if not self.python.is_file():
            raise BtclibValidationError(f"btclib: {self.python} is not built")
        try:
            result = execute_plan(
                self.plan_extract(in_path, finalized_path, tx_path), self._runner, check=False
            )
        except OSError as exc:
            raise BtclibValidationError(f"btclib extraction failed: {exc}") from exc
        if result.returncode != 0:
            raise BtclibValidationError(f"btclib extractor crashed: {result.stderr.strip()}")
        try:
            results = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        except json.JSONDecodeError as exc:
            raise BtclibValidationError("btclib extractor returned invalid JSON") from exc
        if (
            len(results) != 1
            or not isinstance(results[0], dict)
            or results[0].get("file") != str(in_path.resolve())
            or type(results[0].get("ok")) is not bool
            or "error" not in results[0]
        ):
            raise BtclibValidationError("btclib extractor must return exactly one result for the input")
        verdict = results[0]
        if not verdict["ok"]:
            raise BtclibValidationError(f"btclib rejected {in_path.name}: {verdict['error']}")
        if verdict["error"] is not None:
            raise BtclibValidationError("btclib extractor returned an inconsistent success result")
        for output in (finalized_path, tx_path):
            if not output.resolve().is_file():
                raise BtclibValidationError(f"btclib extractor did not write {output}")
        return verdict

    def validate(self, psbt_paths: Sequence[Path]) -> list[dict]:
        """Validate snapshots; return per-file results or raise on any rejection."""

        if not self.python.is_file():
            raise BtclibValidationError(
                f"btclib: {self.python} is not built (run bip375-interop build btclib)"
            )
        result = execute_plan(self.plan_validate(psbt_paths), self._runner, check=False)
        if result.returncode != 0:
            raise BtclibValidationError(f"btclib validator crashed: {result.stderr.strip()}")
        results = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        failures = [item for item in results if not item["ok"]]
        if failures:
            detail = "; ".join(f"{Path(item['file']).name}: {item['error']}" for item in failures)
            raise BtclibValidationError(f"btclib rejected {len(failures)} PSBT(s): {detail}")
        return results


class BtclibCoordinatorAdapter:
    backend = "btclib-coordinator"
    role = "coordinator"

    def __init__(self, checkout_dir: str | Path, *, runner: Runner = subprocess.run) -> None:
        self.checkout_dir = Path(checkout_dir).resolve()
        require_checkout(self.checkout_dir, ("pyproject.toml", "src/btclib_wallet/psbt/psbt.py"))
        self.python = self.checkout_dir / ".venv/bin/python"
        self._runner = runner

    def plan_build(self) -> tuple[CommandPlan, ...]:
        return (
            CommandPlan("btclib-venv", (sys.executable, "-m", "venv", ".venv"), self.checkout_dir),
            CommandPlan(
                "btclib-install",
                (str(self.python), "-m", "pip", "install", "-q", "-e", ".[secp256k1]"),
                self.checkout_dir,
            ),
        )

    def plan_create(self, manifest_path: Path, out_path: Path) -> CommandPlan:
        return CommandPlan(
            "btclib-coordinator-create",
            (
                str(self.python),
                "-I",
                str(_COORDINATOR_SCRIPT),
                "create",
                str(manifest_path.resolve()),
                str(out_path.resolve()),
            ),
            self.checkout_dir,
        )

    def plan_resolve(self, config_path: Path, in_path: Path, out_path: Path) -> CommandPlan:
        return CommandPlan(
            "btclib-coordinator-resolve",
            (
                str(self.python),
                "-I",
                str(_COORDINATOR_SCRIPT),
                "resolve",
                str(config_path.resolve()),
                str(in_path.resolve()),
                str(out_path.resolve()),
            ),
            self.checkout_dir,
        )

    def plan_finalize(self, config_path: Path, in_path: Path, out_path: Path) -> CommandPlan:
        return CommandPlan(
            "btclib-coordinator-finalize",
            (
                str(self.python),
                "-I",
                str(_COORDINATOR_SCRIPT),
                "finalize",
                str(config_path.resolve()),
                str(in_path.resolve()),
                str(out_path.resolve()),
            ),
            self.checkout_dir,
        )

    def create(self, manifest_path: Path, out_path: Path) -> None:
        if not self.python.is_file():
            raise BtclibCoordinatorError(
                f"btclib: {self.python} is not built (run bip375-interop build btclib)"
            )
        result = execute_plan(self.plan_create(manifest_path, out_path), self._runner, check=False)
        if result.returncode != 0:
            raise BtclibCoordinatorError(f"btclib-coordinator create failed: {result.stderr.strip()}")

    def resolve(self, config_path: Path, in_path: Path, out_path: Path) -> None:
        if not self.python.is_file():
            raise BtclibCoordinatorError(
                f"btclib: {self.python} is not built (run bip375-interop build btclib)"
            )
        result = execute_plan(self.plan_resolve(config_path, in_path, out_path), self._runner, check=False)
        if result.returncode != 0:
            raise BtclibCoordinatorError(f"btclib-coordinator resolve failed: {result.stderr.strip()}")

    def finalize(self, config_path: Path, in_path: Path, out_path: Path) -> None:
        if not self.python.is_file():
            raise BtclibCoordinatorError(
                f"btclib: {self.python} is not built (run bip375-interop build btclib)"
            )
        result = execute_plan(self.plan_finalize(config_path, in_path, out_path), self._runner, check=False)
        if result.returncode != 0:
            raise BtclibCoordinatorError(f"btclib-coordinator finalize failed: {result.stderr.strip()}")
