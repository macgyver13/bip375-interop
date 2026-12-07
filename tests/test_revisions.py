import subprocess
import pytest
from pathlib import Path
from sp_interop.revisions import resolve_revision, export_tree, RevisionError

def test_resolve_and_export(tmp_path):
    repo = _jj_repo(tmp_path)
    (repo / "bip-0375").mkdir()
    (repo / "bip-0375" / "test_runner.py").write_text("runner\n")
    (repo / "bip375_test_vectors.json").write_text("{}\n")
    _jj(repo, "commit", "-m", "runner and vectors")
    resolved = resolve_revision(repo, "@-", "bips")
    assert len(resolved.commit_id) == 40
    assert resolved.vcs == "jj"

    out = export_tree(resolved, tmp_path / "export")
    assert (out / "bip-0375" / "test_runner.py").read_text() == "runner\n"
    assert (out / "bip375_test_vectors.json").is_file()


def test_divergent_error(tmp_path):
    repo = _jj_repo(tmp_path)
    (repo / "f.txt").write_text("a\n")
    _jj(repo, "describe", "-m", "one")
    change = _jj_out(repo, "log", "-r", "@", "--no-graph", "-T", "change_id")
    operation = _jj_out(repo, "op", "log", "-n1", "--no-graph", "-T", "id.short()")
    _jj(repo, "describe", "-m", "two")
    _jj(repo, "--at-op", operation, "describe", "-m", "three")
    with pytest.raises(RevisionError) as exc_info:
        resolve_revision(repo, change, "repo")
    assert "divergent" in str(exc_info.value).lower()


def _jj(repo: Path, *args: str) -> None:
    subprocess.run(["jj", "--config=signing.behavior=drop", "--config=git.sign-on-push=false", "-R", str(repo), *args], check=True, capture_output=True)


def _jj_out(repo: Path, *args: str) -> str:
    return subprocess.run(["jj", "-R", str(repo), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def _jj_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    subprocess.run(["jj", "git", "init", str(repo)], check=True, capture_output=True)
    return repo


def test_conflicted_revision_refused(tmp_path):
    repo = _jj_repo(tmp_path)
    (repo / "f.txt").write_text("base\n")
    _jj(repo, "commit", "-m", "base")
    (repo / "f.txt").write_text("left\n")
    _jj(repo, "commit", "-m", "left")
    _jj(repo, "bookmark", "create", "left", "-r", "@-")
    _jj(repo, "new", "-m", "right", "left-")
    (repo / "f.txt").write_text("right\n")
    _jj(repo, "bookmark", "create", "right", "-r", "@")
    _jj(repo, "new", "left", "right")
    _jj(repo, "bookmark", "create", "merged", "-r", "@")
    with pytest.raises(RevisionError) as exc_info:
        resolve_revision(repo, "merged", "repo")
    assert "conflicted" in str(exc_info.value)


def test_stale_local_bookmark_warns(tmp_path, capsys):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
    repo = _jj_repo(tmp_path)
    _jj(repo, "git", "remote", "add", "origin", str(origin))
    (repo / "f.txt").write_text("one\n")
    _jj(repo, "commit", "-m", "one")
    _jj(repo, "bookmark", "create", "main", "-r", "@-")
    _jj(repo, "git", "push", "--bookmark", "main")
    (repo / "f.txt").write_text("two\n")
    _jj(repo, "commit", "-m", "two")
    _jj(repo, "bookmark", "move", "main", "--to", "@-")

    resolve_revision(repo, "main", "repo")
    assert "differs from 'main@origin'" in capsys.readouterr().err

    resolve_revision(repo, "main@origin", "repo")
    assert capsys.readouterr().err == ""
