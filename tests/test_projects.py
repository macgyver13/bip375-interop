"""Unit tests for canonical ``sp-interop projects`` workflows and truthful revisions."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from sp_interop import cli
from sp_interop.core.config import load_config
from sp_interop.manifest import Registry
from sp_interop.adapters.spdk import spdk_patch_args
from sp_interop.core.psbt_maps import PsbtEntry, PsbtMap, PsbtV2
from sp_interop.core.stamp import Source, read_revisions, record as record_stamp, stamp_path
from sp_interop.projects import (
    PROJECTS_SCHEMA,
    projects_build,
    projects_check,
    projects_revisions,
    projects_status,
    projects_switch,
)


def _run(cmd: list[str], cwd: Path, env: dict[str, str] | None = None) -> str:
    full_env = {**os.environ, **(env or {})}
    done = subprocess.run(cmd, cwd=str(cwd), env=full_env, capture_output=True, text=True, check=True)
    return done.stdout.strip()


def _init_git_repo(path: Path, files: dict[str, str], message: str = "initial commit") -> str:
    path.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], path)
    _run(["git", "config", "user.name", "Test User"], path)
    _run(["git", "config", "user.email", "test@example.invalid"], path)
    for rel, content in files.items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    _run(["git", "add", "."], path)
    _run(["git", "commit", "-m", message], path)
    return _run(["git", "rev-parse", "HEAD"], path)


def _git_commit(path: Path, files: dict[str, str], message: str) -> str:
    for rel, content in files.items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    _run(["git", "add", "."], path)
    _run(["git", "commit", "-m", message], path)
    return _run(["git", "rev-parse", "HEAD"], path)


def _minimal_psbt_b64() -> str:
    def _m(*fields):
        return PsbtMap(tuple(PsbtEntry(bytes(k), bytes(v)) for k, v in fields))

    raw = PsbtV2(
        _m((b"\x02", b"\x02\x00\x00\x00"), (b"\x04", b"\x01"), (b"\x05", b"\x01"), (b"\xfb", b"\x02\x00\x00\x00")),
        (_m((b"\x0e", b"\x11" * 32), (b"\x0f", b"\x00\x00\x00\x00")),),
        (_m((b"\x03", (1000).to_bytes(8, "little")), (b"\x04", b"\x51\x20" + b"\x22" * 32)),),
    ).serialize()
    return base64.b64encode(raw).decode()


def _write_fake_judge_provider(path: Path, *, verdict: str = "accept", omit_judge_op: bool = False,
                               role: str = "judge") -> Path:
    """A provider that judges, or with role="finalize" returns the PSBT it is given."""

    ops = ["hello"] if omit_judge_op else ["hello", role]
    roles = [] if omit_judge_op else [role]
    script = f"""
import json, os, subprocess, sys
from pathlib import Path

checkout = Path(os.environ.get("SP_INTEROP_CHECKOUT", ""))
rev = os.environ.get("SP_INTEROP_SOURCE_REVISION")
if not rev and checkout.is_dir() and (checkout / ".git").exists():
    done = subprocess.run(["git", "-C", str(checkout), "rev-parse", "HEAD"], capture_output=True, text=True)
    if done.returncode == 0:
        rev = done.stdout.strip()
impl = {{"name": "fake-judge", "version": "1.0.0", "sourceRevision": rev, "artifactDigest": None}}

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    op = req.get("operation")
    rid = req.get("id")
    if op == "hello":
        reply = {{
            "protocol": "sp-interop.provider/0.1",
            "id": rid,
            "implementation": impl,
            "status": "ok",
            "output": {{
                "capabilities": {{
                    "operations": {ops!r},
                    "roles": {roles!r},
                    "psbtVersions": [2],
                    "scriptTypes": [],
                    "features": [],
                }}
            }},
        }}
    elif op == "judge":
        reply = {{
            "protocol": "sp-interop.provider/0.1",
            "id": rid,
            "implementation": impl,
            "status": "ok",
            "output": {{"verdict": {verdict!r}, "reason": "fake"}},
        }}
    elif op == "finalize":
        reply = {{
            "protocol": "sp-interop.provider/0.1",
            "id": rid,
            "implementation": impl,
            "status": "ok",
            "output": {{"psbt": req["payload"]["psbt"]}},
        }}
    else:
        reply = {{
            "protocol": "sp-interop.provider/0.1",
            "id": rid,
            "implementation": impl,
            "status": "unsupported",
            "error": {{"class": "unsupported", "message": str(op)}},
        }}
    print(json.dumps(reply), flush=True)
"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(script)
    return path


