"""Adapter for Coldcard's headless simulator worker and build sequence."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Mapping

from .base import (
    AdapterCapabilities,
    CommandPlan,
    CommandResult,
    Runner,
    execute_plan,
    require_checkout,
)


class ColdcardAdapter:
    """Plan and run Coldcard simulator builds and persistent workers."""

    backend = "coldcard"
    capabilities = AdapterCapabilities(plain_bip375=True)
    _PLAIN_TEST_MODULE = "test_silentpayments.py"

    def __init__(
        self,
        firmware_dir: str | Path,
        *,
        python_executable: str | Path | None = None,
        worker_python: str | Path = sys.executable,
        runner: Runner = subprocess.run,
    ) -> None:
        self.firmware_dir = Path(firmware_dir).expanduser().resolve()
        require_checkout(
            self.firmware_dir,
            (
                "unix/Makefile",
                "testing/run_sim_tests.py",
                f"testing/{self._PLAIN_TEST_MODULE}",
                "testing/test_bip375_vectors.py",
                "testing/test_bip352_vectors.py",
            ),
        )
        self.testing_dir = self.firmware_dir / "testing"
        self.python_executable = str(
            python_executable or self.firmware_dir / "ENV" / "bin" / "python"
        )
        self.worker_python = str(worker_python)
        self._runner = runner

    def doctor(self) -> list[str]:
        problems: list[str] = []
        if not Path(self.python_executable).is_file():
            problems.append(f"Coldcard Python environment is missing: {self.python_executable}")
        return problems

    def plan_worker(
        self, extra_env: Mapping[str, str] | None = None
    ) -> CommandPlan:
        """Launch one persistent, isolated Coldcard simulator worker."""

        harness_src = Path(__file__).resolve().parents[2]
        protocol_src = self.firmware_dir / "external" / "ckcc-protocol"
        python_paths = [str(harness_src), str(protocol_src)]
        inherited = os.environ.get("PYTHONPATH")
        if inherited:
            python_paths.append(inherited)
        env = {
            "PYTHONPATH": os.pathsep.join(python_paths),
            "BIP375_COLDCARD_CHECKOUT": str(self.firmware_dir),
            "BIP375_COLDCARD_PYTHON": self.python_executable,
        }
        env.update(extra_env or {})
        return CommandPlan(
            name="coldcard-jsonl-worker",
            argv=(self.python_executable, "-u", "-m", "sp_interop.adapters.coldcard_psbt_worker"),
            cwd=self.firmware_dir,
            env=env,
        )

    def plan_build(self) -> tuple[CommandPlan, ...]:
        """Return Coldcard's documented simulator build sequence."""
        # unix/Makefile derives VARIANT_DIR from $(PWD), so `make -C unix` from the
        # top of the checkout fails; its steps run inside unix/ as the README does.
        unix = self.firmware_dir / "unix"
        # The ENV venv plan_worker runs; the README adds pysdl2-dll on Linux.
        env_setup = (
            ("coldcard-venv", (self.worker_python, "-m", "venv", "ENV"), self.firmware_dir),
            ("coldcard-requirements", (self.python_executable, "-m", "pip", "install", "-q", "-r", "requirements.txt"), self.firmware_dir),
        )
        if sys.platform.startswith("linux"):
            env_setup += (("coldcard-pysdl2", (self.python_executable, "-m", "pip", "install", "-q", "pysdl2-dll"), self.firmware_dir),)
        commands = env_setup + (
            ("coldcard-build-mpy-cross", ("make", "-C", "external/micropython/mpy-cross"), self.firmware_dir),
            ("coldcard-setup-simulator", ("make", "setup"), unix),
            ("coldcard-setup-libngu", ("make", "ngu-setup"), unix),
            ("coldcard-build-simulator", ("make",), unix),
        )
        return tuple(CommandPlan(name, argv, cwd) for name, argv, cwd in commands)

    def run(self, plan: CommandPlan, *, check: bool = True) -> CommandResult:
        return execute_plan(plan, self._runner, check=check)
