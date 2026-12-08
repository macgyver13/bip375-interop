import subprocess
from pathlib import Path

import pytest

from sp_interop.core.config import write_lock
from sp_interop.core.models import Checkout, HarnessConfig
from sp_interop.core.stamp import Source, record
from sp_interop import delta as delta_module
from sp_interop.delta import delta
from sp_interop.manifest import ProviderEntry, ProviderManifest, Registry


def _git(path: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(path), "-c", "user.email=t@t", "-c", "user.name=t", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def _repo(path: Path, files: dict[str, str]) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    for relative, text in files.items():
        (path / relative).parent.mkdir(parents=True, exist_ok=True)
        (path / relative).write_text(text)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "init")
    return path


def _commit(path: Path, relative: str, text: str, subject: str) -> str:
    (path / relative).write_text(text)
    _git(path, "add", relative)
    _git(path, "commit", "-q", "-m", subject)
    return _git(path, "rev-parse", "HEAD")


def _lock(tmp_path: Path) -> Path:
    path = tmp_path / "empty.lock"
    write_lock(path, {})
    return path


def _registry(root: Path, provider_id: str, checkout: Checkout | None, kind: str = "library") -> Registry:
    manifest = ProviderManifest.from_dict({
        "id": provider_id, "name": provider_id, "kind": kind,
        "checkout": checkout.name if checkout else None,
        "launch": {"python": "harness", "module": "sp_interop.providers.spdk"},
        "roles": ["judge"],
    })
    checkouts = {checkout.name: checkout} if checkout else {}
    return Registry(root, HarnessConfig(root / "artifacts", checkouts), {provider_id: ProviderEntry(manifest, True)})


@pytest.fixture
def cargo_target(tmp_path, monkeypatch):
    target = tmp_path / "target"
    monkeypatch.setenv("CARGO_TARGET_DIR", str(target))
    return target


def test_uncommitted_files_with_line_counts(tmp_path):
    checkout = Checkout("btclib", _repo(tmp_path / "btclib", {
        "kept.txt": "one\ntwo\nthree\n", "moved.txt": "moved\n", "bin.dat": "data\n",
    }))
    path = checkout.path
    (path / "kept.txt").write_text("one\ntwo\nthree\nfour\n")
    (path / "bin.dat").write_bytes(b"\0\1\2")
    (path / "staged.txt").write_text("a\nb\n")
    _git(path, "add", "staged.txt")
    _git(path, "mv", "moved.txt", "renamed.txt")
    (path / "new.txt").write_text("x\ny")
    (path / "blob.bin").write_bytes(b"\0binary")

    result = delta(_registry(tmp_path, "btclib", checkout), "btclib", _lock(tmp_path))

    files = {item["path"]: (item["added"], item["removed"]) for item in result["uncommitted"]["files"]}
    assert files == {
        "bin.dat": (None, None),
        "blob.bin": (None, None),
        "kept.txt": (1, 0),
        "moved.txt": (0, 0),
        "new.txt": (2, 0),
        "renamed.txt": (0, 0),
        "staged.txt": (2, 0),
    }
    assert result["since_build"] is None
    assert result["unavailable"]["since_build"] == "not a built provider"


def test_clean_checkout_has_no_uncommitted_files(tmp_path):
    checkout = Checkout("btclib", _repo(tmp_path / "btclib", {"lib.py": "one\n"}))
    result = delta(_registry(tmp_path, "btclib", checkout), "btclib", _lock(tmp_path))
    assert result["uncommitted"] == {"files": []}


def _coldcard(tmp_path: Path, checkout: Checkout) -> Registry:
    image = checkout.path / "unix" / "coldcard-mpy"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"image")
    record(image, {"checkout": Source(checkout.path)})
    return _registry(tmp_path, "coldcard", checkout, kind="device")


def test_since_build_lists_changed_added_and_removed_files(tmp_path):
    checkout = Checkout("coldcard", _repo(tmp_path / "coldcard", {"lib.c": "one", "gone.c": "old"}))
    registry = _coldcard(tmp_path, checkout)
    assert delta(registry, "coldcard", _lock(tmp_path))["since_build"] == {"stale": False, "files": []}

    _commit(checkout.path, "lib.c", "two", "edit")
    _git(checkout.path, "rm", "-q", "gone.c")
    (checkout.path / "new.c").write_text("fresh")
    _git(checkout.path, "add", "new.c")

    result = delta(registry, "coldcard", _lock(tmp_path))
    assert result["since_build"] == {"stale": True, "files": [
        {"artifact": "coldcard-mpy", "source": "checkout", "path": "gone.c", "change": "removed"},
        {"artifact": "coldcard-mpy", "source": "checkout", "path": "lib.c", "change": "changed"},
        {"artifact": "coldcard-mpy", "source": "checkout", "path": "new.c", "change": "added"},
    ]}
    assert "since_build" not in result["unavailable"]


