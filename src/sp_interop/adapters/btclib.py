"""Adapter for btclib-wallet as a BIP-375 software signer and coordinator.

btclib-wallet is installed editable into a venv inside its own checkout
(``.venv``, which its .gitignore covers), so its dependencies stay out of
the harness's venv.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from ..core.errors import InteropError
from .base import AdapterCapabilities, CommandPlan, Runner, execute_plan, require_checkout

_COORDINATOR_SCRIPT = Path(__file__).resolve().parent / "btclib_coordinator.py"


class BtclibCoordinatorError(InteropError):
    """btclib-coordinator failed during creation, resolution, or finalization."""


class BtclibAdapter:
    backend = "btclib"
    capabilities = AdapterCapabilities(plain_bip375=True)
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
            (str(self.python), "-u", "-m", "sp_interop.adapters.signer_worker", "--backend", "btclib"),
            self.checkout_dir,
            {"PYTHONPATH": str(harness_src)},
        )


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
                f"btclib: {self.python} is not built (run sp-interop projects build btclib)"
            )
        result = execute_plan(self.plan_create(manifest_path, out_path), self._runner, check=False)
        if result.returncode != 0:
            raise BtclibCoordinatorError(f"btclib-coordinator create failed: {result.stderr.strip()}")

    def resolve(self, config_path: Path, in_path: Path, out_path: Path) -> None:
        if not self.python.is_file():
            raise BtclibCoordinatorError(
                f"btclib: {self.python} is not built (run sp-interop projects build btclib)"
            )
        result = execute_plan(self.plan_resolve(config_path, in_path, out_path), self._runner, check=False)
        if result.returncode != 0:
            raise BtclibCoordinatorError(f"btclib-coordinator resolve failed: {result.stderr.strip()}")

    def finalize(self, config_path: Path, in_path: Path, out_path: Path) -> None:
        if not self.python.is_file():
            raise BtclibCoordinatorError(
                f"btclib: {self.python} is not built (run sp-interop projects build btclib)"
            )
        result = execute_plan(self.plan_finalize(config_path, in_path, out_path), self._runner, check=False)
        if result.returncode != 0:
            raise BtclibCoordinatorError(f"btclib-coordinator finalize failed: {result.stderr.strip()}")