def _make_harness_repo(tmp_path: Path, checkouts: dict[str, dict], providers: dict[str, dict]) -> tuple[Path, Path]:
    repo = tmp_path / "harness"
    (repo / "providers").mkdir(parents=True)
    real_src = Path(__file__).resolve().parents[1] / "src"
    (repo / "src").symlink_to(real_src)
    for pid, manifest in providers.items():
        (repo / "providers" / f"{pid}.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False))
    config = repo / "interop.yaml"
    config.write_text(yaml.safe_dump({
        "artifact_root": str(tmp_path / "artifacts"),
        "checkouts": checkouts,
    }, sort_keys=False))
    return repo, config


# status and truthful revision detection


def test_projects_status_schema_and_truthful_mismatches(tmp_path, monkeypatch, capsys):
    spdk_repo = tmp_path / "spdk"
    spdk_rev = _init_git_repo(spdk_repo, {"src/lib.rs": "pub fn f() {}\n"})
    seedsigner_repo = tmp_path / "seedsigner"
    seedsigner_rev = _init_git_repo(seedsigner_repo, {"src/main.py": "print('hi')\n"})
    gen_repo = tmp_path / "bip375-test-generator"
    gen_rev = _init_git_repo(gen_repo, {"bip375_test_vectors.json": "{}\n"})

    target_dir = tmp_path / "rust-target"
    spdk_bin = target_dir / "release" / "spdk-cli"
    spdk_coord_bin = target_dir / "release" / "spdk-coordinator"
    spdk_bin.parent.mkdir(parents=True)
    spdk_bin.write_bytes(b"fake-spdk-cli")
    spdk_coord_bin.write_bytes(b"fake-spdk-coord")

    monkeypatch.setenv("CARGO_TARGET_DIR", str(target_dir))

    pinned_rev = "1" * 40
    repo, config = _make_harness_repo(
        tmp_path,
        checkouts={
            "spdk": {"path": str(spdk_repo)},
            "embit": {"path": str(tmp_path / "missing-embit")},
            "seedsigner": {"path": str(seedsigner_repo)},
            "bip375-test-generator": {"path": str(gen_repo)},
        },
        providers={
            "spdk": {
                "id": "spdk",
                "name": "SPDK / rust-psbt",
                "kind": "library",
                "kit": True,
                "checkout": "spdk",
                "launch": {"module": "sp_interop.providers.spdk"},
                "roles": ["judge"],
            },
            "embit": {
                "id": "embit",
                "name": "embit",
                "kind": "library",
                "kit": False,
                "checkout": "embit",
                "launch": {"module": "sp_interop.providers.embit", "env": {"SP_INTEROP_CHECKOUT": "{checkout}"}},
                "roles": ["judge"],
            },
            "seedsigner": {
                "id": "seedsigner",
                "name": "SeedSigner",
                "kind": "device",
                "kit": False,
                "checkout": "seedsigner",
                "launch": {"module": "sp_interop.providers.seedsigner"},
                "roles": ["resolve"],
            },
        },
    )
    # Create a spdk-cli/Cargo.lock pinning a different revision from spdk_repo HEAD.
    _init_git_repo(
        repo,
        {
            "spdk-cli/Cargo.lock": (
                f'[[package]]\nname = "psbt"\nsource = "git+https://github.com/example/spdk#{pinned_rev}"\n'
            ),
            "spdk-coordinator/Cargo.toml": '[package]\nname = "spdk-coordinator"\n',
        },
        message="add spdk crates",
    )
    import sp_interop.source as source_mod

    monkeypatch.setattr(cli, "REPO_ROOT", repo)
    monkeypatch.setattr(source_mod, "REPO", repo)

    assert cli.main(["--config", str(config), "projects", "status", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["schema"] == PROJECTS_SCHEMA
    assert out["action"] == "status"

    # spdk: Cargo.lock pin differs from checkout HEAD -> mismatch!
    spdk_item = out["projects"]["spdk"]
    assert spdk_item["checkout"]["head_revision"] == spdk_rev
    assert spdk_item["checkout"]["vcs"] == "git"
    assert spdk_item["tested"]["runs_revision"] == pinned_rev
    assert spdk_item["tested"]["revision_matches_checkout"] is False
    assert "spdk-cli/Cargo.toml pin" in spdk_item["tested"]["mismatch_reason"]

    # embit: configured checkout is missing -> installed=False and mismatch reported truthfully.
    embit_item = out["projects"]["embit"]
    assert embit_item["installed"] is False
    assert embit_item["tested"]["revision_matches_checkout"] is False
    assert "missing" in embit_item["tested"]["mismatch_reason"]

    # seedsigner: runs directly from its configured checkout via isolated worker.
    ss_item = out["projects"]["seedsigner"]
    assert ss_item["checkout"]["head_revision"] == seedsigner_rev
    assert ss_item["tested"]["runs_revision"] == seedsigner_rev
    assert ss_item["tested"]["revision_matches_checkout"] is True
    assert ss_item["tested"]["mismatch_reason"] is None

    # Now write a build stamp for spdk matching the local checkout HEAD.
    record_stamp(
        spdk_bin,
        {"crate": Source(repo, ("spdk-cli",)), "checkout": Source(spdk_repo)},
        revisions={"spdk": spdk_rev},
    )
    record_stamp(
        spdk_coord_bin,
        {"crate": Source(repo, ("spdk-coordinator",)), "checkout": Source(spdk_repo)},
        revisions={"spdk": spdk_rev},
    )
    assert cli.main(["--config", str(config), "projects", "status", "spdk", "--json"]) == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["projects"]["spdk"]["tested"]["runs_revision"] == spdk_rev
    assert out2["projects"]["spdk"]["tested"]["revision_matches_checkout"] is True
    assert out2["projects"]["spdk"]["build"]["stale"] is False

    # Mutate a source file in spdk_repo -> stale build & changed_since_build detected.
    (spdk_repo / "src/lib.rs").write_text("pub fn f() { let _ = 1; }\n")
    assert cli.main(["--config", str(config), "projects", "status", "spdk", "--json"]) == 0
    out3 = json.loads(capsys.readouterr().out)
    assert out3["projects"]["spdk"]["build"]["stale"] is True
    assert any(c["path"].endswith("src/lib.rs") for c in out3["projects"]["spdk"]["build"]["changed_since_build"])
    assert out3["projects"]["spdk"]["tested"]["revision_matches_checkout"] is False

    # Vector-only checkout inspection works via both canonical name and alias "generator".
    assert cli.main(["--config", str(config), "projects", "status", "generator", "--json"]) == 0
    gen_out = json.loads(capsys.readouterr().out)
    assert "bip375-test-generator" in gen_out["projects"]
    gen_item = gen_out["projects"]["bip375-test-generator"]
    assert gen_item["kind"] == "vectors"
    assert gen_item["checkout"]["head_revision"] == gen_rev


def test_projects_status_hello_probes_provider(tmp_path, monkeypatch, capsys):
    provider_repo = tmp_path / "myprov"
    rev = _init_git_repo(provider_repo, {"code.py": "x = 1\n"})
    shim = _write_fake_judge_provider(tmp_path / "fake_judge.py")
    repo, config = _make_harness_repo(
        tmp_path,
        checkouts={"myprov": {"path": str(provider_repo)}},
        providers={
            "myprov": {
                "id": "myprov",
                "name": "My Provider",
                "kind": "library",
                "checkout": "myprov",
                "launch": {
                    "argv": [sys.executable, str(shim)],
                    "env": {"SP_INTEROP_CHECKOUT": "{checkout}"},
                },
                "roles": ["judge"],
            },
        },
    )
    monkeypatch.setattr(cli, "REPO_ROOT", repo)

    assert cli.main(["--config", str(config), "projects", "status", "myprov", "--hello", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    item = out["projects"]["myprov"]
    assert item["hello"]["status"] == "ok"
    assert item["hello"]["operations"] == ["hello", "judge"]
    assert item["hello"]["missing_roles"] == []
    assert item["tested"]["runs_revision"] == rev
    assert item["tested"]["revision_matches_checkout"] is True


# revisions (git and jj)


def test_projects_revisions_git_branches_tags_pr_refs_and_limit(tmp_path, monkeypatch, capsys):
    git_repo = tmp_path / "bips"
    c1 = _init_git_repo(git_repo, {"file.txt": "v1\n"}, message="first commit")
    _run(["git", "tag", "v1.0"], git_repo)
    _run(["git", "checkout", "-b", "feat/bip375"], git_repo)
    c2 = _git_commit(git_repo, {"file.txt": "v2\n"}, message="feature commit")
    _run(["git", "update-ref", "refs/pull/42/head", c2], git_repo)
    _run(["git", "checkout", "main"], git_repo)
    c3 = _git_commit(git_repo, {"file.txt": "v3\n"}, message="main head")

    repo, config = _make_harness_repo(
        tmp_path,
        checkouts={"bip375-reference": {"path": str(git_repo)}},
        providers={
            "bip375-reference": {
                "id": "bip375-reference",
                "name": "BIP-375 reference",
                "kind": "validator",
                "checkout": "bip375-reference",
                "launch": {"module": "sp_interop.providers.reference"},
                "roles": ["judge"],
            },
        },
    )
    monkeypatch.setattr(cli, "REPO_ROOT", repo)

    # Alias "bips" resolves to bip375-reference checkout.
    assert cli.main(["--config", str(config), "projects", "revisions", "bips", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["schema"] == PROJECTS_SCHEMA
    assert out["action"] == "revisions"
    assert out["vcs"] == "git"
    assert out["current"]["commit"] == c3
    assert out["current"]["label"] == "main"

    refs = {(r["kind"], r["ref"]): r["commit"] for r in out["revisions"]}
    assert refs[("branch", "main")] == c3
    assert refs[("branch", "feat/bip375")] == c2
    assert refs[("tag", "v1.0")] == c1
    assert any(r["kind"] == "pr" and r["commit"] == c2 for r in out["revisions"])
    assert all(r["date"].endswith("Z") for r in out["revisions"] if r["date"])

    # --limit truncates cleanly.
    assert cli.main(["--config", str(config), "projects", "revisions", "bips", "--limit", "2", "--json"]) == 0
    limited = json.loads(capsys.readouterr().out)
    assert len(limited["revisions"]) == 2


@pytest.mark.skipif(shutil.which("jj") is None, reason="jj binary not installed")
def test_projects_revisions_and_switch_jj_repo(tmp_path, monkeypatch, capsys):
    jj_repo = tmp_path / "jj-bips"
    _init_git_repo(jj_repo, {"file.txt": "v1\n"}, message="first")
    _run(["jj", "git", "init", "--colocate"], jj_repo)
    _run(["jj", "config", "set", "--repo", "user.name", "Test User"], jj_repo)
    _run(["jj", "config", "set", "--repo", "user.email", "test@example.invalid"], jj_repo)
    _run(["jj", "bookmark", "create", "base-bm", "-r", "@-"], jj_repo)
    base_commit = _run(["jj", "log", "-r", "base-bm", "--no-graph", "-T", "commit_id"], jj_repo)

    (jj_repo / "file.txt").write_text("v2\n")
    _run(["jj", "describe", "-m", "second commit"], jj_repo)
    _run(["jj", "bookmark", "create", "tip-bm", "-r", "@"], jj_repo)
    tip_commit = _run(["jj", "log", "-r", "tip-bm", "--no-graph", "-T", "commit_id"], jj_repo)
    # Create an empty working copy on top of tip-bm.
    _run(["jj", "new", "tip-bm"], jj_repo)

    repo, config = _make_harness_repo(
        tmp_path,
        checkouts={"bip375-reference": {"path": str(jj_repo)}},
        providers={
            "bip375-reference": {
                "id": "bip375-reference",
                "name": "BIP-375 reference",
                "kind": "validator",
                "checkout": "bip375-reference",
                "launch": {"module": "sp_interop.providers.reference"},
                "roles": ["judge"],
            },
        },
    )
    monkeypatch.setattr(cli, "REPO_ROOT", repo)

    assert cli.main(["--config", str(config), "projects", "revisions", "bips", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["vcs"] == "jj"
    assert out["current"]["change_id"]
    refs = {r["ref"]: r for r in out["revisions"]}
    assert "base-bm" in refs and refs["base-bm"]["commit"] == base_commit
    assert "tip-bm" in refs and refs["tip-bm"]["commit"] == tip_commit
    assert not any(r["ref"].endswith("@git") for r in out["revisions"])

    # Clean switch to base-bm succeeds.
    assert cli.main(["--config", str(config), "projects", "switch", "bips", "base-bm", "--json"]) == 0
    switched = json.loads(capsys.readouterr().out)
    assert switched["action"] == "switch"
    assert switched["resolved_revision"] == base_commit
    assert (jj_repo / "file.txt").read_text() == "v1\n"

    # Dirty working tree refuses switch with exit code 2 unless --force is passed.
    (jj_repo / "file.txt").write_text("dirty edit\n")
    assert cli.main(["--config", str(config), "projects", "switch", "bips", "tip-bm", "--json"]) == 2
    assert "uncommitted" in capsys.readouterr().err

    assert cli.main(["--config", str(config), "projects", "switch", "bips", "tip-bm", "--force", "--json"]) == 0
    forced = json.loads(capsys.readouterr().out)
    assert forced["resolved_revision"] == tip_commit
    assert (jj_repo / "file.txt").read_text() == "v2\n"


# switch (git)


def test_projects_switch_git_clean_dirty_force_and_build(tmp_path, monkeypatch, capsys):
    git_repo = tmp_path / "caravan"
    c1 = _init_git_repo(git_repo, {"index.js": "export const v = 1;\n"}, message="c1")
    _run(["git", "checkout", "-b", "feature"], git_repo)
    c2 = _git_commit(git_repo, {"index.js": "export const v = 2;\n"}, message="c2")

    repo, config = _make_harness_repo(
        tmp_path,
        checkouts={"caravan": {"path": str(git_repo)}},
        providers={
            "caravan": {
                "id": "caravan",
                "name": "Caravan",
                "kind": "library",
                "checkout": "caravan",
                "launch": {"module": "sp_interop.providers.caravan"},
                "roles": ["judge"],
            },
        },
    )
    monkeypatch.setattr(cli, "REPO_ROOT", repo)

    # Clean switch to branch "main".
    assert cli.main(["--config", str(config), "projects", "switch", "caravan", "main", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["previous_revision"] == c2
    assert out["resolved_revision"] == c1
    assert out["status"]["checkout"]["branch"] == "main"
    assert (git_repo / "index.js").read_text() == "export const v = 1;\n"

    # Dirty working tree refuses without --force (exit code 2).
    (git_repo / "index.js").write_text("uncommitted change\n")
    assert cli.main(["--config", str(config), "projects", "switch", "caravan", "feature", "--json"]) == 2
    assert "uncommitted" in capsys.readouterr().err

    # --force overrides dirty tree.
    assert cli.main(["--config", str(config), "projects", "switch", "caravan", "feature", "--force", "--json"]) == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["resolved_revision"] == c2
    assert (git_repo / "index.js").read_text() == "export const v = 2;\n"

    # Switch by raw commit SHA detaches cleanly.
    assert cli.main(["--config", str(config), "projects", "switch", "caravan", c1, "--json"]) == 0
    out3 = json.loads(capsys.readouterr().out)
    assert out3["resolved_revision"] == c1
    assert out3["status"]["checkout"]["branch"] is None


# build + Cargo local path patching + build_log NDJSON streaming


def test_spdk_patch_args_reads_git_urls_without_modifying_cargo_toml(tmp_path):
    crate = tmp_path / "spdk-cli"
    crate.mkdir()
    cargo_toml = crate / "Cargo.toml"
    original_toml = (
        '[package]\nname = "spdk-cli"\nversion = "0.1.0"\n\n'
        '[dependencies]\n'
        'psbt = { git = "https://github.com/example/spdk", rev = "aaa" }\n'
        'silentpayments = { git = "https://github.com/example/spdk", rev = "aaa" }\n'
        'psbt-v2 = { git = "https://github.com/example/rust-psbt", rev = "bbb" }\n'
    )
    cargo_toml.write_text(original_toml)

    spdk_checkout = tmp_path / "local-spdk"
    for sub in ("psbt", "silentpayments"):
        (spdk_checkout / sub).mkdir(parents=True)
        (spdk_checkout / sub / "Cargo.toml").write_text(f'[package]\nname = "{sub}"\n')

    rust_psbt_checkout = tmp_path / "local-rust-psbt"
    rust_psbt_checkout.mkdir()
    (rust_psbt_checkout / "Cargo.toml").write_text('[package]\nname = "psbt-v2"\n')

    args = spdk_patch_args(crate, spdk_checkout, rust_psbt_checkout)
    joined = " ".join(args)
    assert 'patch."https://github.com/example/spdk".psbt.path=' in joined
    assert str((spdk_checkout / "psbt").resolve()) in joined
    assert 'patch."https://github.com/example/spdk".silentpayments.path=' in joined
    assert 'patch."https://github.com/example/rust-psbt".psbt-v2.path=' in joined
    assert str(rust_psbt_checkout.resolve()) in joined
    assert cargo_toml.read_text() == original_toml


def test_projects_build_streams_progress_json_and_writes_truthful_stamp(tmp_path, monkeypatch):
    spdk_repo = tmp_path / "spdk"
    spdk_rev = _init_git_repo(
        spdk_repo,
        {
            "psbt/Cargo.toml": '[package]\nname = "psbt"\n',
            "psbt/src/lib.rs": "pub fn x() {}\n",
        },
    )

    target_dir = tmp_path / "rust-target"
    monkeypatch.setenv("CARGO_TARGET_DIR", str(target_dir))

    repo, config = _make_harness_repo(
        tmp_path,
        checkouts={"spdk": {"path": str(spdk_repo)}},
        providers={
            "spdk": {
                "id": "spdk",
                "name": "SPDK",
                "kind": "library",
                "kit": True,
                "checkout": "spdk",
                "launch": {"module": "sp_interop.providers.spdk"},
                "roles": ["judge"],
            },
        },
    )
    from sp_interop.core.config import load_config
    from sp_interop.manifest import Registry
    import sp_interop.adapters.spdk as spdk_adapter
    import sp_interop.core.build as core_build
    import sp_interop.source as source_mod

    _init_git_repo(
        repo,
        {
            "spdk-cli/Cargo.toml": (
                '[package]\nname = "spdk-cli"\nversion = "0.1.0"\n'
                '[dependencies]\n'
                'psbt = { git = "https://github.com/example/spdk", rev = "0000" }\n'
            ),
            "spdk-cli/Cargo.lock": (
                '[[package]]\nname = "psbt"\nsource = "git+https://github.com/example/spdk#' + ("9" * 40) + '"\n'
            ),
            "spdk-coordinator/Cargo.toml": (
                '[package]\nname = "spdk-coordinator"\nversion = "0.1.0"\n'
                '[dependencies]\n'
                'psbt = { git = "https://github.com/example/spdk", rev = "0000" }\n'
            ),
            "tx-verify/Cargo.toml": '[package]\nname = "tx-verify"\nversion = "0.1.0"\n',
        },
        message="init crates",
    )
    monkeypatch.setattr(core_build, "_REPO", repo)
    monkeypatch.setattr(core_build, "_TX_VERIFY_DIR", repo / "tx-verify")
    monkeypatch.setattr(spdk_adapter, "_CRATE_DIR", repo / "spdk-cli")
    monkeypatch.setattr(spdk_adapter, "_COORDINATOR_CRATE_DIR", repo / "spdk-coordinator")
    monkeypatch.setattr(source_mod, "REPO", repo)

    recorded_cmds: list[tuple[str, ...]] = []

    def fake_runner(argv, cwd=None, env=None, check=False, **kwargs):
        recorded_cmds.append(tuple(argv))
        (target_dir / "release").mkdir(parents=True, exist_ok=True)
        for name in ("spdk-cli", "spdk-coordinator", "tx-verify"):
            (target_dir / "release" / name).write_bytes(f"bin-{name}".encode())
        return subprocess.CompletedProcess(argv, 0, stdout="Compiling psbt\nFinished release\n", stderr="")

    events: list[dict] = []
    registry = Registry.load(repo, load_config(config))
    payload, code = projects_build(registry, ["spdk"], runner=fake_runner, progress=events.append)

    assert code == 0
    assert payload["schema"] == PROJECTS_SCHEMA
    assert payload["action"] == "build"
    assert payload["results"]["spdk"]["ok"] is True

    # Cargo invocation passed --config patch for local spdk checkout.
    assert any(any('patch."https://github.com/example/spdk".psbt.path=' in a for a in cmd) for cmd in recorded_cmds)

    # Progress events include run_start, build_log, run_done.
    assert events[0]["event"] == "run_start"
    assert any(e["event"] == "build_log" and e["project"] == "spdk" for e in events)
    assert events[-1]["event"] == "run_done" and events[-1]["exit_code"] == 0

    # Stamp recorded exact local spdk revision, and status now matches checkout.
    revs = read_revisions(target_dir / "release" / "spdk-cli")
    assert revs is not None and revs["spdk"] == spdk_rev
    assert payload["projects"]["spdk"]["tested"]["runs_revision"] == spdk_rev
    assert payload["projects"]["spdk"]["tested"]["revision_matches_checkout"] is True
    assert payload["projects"]["spdk"]["build"]["stale"] is False


def test_projects_build_failure_and_unbuildable_exit_codes(tmp_path, monkeypatch, capsys):
    git_repo = tmp_path / "krux"
    _init_git_repo(git_repo, {"a.py": "x = 1\n"})
    spdk_repo = tmp_path / "spdk"
    _init_git_repo(spdk_repo, {"psbt/Cargo.toml": '[package]\nname = "psbt"\n'})
    repo, config = _make_harness_repo(
        tmp_path,
        checkouts={"krux": {"path": str(git_repo)}, "spdk": {"path": str(spdk_repo)}},
        providers={
            "krux": {
                "id": "krux",
                "name": "Krux",
                "kind": "device",
                "checkout": "krux",
                "launch": {"module": "sp_interop.providers.krux"},
                "roles": ["sign"],
            },
            "spdk": {
                "id": "spdk",
                "name": "SPDK",
                "kind": "library",
                "checkout": "spdk",
                "launch": {"module": "sp_interop.providers.spdk"},
                "roles": ["judge"],
            },
        },
    )
    monkeypatch.setattr(cli, "REPO_ROOT", repo)

    # Non-buildable project exits 2.
    assert cli.main(["--config", str(config), "projects", "build", "krux", "--json"]) == 2
    assert "does not require a build" in capsys.readouterr().err

    # Build failure exits 1.
    from sp_interop.core.config import load_config
    from sp_interop.manifest import Registry

    def failing_runner(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 101, stdout="", stderr="cargo error")

    registry = Registry.load(repo, load_config(config))
    payload, code = projects_build(registry, ["spdk"], runner=failing_runner)
    assert code == 1
    assert payload["results"]["spdk"]["ok"] is False
    assert payload["results"]["spdk"]["error"]


# check


def test_projects_check_pass_fail_and_uninstalled(tmp_path, monkeypatch, capsys):
    ref_repo = tmp_path / "bips"
    _init_git_repo(ref_repo, {"README.md": "ok\n"})
    vec_file = ref_repo / "bip-0375" / "bip375_test_vectors.json"
    vec_file.parent.mkdir(parents=True)
    vec_file.write_text(json.dumps({
        "version": "1.2.0",
        "valid": [{"description": "v0", "task": "finalize", "psbt": _minimal_psbt_b64(),
                   "expected": {"psbt": _minimal_psbt_b64()}}],
        "invalid": [],
    }))

    good_repo = tmp_path / "good"
    _init_git_repo(good_repo, {"app.py": "ok\n"})
    good_shim = _write_fake_judge_provider(tmp_path / "good_shim.py", role="finalize")
    bad_shim = _write_fake_judge_provider(tmp_path / "bad_shim.py", omit_judge_op=True, role="finalize")
    ref_shim = _write_fake_judge_provider(tmp_path / "ref_shim.py", verdict="accept")

    repo, config = _make_harness_repo(
        tmp_path,
        checkouts={
            "bip375-reference": {"path": str(ref_repo)},
            "good": {"path": str(good_repo)},
            "bad": {"path": str(good_repo)},
            "missing": {"path": str(tmp_path / "nope")},
        },
        providers={
            "bip375-reference": {
                "id": "bip375-reference",
                "name": "Ref",
                "kind": "validator",
                "kit": True,
                "checkout": "bip375-reference",
                "launch": {"argv": [sys.executable, str(ref_shim)], "env": {"SP_INTEROP_CHECKOUT": "{checkout}"}},
                "roles": ["judge"],
            },
            "good": {
                "id": "good",
                "name": "Good",
                "kind": "library",
                "checkout": "good",
                "launch": {"argv": [sys.executable, str(good_shim)], "env": {"SP_INTEROP_CHECKOUT": "{checkout}"}},
                "roles": ["finalize"],
            },
            "bad": {
                "id": "bad",
                "name": "Bad",
                "kind": "library",
                "checkout": "bad",
                "launch": {"argv": [sys.executable, str(bad_shim)], "env": {"SP_INTEROP_CHECKOUT": "{checkout}"}},
                "roles": ["finalize"],
            },
            "missing": {
                "id": "missing",
                "name": "Missing",
                "kind": "library",
                "checkout": "missing",
                "launch": {"argv": [sys.executable, str(good_shim)]},
                "roles": ["finalize"],
            },
        },
    )
    monkeypatch.setattr(cli, "REPO_ROOT", repo)

    # Pass by ID
    assert cli.main(["--config", str(config), "projects", "check", "good", "--json"]) == 0
    ok_out = json.loads(capsys.readouterr().out)
    assert ok_out["schema"] == PROJECTS_SCHEMA
    assert ok_out["action"] == "check"
    assert ok_out["ok"] is True
    assert ok_out["revision_check"]["matches_checkout"] is True
    assert ok_out["roles"]["finalize"] == "holds"
    assert Path(ok_out["vectors"]["report"]).is_file()

    # Pass by manifest path
    manifest_path = repo / "providers" / "good.yaml"
    assert cli.main(["--config", str(config), "projects", "check", str(manifest_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    # Missing declared role in hello -> exit 1
    assert cli.main(["--config", str(config), "projects", "check", "bad", "--json"]) == 1
    bad_out = json.loads(capsys.readouterr().out)
    assert bad_out["ok"] is False
    assert bad_out["hello"]["missing_roles"] == ["finalize"]

    # Uninstalled provider -> exit 2
    assert cli.main(["--config", str(config), "projects", "check", "missing", "--json"]) == 2
    miss_out = json.loads(capsys.readouterr().out)
    assert miss_out["installed"] is False

    # --all: one shared vector run for the installed projects that play a scored role.
    assert cli.main(["--config", str(config), "projects", "check", "--all", "--json"]) == 1
    all_out = json.loads(capsys.readouterr().out)
    assert all_out["action"] == "check-all"
    assert sorted(all_out["projects"]) == ["bad", "good"]
    assert all_out["projects"]["good"]["code"] == 0 and all_out["projects"]["bad"]["code"] == 1
    assert all_out["projects"]["good"]["result"]["vectors"]["run_id"] == all_out["run_id"]
    assert all_out["projects"]["good"]["result"]["roles"]["finalize"] == "holds"
    assert cli.main(["--config", str(config), "projects", "check"]) == 2
    assert "or --all" in capsys.readouterr().err


# internal-test


_COLDCARD_MANIFEST = {
    "id": "coldcard",
    "name": "Coldcard",
    "kind": "device",
    "checkout": "coldcard",
    "launch": {"module": "sp_interop.providers.coldcard"},
    "roles": ["sign"],
}


def test_projects_internal_test_exit_codes_and_payload(tmp_path, monkeypatch, capsys):
    from sp_interop.adapters.coldcard import ColdcardAdapter

    coldcard = tmp_path / "coldcard"
    head = _init_git_repo(coldcard, {
        "unix/Makefile": "", "testing/run_sim_tests.py": "", "testing/test_silentpayments.py": "",
        "testing/test_bip375_vectors.py": "", "testing/test_bip352_vectors.py": "",
    })
    (coldcard / "testing" / "test_silentpayments.py").write_text("# edited\n")
    caravan = tmp_path / "caravan"
    _init_git_repo(caravan, {"a.py": ""})
    repo, config = _make_harness_repo(
        tmp_path,
        checkouts={"coldcard": {"path": str(coldcard)}, "caravan": {"path": str(caravan)}},
        providers={"coldcard": _COLDCARD_MANIFEST,
                   "caravan": {**_COLDCARD_MANIFEST, "id": "caravan", "checkout": "caravan"}},
    )
    monkeypatch.setattr(cli, "REPO_ROOT", repo)
    junit = (
        '<testsuite><testcase classname="test_a" name="test_ok"/>'
        '<testcase classname="test_a" name="test_bad"><failure message="AssertionError: nope"/></testcase>'
        "</testsuite>"
    )
    pytest_code = {"value": 0}

    def fake_run(self, junit_path, *, on_line=None):
        if on_line is not None:
            on_line("collected 2 items")
        if pytest_code["value"] in (0, 1):
            junit_path.write_text(junit)
        return pytest_code["value"]

    monkeypatch.setattr(ColdcardAdapter, "run_internal_test", fake_run)
    argv = ["--config", str(config), "projects", "internal-test", "coldcard", "--json"]

    for pytest_exit, expected in ((0, 0), (1, 1), (2, 2), (4, 2), (5, 2)):
        pytest_code["value"] = pytest_exit
        assert cli.main(argv) == expected
        payload = json.loads(capsys.readouterr().out)
        assert payload["action"] == "internal-test"
        assert payload["pytest_exit_code"] == pytest_exit
        assert payload["ok"] is (expected == 0)
        assert payload["checkout"]["head_revision"] == head
        assert payload["checkout"]["uncommitted_files"] == ["testing/test_silentpayments.py"]
        if pytest_exit in (0, 1):
            assert payload["error"] is None
            assert payload["counts"] == {"pass": 1, "fail": 1, "error": 0, "skip": 0}
            assert payload["failures"] == [
                {"test": "test_a::test_bad", "outcome": "fail", "reason": "AssertionError: nope"}
            ]
        else:
            assert payload["counts"] is None
            assert payload["error"]
    assert payload["error"] == "pytest collected no tests (exit 5)\ncollected 2 items"

    # --progress-json streams output lines the way `projects build` does.
    pytest_code["value"] = 0
    assert cli.main([*argv, "--progress-json"]) == 0
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert [e["event"] for e in events] == ["run_start", "build_log", "run_done"]
    assert events[1]["line"] == "collected 2 items" and events[1]["project"] == "coldcard"
    assert all("run_id" not in e for e in events)

    assert cli.main(["--config", str(config), "projects", "internal-test", "caravan"]) == 2
    assert "has no internal test" in capsys.readouterr().err

    status = projects_status(Registry.load(repo, load_config(config)))["projects"]
    assert status["coldcard"]["internal_test"] is True
    assert status["caravan"]["internal_test"] is False


def test_projects_internal_test_missing_checkout_exits_2(tmp_path, monkeypatch, capsys):
    repo, config = _make_harness_repo(
        tmp_path,
        checkouts={"coldcard": {"path": str(tmp_path / "absent")}},
        providers={"coldcard": _COLDCARD_MANIFEST},
    )
    monkeypatch.setattr(cli, "REPO_ROOT", repo)
    assert cli.main(["--config", str(config), "projects", "internal-test", "coldcard"]) == 2
    assert "checkout is missing" in capsys.readouterr().err

    (tmp_path / "absent").mkdir()
    assert cli.main(["--config", str(config), "projects", "internal-test", "coldcard"]) == 2
    assert "invalid checkout" in capsys.readouterr().err


# init


def test_projects_init_dry_run_json(tmp_path, monkeypatch, capsys):
    alpha, gamma = "a" * 40, "c" * 40
    repo, config = _make_harness_repo(
        tmp_path,
        checkouts={
            "alpha": {"path": "/nowhere/alpha", "revision": alpha},
            "beta": {"path": "/nowhere/beta", "revision": "b" * 40},
            "gamma": {"path": "/nowhere/gamma", "revision": gamma},
        },
        providers={
            "alpha": {"id": "alpha", "name": "Alpha", "kind": "library", "kit": True, "checkout": "alpha",
                      "launch": {"module": "fakealpha"}, "roles": ["judge"]},
            "beta": {"id": "beta", "name": "Beta", "kind": "library", "kit": False, "checkout": "beta",
                     "launch": {"module": "fakebeta"}, "roles": ["judge"]},
            "gamma": {"id": "gamma", "name": "Gamma", "kind": "library", "kit": True, "checkout": "gamma",
                      "launch": {"module": "fakegamma"}, "roles": ["judge"]},
        },
    )
    (repo / "sources.yaml").write_text(yaml.safe_dump({
        "alpha": "https://example.invalid/alpha.git",
        "beta": "https://example.invalid/beta.git",
        "gamma": "https://example.invalid/gamma.git",
    }))
    monkeypatch.setattr(cli, "REPO_ROOT", repo)

    assert cli.main(["--config", str(config), "projects", "init", "--kit", "--dry-run", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["schema"] == PROJECTS_SCHEMA
    assert out["action"] == "init"
    assert out["dry_run"] is True
    assert [step["checkout"] for step in out["fetch"]] == ["alpha", "gamma"]
    assert out["build"] == ["alpha", "gamma"]


def test_embit_provider_loads_from_sp_interop_checkout(tmp_path, monkeypatch, capsys):
    """Ensure providers/embit.py imports embit from SP_INTEROP_CHECKOUT and reports its git HEAD."""

    embit_repo = tmp_path / "embit-checkout"
    rev = _init_git_repo(
        embit_repo,
        {
            "src/embit/__init__.py": "__version__ = '9.9.9-test'\n",
            "src/embit/base.py": "class EmbitError(Exception):\n    pass\n",
            "src/embit/silent_payments.py": (
                "class SilentPaymentsPSBT:\n"
                "    @classmethod\n"
                "    def parse(cls, data):\n"
                "        return cls()\n"
                "    def validate_sp(self):\n"
                "        return True\n"
            ),
        },
        message="fake embit checkout",
    )
    repo, config = _make_harness_repo(
        tmp_path,
        checkouts={"embit": {"path": str(embit_repo)}},
        providers={
            "embit": {
                "id": "embit",
                "name": "embit",
                "kind": "library",
                "checkout": "embit",
                "launch": {
                    "python": "harness",
                    "module": "sp_interop.providers.embit",
                    "env": {"SP_INTEROP_CHECKOUT": "{checkout}"},
                },
                "roles": ["judge"],
            },
        },
    )
    monkeypatch.setattr(cli, "REPO_ROOT", repo)

    assert cli.main(["--config", str(config), "projects", "status", "embit", "--hello", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    item = out["projects"]["embit"]
    assert item["hello"]["status"] == "ok"
    assert item["tested"]["runs_revision"] == rev
    assert item["tested"]["revision_matches_checkout"] is True


def test_extract_check_findings_and_render_check_text():
    from sp_interop.projects import _extract_check_findings, render_check_text

    report = {
        "vectors": [
            {
                "id": "valid:1",
                "section": "valid",
                "task": "sign",
                "description": "passing vector",
                "cells": {"coldcard": {"status": "pass", "role": "sign", "reason": None}},
            },
            {
                "id": "valid:25",
                "section": "valid",
                "task": "sign",
                "description": "high fee vector",
                "cells": {
                    "coldcard": {
                        "status": "differs",
                        "role": "sign",
                        "reason": "Network fee bigger than 10%",
                        "rule_ids": [],
                        "differences": [],
                    },
                },
            },
            {
                "id": "invalid:33",
                "section": "invalid",
                "task": "fail_sign",
                "description": "ecdh coverage mismatch",
                "cells": {
                    "coldcard": {
                        "status": "fail",
                        "role": "sign",
                        "reason": "signed a vector it must refuse",
                        "rule_ids": ["ROLE-SIGN-01"],
                        "differences": ["in[1]: missing share"],
                        "artifact": "/tmp/sign-coldcard.psbt",
                    },
                },
            },
            {
                "id": "valid:99",
                "section": "valid",
                "task": "sign",
                "description": "crashed signer",
                "cells": {
                    "coldcard": {
                        "status": "error",
                        "role": "sign",
                        "reason": "timeout",
                    },
                },
            },
            {
                "id": "workflow:1",
                "section": "workflow",
                "task": "create",
                "description": "not supported",
                "cells": {"coldcard": {"status": "unsupported", "role": "create"}},
            },
        ],
    }

    findings = _extract_check_findings(report, "coldcard")
    # Sorted by severity: error -> fail -> differs (pass and unsupported omitted).
    assert [f["id"] for f in findings] == ["valid:99", "invalid:33", "valid:25"]
    assert [f["status"] for f in findings] == ["error", "fail", "differs"]
    assert findings[1]["rule_ids"] == ["ROLE-SIGN-01"]
    assert findings[1]["artifact"] == "/tmp/sign-coldcard.psbt"

    text = render_check_text({
        "project": "coldcard",
        "ok": False,
        "installed": True,
        "hello": {"status": "ok", "missing_roles": []},
        "revision_check": {"matches_checkout": True},
        "roles": {"sign": "fails", "resolve": "holds"},
        "vectors": {
            "run_id": "vectors-test",
            "report": "/tmp/report.json",
            "summary": {
                "by_project": {
                    "coldcard": {"pass": 46, "fail": 1, "differs": 3, "unsupported": 9, "error": 1},
                },
            },
            "findings": findings,
        },
    })
    assert "score: P:46 F:1 D:3 U:9 E:1" in text
    assert "[fail] invalid:33 (fail_sign): signed a vector it must refuse" in text
    assert "[differs] valid:25 (sign): Network fee bigger than 10%" in text




# status --remote: tracked branch and PR provenance


def test_projects_status_remote_reports_tracked_branch_and_pr(tmp_path, monkeypatch, capsys):
    import sp_interop.provenance as provenance

    origin = tmp_path / "remotes" / "me" / "proj"
    base = _init_git_repo(origin, {"a.txt": "one\n"})
    _run(["git", "branch", "feat"], origin)
    work = tmp_path / "work"
    _run(["git", "clone", "-q", str(origin), str(work)], tmp_path)
    _run(["git", "config", "user.name", "Test User"], work)
    _run(["git", "config", "user.email", "test@example.invalid"], work)
    _run(["git", "checkout", "-q", "-b", "feat", "origin/feat"], work)
    local = _git_commit(work, {"a.txt": "two\n"}, "local work")
    plain = tmp_path / "plain"
    _run(["git", "clone", "-q", str(origin), str(plain)], tmp_path)
    # A remote commit the checkouts never fetched.
    _run(["git", "checkout", "-q", "-b", "later"], origin)
    later = _git_commit(origin, {"a.txt": "later\n"}, "remote only")
    # plain has a local branch named like its tracked branch, but sits on main: local is HEAD.
    _run(["git", "config", "user.name", "Test User"], plain)
    _run(["git", "config", "user.email", "test@example.invalid"], plain)
    _run(["git", "checkout", "-q", "-b", "later"], plain)
    _git_commit(plain, {"b.txt": "side\n"}, "local side branch")
    _run(["git", "checkout", "-q", "main"], plain)

    # gh stand-in: the PR head is the pushed branch tip.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        'if [ "$3" = 404 ]; then echo "GraphQL: Could not resolve to a PullRequest" >&2; exit 1; fi\n'
        f"echo '{{\"state\": \"OPEN\", \"headRefOid\": \"{base}\", \"headRefName\": \"feat\", "
        "\"headRepositoryOwner\": {\"login\": \"me\"}, \"updatedAt\": \"2026-12-01T00:00:00Z\", "
        "\"url\": \"https://example.invalid/pr/7\"}'\n"
    )
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(provenance, "github_url", lambda repo: str(tmp_path / "remotes" / repo))

    repo, config = _make_harness_repo(
        tmp_path,
        checkouts={
            "proj": {"path": str(work), "track": {"branch": "me/proj:feat", "pr": "up/proj#7"}},
            "unpushed": {"path": str(work), "track": {"branch": "me/proj:nope"}},
            "plain": {"path": str(plain)},
            "stale": {"path": str(plain), "track": {"branch": "me/proj:later", "pr": "up/proj#404"}},
        },
        providers={},
    )
    monkeypatch.setattr(cli, "REPO_ROOT", repo)

    assert cli.main(["--config", str(config), "projects", "status", "proj", "unpushed", "plain", "stale",
                     "--remote", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)["projects"]

    prov = out["proj"]["provenance"]
    assert prov["local"] == {"ref": "feat", "revision": local}
    branch = prov["branch"]
    assert (branch["source"], branch["revision"], branch["exists"]) == ("config", base, True)
    assert (branch["matches_local"], branch["ahead"], branch["behind"]) == (False, 1, 0)
    pr = prov["pr"]
    assert (pr["state"], pr["head_ref"], pr["revision"], pr["ahead"]) == ("OPEN", "me:feat", base, 1)

    unpushed = out["unpushed"]["provenance"]["branch"]
    assert (unpushed["exists"], unpushed["revision"], unpushed["error"]) == (False, None, None)

    plain_branch = out["plain"]["provenance"]["branch"]
    assert (plain_branch["source"], plain_branch["spec"]) == ("upstream", "origin/main")
    assert plain_branch["matches_local"] is True

    stale = out["stale"]["provenance"]
    assert stale["local"] == {"ref": "main", "revision": base}
    assert (stale["branch"]["revision"], stale["branch"]["matches_local"], stale["branch"]["ahead"]) == (later, False, None)
    assert stale["pr"]["revision"] is None and "Could not resolve" in stale["pr"]["error"]

    assert cli.main(["--config", str(config), "projects", "status", "proj", "unpushed", "stale", "--remote"]) == 0
    text = capsys.readouterr().out
    assert f"tracked: me/proj:feat @ {base[:8]} (local 1 ahead, 0 behind)" in text
    assert "pr: up/proj#7 OPEN me:feat" in text
    assert "tracked: me/proj:nope NOT PUSHED" in text
    assert f"tracked: me/proj:later @ {later[:8]} (differs from local; not fetched)" in text
    assert "pr: up/proj#404: GraphQL: Could not resolve to a PullRequest" in text

    # Without --remote nothing touches the network and provenance is null.
    assert cli.main(["--config", str(config), "projects", "status", "proj", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["projects"]["proj"]["provenance"] is None


@pytest.mark.skipif(shutil.which("jj") is None, reason="jj binary not installed")
def test_projects_status_remote_jj_working_copy(tmp_path, monkeypatch, capsys):
    import sp_interop.provenance as provenance

    origin = tmp_path / "remotes" / "me" / "proj"
    pushed = _init_git_repo(origin, {"a.txt": "one\n"})
    work = tmp_path / "work"
    _run(["git", "clone", "-q", str(origin), str(work)], tmp_path)
    _run(["jj", "git", "init", "--colocate"], work)
    _run(["jj", "config", "set", "--repo", "user.name", "Test User"], work)
    _run(["jj", "config", "set", "--repo", "user.email", "test@example.invalid"], work)
    monkeypatch.setattr(provenance, "github_url", lambda repo: str(tmp_path / "remotes" / repo))
    repo, config = _make_harness_repo(
        tmp_path,
        checkouts={"proj": {"path": str(work), "track": {"branch": "me/proj:main"}}},
        providers={},
    )
    monkeypatch.setattr(cli, "REPO_ROOT", repo)

    def provenance_of() -> dict:
        assert cli.main(["--config", str(config), "projects", "status", "proj", "--remote", "--json"]) == 0
        return json.loads(capsys.readouterr().out)["projects"]["proj"]["provenance"]

    # jj's empty working copy on top of the pushed commit holds the pushed files.
    prov = provenance_of()
    assert prov["local"]["revision"] == pushed
    assert prov["branch"]["matches_local"] is True

    (work / "a.txt").write_text("two\n")
    prov = provenance_of()
    working_copy = _run(["jj", "log", "-r", "@", "--no-graph", "-T", "commit_id"], work)
    assert prov["local"]["revision"] == working_copy != pushed
    assert (prov["branch"]["ahead"], prov["branch"]["behind"]) == (1, 0)


@pytest.mark.parametrize("track", [{"branch": "no-colon"}, {"pr": "owner/repo"}, {"remote": "x"}])
def test_track_config_rejects_malformed_specs(tmp_path, track):
    from sp_interop.core.config import load_config
    from sp_interop.core.errors import ConfigurationError

    config = tmp_path / "interop.yaml"
    config.write_text(yaml.safe_dump({"checkouts": {"proj": {"path": str(tmp_path), "track": track}}}))
    with pytest.raises(ConfigurationError, match="track"):
        load_config(config)


def test_projects_internal_test_all_reports_each_project(tmp_path, monkeypatch, capsys):
    from sp_interop import internal_tests, projects
    from sp_interop.core.errors import ConfigurationError

    checkouts = {}
    for pid in ("passes", "fails", "unbuilt"):
        _init_git_repo(tmp_path / pid, {"a.py": ""})
        checkouts[pid] = {"path": str(tmp_path / pid)}
    repo, config = _make_harness_repo(
        tmp_path, checkouts=checkouts,
        providers={pid: {**_COLDCARD_MANIFEST, "id": pid, "checkout": pid} for pid in checkouts},
    )
    monkeypatch.setattr(cli, "REPO_ROOT", repo)

    def unbuilt(_checkout, _junit, _on_line):
        raise ConfigurationError("missing build")

    monkeypatch.setattr(projects, "INTERNAL_TESTS", {
        "passes": internal_tests.InternalTest(("t.py",), lambda _c, _j, _l: 0),
        "fails": internal_tests.InternalTest(("t.py",), lambda _c, _j, _l: 1),
        "unbuilt": internal_tests.InternalTest(("t.py",), unbuilt),
    })
    assert cli.main(["--config", str(config), "projects", "internal-test", "--all", "--json"]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["action"] == "internal-test-all"
    assert {pid: item["code"] for pid, item in out["projects"].items()} == {"passes": 0, "fails": 1, "unbuilt": 2}
    assert out["projects"]["unbuilt"]["result"]["error"] == "missing build"
