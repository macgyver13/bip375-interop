import json
import sys

import yaml

from sp_interop import cli

from .test_hops import FAKE, ONE_GLOBAL, ROLES, SRC


def _repo(tmp_path, faults=None):
    (tmp_path / "providers").mkdir()
    for provider_id, roles in ROLES.items():
        env = {"PYTHONPATH": str(SRC), "FAKE_NAME": provider_id}
        if faults and provider_id in faults:
            env["FAKE_FAULTS"] = faults[provider_id]
        (tmp_path / "providers" / f"{provider_id}.yaml").write_text(yaml.safe_dump({
            "id": provider_id, "name": provider_id, "kind": "library", "checkout": None,
            "launch": {"argv": [sys.executable, str(FAKE)], "env": env}, "roles": roles}))
    config = tmp_path / "interop.yaml"
    config.write_text(f"artifact_root: {tmp_path / 'artifacts'}\ncheckouts: {{}}\n")
    spec = tmp_path / "case.yaml"
    spec.write_text(ONE_GLOBAL)
    return config, spec


def test_case_run_end_to_end(tmp_path, monkeypatch, capsys):
    config, spec = _repo(tmp_path)
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    code = cli.main(["--config", str(config), "case", "run", str(spec), "--progress-json"])
    out, err = capsys.readouterr()
    assert code == 0, err
    summary = json.loads(out)
    assert summary["status"] == "clean" and summary["exit_code"] == 0
    events = [json.loads(line) for line in err.splitlines()]
    assert [e["event"] for e in events] == ["hop"] * 5 + ["case"]
    report = json.loads(open(summary["report"]).read())
    assert report["mode"] == "case" and report["backend"] == "offline"
    assert report["summary"]["clean"] == 1
    assert report["providers"]["coord"]["implementation"]["name"] == "coord"
    assert report["providers"]["coord"]["missing_roles"] == []
    run_dir = tmp_path / "artifacts" / "runs" / summary["run_id"]
    assert (run_dir / "report.html").exists()
    assert (run_dir / report["cases"][0]["id"] / "final.tx").exists()


def test_case_run_finding_rules_and_judges_override(tmp_path, monkeypatch, capsys):
    config, spec = _repo(tmp_path, faults={"judge-b": "judge:reject"})
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    assert cli.main(["--config", str(config), "case", "run", str(spec)]) == 1
    assert cli.main(["--config", str(config), "case", "run", str(spec),
                     "--judges", "judge-a"]) == 0
    (tmp_path / "findings.yaml").write_text(
        "rules:\n  - {id: fake-b, class: judge-split, reason: 'judge-b rejects', status: known}\n")
    capsys.readouterr()
    assert cli.main(["--config", str(config), "case", "run", str(spec)]) == 0
    report = json.loads(open(json.loads(capsys.readouterr().out)["report"]).read())
    assert {f["rule"] for f in report["cases"][0]["findings"]} == {"fake-b"}


def test_case_run_missing_provider_is_a_setup_failure(tmp_path, monkeypatch, capsys):
    config, spec = _repo(tmp_path)
    spec.write_text(ONE_GLOBAL.replace("finalizer: fin", "finalizer: nowhere"))
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    assert cli.main(["--config", str(config), "case", "run", str(spec)]) == 2
    assert "nowhere (no manifest)" in capsys.readouterr().err
