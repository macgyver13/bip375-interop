import json
import os
import subprocess
from pathlib import Path

import pytest

from sp_interop.core.errors import InteropError
from sp_interop.core.stamp import Source, judge, record, snapshot, spdk_locked_revisions, stamp_path


def _git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), "-c", "user.email=t@t", "-c", "user.name=t", *args],
                   check=True, capture_output=True)


def _repo(path: Path, files: dict[str, str]) -> Path:
    path.mkdir(parents=True)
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


@pytest.fixture
def out(tmp_path) -> Path:
    directory = tmp_path / "out"
    directory.mkdir()
    return directory


def _built(out: Path, repo: Path, scope: tuple[str, ...] = ()) -> Path:
    artifact = out / "tool"
    artifact.write_bytes(b"binary")
    record(artifact, {"crate": Source(repo, scope)})
    return artifact


def test_stamp_is_written_beside_the_artifact(tmp_path, out):
    repo = _repo(tmp_path / "repo", {"lib.rs": "one"})
    artifact = _built(out, repo)
    assert stamp_path(artifact) == out / "tool.source"
    assert "lib.rs" in stamp_path(artifact).read_text()


def test_clean_build_is_fresh_after_an_unrelated_commit(tmp_path, out):
    repo = _repo(tmp_path / "repo", {"lib.rs": "one", "other.txt": "x"})
    artifact = _built(out, repo, scope=("lib.rs",))
    _commit(repo, "other.txt", "y")
    assert judge(artifact, "spdk", {"crate": Source(repo, ("lib.rs",))}) == (False, None)


def test_dirty_build_then_commit_of_the_same_content_is_fresh(tmp_path, out):
    repo = _repo(tmp_path / "repo", {"lib.rs": "one"})
    (repo / "lib.rs").write_text("two")
    artifact = _built(out, repo)
    _commit(repo, "lib.rs", "two")
    assert judge(artifact, "spdk", {"crate": Source(repo)}) == (False, None)


def test_same_size_rewrite_in_the_indexed_second_is_stamped_by_content(tmp_path, out):
    repo = _repo(tmp_path / "repo", {"lib.rs": "x"})
    lib = repo / "lib.rs"
    lib.write_text("one")
    os.utime(lib, (1_700_000_000, 1_700_000_000))
    _git(repo, "add", "lib.rs")
    lib.write_text("two")
    os.utime(lib, (1_700_000_000, 1_700_000_000))
    artifact = _built(out, repo)
    blob = subprocess.run(["git", "-C", str(repo), "hash-object", "lib.rs"],
                          check=True, capture_output=True, text=True).stdout.strip()
    assert json.loads(stamp_path(artifact).read_text())["crate"]["files"] == {"lib.rs": f"100644 {blob}"}


def test_commit_then_build_is_fresh(tmp_path, out):
    repo = _repo(tmp_path / "repo", {"lib.rs": "one"})
    _commit(repo, "lib.rs", "two")
    artifact = _built(out, repo)
    assert judge(artifact, "spdk", {"crate": Source(repo)}) == (False, None)


def test_edit_after_the_build_is_stale_and_named(tmp_path, out):
    repo = _repo(tmp_path / "repo", {"lib.rs": "one", "other.txt": "x"})
    artifact = _built(out, repo)
    (repo / "lib.rs").write_text("two")
    assert judge(artifact, "spdk", {"crate": Source(repo)}) == (
        True, "lib.rs changed after tool was built; rebuild it")


def test_edit_outside_the_scope_is_ignored(tmp_path, out):
    repo = _repo(tmp_path / "repo", {"crate/lib.rs": "one", "other.txt": "x"})
    artifact = _built(out, repo, scope=("crate",))
    (repo / "other.txt").write_text("y")
    assert judge(artifact, "spdk", {"crate": Source(repo, ("crate",))}) == (False, None)
    (repo / "crate" / "lib.rs").write_text("two")
    assert judge(artifact, "spdk", {"crate": Source(repo, ("crate",))}) == (
        True, "crate/lib.rs changed after tool was built; rebuild it")


