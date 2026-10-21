import json
from pathlib import Path

import pytest

from sp_interop import cli

SRC = Path(__file__).resolve().parents[2] / "src"


def _repo(tmp_path):
    (tmp_path / "providers").mkdir()
    (tmp_path / "providers/fake.yaml").write_text(
        "id: fake\nname: Fake\nkind: library\nkit: true\ncheckout: null\n"
        "launch: {module: fakeprov}\nroles: [judge, receive]\n")
    (tmp_path / "providers/gone.yaml").write_text(
        "id: gone\nname: Gone\nkind: device\ncheckout: gone\n"
        "launch: {module: goneprov}\nroles: [sign]\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src/fakeprov.py").write_text(
        "from sp_interop.contract import serve\n"
        "serve({'hello': lambda p: {'capabilities': {'operations': ['hello', 'judge']}}},"
        " {'name': 'fake', 'version': '1'})\n")
    config = tmp_path / "interop.yaml"
    config.write_text("checkouts: {}\n")
    return config


def test_providers_json_with_hello(tmp_path, monkeypatch, capsys):
    config = _repo(tmp_path)
    # The fake provider runs with PYTHONPATH=<repo>/src and imports the real packages.
    for package in ("sp_interop", "bip375_interop"):
        (tmp_path / "src" / package).symlink_to(SRC / package)
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    assert cli.main(["--config", str(config), "providers", "--json", "--hello"]) == 0
    data = json.loads(capsys.readouterr().out)["providers"]
    assert data["gone"]["installed"] is False
    assert data["gone"]["reason"] == "checkout gone not configured"
    assert "hello" not in data["gone"]
    fake = data["fake"]
    assert fake["installed"] and fake["kit"]
    assert fake["hello"]["status"] == "ok"
    assert fake["hello"]["implementation"] == {"name": "fake", "version": "1"}
    assert fake["hello"]["missing_roles"] == ["receive"]


def test_providers_text(tmp_path, monkeypatch, capsys):
    config = _repo(tmp_path)
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    assert cli.main(["--config", str(config), "providers"]) == 0
    out = capsys.readouterr().out
    assert "fake" in out and "not installed (checkout gone not configured)" in out


def test_bad_config_is_a_setup_failure(tmp_path, capsys):
    assert cli.main(["--config", str(tmp_path / "missing.yaml"), "providers"]) == 2


@pytest.mark.parametrize("argv", [
    ["gate", "--project", "btclib"],
    ["fuzz", "--seed", "1", "--budget", "5m"], ["init", "--kit"], ["replay", "r.json", "c-1"],
])
def test_later_milestones_exit_2(argv, capsys):
    assert cli.main(argv) == 2
    assert "not implemented in this milestone" in capsys.readouterr().err


def test_psbtlab_flag_is_global():
    assert cli._parser().parse_args(["--psbtlab", "providers"]).psbtlab is True
    assert cli._parser().parse_args(["providers"]).psbtlab is False
