import os
import subprocess
from pathlib import Path

import pytest

from bip375_interop.models import Checkout, HarnessConfig
from sp_interop import source
from sp_interop.manifest import ProviderEntry, ProviderManifest, Registry

COMMIT_TIME = 2_000_000_000
BUILD_TIME = COMMIT_TIME + 100


def _git(path: Path, *args: str, when: int = COMMIT_TIME) -> None:
    env = {**os.environ, "GIT_AUTHOR_DATE": f"{when} +0000", "GIT_COMMITTER_DATE": f"{when} +0000"}
    subprocess.run(["git", "-C", str(path), "-c", "user.email=t@t", "-c", "user.name=t", *args],
                   check=True, capture_output=True, env=env)


def _checkout(path: Path, name: str = "spdk") -> Checkout:
    """A git checkout with one committed file, its mtime set to the commit time."""

    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    (path / "lib.rs").write_text("one")
    _git(path, "add", "lib.rs")
    _git(path, "commit", "-q", "-m", "one")
    os.utime(path / "lib.rs", (COMMIT_TIME, COMMIT_TIME))
    return Checkout(name, path)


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


@pytest.fixture
def cargo_target(tmp_path, monkeypatch):
    target = tmp_path / "target"
    monkeypatch.setenv("CARGO_TARGET_DIR", str(target))
    return target


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A fake harness repo whose crates' manifests the staleness rules read."""

    root = tmp_path / "repo"
    for crate in ("spdk-cli", "tx-verify"):
        (root / crate).mkdir(parents=True)
        (root / crate / "Cargo.toml").write_text("[package]")
        (root / crate / "Cargo.lock").write_text("version = 4")
    monkeypatch.setattr(source, "REPO", root)
    return root


def _entry_source(registry: Registry, provider_id: str, implementation=None) -> dict:
    return source.source_of(registry, registry.providers[provider_id], implementation)


def test_checkout_reports_revision_dirty_and_runs(tmp_path, repo, cargo_target, monkeypatch):
    monkeypatch.setattr(source, "built_revisions", lambda: {"spdk": "local"})
    checkout = _checkout(tmp_path / "spdk")
    registry = _registry(repo, "spdk", checkout)
    head = _git_head(checkout.path)
    _binary(cargo_target / "release" / "spdk-cli", BUILD_TIME)

    clean = _entry_source(registry, "spdk", {"version": "spdk@local:abc", "sourceRevision": head})
    assert clean == {"path": str(checkout.path), "revision": head, "dirty": False,
                     "runs": "spdk@local:abc", "runs_revision": head, "stale": False,
                     "stale_reason": None}

    (checkout.path / "lib.rs").write_text("two")
    dirty = _entry_source(registry, "spdk")
    assert dirty["dirty"] is True
    assert dirty["runs"] is None and dirty["runs_revision"] is None


def test_pinned_spdk_is_judged_by_its_crate_not_its_checkout(tmp_path, repo, cargo_target, monkeypatch):
    monkeypatch.setattr(source, "built_revisions", lambda: {"spdk": "0123456789abcdef"})
    checkout = _checkout(tmp_path / "spdk")
    registry = _registry(repo, "spdk", checkout)
    _binary(cargo_target / "release" / "spdk-cli", BUILD_TIME)
    # A newer edit to the checkout does not matter for a pinned build.
    os.utime(checkout.path / "lib.rs", (BUILD_TIME + 500, BUILD_TIME + 500))

    assert _entry_source(registry, "spdk")["stale"] is False

    os.utime(repo / "spdk-cli" / "Cargo.lock", (BUILD_TIME + 50, BUILD_TIME + 50))
    stale = _entry_source(registry, "spdk")
    assert stale["stale"] is True
    assert stale["stale_reason"] == "spdk-cli was built before the latest change to spdk-cli/Cargo.lock; rebuild it"


def test_local_spdk_is_stale_when_the_checkout_changes_after_the_build(tmp_path, repo, cargo_target, monkeypatch):
    monkeypatch.setattr(source, "built_revisions", lambda: {"spdk": "local"})
    checkout = _checkout(tmp_path / "spdk")
    registry = _registry(repo, "spdk", checkout)
    binary = _binary(cargo_target / "release" / "spdk-cli", BUILD_TIME)
    assert _entry_source(registry, "spdk")["stale"] is False

    os.utime(checkout.path / "lib.rs", (BUILD_TIME - 10, BUILD_TIME - 10))
    os.utime(binary, (BUILD_TIME - 100, BUILD_TIME - 100))
    stale = _entry_source(registry, "spdk")
    assert stale["stale"] is True
    assert stale["stale_reason"] == f"spdk-cli was built before the latest change in {checkout.path}; rebuild it"


