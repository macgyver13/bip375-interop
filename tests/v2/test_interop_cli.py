import json
import sys

import yaml

from sp_interop import cli, hops
from sp_interop.case import CaseSpec
from sp_interop.report import INTEROP_RUN_SCHEMA, INTEROP_RUN_TOP_LEVEL

from .test_hops import FAKE, ONE_GLOBAL, SRC, TWEAK

SIGNER_FEATURES = ["global-share", "per-input-share", "co-owner", "sighash-default", "resolve-signs"]
BASE_PROVIDERS = {
    "coord": (["create", "resolve"], ["label-recipient", "multi-recipient"]),
    "signer-a": (["contribute", "resolve", "sign"], SIGNER_FEATURES),
    "signer-b": (["contribute", "resolve", "sign"], SIGNER_FEATURES),
    "fin": (["finalize", "extract"], []),
    "judge-a": (["judge"], []),
    "judge-b": (["judge"], []),
    "tx-verify": (["judge"], []),
    "rcv": (["receive"], []),
}


def _repo(tmp_path, *, faults=None, include_spender=False):
    (tmp_path / "providers").mkdir(parents=True)
    providers = dict(BASE_PROVIDERS)
    if include_spender:
        providers["spender"] = (["spend"], ["bip376"])
    for provider_id, (roles, features) in providers.items():
        env = {"PYTHONPATH": str(SRC), "FAKE_NAME": provider_id}
        if faults and provider_id in faults:
            env["FAKE_FAULTS"] = faults[provider_id]
        (tmp_path / "providers" / f"{provider_id}.yaml").write_text(yaml.safe_dump({
            "id": provider_id,
            "name": provider_id,
            "kind": "library",
            "checkout": None,
            "launch": {"argv": [sys.executable, str(FAKE)], "env": env},
            "roles": roles,
            "features": features,
        }))
    config = tmp_path / "interop.yaml"
    config.write_text(f"artifact_root: {tmp_path / 'artifacts'}\ncheckouts: {{}}\n")
    spec = tmp_path / "case.yaml"
    spec.write_text(ONE_GLOBAL)
    return config, spec


def test_interop_run_yaml_emits_canonical_schema_and_progress(tmp_path, monkeypatch, capsys):
    config, spec = _repo(tmp_path)
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    code = cli.main([
        "--config", str(config),
        "interop", "run", str(spec),
        "--json", "--progress-json",
    ])
    out, err = capsys.readouterr()
    assert code == 0, err
    summary = json.loads(out)
    assert summary["exit_code"] == 0
    assert summary["overview"] == {"verdict": "explained"}
    assert summary["status"] == "clean"

    events = [json.loads(line) for line in err.splitlines()]
    assert all("ts" in event for event in events)
    assert events[-1]["event"] == "run_done"
    assert events[-1]["run_id"] == summary["run_id"]
    assert events[-1]["exit_code"] == 0

    report = json.loads(open(summary["report"]).read())
    assert report["schema"] == INTEROP_RUN_SCHEMA
    assert set(INTEROP_RUN_TOP_LEVEL) <= set(report)
    assert report["mode"] == "run"
    assert report["backend"] == "offline"
    assert report["fuzz"] is None
    assert report["replay_of"] is None
    assert report["coverage_gaps"] == []
    assert report["summary"]["not_run"] == []
    assert report["projects"]["coord"]["installed"] is True
    assert report["projects"]["coord"]["implementation"]["name"] == "coord"
    assert "source_revision" in report["projects"]["coord"]["implementation"]

    case = report["cases"][0]
    assert case["backend"] == "offline"
    assert case["shrunk"] is None
    gt = case["ground_truth"]
    assert len(gt["txid"]) == 64
    assert gt["script"]["provider"] == "tx-verify"
    assert gt["script"]["verdict"] == "valid"
    assert gt["receivers"][0]["verdict"] == "found"
    assert gt["receivers"][0]["outputs"] == [
        {"recipient": "rcpt-1", "vout": 0, "amount_sat": 99000, "label": None}
    ]
    for hop in case["hops"]:
        for key in ("n", "kind", "phase", "role", "operation", "provider", "participant",
                    "stage", "status", "reason", "artifact", "psbt_diff", "invariants", "votes"):
            assert key in hop
        for vote in hop["votes"]:
            assert "rule_ids" in vote
    assert case["hops"][1]["psbt_diff"]["added"]


def test_interop_run_adhoc_multi_signer_and_spend(tmp_path, monkeypatch, capsys):
    config, _ = _repo(tmp_path, include_spender=True)
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(hops, "scan_tweak", lambda *args: TWEAK)

    code = cli.main([
        "--config", str(config),
        "interop", "run",
        "--coordinator", "coord",
        "--signer", "signer-a", "signer-b",
        "--resolver", "coordinator",
        "--finalizer", "fin",
        "--extractor", "fin",
        "--receiver", "rcv",
        "--spend", "spender",
        "--input-type", "p2tr-keypath",
        "--sighash", "default",
        "--json",
    ])
    out, err = capsys.readouterr()
    assert code == 0, err
    summary = json.loads(out)
    report = json.loads(open(summary["report"]).read())
    assert report["schema"] == INTEROP_RUN_SCHEMA
    case = report["cases"][0]
    assert case["status"] == "clean"
    assert case["spec"]["suite"] == "bip376"
    assert [p["provider"] for p in case["spec"]["participants"]] == ["signer-a", "signer-b"]
    assert case["spec"]["resolver"] == "coordinator"
    assert case["ground_truth"]["spend"]["verdict"] == "spent"
    assert case["ground_truth"]["spend"]["tx"]


