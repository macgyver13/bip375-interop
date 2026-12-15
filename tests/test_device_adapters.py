from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from sp_interop.adapters import ColdcardAdapter, JadeAdapter, SeedSignerAdapter, coldcard
from sp_interop.adapters.coldcard import INTERNAL_TEST_MODULES, parse_junit
from sp_interop.core.errors import ConfigurationError, InteropError
from sp_interop.core.suites import SuiteName


class RecordingRunner:
    def __init__(self) -> None:
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout="passed\n", stderr="")


def _touch(root: Path, relative: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def _jade_checkout(root: Path) -> Path:
    _touch(root, "build/flash_image.bin")
    _touch(root, "build/qemu_efuse.bin")
    _touch(root, "test_jade.py")
    (root / "jadepy").mkdir()
    return root


def _seedsigner_checkout(root: Path) -> Path:
    _touch(root, "pyproject.toml")
    _touch(root, "tests/test_silent_payments.py")
    (root / "src/seedsigner").mkdir(parents=True)
    return root


def _coldcard_checkout(root: Path) -> Path:
    _touch(root, "unix/Makefile")
    _touch(root, "testing/run_sim_tests.py")
    _touch(root, "testing/test_silentpayments.py")
    _touch(root, "testing/test_bip375_vectors.py")
    _touch(root, "testing/test_bip352_vectors.py")
    _touch(root, "ENV/bin/python")
    (root / "external" / "ckcc-protocol").mkdir(parents=True)
    return root


def test_capabilities_declare_bip375(tmp_path: Path) -> None:
    jade = JadeAdapter(_jade_checkout(tmp_path / "jade"))
    upstream = SeedSignerAdapter(_seedsigner_checkout(tmp_path / "seedsigner"))
    coldcard = ColdcardAdapter(_coldcard_checkout(tmp_path / "coldcard"))

    assert jade.capabilities.supports(SuiteName.BIP375)
    assert upstream.capabilities.supports(SuiteName.BIP375)
    assert coldcard.capabilities.supports(SuiteName.BIP375)


def test_jade_plans_native_qemu_worker_and_tcp_test(tmp_path: Path) -> None:
    adapter = JadeAdapter(
        _jade_checkout(tmp_path / "jade"),
        python_executable="python-test",
    )

    test = adapter.plan_test(tmp_path / "artifacts")
    worker = adapter.plan_worker()

    assert test.argv == (
        "python-test",
        "test_jade.py",
        "--serialport",
        "tcp:localhost:30121",
    )
    assert worker.argv == (
        "python-test",
        "-u",
        "-m",
        "sp_interop.adapters.jade_worker",
    )
    assert worker.env["BIP375_JADE_CHECKOUT"] == str(adapter.firmware_dir)
    assert "BIP375_JADE_DOCKER" not in worker.env


def test_coldcard_plans_persistent_native_simulator_worker(tmp_path: Path) -> None:
    adapter = ColdcardAdapter(_coldcard_checkout(tmp_path / "coldcard"))

    worker = adapter.plan_worker()

    assert worker.argv == (
        str(adapter.firmware_dir / "ENV" / "bin" / "python"),
        "-u",
        "-m",
        "sp_interop.adapters.coldcard_psbt_worker",
    )
    assert worker.env["BIP375_COLDCARD_CHECKOUT"] == str(adapter.firmware_dir)
    assert worker.env["BIP375_COLDCARD_PYTHON"] == str(adapter.firmware_dir / "ENV" / "bin" / "python")


def test_seedsigner_plans_plain_bip375_worker(tmp_path: Path) -> None:
    adapter = SeedSignerAdapter(
        _seedsigner_checkout(tmp_path / "seedsigner"),
        python_executable="python-test",
    )

    plan = adapter.plan_test(tmp_path / "artifacts", {"CASE": "plain"})

    assert plan.argv == (
        "python-test",
        "-m",
        "pytest",
        "tests/test_silent_payments.py",
    )
    assert plan.env["CASE"] == "plain"
    worker = adapter.plan_worker()
    assert worker.argv[-2:] == ("--backend", "seedsigner")
    assert str(adapter.checkout_dir / "src") in worker.env["PYTHONPATH"]

    worker = adapter.plan_worker({"WORKER_CASE": "plain"})
    assert worker.argv == (
        "python-test",
        "-u",
        "-m",
        "sp_interop.adapters.signer_worker",
        "--backend",
        "seedsigner",
    )
    assert worker.env["PYTHONPATH"].split(os.pathsep)[0] == str(adapter.checkout / "src")
    assert worker.env["WORKER_CASE"] == "plain"


def test_runner_is_injected_and_receives_checkout_and_environment(tmp_path: Path) -> None:
    runner = RecordingRunner()
    checkout = _seedsigner_checkout(tmp_path / "seedsigner")
    adapter = SeedSignerAdapter(checkout, runner=runner)
    plan = adapter.plan_test(tmp_path / "artifacts", {"HARNESS_RUN": "unit"})

    result = adapter.run(plan)

    assert result.returncode == 0
    assert result.stdout == "passed\n"
    argv, kwargs = runner.calls[0]
    assert argv == list(plan.argv)
    assert kwargs["cwd"] == checkout.resolve()
    assert kwargs["env"]["HARNESS_RUN"] == "unit"
    assert kwargs["check"] is True


def test_invalid_checkout_fails_before_any_subprocess_runs(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="invalid checkout"):
        JadeAdapter(tmp_path)


def test_jade_plans_its_build_before_the_flash_image_exists(tmp_path: Path) -> None:
    root = tmp_path / "jade"
    _touch(root, "test_jade.py")
    (root / "jadepy").mkdir()
    with pytest.raises(ValueError, match="flash_image.bin"):
        JadeAdapter(root)

    plans = JadeAdapter(root, require_build=False).plan_build()

    assert [plan.name for plan in plans] == ["jade-switch-to-qemu", "jade-build", "jade-flash-image"]
    # switch_to.sh calls idf.py too, so every step runs in the ESP-IDF environment.
    assert plans[0].argv[2].endswith("./tools/switch_to.sh qemu --dev --ci")
    assert all('"$IDF_PATH/export.sh"' in plan.argv[2] for plan in plans)
    assert plans[2].argv[2].endswith("make_flash_img.sh build/flash_image.bin build/qemu_efuse.bin")


def test_seedsigner_install_keeps_the_harness_embit(tmp_path: Path) -> None:
    adapter = SeedSignerAdapter(_seedsigner_checkout(tmp_path / "ss"))

    assert "--no-deps" in adapter.plan_build()[0].argv


# Coldcard internal test

_FAKE_COLDCARD_PYTHON = """\
import json, os, subprocess, sys, time
from pathlib import Path

tmp = Path(os.environ["FAKE_TMP"])
if sys.argv[1] == "simulator.py":
    if os.environ.get("FAKE_SIM_EXIT"):
        print("simulator broke")
        sys.exit(3)
    # simulator.py starts coldcard-mpy in its own process group
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    (tmp / "mpy.pid").write_text(str(child.pid))
    (tmp / "cc-simulators" / str(os.getpid())).mkdir(parents=True)
    (tmp / f"ckcc-simulator-{os.getpid()}.sock").touch()
    time.sleep(60)
else:
    assert sys.argv[1:3] == ["-m", "pytest"], sys.argv
    (tmp / "pytest.env").write_text(json.dumps(
        {"argv": sys.argv, "PYSECP_SO": os.environ.get("PYSECP_SO"), "TMPDIR": os.environ.get("TMPDIR")}))
    junit = sys.argv[sys.argv.index("--junitxml") + 1]
    Path(junit).write_text(os.environ.get("FAKE_JUNIT", "<testsuites/>"))
    print("test_bip375_vectors.py::test_one PASSED")
    sys.exit(int(os.environ.get("FAKE_PYTEST_CODE", "0")))
"""


def _fake_built_coldcard(root: Path) -> Path:
    _coldcard_checkout(root)
    _touch(root, "unix/coldcard-mpy")
    python = root / "ENV" / "bin" / "python"
    python.write_text(f"#!{sys.executable}\n" + _FAKE_COLDCARD_PYTHON)
    python.chmod(0o755)
    return root


@pytest.fixture
def fake_tmp(tmp_path, monkeypatch):
    root = tmp_path / "tmp"
    root.mkdir()
    monkeypatch.setattr(coldcard, "SIMULATOR_TMP", root)
    monkeypatch.setenv("FAKE_TMP", str(root))
    # Another simulator's files: never touched.
    (root / "ckcc-simulator-1.sock").touch()
    (root / "cc-simulators" / "1").mkdir(parents=True)
    return root


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def _assert_cleaned(root: Path) -> None:
    mpy = int((root / "mpy.pid").read_text())
    for _ in range(50):
        if _gone(mpy):
            break
        time.sleep(0.05)
    assert _gone(mpy)
    assert sorted(p.name for p in root.glob("ckcc-simulator-*.sock")) == ["ckcc-simulator-1.sock"]
    assert sorted(p.name for p in (root / "cc-simulators").iterdir()) == ["1"]


def test_coldcard_plans_internal_test(tmp_path: Path) -> None:
    adapter = ColdcardAdapter(_coldcard_checkout(tmp_path / "coldcard"))
    python = str(adapter.firmware_dir / "ENV" / "bin" / "python")
    simulator = adapter.plan_simulator()
    assert simulator.argv == (python, "simulator.py", "--eff", "--set", "nfc=1", "--headless", "--segregate")
    assert simulator.cwd == adapter.firmware_dir / "unix"
    plan = adapter.plan_internal_test(Path("/tmp/ckcc-simulator-7.sock"), Path("/x/junit.xml"))
    assert plan.cwd == adapter.testing_dir
    assert plan.argv == (
        python, "-m", "pytest", "-p", "no:cacheprovider", "--assert=plain", "--sim", "--headless",
        "--sim-socket=/tmp/ckcc-simulator-7.sock",
        "-m", "not onetime and not veryslow and not manual",
        "--junitxml", "/x/junit.xml", *INTERNAL_TEST_MODULES,
    )


def test_coldcard_internal_test_env_sets_pysecp_only_when_unset(tmp_path: Path, monkeypatch) -> None:
    adapter = ColdcardAdapter(_coldcard_checkout(tmp_path / "coldcard"))
    secp = tmp_path / "libsecp256k1.dylib"
    monkeypatch.setattr(coldcard, "_HOMEBREW_SECP", secp)

    env = adapter.internal_test_env({"PATH": "/usr/bin"})
    assert "PYSECP_SO" not in env  # no library installed
    assert env["PATH"] == str(adapter.firmware_dir / "ENV" / "bin") + os.pathsep + "/usr/bin"
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"

    secp.touch()
    assert adapter.internal_test_env({})["PYSECP_SO"] == str(secp)
    assert adapter.internal_test_env({"PYSECP_SO": "/mine.so"})["PYSECP_SO"] == "/mine.so"


def test_parse_junit_counts_and_failure_reasons(tmp_path: Path) -> None:
    junit = tmp_path / "junit.xml"
    junit.write_text(
        '<testsuites><testsuite name="pytest">'
        '<testcase classname="test_a" name="test_ok"/>'
        '<testcase classname="test_a" name="test_bad"><failure message="AssertionError: nope">trace</failure></testcase>'
        '<testcase classname="test_b.TestX" name="test_err"><error message="">setup\nRuntimeError: boom</error></testcase>'
        '<testcase classname="test_b" name="test_skip"><skipped message="later"/></testcase>'
        "</testsuite></testsuites>"
    )
    assert parse_junit(junit) == {
        "counts": {"pass": 1, "fail": 1, "error": 1, "skip": 1},
        "failures": [
            {"test": "test_a::test_bad", "outcome": "fail", "reason": "AssertionError: nope"},
            {"test": "test_b.TestX::test_err", "outcome": "error", "reason": "RuntimeError: boom"},
        ],
    }
    junit.write_text('<testsuite><testcase classname="t" name="one"/></testsuite>')
    assert parse_junit(junit)["counts"] == {"pass": 1, "fail": 0, "error": 0, "skip": 0}


def test_coldcard_internal_test_stops_simulator_group_and_removes_only_its_files(
    tmp_path: Path, fake_tmp: Path, monkeypatch
) -> None:
    adapter = ColdcardAdapter(_fake_built_coldcard(tmp_path / "coldcard"))
    monkeypatch.setenv("FAKE_PYTEST_CODE", "1")
    monkeypatch.setenv("PYSECP_SO", "/mine.so")
    lines: list[str] = []
    code = adapter.run_internal_test(tmp_path / "junit.xml", on_line=lines.append)

    assert code == 1
    assert lines == ["test_bip375_vectors.py::test_one PASSED"]
    pytest_env = json.loads((fake_tmp / "pytest.env").read_text())
    assert pytest_env["PYSECP_SO"] == "/mine.so"
    assert pytest_env["TMPDIR"] == str(tmp_path)
    _assert_cleaned(fake_tmp)


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_coldcard_internal_test_cleans_up_on_sigterm_and_ctrl_c(tmp_path: Path, fake_tmp: Path, sig) -> None:
    adapter = ColdcardAdapter(_fake_built_coldcard(tmp_path / "coldcard"))
    before = signal.getsignal(sig)

    with pytest.raises(SystemExit) as exc:
        adapter.run_internal_test(tmp_path / "junit.xml", on_line=lambda _line: os.kill(os.getpid(), sig))

    assert exc.value.code == 2
    assert signal.getsignal(sig) is before
    _assert_cleaned(fake_tmp)


def test_coldcard_internal_test_reports_a_simulator_that_exits(
    tmp_path: Path, fake_tmp: Path, monkeypatch
) -> None:
    adapter = ColdcardAdapter(_fake_built_coldcard(tmp_path / "coldcard"))
    monkeypatch.setenv("FAKE_SIM_EXIT", "1")
    with pytest.raises(InteropError, match="exited with code 3:\nsimulator broke"):
        adapter.run_internal_test(tmp_path / "junit.xml")
    assert not (fake_tmp / "pytest.env").exists()


def test_coldcard_internal_test_requires_a_built_simulator(tmp_path: Path) -> None:
    adapter = ColdcardAdapter(_coldcard_checkout(tmp_path / "coldcard"))
    with pytest.raises(ConfigurationError, match="coldcard-mpy"):
        adapter.run_internal_test(tmp_path / "junit.xml")


def test_stop_simulator_removes_its_files_when_only_exited_processes_are_left(fake_tmp: Path, monkeypatch) -> None:
    def killpg(_pid: int, _sig: int) -> None:
        raise PermissionError("Operation not permitted")

    monkeypatch.setattr(coldcard.os, "killpg", killpg)
    simulator = subprocess.Popen([sys.executable, "-c", "pass"])
    simulator.wait()
    socket = coldcard.simulator_socket(simulator.pid)
    socket.touch()
    coldcard.stop_simulator(simulator)
    assert not socket.exists()
