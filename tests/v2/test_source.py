import os
import subprocess
from pathlib import Path

import pytest

from bip375_interop.checkouts import inspect_checkout as real_inspect
from bip375_interop.models import Checkout, HarnessConfig
from sp_interop import source
from sp_interop.manifest import ProviderEntry, ProviderManifest, Registry

COMMIT_TIME = 1_900_000_000
BUILD_TIME = 2_000_000_000
# Where a fresh checkout or worktree leaves file mtimes: newer than the build, but no change.
LATER = BUILD_TIME + 500


def _git(path: Path, *args: str, when: int = COMMIT_TIME) -> str:
    env = {**os.environ, "GIT_AUTHOR_DATE": f"{when} +0000", "GIT_COMMITTER_DATE": f"{when} +0000"}
    done = subprocess.run(["git", "-C", str(path), "-c", "user.email=t@t", "-c", "user.name=t", *args],
                          check=True, capture_output=True, text=True, env=env)
    return done.stdout.strip()


def _repo(path: Path, files: dict[str, str], name: str, when: int = COMMIT_TIME) -> Checkout:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    for relative, text in files.items():
        (path / relative).parent.mkdir(parents=True, exist_ok=True)
        (path / relative).write_text(text)
    _git(path, "add", "-A", when=when)
    _git(path, "commit", "-q", "-m", "init", when=when)
    return Checkout(name, path)


def _commit(path: Path, relative: str, text: str, when: int) -> None:
    (path / relative).write_text(text)
    _git(path, "add", relative, when=when)
    _git(path, "commit", "-q", "-m", f"edit {relative}", when=when)


def _edit(path: Path, relative: str, text: str, mtime: int) -> None:
    (path / relative).write_text(text)
    os.utime(path / relative, (mtime, mtime))


