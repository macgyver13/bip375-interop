import os
import subprocess
from pathlib import Path

import pytest

from sp_interop.core.models import Checkout, HarnessConfig
from sp_interop.core.stamp import Source, record
from sp_interop import source
from sp_interop.manifest import ProviderEntry, ProviderManifest, Registry


def _git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), "-c", "user.email=t@t", "-c", "user.name=t", *args],
                   check=True, capture_output=True)


def _repo(path: Path, files: dict[str, str]) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    for relative, text in files.items():
        (path / relative).parent.mkdir(parents=True, exist_ok=True)
        (path / relative).write_text(text)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "init")
    return path


def _commit(path: Path, relative: str, text: str) -> None:
    (path / relative).write_text(text)
    _git(path, "add", relative)
    _git(path, "commit", "-q", "-m", f"edit {relative}")


def _registry(root: Path, provider_id: str, checkout: Checkout | None, kind: str = "library") -> Registry:
    manifest = ProviderManifest.from_dict({
        "id": provider_id, "name": provider_id, "kind": kind,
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
def pinned_spdk(monkeypatch):
    monkeypatch.setattr(source, "built_revisions", lambda: {"spdk": "0123456789abcdef"})


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A harness repo whose crates the provider rules read, freshly checked out."""

    root = _repo(tmp_path / "harness", {
        "spdk-cli/Cargo.toml": "[package]", "spdk-cli/Cargo.lock": "version = 4",
        "spdk-cli/src/main.rs": "fn main() {}",
        "spdk-coordinator/Cargo.toml": "[package]", "spdk-coordinator/src/main.rs": "fn main() {}",
        "tx-verify/Cargo.toml": "[package]", "tx-verify/src/main.rs": "fn main() {}",
        "other.txt": "x",
    })
    monkeypatch.setattr(source, "REPO", root)
    return root


def _stamp_crates(repo: Path, cargo_target: Path, *crates: str, checkout: Checkout | None = None) -> None:
    """What the harness build writes: a stamp beside each binary, from the sources as they are now."""

    for crate in crates:
        sources = {"crate": Source(repo, (crate,))}
        if checkout is not None:
            sources["checkout"] = Source(checkout.path, (), " in the spdk checkout",
                                         " (spdk is a local development build)")
        binary = cargo_target / "release" / crate
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_bytes(b"binary")
        record(binary, sources)


def test_fresh_worktree_with_new_mtimes_is_not_stale(repo, cargo_target, pinned_spdk):
    _stamp_crates(repo, cargo_target, "spdk-cli", "spdk-coordinator")
    for path in repo.rglob("*"):
        if path.is_file() and ".git" not in path.parts:
            os.utime(path, (4_000_000_000, 4_000_000_000))
    result = _entry_source(_registry(repo, "spdk", None), "spdk")
    assert result["stale"] is False and result["stale_reason"] is None


def test_pinned_spdk_is_stale_only_for_its_own_crates(repo, cargo_target, pinned_spdk):
    _stamp_crates(repo, cargo_target, "spdk-cli", "spdk-coordinator")
    registry = _registry(repo, "spdk", None)

    _commit(repo, "other.txt", "y")
    assert _entry_source(registry, "spdk")["stale"] is False

    _commit(repo, "spdk-cli/Cargo.lock", "version = 5")
    result = _entry_source(registry, "spdk")
    assert result["stale"] is True
    assert result["stale_reason"] == "spdk-cli/Cargo.lock changed after spdk-cli was built; rebuild it"


def test_coordinator_edit_makes_spdk_stale(repo, cargo_target, pinned_spdk):
    _stamp_crates(repo, cargo_target, "spdk-cli", "spdk-coordinator")
    (repo / "spdk-coordinator" / "src" / "main.rs").write_text("fn main() { }")
    result = _entry_source(_registry(repo, "spdk", None), "spdk")
    assert result["stale"] is True
    assert result["stale_reason"] == ("spdk-coordinator/src/main.rs changed after spdk-coordinator was built; "
                                      "rebuild it")


def test_missing_stamp_is_unknown_not_guessed(repo, cargo_target, pinned_spdk):
    result = _entry_source(_registry(repo, "spdk", None), "spdk")
    assert result["stale"] is None
    assert result["stale_reason"] == ("built outside the harness; run `sp-interop projects build spdk` "
                                      "to track it")


def test_tx_verify_is_judged_by_its_own_crate(repo, cargo_target):
    _stamp_crates(repo, cargo_target, "tx-verify")
    registry = _registry(repo, "tx-verify", None, kind="validator")
    _commit(repo, "spdk-cli/src/main.rs", "fn main() { }")
    assert _entry_source(registry, "tx-verify")["stale"] is False

    _commit(repo, "tx-verify/src/main.rs", "fn main() { }")
    result = _entry_source(registry, "tx-verify")
    assert result["stale"] is True
    assert result["stale_reason"] == "tx-verify/src/main.rs changed after tx-verify was built; rebuild it"
    assert _entry_source(registry, "tx-verify")["path"] is None


def test_local_spdk_judges_the_whole_checkout_and_says_so(tmp_path, repo, cargo_target, local_spdk):
    checkout = Checkout("spdk", _repo(tmp_path / "spdk", {"lib.rs": "one"}))
    _stamp_crates(repo, cargo_target, "spdk-cli", "spdk-coordinator", checkout=checkout)
    registry = _registry(repo, "spdk", checkout)
    assert _entry_source(registry, "spdk")["stale"] is False

    (checkout.path / "lib.rs").write_text("two")
    result = _entry_source(registry, "spdk")
    assert result["stale"] is True
    assert result["stale_reason"] == ("lib.rs in the spdk checkout changed after spdk-cli was built "
                                      "(spdk is a local development build); rebuild it")


def test_dirty_local_build_then_commit_of_the_same_content_is_fresh(tmp_path, repo, cargo_target, local_spdk):
    checkout = Checkout("spdk", _repo(tmp_path / "spdk", {"lib.rs": "one"}))
    (checkout.path / "lib.rs").write_text("two")
    _stamp_crates(repo, cargo_target, "spdk-cli", "spdk-coordinator", checkout=checkout)
    _commit(checkout.path, "lib.rs", "two")
    result = _entry_source(_registry(repo, "spdk", checkout), "spdk")
    assert result["stale"] is False
    assert result["dirty"] is False


def test_local_spdk_without_its_checkout_is_unknown(repo, cargo_target, local_spdk):
    result = _entry_source(_registry(repo, "spdk", None), "spdk")
    assert result["stale"] is None


def test_coldcard_image_is_judged_by_its_checkout(tmp_path):
    checkout = Checkout("coldcard", _repo(tmp_path / "coldcard", {"lib.c": "one"}))
    _commit(checkout.path, "lib.c", "two")
    image = checkout.path / "unix" / "coldcard-mpy"
    image.parent.mkdir()
    image.write_bytes(b"image")
    record(image, {"checkout": Source(checkout.path)})
    registry = _registry(tmp_path, "coldcard", checkout, kind="device")
    assert _entry_source(registry, "coldcard")["stale"] is False

    _commit(checkout.path, "lib.c", "three")
    result = _entry_source(registry, "coldcard")
    assert result["stale"] is True
    assert result["stale_reason"] == "lib.c changed after coldcard-mpy was built; rebuild it"


def test_jade_image_is_stale_after_an_edit_to_its_checkout(tmp_path):
    checkout = Checkout("jade", _repo(tmp_path / "jade", {"lib.c": "one"}))
    image = checkout.path / "build" / "flash_image.bin"
    image.parent.mkdir()
    image.write_bytes(b"image")
    record(image, {"checkout": Source(checkout.path)})
    registry = _registry(tmp_path, "jade", checkout, kind="device")
    (checkout.path / "lib.c").write_text("two")
    assert _entry_source(registry, "jade")["stale"] is True


def test_library_that_runs_from_its_checkout_is_never_stale(tmp_path):
    checkout = Checkout("btclib", _repo(tmp_path / "btclib", {"lib.py": "one"}))
    _commit(checkout.path, "lib.py", "two")
    assert _entry_source(_registry(tmp_path, "btclib", checkout), "btclib")["stale"] is False


def test_missing_checkout_is_unknown(tmp_path, repo, cargo_target, local_spdk):
    missing = Checkout("spdk", tmp_path / "absent")
    result = _entry_source(_registry(repo, "spdk", missing), "spdk")
    assert result["path"] == str(tmp_path / "absent")
    assert result["revision"] is None and result["dirty"] is None and result["stale"] is None


def test_jj_checkout_reports_git_head_and_the_working_copy_only_when_it_differs(tmp_path, monkeypatch):
    checkout = Checkout("btclib", _repo(tmp_path / "btclib", {"lib.py": "one"}))
    (checkout.path / ".jj").mkdir()
    head = subprocess.run(["git", "-C", str(checkout.path), "rev-parse", "HEAD"], capture_output=True,
                          text=True, check=True).stdout.strip()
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

    (checkout.path / "lib.py").write_text("two")
    assert _entry_source(registry, "btclib")["dirty"] is True


def test_source_object_keys(tmp_path):
    checkout = Checkout("btclib", _repo(tmp_path / "btclib", {"lib.py": "one"}))
    result = _entry_source(_registry(tmp_path, "btclib", checkout), "btclib")
    assert set(result) == {"path", "revision", "dirty", "jj_working_copy", "runs", "runs_revision",
                           "stale", "stale_reason"}