def test_newer_commit_makes_a_device_image_stale(tmp_path, repo):
    checkout = _checkout(tmp_path / "coldcard", name="coldcard")
    manifest = ProviderManifest.from_dict({
        "id": "coldcard", "name": "C", "kind": "device", "checkout": "coldcard",
        "launch": {"python": "harness", "module": "sp_interop.providers.coldcard"}, "roles": ["sign"],
    })
    registry = Registry(repo, HarnessConfig(repo / "artifacts", {"coldcard": checkout}),
                        {"coldcard": ProviderEntry(manifest, True)})
    _binary(checkout.path / "unix" / "coldcard-mpy", BUILD_TIME)
    assert _entry_source(registry, "coldcard")["stale"] is False

    _git(checkout.path, "commit", "-q", "--allow-empty", "-m", "two", when=BUILD_TIME + 50)
    stale = _entry_source(registry, "coldcard")
    assert stale["stale"] is True
    assert stale["stale_reason"].startswith("coldcard-mpy was built before the latest change in ")


def test_build_byproduct_does_not_make_a_jade_image_stale(tmp_path, repo):
    checkout = _checkout(tmp_path / "jade", name="jade")
    (checkout.path / "dependencies.lock.esp32").write_text("lock")
    _git(checkout.path, "add", "dependencies.lock.esp32")
    _git(checkout.path, "commit", "-q", "-m", "lock")
    manifest = ProviderManifest.from_dict({
        "id": "jade", "name": "J", "kind": "device", "checkout": "jade",
        "launch": {"python": "harness", "module": "sp_interop.providers.jade"}, "roles": ["sign"],
    })
    registry = Registry(repo, HarnessConfig(repo / "artifacts", {"jade": checkout}),
                        {"jade": ProviderEntry(manifest, True)})
    _binary(checkout.path / "build" / "flash_image.bin", BUILD_TIME)
    os.utime(checkout.path / "dependencies.lock.esp32", (BUILD_TIME + 50, BUILD_TIME + 50))
    assert _entry_source(registry, "jade")["stale"] is False


def test_tx_verify_is_judged_by_its_crate(tmp_path, repo, cargo_target):
    registry = _registry(repo, "tx-verify", None)
    _binary(cargo_target / "release" / "tx-verify", BUILD_TIME)
    assert _entry_source(registry, "tx-verify") == {
        "path": None, "revision": None, "dirty": None, "runs": None, "runs_revision": None,
        "stale": False, "stale_reason": None}

    os.utime(repo / "tx-verify" / "Cargo.toml", (BUILD_TIME + 1, BUILD_TIME + 1))
    stale = _entry_source(registry, "tx-verify")
    assert stale["stale"] is True
    assert stale["stale_reason"] == "tx-verify was built before the latest change to tx-verify/Cargo.toml; rebuild it"


def test_library_that_runs_from_its_checkout_is_never_stale(tmp_path, repo):
    checkout = _checkout(tmp_path / "btclib", name="btclib")
    registry = _registry(repo, "btclib", checkout)
    _git(checkout.path, "commit", "-q", "--allow-empty", "-m", "later", when=BUILD_TIME + 999)
    assert _entry_source(registry, "btclib")["stale"] is False


def test_missing_artifact_or_checkout_is_unknown(tmp_path, repo, cargo_target, monkeypatch):
    monkeypatch.setattr(source, "built_revisions", lambda: {"spdk": "local"})
    registry = _registry(repo, "tx-verify", None)
    assert _entry_source(registry, "tx-verify")["stale"] is None

    missing = _registry(repo, "spdk", Checkout("spdk", tmp_path / "absent"))
    result = _entry_source(missing, "spdk")
    assert result["path"] == str(tmp_path / "absent")
    assert result["revision"] is None and result["dirty"] is None and result["stale"] is None


def _git_head(path: Path) -> str:
    return subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], capture_output=True,
                          text=True, check=True).stdout.strip()