def _binary(path: Path, mtime: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x7fELF")
    os.utime(path, (mtime, mtime))
    return path


def _registry(root: Path, provider_id: str, checkout: Checkout | None) -> Registry:
    manifest = ProviderManifest.from_dict({
        "id": provider_id, "name": provider_id, "kind": "library",
        "checkout": checkout.name if checkout else None,
        "launch": {"python": "harness", "module": "sp_interop.providers.spdk"},
        "roles": ["judge"],
    })
    checkouts = {checkout.name: checkout} if checkout else {}
    config = HarnessConfig(root / "artifacts", checkouts)
    return Registry(root, config, {provider_id: ProviderEntry(manifest, True)})


def _entry_source(registry: Registry, provider_id: str, implementation=None) -> dict:
    return source.source_of(registry, registry.providers[provider_id], implementation)


@pytest.fixture
def cargo_target(tmp_path, monkeypatch):
    target = tmp_path / "target"
    monkeypatch.setenv("CARGO_TARGET_DIR", str(target))
    return target


@pytest.fixture
def local_spdk(monkeypatch):
    monkeypatch.setattr(source, "built_revisions", lambda: {"spdk": "local"})


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A harness repo with two crates, freshly checked out (every file's mtime is LATER)."""

    root = _repo(tmp_path / "harness", {
        "spdk-cli/Cargo.toml": "[package]", "spdk-cli/Cargo.lock": "version = 4",
        "spdk-cli/src/main.rs": "fn main() {}",
        "tx-verify/Cargo.toml": "[package]", "tx-verify/Cargo.lock": "version = 4",
        "other.txt": "x",
    }, name="harness").path
    for path in root.rglob("*"):
        if path.is_file() and ".git" not in path.parts:
            os.utime(path, (LATER, LATER))
    monkeypatch.setattr(source, "REPO", root)
    return root


def test_fresh_checkout_with_new_mtimes_is_not_stale(tmp_path, cargo_target, local_spdk):
    checkout = _repo(tmp_path / "spdk", {"lib.rs": "one"}, name="spdk")
    os.utime(checkout.path / "lib.rs", (LATER, LATER))
    _binary(cargo_target / "release" / "spdk-cli", BUILD_TIME)
    registry = _registry(tmp_path, "spdk", checkout)
    assert _entry_source(registry, "spdk")["stale"] is False


def test_fresh_worktree_of_a_pinned_build_is_not_stale(repo, cargo_target, monkeypatch):
    monkeypatch.setattr(source, "built_revisions", lambda: {"spdk": "0123456789abcdef"})
    _binary(cargo_target / "release" / "spdk-cli", BUILD_TIME)
    registry = _registry(repo, "spdk", None)
    assert _entry_source(registry, "spdk")["stale"] is False


def test_commit_after_the_build_makes_a_local_spdk_stale(tmp_path, cargo_target, local_spdk):
    checkout = _repo(tmp_path / "spdk", {"lib.rs": "one"}, name="spdk")
    _binary(cargo_target / "release" / "spdk-cli", BUILD_TIME)
    _commit(checkout.path, "lib.rs", "two", when=BUILD_TIME + 50)
    result = _entry_source(_registry(tmp_path, "spdk", checkout), "spdk")
    assert result["stale"] is True
    assert result["stale_reason"].startswith("lib.rs changed in commit ")
    assert result["stale_reason"].endswith(
        "after spdk-cli was built (spdk is a local development build, so the whole spdk checkout counts); "
        "rebuild it")


def test_uncommitted_edit_after_the_build_makes_it_stale(tmp_path, cargo_target, local_spdk):
    checkout = _repo(tmp_path / "spdk", {"lib.rs": "one"}, name="spdk")
    _binary(cargo_target / "release" / "spdk-cli", BUILD_TIME)
    _edit(checkout.path, "lib.rs", "two", BUILD_TIME + 50)
    result = _entry_source(_registry(tmp_path, "spdk", checkout), "spdk")
    assert result["stale"] is True
    assert result["stale_reason"].startswith("lib.rs has uncommitted changes after spdk-cli was built")
    assert result["dirty"] is True


def test_uncommitted_edit_before_the_build_is_not_stale(tmp_path, cargo_target, local_spdk):
    checkout = _repo(tmp_path / "spdk", {"lib.rs": "one"}, name="spdk")
    _edit(checkout.path, "lib.rs", "two", BUILD_TIME - 50)
    _binary(cargo_target / "release" / "spdk-cli", BUILD_TIME)
    assert _entry_source(_registry(tmp_path, "spdk", checkout), "spdk")["stale"] is False


def test_pinned_spdk_is_judged_by_its_crate_only(repo, cargo_target, monkeypatch):
    monkeypatch.setattr(source, "built_revisions", lambda: {"spdk": "0123456789abcdef"})
    _binary(cargo_target / "release" / "spdk-cli", BUILD_TIME)
    registry = _registry(repo, "spdk", None)

    _commit(repo, "other.txt", "y", when=BUILD_TIME + 50)
    assert _entry_source(registry, "spdk")["stale"] is False

    _commit(repo, "spdk-cli/Cargo.lock", "version = 5", when=BUILD_TIME + 60)
    result = _entry_source(registry, "spdk")
    assert result["stale"] is True
    assert result["stale_reason"].startswith("spdk-cli/Cargo.lock changed in commit ")
    assert result["stale_reason"].endswith("after spdk-cli was built; rebuild it")


def test_tx_verify_is_judged_by_its_own_crate(repo, cargo_target):
    _binary(cargo_target / "release" / "tx-verify", BUILD_TIME)
    registry = _registry(repo, "tx-verify", None)
    assert _entry_source(registry, "tx-verify") == {
        "path": None, "revision": None, "dirty": None, "jj_working_copy": None, "runs": None,
        "runs_revision": None, "stale": False, "stale_reason": None}

    _commit(repo, "spdk-cli/src/main.rs", "fn main() { }", when=BUILD_TIME + 50)
    assert _entry_source(registry, "tx-verify")["stale"] is False

    _commit(repo, "tx-verify/Cargo.toml", "[package] x", when=BUILD_TIME + 60)
    result = _entry_source(registry, "tx-verify")
    assert result["stale"] is True
    assert result["stale_reason"].startswith("tx-verify/Cargo.toml changed in commit ")


def test_device_image_is_stale_after_a_commit_to_its_checkout(tmp_path, cargo_target):
    checkout = _repo(tmp_path / "coldcard", {"lib.c": "one"}, name="coldcard")
    manifest = ProviderManifest.from_dict({
        "id": "coldcard", "name": "C", "kind": "device", "checkout": "coldcard",
        "launch": {"python": "harness", "module": "sp_interop.providers.coldcard"}, "roles": ["sign"],
    })
    registry = Registry(tmp_path, HarnessConfig(tmp_path / "artifacts", {"coldcard": checkout}),
                        {"coldcard": ProviderEntry(manifest, True)})
    _binary(checkout.path / "unix" / "coldcard-mpy", BUILD_TIME)
    assert _entry_source(registry, "coldcard")["stale"] is False

    _commit(checkout.path, "lib.c", "two", when=BUILD_TIME + 50)
    stale = _entry_source(registry, "coldcard")
    assert stale["stale"] is True
    assert stale["stale_reason"].endswith("after coldcard-mpy was built; rebuild it")


def test_build_byproduct_does_not_make_a_jade_image_stale(tmp_path):
    checkout = _repo(tmp_path / "jade", {"lib.c": "one", "dependencies.lock.esp32": "lock"}, name="jade")
    manifest = ProviderManifest.from_dict({
        "id": "jade", "name": "J", "kind": "device", "checkout": "jade",
        "launch": {"python": "harness", "module": "sp_interop.providers.jade"}, "roles": ["sign"],
    })
    registry = Registry(tmp_path, HarnessConfig(tmp_path / "artifacts", {"jade": checkout}),
                        {"jade": ProviderEntry(manifest, True)})
    _binary(checkout.path / "build" / "flash_image.bin", BUILD_TIME)
    _edit(checkout.path, "dependencies.lock.esp32", "rewritten", BUILD_TIME + 50)
    assert _entry_source(registry, "jade")["stale"] is False

    _edit(checkout.path, "lib.c", "two", BUILD_TIME + 60)
    assert _entry_source(registry, "jade")["stale"] is True


def test_library_that_runs_from_its_checkout_is_never_stale(tmp_path):
    checkout = _repo(tmp_path / "btclib", {"lib.py": "one"}, name="btclib")
    _commit(checkout.path, "lib.py", "two", when=BUILD_TIME + 999)
    assert _entry_source(_registry(tmp_path, "btclib", checkout), "btclib")["stale"] is False


def test_missing_artifact_or_checkout_is_unknown(tmp_path, cargo_target, local_spdk):
    missing = _registry(tmp_path, "spdk", Checkout("spdk", tmp_path / "absent"))
    result = _entry_source(missing, "spdk")
    assert result["path"] == str(tmp_path / "absent")
    assert result["revision"] is None and result["dirty"] is None and result["stale"] is None

    checkout = _repo(tmp_path / "spdk", {"lib.rs": "one"}, name="spdk")
    assert _entry_source(_registry(tmp_path, "spdk", checkout), "spdk")["stale"] is None


def test_jj_checkout_reports_git_head_and_the_working_copy_only_when_it_differs(tmp_path, monkeypatch):
    checkout = _repo(tmp_path / "btclib", {"lib.py": "one"}, name="btclib")
    (checkout.path / ".jj").mkdir()
    head = _git(checkout.path, "rev-parse", "HEAD")
    registry = _registry(tmp_path, "btclib", checkout)

    class Working:
        revision = "f" * 40
        dirty = False

    monkeypatch.setattr(source, "inspect_checkout", lambda *args, **kwargs: Working)
    result = _entry_source(registry, "btclib")
    assert result["revision"] == head
    assert result["jj_working_copy"] == "f" * 40

    Working.revision = head
    result = _entry_source(registry, "btclib")
    assert result["revision"] == head and result["jj_working_copy"] is None

    _edit(checkout.path, "lib.py", "two", LATER)
    assert _entry_source(registry, "btclib")["dirty"] is True


def test_real_checkout_state_is_the_inspected_revision_when_not_jj(tmp_path):
    checkout = _repo(tmp_path / "btclib", {"lib.py": "one"}, name="btclib")
    registry = _registry(tmp_path, "btclib", checkout)
    result = _entry_source(registry, "btclib")
    assert result["revision"] == real_inspect(checkout, allow_dirty=True).revision
    assert result["jj_working_copy"] is None
