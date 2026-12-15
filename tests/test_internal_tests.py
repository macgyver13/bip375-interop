from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from sp_interop import internal_tests
from sp_interop.core.errors import ConfigurationError


def test_run_pytest_streams_output_and_returns_the_exit_code(tmp_path: Path) -> None:
    lines: list[str] = []
    script = "import sys; print('collected 2 items'); print('1 failed'); sys.exit(1)"
    code = internal_tests.run_pytest([sys.executable, "-c", script], tmp_path, dict(os.environ), lines.append)
    assert code == 1
    assert lines == ["collected 2 items", "1 failed"]


def test_krux_names_the_submodules_it_needs(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="git submodule update --init --depth 1 firmware/MaixPy"):
        internal_tests.INTERNAL_TESTS["krux"].run(tmp_path, tmp_path / "junit.xml", None)


def test_seedsigner_needs_its_own_venv(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="SeedSigner's venv"):
        internal_tests.INTERNAL_TESTS["seedsigner"].run(tmp_path, tmp_path / "junit.xml", None)