def test_since_build_names_the_missing_stamp(tmp_path):
    checkout = Checkout("jade", _repo(tmp_path / "jade", {"lib.c": "one"}))
    result = delta(_registry(tmp_path, "jade", checkout, kind="device"), "jade", _lock(tmp_path))
    assert result["since_build"] is None
    assert result["unavailable"]["since_build"] == "no build stamp for flash_image.bin"


@pytest.mark.parametrize("direction", ["ahead", "behind"])
def test_baseline_ahead_and_behind_from_the_lock(tmp_path, direction):
    checkout = Checkout("btclib", _repo(tmp_path / "btclib", {"file": "first"}))
    first = _git(checkout.path, "rev-parse", "HEAD")
    second = _commit(checkout.path, "file", "second", "second subject")
    baseline, live = (first, second) if direction == "ahead" else (second, first)
    if direction == "behind":
        _git(checkout.path, "checkout", "-q", "--detach", first)
    lock = tmp_path / "baseline.lock"
    write_lock(lock, {"btclib": baseline})

    result = delta(_registry(tmp_path, "btclib", checkout), "btclib", lock)

    baseline_view = result["baseline"]
    assert baseline_view["lock"] == str(lock.resolve())
    assert baseline_view["baseline_revision"] == baseline
    assert baseline_view["revision"] == live
    assert baseline_view["status"] == direction
    assert (baseline_view["ahead"], baseline_view["behind"]) == {"ahead": (1, 0), "behind": (0, 1)}[direction]
    assert baseline_view["changed_files"] == ["file"]
    assert [item["subject"] for item in baseline_view["commits"]] == (
        ["second subject"] if direction == "ahead" else [])


def test_checkout_without_a_pin_has_no_baseline_view(tmp_path):
    checkout = Checkout("btclib", _repo(tmp_path / "btclib", {"file": "one"}))
    lock = tmp_path / "baseline.lock"
    write_lock(lock, {})
    result = delta(_registry(tmp_path, "btclib", checkout), "btclib", lock)
    assert result["baseline"] is None
    assert result["unavailable"]["baseline"] == f"no baseline pin for btclib in {lock.resolve()}"


def test_missing_checkout_says_so_in_both_views(tmp_path):
    checkout = Checkout("btclib", tmp_path / "absent")
    result = delta(_registry(tmp_path, "btclib", checkout), "btclib", _lock(tmp_path))
    assert result["path"] == str(tmp_path / "absent")
    assert result["uncommitted"] is None and result["baseline"] is None
    assert result["unavailable"]["uncommitted"] == f"checkout is missing: {tmp_path / 'absent'}"


def test_spdk_note_names_the_pinned_revisions_for_a_pinned_build(tmp_path, monkeypatch, cargo_target):
    monkeypatch.setattr(delta_module, "built_revisions", lambda: {"spdk": "7df4615a"})
    repo = _repo(tmp_path / "harness", {"spdk-cli/Cargo.toml": (
        '[dependencies]\n'
        'psbt = { git = "https://example.com/spdk.git", rev = "aaaa1111" }\n'
        'psbt-v2 = { git = "https://example.com/psbt.git", rev = "bbbb2222", features = ["miniscript"] }\n'
    )})
    registry = _registry(repo, "spdk", None)
    note = delta(registry, "spdk", _lock(tmp_path))["note"]
    assert note == ("The tested spdk code is pinned separately in spdk-cli/Cargo.toml: spdk aaaa1111, "
                    "rust-psbt bbbb2222. Baseline ahead and behind describe the spdk checkout, "
                    "not the code that ran.")


def test_spdk_local_build_has_no_pinned_note(tmp_path, monkeypatch, cargo_target):
    monkeypatch.setattr(delta_module, "built_revisions", lambda: {"spdk": "local"})
    registry = _registry(_repo(tmp_path / "harness", {"x": "y"}), "spdk", None)
    assert delta(registry, "spdk", _lock(tmp_path))["note"] is None


def test_other_providers_have_no_note(tmp_path):
    checkout = Checkout("btclib", _repo(tmp_path / "btclib", {"file": "one"}))
    result = delta(_registry(tmp_path, "btclib", checkout), "btclib", _lock(tmp_path))
    assert result["note"] is None
