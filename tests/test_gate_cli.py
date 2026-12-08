import json
import sys

import yaml

from sp_interop import cli
from sp_interop.generate import pairwise
from sp_interop.manifest import Registry

from .test_hops import FAKE, SRC

# The fake providers, with the features the constraint filter reads.
ROLES = {
    "coord": (["create", "resolve"], ["label-recipient", "multi-recipient"]),
    "signer-a": (["contribute", "resolve", "sign"],
                 ["global-share", "per-input-share", "co-owner", "sighash-default"]),
    "signer-b": (["contribute", "resolve", "sign"],
                 ["global-share", "per-input-share", "co-owner", "sighash-default"]),
    "fin": (["finalize", "extract"], []),
    "judge-a": (["judge"], []),
    "tx-verify": (["judge"], []),
    "rcv": (["receive"], []),
}


def _repo(tmp_path):
    (tmp_path / "providers").mkdir()
    for provider_id, (roles, features) in ROLES.items():
        env = {"PYTHONPATH": str(SRC), "FAKE_NAME": provider_id}
        (tmp_path / "providers" / f"{provider_id}.yaml").write_text(yaml.safe_dump({
            "id": provider_id, "name": provider_id, "kind": "library", "checkout": None,
            "launch": {"argv": [sys.executable, str(FAKE)], "env": env},
            "roles": roles, "features": features}))
    config = tmp_path / "interop.yaml"
    config.write_text(f"artifact_root: {tmp_path / 'artifacts'}\ncheckouts: {{}}\n")
    return config


def _registry(tmp_path):
    from sp_interop.core.config import load_config

    return Registry.load(tmp_path, load_config(tmp_path / "interop.yaml"))


def test_gate_dry_run_prints_cases_and_gaps_without_running(tmp_path, monkeypatch, capsys):
    config = _repo(tmp_path)
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    assert cli.main(["--config", str(config), "gate", "--project", "signer-a", "--dry-run"]) == 0
    out = json.loads(capsys.readouterr().out)
    expected = pairwise(_registry(tmp_path), "signer-a", 0)
    assert [case["id"] for case in out["cases"]] == [case.case_id for case in expected]
    assert out["gaps"] == []
    assert not (tmp_path / "artifacts").exists()


def test_gate_zero_budget_records_every_case_as_not_run(tmp_path, monkeypatch, capsys):
    config = _repo(tmp_path)
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    assert cli.main(["--config", str(config), "gate", "--project", "signer-a",
                     "--budget", "0s"]) == 0
    summary = json.loads(capsys.readouterr().out)
    report = json.loads(open(summary["report"]).read())
    total = len(pairwise(_registry(tmp_path), "signer-a", 0))
    assert report["mode"] == "gate" and report["cases"] == []
    assert report["summary"]["cases"] == 0
    assert len(report["summary"]["not_run"]) == total
    assert report["summary"]["not_run"][0] == "pairwise-1"


def test_gate_runs_every_case_and_reports_them(tmp_path, monkeypatch, capsys):
    config = _repo(tmp_path)
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    assert cli.main(["--config", str(config), "gate", "--project", "signer-a",
                     "--budget", "10m"]) == 0, capsys.readouterr().err
    summary = json.loads(capsys.readouterr().out)
    report = json.loads(open(summary["report"]).read())
    total = len(pairwise(_registry(tmp_path), "signer-a", 0))
    assert report["summary"]["cases"] == total
    assert report["summary"]["not_run"] == []
    assert report["summary"]["clean"] == total
    assert report["coverage"]["gaps"] == []
    assert summary["exit_code"] == 0


def test_gate_rejects_bad_budget_and_uninstalled_project(tmp_path, monkeypatch, capsys):
    config = _repo(tmp_path)
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    assert cli.main(["--config", str(config), "gate", "--project", "signer-a",
                     "--budget", "10x"]) == 2
    assert "budget" in capsys.readouterr().err
    assert cli.main(["--config", str(config), "gate", "--project", "nobody"]) == 2
