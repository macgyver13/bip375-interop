import json
import shutil
from pathlib import Path

import pytest

from sp_interop.manifest import ProviderManifest
from sp_interop.psbtlab_manifests import generate
from sp_interop.roles import Role

REPO = Path(__file__).resolve().parents[2]


def adapters_file(path: Path, adapters) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema": "psbt-lab.adapters/0.1", "adapters": adapters}))
    return path


DOCKER = {"id": "rust-psbt-v2", "command": "docker", "args": ["run", "--rm", "-i", "image"],
          "expected": {"name": "rust-psbt-v2", "version": "0.1.0", "sourceRevision": "r",
                       "artifactDigest": "sha256:" + "0" * 64}}


def test_generated_manifest_is_a_judge_launched_through_the_shim(tmp_path):
    manifest = adapters_file(tmp_path / "providers" / "psbtlab" / "adapters.json", [DOCKER])
    written = generate(manifest, tmp_path / "providers")
    assert written == [tmp_path / "providers" / "psbtlab" / "psbtlab-rust-psbt-v2.yaml"]
    loaded = ProviderManifest.load(written[0])
    assert loaded.id == "psbtlab-rust-psbt-v2"
    assert loaded.kind == "validator"
    assert loaded.roles == (Role.JUDGE,)
    assert loaded.launch.module == "sp_interop.providers.psbtlab"
    assert loaded.launch.env == {
        "SP_PSBTLAB_MANIFEST": "{repo}/providers/psbtlab/adapters.json",
        "SP_PSBTLAB_ADAPTER": "rust-psbt-v2",
    }
    assert loaded.requires_command == ("docker", "info")


def test_bare_commands_probe_their_version_and_paths_do_not(tmp_path):
    bare = {"id": "cli", "command": "psbt-cli", "expected": DOCKER["expected"]}
    absolute = {"id": "local", "command": "/opt/adapters/local", "expected": DOCKER["expected"]}
    manifest = adapters_file(tmp_path / "providers" / "psbtlab" / "adapters.json", [bare, absolute])
    generate(manifest, tmp_path / "providers")
    assert ProviderManifest.load(tmp_path / "providers" / "psbtlab" / "psbtlab-cli.yaml").requires_command == (
        "psbt-cli", "--version")
    assert ProviderManifest.load(tmp_path / "providers" / "psbtlab" / "psbtlab-local.yaml").requires_command == ()


def test_manifest_outside_the_repo_is_referenced_by_absolute_path(tmp_path):
    manifest = adapters_file(tmp_path / "elsewhere" / "adapters.json", [DOCKER])
    out = tmp_path / "repo" / "providers"
    out.mkdir(parents=True)
    generate(manifest, out)
    env = ProviderManifest.load(out / "psbtlab" / "psbtlab-rust-psbt-v2.yaml").launch.env
    assert env["SP_PSBTLAB_MANIFEST"] == str(manifest.resolve())


def test_schema_mismatch_is_refused(tmp_path):
    bad = tmp_path / "adapters.json"
    bad.write_text(json.dumps({"schema": "psbt-lab.adapters/0.2", "adapters": []}))
    with pytest.raises(ValueError, match="psbt-lab.adapters/0.1"):
        generate(bad, tmp_path / "providers")


def test_committed_bridge_manifests_match_the_generator(tmp_path):
    """Regenerating from the committed adapters.json must reproduce the committed YAML."""

    staged = tmp_path / "providers"
    (staged / "psbtlab").mkdir(parents=True)
    shutil.copy(REPO / "providers" / "psbtlab" / "adapters.json", staged / "psbtlab" / "adapters.json")
    written = generate(staged / "psbtlab" / "adapters.json", staged)
    assert {path.name for path in written} == {"psbtlab-rust-psbt-v2.yaml", "psbtlab-libwally.yaml"}
    for path in written:
        assert path.read_text() == (REPO / "providers" / "psbtlab" / path.name).read_text()
