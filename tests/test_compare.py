import json

from sp_interop import cli
from sp_interop.compare import compare, matrix, render_text
from sp_interop.report import build_report


def _hop(n, role, provider, status="ok"):
    return {"n": n, "role": role, "provider": provider, "status": status}


def _finding(cls, provider, role, rule=None, hop=None):
    return {"class": cls, "provider": provider, "role": role, "hop": hop, "reason": "x", "rule": rule}


def _case(case_id, status="clean", hops=(), findings=()):
    return {"id": case_id, "seed": 1, "status": status, "hops": list(hops), "findings": list(findings)}


def _report(run_id, cases):
    return build_report(
        run_id=run_id, mode="case", started="2026-10-20T00:00:00Z", finished="2026-10-20T00:00:01Z",
        backend="offline", profile=None, checkouts={}, providers={}, cases=cases, exit_code=0,
    )


def test_same_outcome_ignores_which_rule_matched():
    local = _report("local", [_case("c1", "finding", findings=[
        _finding("judge-split", "spdk", "finalize", rule="spdk-split", hop=4)])])
    published = _report("pub", [_case("c1", "finding", findings=[
        _finding("judge-split", "spdk", "finalize", hop=4)])])

    result = compare(local, published)

    assert result["shared"] == [{"id": "c1", "outcome": "same"}]
    assert (result["same"], result["different"], result["local_only"], result["published_only"]) == (1, 0, 0, 0)


def test_different_outcome_shows_both_sides():
    local = _report("local", [_case("c1")])
    published = _report("pub", [_case("c1", "finding", findings=[
        _finding("judge-split", "spdk", "finalize", hop=4)])])

    result = compare(local, published)

    assert result["shared"] == [{
        "id": "c1", "outcome": "different",
        "local": {"status": "clean", "findings": []},
        "published": {"status": "finding", "findings": [{"class": "judge-split", "provider": "spdk"}]},
    }]
    assert (result["same"], result["different"]) == (0, 1)


def test_a_different_provider_on_the_same_class_is_a_different_outcome():
    local = _report("local", [_case("c1", "finding", findings=[_finding("receiver-miss", "btclib", "receive")])])
    published = _report("pub", [_case("c1", "finding", findings=[_finding("receiver-miss", "spdk", "receive")])])

    assert compare(local, published)["different"] == 1


def test_cases_on_one_side_only_are_counted_not_compared():
    local = _report("local", [_case("a"), _case("b")])
    published = _report("pub", [_case("a"), _case("c"), _case("d")])

    result = compare(local, published)

    assert [item["id"] for item in result["shared"]] == ["a"]
    assert (result["local_only"], result["published_only"]) == (1, 2)


def test_matrix_takes_the_worst_outcome_per_provider_and_role():
    report = _report("local", [
        _case("x", "finding", hops=[_hop(1, "create", "btclib"), _hop(2, "finalize", "spdk"),
                                    _hop(3, "extract", "spdk"), _hop(4, "finalize", "embit", "skipped")],
              findings=[_finding("judge-split", "spdk", "finalize", hop=2)]),
        _case("y", "error", hops=[_hop(1, "create", "btclib"), _hop(2, "sign", "coldcard", "error")],
              findings=[_finding("provider-error", "coldcard", "sign", hop=2)]),
        _case("z", "finding", hops=[_hop(1, "create", "btclib")],
              findings=[_finding("judge-split", "spdk", "finalize", rule="spdk-split", hop=2),
                        _finding("receiver-miss", "btclib", "receive", rule="btclib-miss")]),
    ])

    grid = matrix(report)

    assert grid["providers"] == ["btclib", "coldcard", "spdk"]
    assert grid["roles"] == ["create", "sign", "finalize", "extract", "receive"]
    assert grid["cells"] == {
        "btclib": {"create": "clean", "sign": "", "finalize": "", "extract": "", "receive": "known"},
        "coldcard": {"create": "", "sign": "fail", "finalize": "", "extract": "", "receive": ""},
        "spdk": {"create": "", "sign": "", "finalize": "split", "extract": "clean", "receive": ""},
    }


def test_text_summary_lists_each_shared_case_and_the_grid():
    local = _report("local", [_case("c1"), _case("c2", hops=[_hop(1, "create", "btclib")])])
    published = _report("pub", [_case("c1", "finding", findings=[_finding("judge-split", "spdk", "finalize")]),
                                _case("c2", hops=[_hop(1, "create", "btclib")])])

    text = render_text(compare(local, published))

    assert "different  c1" in text
    assert "local:     clean" in text
    assert "published: finding: judge-split by spdk" in text
    assert "same       c2" in text
    assert "2 shared: 1 same, 1 different; 0 local only, 0 published only" in text
    assert "btclib" in text and "create" in text


def test_compare_exit_codes_and_json(tmp_path, capsys):
    local_path = tmp_path / "local.json"
    published_path = tmp_path / "published.json"
    same = _report("pub", [_case("c1")])
    published_path.write_text(json.dumps(same))

    local_path.write_text(json.dumps(_report("local", [_case("c1")])))
    assert cli.main(["compare", str(local_path), "--published", str(published_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["same"] == 1

    local_path.write_text(json.dumps(_report("local", [_case("c1", "error")])))
    assert cli.main(["compare", str(local_path), "--published", str(published_path)]) == 1
    assert "different  c1" in capsys.readouterr().out

    local_path.write_text(json.dumps(_report("local", [_case("other")])))
    assert cli.main(["compare", str(local_path), "--published", str(published_path)]) == 1
    assert "0 shared" in capsys.readouterr().out

    local_path.write_text("not json")
    assert cli.main(["compare", str(local_path), "--published", str(published_path)]) == 2
