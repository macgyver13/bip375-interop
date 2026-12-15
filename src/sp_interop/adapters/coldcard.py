"""Adapter for Coldcard's headless simulator worker and build sequence."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable, Mapping

from ..core.errors import ConfigurationError, InteropError

from .base import (
    AdapterCapabilities,
    CommandPlan,
    CommandResult,
    Runner,
    execute_plan,
    require_checkout,
)

# Coldcard's own simulator tests that `projects internal-test coldcard` runs.
INTERNAL_TEST_MODULES = ("test_bip352_vectors.py", "test_bip375_vectors.py", "test_silentpayments.py")
_INTERNAL_TEST_MARKERS = "not onetime and not veryslow and not manual"
# ENV/bin/activate exports this; conftest.py cannot import without it.
_HOMEBREW_SECP = Path("/opt/homebrew/lib/libsecp256k1.dylib")
# simulator.py --segregate names its socket and work folder under /tmp by its own pid.
SIMULATOR_TMP = Path("/tmp")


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

    def internal_test_env(self, environ: Mapping[str, str]) -> dict[str, str]:
        """The environment ENV/bin/activate would give the simulator and pytest."""

        env = dict(environ)
        env["PATH"] = str(Path(self.python_executable).parent) + os.pathsep + env.get("PATH", "")
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        if "PYSECP_SO" not in env and _HOMEBREW_SECP.exists():
            env["PYSECP_SO"] = str(_HOMEBREW_SECP)
        return env

    def plan_simulator(self) -> CommandPlan:
        return CommandPlan(
            "coldcard-simulator",
            (self.python_executable, "simulator.py", "--eff", "--set", "nfc=1", "--headless", "--segregate"),
            self.firmware_dir / "unix",
        )

    def plan_internal_test(self, socket: Path, junit: Path) -> CommandPlan:
        # Rebuild installs the pytest 6.2.5 Coldcard pins. It takes a separate --sim-socket value
        # for a test path and then misses conftest.py, and its assert rewriting fails on Python 3.14.
        return CommandPlan(
            "coldcard-internal-test",
            (
                self.python_executable, "-m", "pytest", "-p", "no:cacheprovider", "--assert=plain",
                "--sim", "--headless", f"--sim-socket={socket}",
                "-m", _INTERNAL_TEST_MARKERS, "--junitxml", str(junit),
                *INTERNAL_TEST_MODULES,
            ),
            self.testing_dir,
        )

    def run_internal_test(
        self,
        junit: Path,
        *,
        on_line: Callable[[str], None] | None = None,
        startup_seconds: float = 60.0,
    ) -> int:
        """Run Coldcard's pytest suite against a private simulator; return pytest's exit code.

        The simulator runs in its own session, so the caller's process group signals never
        reach it: it is stopped here on every exit path, SIGTERM and Ctrl-C included.
        """

        for required in (Path(self.python_executable), self.firmware_dir / "unix" / "coldcard-mpy"):
            if not required.is_file():
                raise ConfigurationError(f"Coldcard checkout is not built: missing {required}")
        env = self.internal_test_env(os.environ)
        simulator_plan = self.plan_simulator()
        previous = {sig: signal.signal(sig, _exit_on_signal) for sig in (signal.SIGTERM, signal.SIGINT)}
        simulator: subprocess.Popen[bytes] | None = None
        tests: subprocess.Popen[str] | None = None
        with tempfile.TemporaryFile() as simulator_log:
            try:
                simulator = subprocess.Popen(
                    simulator_plan.argv, cwd=simulator_plan.cwd, env=env, stdin=subprocess.DEVNULL,
                    stdout=simulator_log, stderr=subprocess.STDOUT, start_new_session=True,
                )
                socket = simulator_socket(simulator.pid)
                _wait_for_simulator(simulator, socket, time.monotonic() + startup_seconds, simulator_log)
                plan = self.plan_internal_test(socket, junit)
                # sp_helpers.py passes parameters through a fixed file name in the temp folder, so
                # another Coldcard test run would overwrite them. Give this run its own folder.
                tests = subprocess.Popen(
                    plan.argv, cwd=plan.cwd, env={**env, "TMPDIR": str(junit.parent)}, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                )
                assert tests.stdout is not None
                for line in tests.stdout:
                    if on_line is not None:
                        on_line(line.rstrip("\n"))
                return tests.wait()
            finally:
                # A second SIGTERM or Ctrl-C must not interrupt the cleanup below.
                for sig in previous:
                    signal.signal(sig, signal.SIG_IGN)
                if tests is not None and tests.poll() is None:
                    tests.terminate()
                    try:
                        tests.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        tests.kill()
                        tests.wait()
                if simulator is not None:
                    stop_simulator(simulator, tests.pid if tests is not None else None)
                for sig, handler in previous.items():
                    signal.signal(sig, handler)


def _exit_on_signal(_signum: int, _frame: Any) -> None:
    # Unwinds through run_internal_test's finally; a cancelled run is neither a pass nor a fail.
    raise SystemExit(2)


def simulator_socket(pid: int) -> Path:
    return SIMULATOR_TMP / f"ckcc-simulator-{pid}.sock"


def _wait_for_simulator(simulator: subprocess.Popen[bytes], socket: Path, deadline: float, log: Any) -> None:
    while not socket.exists():
        code = simulator.poll()
        if code is not None or time.monotonic() > deadline:
            log.seek(0)
            tail = "\n".join(log.read().decode(errors="replace").splitlines()[-20:])
            reason = f"exited with code {code}" if code is not None else "did not become ready in time"
            raise InteropError(f"Coldcard simulator {reason}" + (f":\n{tail}" if tail else ""))
        time.sleep(0.1)


def stop_simulator(simulator: subprocess.Popen[bytes], pytest_pid: int | None = None) -> None:
    """Stop the simulator's process group (simulator.py and coldcard-mpy) and remove its files.

    Only names derived from this simulator's pid are removed; nothing in /tmp is globbed.
    """

    # start_new_session made the simulator its group leader, so its pid is the group id.
    for sig, wait in ((signal.SIGTERM, 0.5), (signal.SIGKILL, 1.0)):
        try:
            os.killpg(simulator.pid, sig)
        except (ProcessLookupError, PermissionError):
            # macOS answers EPERM when only exited, unreaped processes are left in the group.
            break
        try:
            simulator.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            pass
    # SIGTERM skips simulator.py's atexit cleanup of its socket.
    simulator_socket(simulator.pid).unlink(missing_ok=True)
    shutil.rmtree(SIMULATOR_TMP / "cc-simulators" / str(simulator.pid), ignore_errors=True)
    if pytest_pid is not None:
        # ckcc's client binds one of these per connection; a killed pytest leaves it behind.
        for instance in range(5):
            (SIMULATOR_TMP / f"ckcc-client-{simulator.pid}-{pytest_pid}-{instance}.sock").unlink(missing_ok=True)


def parse_junit(path: Path) -> dict[str, Any]:
    """Counts and failing tests from a pytest junit XML report."""

    counts = {"pass": 0, "fail": 0, "error": 0, "skip": 0}
    failures: list[dict[str, str]] = []
    for case in ET.parse(path).getroot().iter("testcase"):
        name = f"{case.get('classname', '')}::{case.get('name', '')}"
        outcome = "pass"
        for child in case:
            if child.tag in ("failure", "error", "skipped"):
                outcome = {"failure": "fail", "error": "error", "skipped": "skip"}[child.tag]
                if outcome != "skip":
                    text = (child.text or "").strip()
                    reason = child.get("message") or (text.splitlines()[-1] if text else "")
                    failures.append({"test": name, "outcome": outcome, "reason": reason})
                break
        counts[outcome] += 1
    return {"counts": counts, "failures": failures}
