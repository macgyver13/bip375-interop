import json
import subprocess
from sp_interop.consumer import (GENERATOR, VectorResult, canonicalize_vectors_file, export_vectors,
                                 find_flips, run_bips_runner)

_STUB_RUNNER = '''
print("Description: stub")
print("Invalid PSBTs: 1")
print("missing share")
print("  rejected as expected")
print("Valid PSBTs: 2")
print("one input")
print("  ok")
print("two inputs")
print("  ERROR: bad dleq")
print("Summary: 2/3")
'''


def test_run_bips_runner_parses_verbose_output(tmp_path):
    (tmp_path / "bip-0375").mkdir()
    (tmp_path / "bip-0375" / "test_runner.py").write_text(_STUB_RUNNER)
    vectors_path = tmp_path / "vectors.json"
    vectors_path.write_text("{}")
    results = run_bips_runner(tmp_path, vectors_path)
    assert results == {
        "missing share": VectorResult("missing share", "invalid", "pass", "rejected as expected"),
        "one input": VectorResult("one input", "valid", "pass"),
        "two inputs": VectorResult("two inputs", "valid", "fail", "bad dleq"),
    }

def test_find_flips():
    before = {
        "v1": VectorResult("v1", "valid", "pass"),
        "v2": VectorResult("v2", "invalid", "fail", "err A"),
    }
    after = {
        "v1": VectorResult("v1", "valid", "fail", "err B"),
        "v2": VectorResult("v2", "invalid", "pass"),
    }
    flips = find_flips(before, after)
    assert len(flips) == 2
    f1 = next(f for f in flips if f.description == "v1")
    assert f1.before_status == "pass" and f1.after_status == "fail"
    f2 = next(f for f in flips if f.description == "v2")
    assert f2.before_status == "fail" and f2.after_status == "pass"


def test_canonicalize_hoists_task(tmp_path):
    f = tmp_path / "v.json"
    f.write_text(json.dumps({
        "valid": [{"description": "a", "task": "finalize", "supplementary": {"inputs": []}}],
        "invalid": [{"description": "b", "supplementary": {"task": "fail_sign", "hex": "00"}}],
        "workflows": [{"description": "w", "supplementary": {"task": "create"}}],
    }))
    assert canonicalize_vectors_file(f) == 2
    data = json.loads(f.read_text())
    assert data["valid"][0] == {"description": "a", "task": "finalize", "supplementary": {"inputs": []}}
    assert data["invalid"][0] == {"description": "b", "task": "fail_sign", "supplementary": {"hex": "00"}}
    assert data["workflows"][0]["task"] == "create"


def test_canonicalize_nested_copy_for_old_runners(tmp_path):
    f = tmp_path / "v.json"
    f.write_text(json.dumps({"valid": [{"description": "a", "task": "finalize"}], "invalid": []}))
    assert canonicalize_vectors_file(f, nest_task=True) == 0
    vector = json.loads(f.read_text())["valid"][0]
    assert vector["task"] == "finalize" and vector["supplementary"]["task"] == "finalize"


def _jj(repo, *args):
    subprocess.run(["jj", "--config=signing.behavior=drop", "-R", str(repo), *args],
                   check=True, capture_output=True)


def test_generator_commit_without_regenerated_vectors_warns(tmp_path):
    repo = tmp_path / "gen"
    subprocess.run(["jj", "git", "init", str(repo)], check=True, capture_output=True)
    (repo / "bip375_test_vectors.json").write_text(json.dumps({"valid": [], "invalid": []}))
    (repo / "test_generator.py").write_text("v1\n")
    _jj(repo, "commit", "-m", "generate")
    (repo / "test_generator.py").write_text("v2\n")
    _jj(repo, "commit", "-m", "change the generator only")
    paths = {GENERATOR: repo}
    _, _, warnings = export_vectors(f"{GENERATOR}@@-", paths, tmp_path / "out")
    assert any("may be stale" in w for w in warnings)
    _, _, warnings = export_vectors(f"{GENERATOR}@@--", paths, tmp_path / "out2")
    assert warnings == []
