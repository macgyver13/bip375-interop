from sp_interop.impact import diff_reports, notable, render


def _judge_case(kind, description, votes):
    return {"kind": kind, "description": description,
            "hops": [{"votes": [{"judge": j, "agreement": a, "reason": r} for j, a, r in votes]}]}


def _report(run_id, cases, judges=None, source=None):
    return {"run_id": run_id, "cases": cases,
            "vectors": {"path": "/tmp/v.json", "source": source, "spec": None, "warnings": [],
                        "judges": judges or {}, "roles": {}}}


def test_diff_pairs_by_description_not_position():
    before = _report("a", [
        _judge_case("valid", "x", [("j", "agree", "")]),
        _judge_case("invalid", "y", [("j", "disagree", "accepted")]),
    ])
    after = _report("b", [
        _judge_case("invalid", "new", [("j", "disagree", "accepted")]),  # inserted first
        _judge_case("valid", "x", [("j", "disagree", "rejected")]),
        _judge_case("invalid", "y", [("j", "agree", "")]),
    ])
    changes = {c["description"]: c for c in diff_reports(before, after)}
    assert (changes["x"]["before"], changes["x"]["after"]) == ("agree", "disagree")
    assert (changes["y"]["before"], changes["y"]["after"]) == ("disagree", "agree")
    assert changes["new"]["before"] == "missing"
    assert {d for d, c in changes.items() if notable(c)} == {"x", "y", "new"}


def test_diff_covers_workflow_roles():
    step = lambda result: {"kind": "workflow", "description": "W: sign",
                           "hops": [{"provider": "jade", "role": "sign", "result": result, "reason": "r"}]}
    changes = diff_reports(_report("a", [step("pass")]), _report("b", [step("fail")]))
    assert changes == [{"section": "workflow", "description": "W: sign", "subject": "jade:sign",
                        "before": "pass", "after": "fail", "reason": "r"}]


def test_new_vector_handled_correctly_is_not_notable():
    assert not notable({"before": "missing", "after": "agree"})
    assert not notable({"before": "missing", "after": "n/a"})
    assert notable({"before": "agree", "after": "n/a"})


def test_render_collapses_errors():
    counts = {"agree": 0, "disagree": 0, "not comparable": 0, "n/a": 0, "error": 0}
    before = _report("a", [_judge_case("valid", "x", [("j", "agree", "")])], {"j": dict(counts, agree=1)})
    after = _report("b", [_judge_case("valid", "x", [("j", "error", "Traceback\nImportError: nope")])],
                    {"j": dict(counts, error=1)})
    after["vectors"]["changes"] = {"baseline": "a", "items": diff_reports(before, after)}
    text = render(before, after)
    assert "1 vectors errored: ImportError: nope" in text
    assert "Traceback" not in text


def test_change_summary_lists_added_removed_persisting_and_regenerated():
    from sp_interop.impact import change_summary, psbt_digests

    before = _report("a", [
        _judge_case("valid", "kept", [("j", "agree", "")]),
        _judge_case("invalid", "still wrong", [("j", "disagree", "accepted")]),
        _judge_case("valid", "gone", [("j", "agree", "")]),
    ])
    after = _report("b", [
        _judge_case("valid", "kept", [("j", "agree", "")]),
        _judge_case("invalid", "still wrong", [("j", "disagree", "accepted")]),
        _judge_case("invalid", "new", [("j", "agree", "")]),
    ])
    before["vectors"]["digests"] = psbt_digests({"valid": [{"description": "kept", "psbt": "AA"}]})
    after["vectors"]["digests"] = psbt_digests({"valid": [{"description": "kept", "psbt": "BB"}]})
    summary = change_summary(before, after)
    assert summary["baseline"] == "a"
    assert summary["added"] == [{"section": "invalid", "description": "new"}]
    assert summary["removed"] == [{"section": "valid", "description": "gone"}]
    assert summary["persisting"] == [{"section": "invalid", "description": "still wrong", "subject": "j",
                                      "status": "disagree", "reason": "accepted"}]
    assert summary["psbt_changed"] == [{"section": "valid", "description": "kept"}]


def test_psbt_digests_key_workflow_steps_by_kind():
    from sp_interop.impact import psbt_digests

    digests = psbt_digests({"workflows": [{"description": "W: sign", "psbt": "AA", "expected": {"psbt": "BB"}}]})
    assert list(digests) == ["workflow:W: sign"]


def _full_report(run_id, mode, cases):
    from sp_interop.report import SCHEMA

    return {"schema": SCHEMA, "run_id": run_id, "mode": mode, "started": "", "finished": "", "backend": "none",
            "profile": None, "checkouts": {}, "providers": {}, "coverage": {"gaps": []}, "summary": {},
            "exit_code": 0, "cases": [dict(case, status="clean") for case in cases],
            "vectors": {"path": "/tmp/v.json", "judges": {"j": {}}, "roles": {}}}


def test_vectors_diff_cli_compares_two_reports_on_disk(tmp_path, capsys):
    import json
    from sp_interop import cli

    before = tmp_path / "before.json"
    after = tmp_path / "after.json"
    before.write_text(json.dumps(_full_report("a", "vectors", [_judge_case("valid", "x", [("j", "agree", "")])])))
    after.write_text(json.dumps(_full_report("b", "vectors", [_judge_case("valid", "x", [("j", "disagree", "no")])])))
    assert cli.main(["vectors-diff", str(before), str(after), "--json"]) == 0
    changes = json.loads(capsys.readouterr().out)
    assert changes["baseline"] == "a"
    assert [(c["before"], c["after"]) for c in changes["items"]] == [("agree", "disagree")]

    gate = tmp_path / "gate.json"
    gate.write_text(json.dumps(_full_report("g", "gate", [])))
    assert cli.main(["vectors-diff", str(gate), str(after)]) == 2
    assert "not a vectors report" in capsys.readouterr().err


def test_is_target_accepts_checkout_names_and_revisions(tmp_path):
    from sp_interop.impact import is_target
    assert is_target("bip375-test-generator")
    assert is_target("generator@uvrulpmy")
    assert not is_target(None)
    assert not is_target(str(tmp_path / "vectors.json"))
