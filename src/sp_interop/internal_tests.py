"""Each project's own silent payment tests, as `projects internal-test` runs them.

Every runner takes the checkout, the junit XML path and a line callback, and returns
pytest's exit code. None of them write to the checkout beyond what the project's own
tooling does (Krux's `uv run` keeps its ignored .venv there).
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from .adapters.coldcard import INTERNAL_TEST_MODULES as COLDCARD_MODULES
from .adapters.coldcard import ColdcardAdapter
from .adapters.jade_worker import JadeWorker
from .adapters.signer_worker import WorkerRequestError
from .core.errors import ConfigurationError, InteropError

OnLine = Callable[[str], None] | None
_HOMEBREW_LIB = Path("/opt/homebrew/lib")


@dataclass(frozen=True)
class InternalTest:
    modules: tuple[str, ...]
    run: Callable[[Path, Path, OnLine], int]


def _exit_on_signal(_signum: int, _frame: Any) -> None:
    # Unwinds through the finally blocks below; a cancelled run is neither a pass nor a fail.
    raise SystemExit(2)


def run_pytest(argv: Sequence[str], cwd: Path, env: dict[str, str], on_line: OnLine) -> int:
    """Stream pytest's output to on_line and return its exit code; stop it on SIGTERM and Ctrl-C."""

    previous = {sig: signal.signal(sig, _exit_on_signal) for sig in (signal.SIGTERM, signal.SIGINT)}
    tests: subprocess.Popen[str] | None = None
    try:
        tests = subprocess.Popen(
            argv, cwd=cwd, env={**env, "PYTHONUNBUFFERED": "1"}, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
        )
        assert tests.stdout is not None
        for line in tests.stdout:
            if on_line is not None:
                on_line(line.rstrip("\n"))
        return tests.wait()
    finally:
        for sig in previous:
            signal.signal(sig, signal.SIG_IGN)
        if tests is not None and tests.poll() is None:
            tests.terminate()
            try:
                tests.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                tests.kill()
                tests.wait()
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _pytest(command: Sequence[str], junit: Path, modules: Sequence[str], *extra: str) -> list[str]:
    return [*command, "-p", "no:cacheprovider", "--junitxml", str(junit), *extra, *modules]


def _require(path: Path, hint: str) -> None:
    if not path.exists():
        raise ConfigurationError(f"missing {path}: {hint}")


def _coldcard(checkout: Path, junit: Path, on_line: OnLine) -> int:
    return ColdcardAdapter(checkout).run_internal_test(junit, on_line=on_line)


EMBIT_MODULES = tuple(f"tests/tests/{name}" for name in (
    "test_bip375.py", "test_dleq.py", "test_sp.py", "test_psbt_sp_signer.py", "test_sp_descriptor.py"))


def _embit(checkout: Path, junit: Path, on_line: OnLine) -> int:
    # The harness venv has pytest but not pytest-cov, which embit's addopts asks for.
    env = {**os.environ, "PYTHONPATH": str(checkout / "src")}
    return run_pytest(_pytest((sys.executable, "-m", "pytest"), junit, EMBIT_MODULES, "-o", "addopts="), checkout, env, on_line)


SEEDSIGNER_MODULES = ("tests/test_silent_payments.py", "tests/test_psbt_parser.py")


def _seedsigner(checkout: Path, junit: Path, on_line: OnLine) -> int:
    python = checkout / ".venv" / "bin" / "python"
    _require(python, "create SeedSigner's venv and install tests/requirements.txt")
    env = dict(os.environ)
    # pyzbar loads libzbar with ctypes, which does not search Homebrew's prefix.
    if "DYLD_LIBRARY_PATH" not in env and (_HOMEBREW_LIB / "libzbar.dylib").exists():
        env["DYLD_LIBRARY_PATH"] = str(_HOMEBREW_LIB)
    return run_pytest(_pytest((str(python), "-m", "pytest"), junit, SEEDSIGNER_MODULES), checkout, env, on_line)


KRUX_MODULES = ("tests/test_psbt_silent_payments.py",)
_KRUX_BCUR = Path("firmware/MaixPy/components/micropython/port/src/bc-ur/pyproject.toml")


def _krux(checkout: Path, junit: Path, on_line: OnLine) -> int:
    _require(checkout / _KRUX_BCUR, "Krux's uUR dependency builds from it; run "
             "`git submodule update --init --depth 1 firmware/MaixPy` and then, in firmware/MaixPy, "
             "`git submodule update --init --depth 1 components/micropython/port/src/bc-ur`")
    uv = shutil.which("uv")
    if uv is None:
        raise ConfigurationError("Krux's tests run under uv, which is not on PATH")
    return run_pytest(_pytest((uv, "run", "--frozen", "pytest"), junit, KRUX_MODULES), checkout,
                      dict(os.environ), on_line)


JADE_MODULES = ("tests/rpc/test_silent_payments.py",)


def _jade(checkout: Path, junit: Path, on_line: OnLine) -> int:
    for built in ("build/flash_image.bin", "build/qemu_efuse.bin"):
        _require(checkout / built, "rebuild Jade's QEMU image")
    env = {**os.environ, "BIP375_JADE_CHECKOUT": str(checkout),
           "PYTHONPATH": os.pathsep.join(filter(None, (str(checkout), os.environ.get("PYTHONPATH"))))}
    # The worker imports jadepy from the checkout in this process.
    sys.path.insert(0, str(checkout))
    previous = {sig: signal.signal(sig, _exit_on_signal) for sig in (signal.SIGTERM, signal.SIGINT)}
    worker = JadeWorker(environ=env)
    try:
        try:
            endpoint = worker.start()
        except WorkerRequestError as exc:
            raise InteropError(str(exc)) from None
        argv = _pytest((sys.executable, "-m", "pytest"), junit, JADE_MODULES, "--device", endpoint)
        return run_pytest(argv, checkout, env, on_line)
    finally:
        worker.close()
        for sig, handler in previous.items():
            signal.signal(sig, handler)


INTERNAL_TESTS: dict[str, InternalTest] = {
    "coldcard": InternalTest(tuple(COLDCARD_MODULES), _coldcard),
    "embit": InternalTest(EMBIT_MODULES, _embit),
    "jade": InternalTest(JADE_MODULES, _jade),
    "krux": InternalTest(KRUX_MODULES, _krux),
    "seedsigner": InternalTest(SEEDSIGNER_MODULES, _seedsigner),
}