def test_no_stamp_is_unknown_with_a_pointer_to_the_harness(tmp_path, out):
    repo = _repo(tmp_path / "repo", {"lib.rs": "one"})
    artifact = out / "tool"
    artifact.write_bytes(b"binary")
    assert judge(artifact, "spdk", {"crate": Source(repo)}) == (
        None, "built outside the harness; run `sp-interop projects build spdk` to track it")


def test_stamp_with_a_different_source_layout_is_stale(tmp_path, out):
    repo = _repo(tmp_path / "repo", {"lib.rs": "one"})
    artifact = _built(out, repo)
    verdict = judge(artifact, "spdk", {"crate": Source(repo), "checkout": Source(repo)})
    assert verdict == (True, "tool was built from a different source layout; rebuild it")


def test_checkout_changes_are_named_with_their_where_and_note(tmp_path, out):
    repo = _repo(tmp_path / "repo", {"src/x.c": "one"})
    artifact = out / "tool"
    artifact.write_bytes(b"binary")
    source = Source(repo, (), " in the spdk checkout", " (spdk is a local development build)")
    record(artifact, {"checkout": source})
    (repo / "src" / "x.c").write_text("two")
    assert judge(artifact, "spdk", {"checkout": source}) == (
        True, "src/x.c in the spdk checkout changed after tool was built "
              "(spdk is a local development build); rebuild it")


def test_submodule_change_is_named_and_its_mtime_is_not_used(tmp_path, out):
    sub = _repo(tmp_path / "libsub", {"sub.txt": "one"})
    parent = _repo(tmp_path / "parent", {"lib.rs": "one"})
    subprocess.run(["git", "-C", str(parent), "-c", "protocol.file.allow=always",
                    "submodule", "add", "-q", str(sub), "libsub"], check=True, capture_output=True)
    _git(parent, "commit", "-q", "-m", "add libsub")
    artifact = _built(out, parent)
    os.utime(parent / "libsub", (0, 0))
    assert judge(artifact, "spdk", {"crate": Source(parent)}) == (False, None)

    _commit(sub, "sub.txt", "two")
    subprocess.run(["git", "-C", str(parent / "libsub"), "fetch", "-q", str(sub)], check=True)
    subprocess.run(["git", "-C", str(parent / "libsub"), "checkout", "-q", "FETCH_HEAD"], check=True)
    assert judge(artifact, "spdk", {"crate": Source(parent)}) == (
        True, "submodule libsub changed after tool was built; rebuild it")


def test_snapshot_reports_none_outside_git(tmp_path):
    assert snapshot(tmp_path) is None


def test_spdk_locked_revisions_reads_the_lock(tmp_path):
    lock = tmp_path / "Cargo.lock"
    lock.write_text('[[package]]\nname = "psbt"\nsource = "git+https://x#abc123"\n\n'
                    '[[package]]\nname = "psbt-v2"\nsource = "git+https://y#def456"\n')
    assert spdk_locked_revisions(lock) == {"spdk": "abc123", "rust-psbt": "def456"}
    lock.write_text('[[package]]\nname = "psbt"\n')
    assert spdk_locked_revisions(lock) == {"spdk": "local"}


def test_build_writes_the_stamp_for_a_device_image(tmp_path):
    from sp_interop.core.build import _record_stamps
    from sp_interop.core.models import Checkout as CheckoutConfig, HarnessConfig

    repo = _repo(tmp_path / "coldcard", {"lib.c": "one"})
    image = repo / "unix" / "coldcard-mpy"
    image.parent.mkdir()
    image.write_bytes(b"image")
    config = HarnessConfig(tmp_path / "artifacts", {"coldcard": CheckoutConfig("coldcard", repo)})
    _record_stamps("coldcard", config)
    assert stamp_path(image).is_file()
    assert judge(image, "coldcard", {"checkout": Source(repo)}) == (False, None)
