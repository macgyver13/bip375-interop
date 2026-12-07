import json
import sys
from itertools import islice

import yaml

from sp_interop.core import config as harness_config
from sp_interop import cli, fuzz
from sp_interop.case import CaseSpec
from sp_interop.fuzz import stream
from sp_interop.manifest import Registry
from sp_interop.prevouts import ChainVerdict, OfflineBackend

from .test_hops import FAKE, SRC

SIGNER = ["global-share", "per-input-share", "co-owner", "sighash-default"]
ROLES = {
    "coord": (["create", "resolve"], ["label-recipient", "multi-recipient"]),
    "signer-a": (["contribute", "resolve", "sign"], SIGNER),
    "signer-b": (["contribute", "resolve", "sign"], SIGNER),
    "fin": (["finalize", "extract"], []),
    "judge-a": (["judge"], []),
    "judge-b": (["judge"], []),
    "tx-verify": (["judge"], []),
    "rcv": (["receive"], []),
}


def _repo(tmp_path, faults=None):
    (tmp_path / "providers").mkdir()
    for provider_id, (roles, features) in ROLES.items():
        env = {"PYTHONPATH": str(SRC), "FAKE_NAME": provider_id}
        if faults and provider_id in faults:
            env["FAKE_FAULTS"] = faults[provider_id]
        (tmp_path / "providers" / f"{provider_id}.yaml").write_text(yaml.safe_dump({
            "id": provider_id, "name": provider_id, "kind": "library", "checkout": None,
            "launch": {"argv": [sys.executable, str(FAKE)], "env": env},
            "roles": roles, "features": features}))
    config = tmp_path / "interop.yaml"
    config.write_text(f"artifact_root: {tmp_path / 'artifacts'}\ncheckouts: {{}}\n")
    return config


def _registry(tmp_path):
    return Registry.load(tmp_path, harness_config.load_config(tmp_path / "interop.yaml"))


def _report(summary):
    return json.loads(open(summary["report"]).read())


def test_fuzz_shrinks_a_planted_judge_fault_and_the_fault_replays_and_promotes(
        tmp_path, monkeypatch, capsys):
    config = _repo(tmp_path, faults={"judge-b": "judge:reject"})
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    code = cli.main(["--config", str(config), "fuzz", "--seed", "5", "--budget", "10m",
                     "--max-cases", "2"])
    captured = capsys.readouterr()
    assert code == 1, captured.err
    summary = json.loads(captured.out)
    report = _report(summary)
    assert report["mode"] == "fuzz" and report["fuzz"]["seed"] == 5
    assert report["fuzz"]["stopped"] == "max-cases"
    assert [case["id"] for case in report["cases"]] == ["fuzz-seed5-1", "fuzz-seed5-2"]
    for case in report["cases"]:
        assert case["findings"] and all(f["rule"] is None for f in case["findings"])
        shrunk = CaseSpec.from_dict(case["shrunk"]["spec"])
        assert 1 <= case["shrunk"]["attempts"] <= 20
        assert len(shrunk.outputs) <= len(case["spec"]["outputs"])
        assert len(shrunk.inputs) <= len(case["spec"]["inputs"])

    first = report["cases"][0]
    capsys.readouterr()
    code = cli.main(["--config", str(config), "replay", summary["report"], first["id"]])
    replayed = json.loads(capsys.readouterr().out)
    assert code == 1
    assert replayed["reproduced"] is True and replayed["status"] == first["status"]
    assert replayed["original_status"] == first["status"]

    assert cli.main(["promote", summary["report"], first["id"], "--name", "planted-judge"]) == 0
    path = tmp_path / "cases" / "pinned" / "planted-judge.yaml"
    promoted = CaseSpec.from_yaml(path)
    assert promoted.case_id == "planted-judge"
    assert promoted == CaseSpec.from_dict({**first["shrunk"]["spec"], "id": "planted-judge"})
    assert path.read_text().startswith("# Promoted from fuzz run ")

    capsys.readouterr()
    assert cli.main(["promote", summary["report"], first["id"], "--name", "planted-judge"]) == 2
    assert "already exists" in capsys.readouterr().err


def test_fuzz_regtest_sample_builds_one_backend_and_follows_the_stream(
        tmp_path, monkeypatch, capsys):
    config = _repo(tmp_path)
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    built = []

    class FakeRegtest(OfflineBackend):
        name = "regtest"

        def settle(self, tx, prevouts):
            return ChainVerdict(mempool=True, mined=True, reason="")

    def fake_backend_for(name, config=None):
        built.append(name)
        return FakeRegtest() if name == "regtest" else OfflineBackend()

    monkeypatch.setattr(fuzz, "backend_for", fake_backend_for)
    code = cli.main(["--config", str(config), "fuzz", "--seed", "2", "--budget", "10m",
                     "--max-cases", "4", "--regtest-sample", "0.5"])
    report = _report(json.loads(capsys.readouterr().out))
    assert code == 0
    flags = [d.regtest for d in islice(stream(_registry(tmp_path), 2, 0.5), 4)]
    assert [case["backend"] for case in report["cases"]] == [
        "regtest" if flag else "offline" for flag in flags]
    assert built.count("regtest") == (1 if any(flags) else 0)
    assert report["fuzz"]["regtest_sample"] == 0.5


def test_fuzz_rejects_a_bad_sample_and_chain_with_sample(tmp_path, monkeypatch, capsys):
    config = _repo(tmp_path)
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    assert cli.main(["--config", str(config), "fuzz", "--seed", "1", "--budget", "0s",
                     "--regtest-sample", "1.5"]) == 2
    assert "between 0 and 1" in capsys.readouterr().err
    assert cli.main(["--config", str(config), "fuzz", "--seed", "1", "--budget", "0s",
                     "--chain", "regtest", "--regtest-sample", "0.5"]) == 2