def test_interop_run_adhoc_defaults_and_argument_errors(tmp_path, monkeypatch, capsys):
    config, spec = _repo(tmp_path)
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)

    # Defaults for finalizer, extractor, and receivers come from the installed registry.
    code = cli.main([
        "--config", str(config),
        "interop", "run",
        "--coordinator", "coord",
        "--signer", "signer-a",
        "--json",
    ])
    out, err = capsys.readouterr()
    assert code == 0, err
    report = json.loads(open(json.loads(out)["report"]).read())
    case_spec = report["cases"][0]["spec"]
    assert case_spec["finalizer"] == "fin"
    assert case_spec["extractor"] == "fin"
    assert case_spec["receivers"] == ["rcv"]

    # Combining YAML and ad-hoc flags is rejected with exit code 2.
    assert cli.main([
        "--config", str(config), "interop", "run", str(spec), "--coordinator", "coord",
    ]) == 2
    assert "cannot combine" in capsys.readouterr().err

    # Missing both YAML and ad-hoc flags is rejected with exit code 2.
    assert cli.main(["--config", str(config), "interop", "run"]) == 2
    assert "CASE_SPEC.yaml" in capsys.readouterr().err

    # Missing --signer is rejected with exit code 2.
    assert cli.main(["--config", str(config), "interop", "run", "--coordinator", "coord"]) == 2
    assert "--signer" in capsys.readouterr().err


def test_interop_gate_and_spend_filter(tmp_path, monkeypatch, capsys):
    config, _ = _repo(tmp_path, include_spender=False)
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)

    assert cli.main([
        "--config", str(config), "interop", "gate", "--project", "signer-a", "--spend", "--dry-run",
    ]) == 2
    assert "--spend requested" in capsys.readouterr().err

    config_spend, _ = _repo(tmp_path / "with-spend", include_spender=True)
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path / "with-spend")
    assert cli.main([
        "--config", str(config_spend),
        "interop", "gate", "--project", "signer-a", "--spend", "--dry-run", "--json",
    ]) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["cases"]
    assert all(case.get("spend") is not None for case in dry["cases"])

    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    code = cli.main([
        "--config", str(config),
        "interop", "gate", "--project", "signer-a", "--budget", "0s", "--json", "--progress-json",
    ])
    out, err = capsys.readouterr()
    assert code == 0, err
    summary = json.loads(out)
    assert summary["overview"] == {"verdict": "explained"}
    events = [json.loads(line) for line in err.splitlines()]
    assert events[-1]["event"] == "run_done"
    report = json.loads(open(summary["report"]).read())
    assert report["schema"] == INTEROP_RUN_SCHEMA
    assert report["mode"] == "gate"
    assert report["summary"]["not_run"]


def test_interop_fuzz_replay_promote_and_export_stub(tmp_path, monkeypatch, capsys):
    config, _ = _repo(tmp_path, faults={"judge-b": "judge:reject"})
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)

    code = cli.main([
        "--config", str(config),
        "interop", "fuzz", "--seed", "5", "--budget", "10m", "--max-cases", "1",
        "--chain", "offline", "--json", "--progress-json",
    ])
    out, err = capsys.readouterr()
    assert code == 1, err
    fuzz_summary = json.loads(out)
    assert fuzz_summary["overview"] == {"verdict": "new"}
    assert json.loads(err.splitlines()[-1])["event"] == "run_done"
    fuzz_report = json.loads(open(fuzz_summary["report"]).read())
    assert fuzz_report["schema"] == INTEROP_RUN_SCHEMA
    assert fuzz_report["fuzz"]["seed"] == 5
    case_id = fuzz_report["cases"][0]["id"]

    code = cli.main([
        "--config", str(config),
        "interop", "replay", fuzz_summary["report"], case_id,
        "--chain", "offline", "--json", "--progress-json",
    ])
    out, err = capsys.readouterr()
    assert code == 1, err
    replay_summary = json.loads(out)
    assert replay_summary["reproduced"] is True
    assert json.loads(err.splitlines()[-1])["event"] == "run_done"
    replay_report = json.loads(open(replay_summary["report"]).read())
    assert replay_report["schema"] == INTEROP_RUN_SCHEMA
    assert replay_report["replay_of"] == {"run_id": fuzz_report["run_id"], "case": case_id}

    code = cli.main([
        "--config", str(config),
        "interop", "promote", fuzz_summary["report"], case_id,
        "--name", "promoted-from-interop", "--json",
    ])
    out, _ = capsys.readouterr()
    assert code == 0
    promoted = json.loads(out)
    assert promoted["spec"] == "shrunk"
    assert CaseSpec.from_yaml(tmp_path / "cases" / "pinned" / "promoted-from-interop.yaml").case_id == "promoted-from-interop"

    code = cli.main([
        "--config", str(config),
        "interop", "export-finding", fuzz_summary["report"], case_id,
        "--format", "bip-vector",
    ])
    out, err = capsys.readouterr()
    assert code == 0, err
    entry = json.loads(out)
    assert set(entry) == {"description", "task", "psbt", "supplementary"}
    assert entry["supplementary"]["interop"]["case"] == case_id
