import json
import sys
from pathlib import Path

import pytest

from sp_interop.core.models import HarnessConfig
from sp_interop.core.errors import ConfigurationError
from sp_interop import hops
from sp_interop.case import CaseSpec
from sp_interop.hops import _CaseRun, plan, run_case
from sp_interop.manifest import Launch, ProviderEntry, ProviderManifest, Registry
from sp_interop.pool import Pool
from sp_interop.prevouts import OfflineBackend
from sp_interop.roles import Role

FAKE = Path(__file__).with_name("sp_fake.py")
SRC = Path(__file__).resolve().parents[2] / "src"
ROLES = {
    "coord": ["create", "resolve"], "signer-a": ["contribute", "resolve", "sign"],
    "signer-b": ["contribute", "resolve", "sign"], "fin": ["finalize", "extract"],
    "judge-a": ["judge"], "judge-b": ["judge"], "tx-verify": ["judge"], "rcv": ["receive"],
    "spender": ["spend"],
}

ONE_GLOBAL = """
seed: 1
participants: [{name: alice, provider: signer-a, seed_id: test-a}]
coordinator: coord
finalizer: fin
extractor: fin
receivers: [rcv]
contribution_mode: global
inputs: [{owner: alice, type: p2wpkh, amount_sat: 100000}]
outputs:
  - {type: silent-payment, recipient: rcpt-1, amount_sat: 99000}
  - {type: p2wpkh, amount_sat: 500}
"""

TWO = """
seed: 2
participants:
  - {name: alice, provider: signer-a, seed_id: test-a}
  - {name: bob, provider: signer-a, seed_id: test-b}
coordinator: coord
resolver: bob
finalizer: fin
extractor: fin
receivers: [rcv]
inputs:
  - {owner: alice, type: p2wpkh, amount_sat: 60000}
  - {owner: bob, type: p2tr-keypath, amount_sat: 50000, sighash: default}
outputs:
  - {type: silent-payment, recipient: rcpt-1, label: 3, amount_sat: 70000}
  - {type: silent-payment, recipient: rcpt-2, amount_sat: 39000}
  - {type: p2tr, amount_sat: 500}
"""


def manifest(provider_id, env):
    return ProviderManifest(
        id=provider_id, name=provider_id, kind="library", kit=False, checkout=None,
        launch=Launch(argv=(sys.executable, str(FAKE)),
                      env={"PYTHONPATH": str(SRC), "FAKE_NAME": provider_id, **env}),
        roles=tuple(Role(role) for role in ROLES[provider_id]),
        features=("bip376",) if "spend" in ROLES[provider_id] else ())


def fake_registry(tmp_path, faults=None, ops=None):
    providers = {}
    for provider_id in ROLES:
        env = {}
        if faults and provider_id in faults:
            env["FAKE_FAULTS"] = faults[provider_id]
        if ops and provider_id in ops:
            env["FAKE_OPS"] = ops[provider_id]
        providers[provider_id] = ProviderEntry(manifest(provider_id, env), True)
    return Registry(tmp_path, HarnessConfig(tmp_path, {}), providers)


@pytest.fixture
def run(tmp_path):
    pools = []

    def go(text, faults=None, ops=None, events=None):
        registry = fake_registry(tmp_path, faults, ops)
        pool = Pool(registry)
        pools.append(pool)
        progress = events.append if events is not None else None
        return run_case(CaseSpec.from_yaml(text), registry, OfflineBackend(), tmp_path / "art",
                        pool, progress)

    yield go
    for pool in pools:
        pool.close_all()


def sequence(case):
    return [(hop["role"], hop["provider"], hop.get("participant"), hop["status"])
            for hop in case["hops"]]


def test_one_participant_global_is_clean(run, tmp_path):
    events = []
    case = run(ONE_GLOBAL, events=events)
    assert case["status"] == "clean", case["findings"]
    assert sequence(case) == [
        ("create", "coord", None, "ok"),
        ("resolve", "signer-a", "alice", "ok"),
        ("resolve", "coord", None, "ok"),
        ("finalize", "fin", None, "ok"),
        ("extract", "fin", None, "ok"),
    ]
    assert [vote["judge"] for vote in case["hops"][0]["votes"]] == ["judge-a", "judge-b"]
    assert all("rule_ids" in vote for vote in case["hops"][0]["votes"])
    assert case["ground_truth"] == case["final"]
    assert len(case["ground_truth"]["txid"]) == 64
    assert case["ground_truth"]["script"]["verdict"] == "valid"
    assert case["ground_truth"]["script"]["provider"] == "tx-verify"
    assert case["ground_truth"]["receivers"] == [{
        "provider": "rcv",
        "found": 1,
        "expected": 1,
        "outputs": [{"recipient": "rcpt-1", "vout": 0, "amount_sat": 99000, "label": None}],
        "verdict": "found",
        "reason": "",
    }]
    assert case["hops"][1]["psbt_diff"]["added"]
    directory = tmp_path / "art" / case["id"]
    for name in ("case.yaml", "prevouts.json", "01-create-coord.psbt", "02-resolve-signer-a.psbt",
                 "02-resolve-signer-a.diff.json", "02-resolve-signer-a.votes.json", "final.tx",
                 "case.json"):
        assert (directory / name).exists(), name
    assert [e["event"] for e in events] == ["hop"] * 5 + ["case"]
    assert events[-1]["status"] == "clean"


def test_two_participants_resolver_second(run):
    case = run(TWO)
    assert case["status"] == "clean", case["findings"]
    assert sequence(case) == [
        ("create", "coord", None, "ok"),
        ("contribute", "signer-a", "alice", "ok"),
        ("resolve", "signer-a", "bob", "ok"),
        ("sign", "signer-a", "alice", "ok"),
        ("resolve", "coord", None, "ok"),
        ("finalize", "fin", None, "ok"),
        ("extract", "fin", None, "ok"),
    ]
    assert case["final"]["receivers"][0]["found"] == 2


def test_resolver_first_participant_moves_it_last(run):
    case = run(TWO.replace("resolver: bob", "resolver: alice"))
    assert case["status"] == "clean", case["findings"]
    assert [hop.get("participant") for hop in case["hops"][1:4]] == ["bob", "alice", "bob"]


def test_coordinator_resolver(run):
    case = run(TWO.replace("resolver: bob", "resolver: coordinator"))
    assert case["status"] == "clean", case["findings"]
    assert sequence(case) == [
        ("create", "coord", None, "ok"),
        ("contribute", "signer-a", "alice", "ok"),
        ("contribute", "signer-a", "bob", "ok"),
        ("resolve", "coord", None, "ok"),
        ("sign", "signer-a", "alice", "ok"),
        ("sign", "signer-a", "bob", "ok"),
        ("finalize", "fin", None, "ok"),
        ("extract", "fin", None, "ok"),
    ]


def test_last_contributor_that_resolves_early_is_confirmed_and_skips_its_signing(run):
    case = run(TWO.replace("resolver: bob", "resolver: coordinator"),
               faults={"signer-a": "sp-contribute:resolve-early"})
    assert case["status"] == "clean", case["findings"]
    assert sequence(case) == [
        ("create", "coord", None, "ok"),
        ("contribute", "signer-a", "alice", "ok"),
        ("contribute", "signer-a", "bob", "ok"),
        ("resolve", "coord", None, "ok"),
        ("sign", "signer-a", "alice", "ok"),
        ("sign", "signer-a", "bob", "skipped"),
        ("finalize", "fin", None, "ok"),
        ("extract", "fin", None, "ok"),
    ]
    assert [hop.get("note") for hop in case["hops"]] == [None, None, "resolved-early", None,
                                                         None, None, None, None]
    assert case["hops"][3]["operation"] == "sp-resolve"
    assert case["hops"][5]["reason"] == "signed while resolving early"
    assert case["hops"][5]["artifact"] is None
    assert case["final"]["receivers"][0]["found"] == 2


def test_contributor_that_signs_without_resolving_is_an_invariant_violation(run):
    case = run(TWO.replace("resolver: bob", "resolver: coordinator"),
               faults={"signer-a": "sp-contribute:sign-early"})
    assert case["status"] == "finding"
    [finding] = case["findings"]
    assert (finding["class"], finding["provider"], finding["role"], finding["hop"]) == (
        "invariant-violation", "signer-a", "contribute", 3)
    assert "added a signature during the contribute phase" in finding["reason"]
    assert "note" not in case["hops"][2]
    assert [hop["status"] for hop in case["hops"][3:]] == ["skipped"] * 5


def test_coordinator_without_resolve_skips_the_confirmation(run):
    case = run(ONE_GLOBAL, ops={"coord": "hello,sp-create"})
    assert case["status"] == "clean"
    assert [hop["role"] for hop in case["hops"]] == ["create", "resolve", "finalize", "extract"]


def test_mutated_amount_is_an_invariant_violation_naming_the_signer(run):
    case = run(ONE_GLOBAL, faults={"signer-a": "sp-resolve:mutate-amount"})
    assert case["status"] == "finding"
    [finding] = case["findings"]
    assert finding["class"] == "invariant-violation"
    assert (finding["provider"], finding["role"], finding["hop"]) == ("signer-a", "resolve", 2)
    assert "output 0 amount" in finding["reason"]
    assert case["hops"][1]["invariants"]["ok"] is False
    assert [hop["status"] for hop in case["hops"][2:]] == ["skipped"] * 3
    assert case["final"]["script"]["verdict"] == "skipped"


def test_crashed_provider_skips_later_hops(run):
    case = run(ONE_GLOBAL, faults={"fin": "finalize:crash"})
    assert case["status"] == "error"
    [finding] = case["findings"]
    assert (finding["class"], finding["provider"], finding["role"]) == ("provider-error", "fin", "finalize")
    assert "crashed" in finding["reason"]
    assert [hop["status"] for hop in case["hops"][3:]] == ["crashed", "skipped"]


def test_judge_split_is_attributed_to_the_hop_provider(run):
    case = run(ONE_GLOBAL, faults={"judge-b": "judge:reject"})
    assert case["status"] == "finding"
    splits = [(f["class"], f["provider"], f["hop"]) for f in case["findings"]]
    assert splits == [("judge-split", "coord", 1), ("judge-split", "signer-a", 2),
                      ("judge-split", "coord", 3), ("judge-split", "fin", 4)]
    assert "judge-b rejects: fake rejects create" in case["findings"][0]["reason"]


def test_all_judges_reject(run):
    case = run(ONE_GLOBAL, faults={"judge-a": "judge:reject", "judge-b": "judge:reject"})
    assert {f["class"] for f in case["findings"]} == {"all-judges-reject"}
    assert case["hops"][-1]["status"] == "ok"  # votes never stop the case


def test_tx_verify_reject_is_a_consensus_reject(run):
    case = run(ONE_GLOBAL, faults={"tx-verify": "judge:reject"})
    assert case["final"]["script"]["verdict"] == "invalid"
    [finding] = case["findings"]
    assert (finding["class"], finding["provider"], finding["role"]) == ("consensus-reject", "fin", "extract")


def test_receiver_miss(run):
    case = run(ONE_GLOBAL, faults={"rcv": "scan:miss"})
    assert case["status"] == "finding"
    [finding] = case["findings"]
    assert (finding["class"], finding["provider"], finding["role"]) == ("receiver-miss", "rcv", "receive")
    assert case["final"]["receivers"][0]["verdict"] == "missed"


def test_legacy_recipient_is_not_scanned(run):
    case = run(ONE_GLOBAL.replace("recipient: rcpt-1", "recipient: recipient-a"))
    assert case["status"] == "clean"
    assert case["final"]["receivers"][0]["verdict"] == "n/a"


def test_case_json_matches_return(run, tmp_path):
    case = run(ONE_GLOBAL)
    stored = json.loads((tmp_path / "art" / case["id"] / "case.json").read_text())
    assert stored == case


def test_failing_judge_votes_error_and_does_not_stop_the_case(run):
    case = run(ONE_GLOBAL, faults={"judge-b": "judge:crash"})
    assert case["status"] == "clean"
    vote = case["hops"][0]["votes"][1]
    assert vote["judge"] == "judge-b" and vote["verdict"] == "error"
    assert "crashed" in vote["reason"]


def test_coordinator_hops_ask_for_keyless_resolution(tmp_path):
    def payload(text, kind, confirms):
        spec = CaseSpec.from_yaml(text)
        case_run = _CaseRun(spec, None, None, tmp_path, None, None, ())
        case_run.current, case_run.commitment = b"psbt", "00" * 32
        hop = next(h for h in plan(spec, confirms) if h.kind == kind)
        return case_run._payload(hop)

    coordinator = TWO.replace("resolver: bob", "resolver: coordinator")
    assert payload(coordinator, "coordinator-resolve", False)["as"] == "coordinator"
    assert payload(TWO, "confirm", True)["as"] == "coordinator"
    assert "as" not in payload(TWO, "signer", True)


def test_global_share_is_allowed_while_contributing_for_a_coordinator_resolver():
    from sp_interop.core.invariants import _addition_allowed
    from sp_interop.core.psbt_maps import DiffSummary, FieldChange
    from sp_interop import legacy
    from sp_interop.case import CaseSpec

    spec = CaseSpec.from_yaml(ONE_GLOBAL + "resolver: coordinator\n")
    scenario = legacy.scenario(spec)
    share = FieldChange("global", None, "sp_ecdh_share", "07" + "02" * 33, None, "03" * 33)
    diff = DiffSummary(added=(share,), removed=(), modified=())
    assert _addition_allowed(scenario, "contribute", set(), share, diff)
    assert not _addition_allowed(scenario, "sign", set(), share, diff)


def test_pruned_fields_of_a_finalized_input_are_restored():
    from sp_interop.core.psbt_maps import PsbtEntry, PsbtMap, PsbtV2, parse_psbt
    from sp_interop.hops import restore_pruned_final_inputs

    globals_ = PsbtMap((PsbtEntry(b"\xfb", (2).to_bytes(4, "little")), PsbtEntry(b"\x02", b"\x02\x00\x00\x00"),
                        PsbtEntry(b"\x04", b"\x01"), PsbtEntry(b"\x05", b"\x01")))
    outpoint = (PsbtEntry(b"\x0e", b"\x11" * 32), PsbtEntry(b"\x0f", b"\x00" * 4))
    output = PsbtMap((PsbtEntry(b"\x03", (1000).to_bytes(8, "little")), PsbtEntry(b"\x04", b"\x51\x20" + b"\x22" * 32)))
    final = PsbtEntry(b"\x08", b"\x01\x40" + b"\x33" * 64)
    signed = PsbtMap(outpoint + (PsbtEntry(b"\x03", b"\x01\x00\x00\x00"), PsbtEntry(b"\x13", b"\x33" * 64), final))
    pruned = PsbtMap(outpoint + (final,))
    before = PsbtV2(globals_, (signed,), (output,)).serialize()
    after = PsbtV2(globals_, (pruned,), (output,)).serialize()
    restored, indexes = restore_pruned_final_inputs(before, after)
    assert indexes == [0]
    assert {e.key for e in parse_psbt(restored).inputs[0].entries} == {e.key for e in signed.entries}
    # A changed final witness is not restored.
    other = PsbtV2(globals_, (PsbtMap(outpoint + (PsbtEntry(b"\x08", b"\x00"),)),), (output,)).serialize()
    assert restore_pruned_final_inputs(before, other)[1] == []


SPEND = ONE_GLOBAL + """spend:
  provider: spender
  outputs:
    - {type: p2wpkh, amount_sat: 98000}
"""
# Fake outputs carry placeholder scripts, so the tweak is supplied rather than recomputed.
TWEAK = b"\x01" * 32


def spend_hops(case):
    return [hop for hop in case["hops"] if hop.get("phase") == "spend"]


def test_spend_follows_a_found_output_and_ends_spent(run, tmp_path, monkeypatch):
    monkeypatch.setattr(hops, "scan_tweak", lambda *args: TWEAK)
    case = run(SPEND)
    assert case["status"] == "clean", case["findings"]
    assert [(hop["role"], hop["provider"], hop["operation"], hop["status"], hop.get("participant"))
            for hop in spend_hops(case)] == [
        ("create", "harness", "build-spend", "ok", None),
        ("spend", "spender", "sp-spend", "ok", "spender rcpt-1"),
        ("finalize", "fin", "finalize", "ok", None),
        ("extract", "fin", "extract", "ok", None),
    ]
    assert [hop["n"] for hop in spend_hops(case)] == [6, 7, 8, 9]
    assert case["hops"][0]["phase"] is None
    assert case["final"]["spend"]["verdict"] == "spent"
    assert case["final"]["spend"]["tx"]
    assert case["final"]["spend"]["mempool"] is None
    assert (tmp_path / "art" / case["id"] / "spend.tx").exists()


def test_no_found_output_is_a_spend_n_a(run):
    case = run(SPEND, faults={"rcv": "scan:miss"})
    assert spend_hops(case) == []
    assert case["final"]["spend"]["verdict"] == "n/a"
    assert case["final"]["spend"]["reason"] == "no receiver found a silent payment output"
    assert [f["class"] for f in case["findings"]] == ["receiver-miss"]


def test_tweak_that_does_not_reproduce_the_output_is_a_spend_n_a(run, monkeypatch):
    monkeypatch.setattr(hops, "scan_tweak", lambda *args: None)
    case = run(SPEND)
    assert spend_hops(case) == []
    assert case["final"]["spend"]["verdict"] == "n/a"
    assert "could not recompute the tweak of rcpt-1 vout 0" in case["final"]["spend"]["reason"]


def test_spender_failure_is_a_spend_fail_attributed_to_the_spender(run, monkeypatch):
    monkeypatch.setattr(hops, "scan_tweak", lambda *args: TWEAK)
    case = run(SPEND, faults={"spender": "sp-spend:crash"})
    [finding] = [f for f in case["findings"] if f["class"] == "spend-fail"]
    assert (finding["provider"], finding["role"], finding["hop"]) == ("spender", "spend", 7)
    assert finding["reason"].startswith("crashed")
    assert [hop["status"] for hop in spend_hops(case)] == ["ok", "crashed", "skipped", "skipped"]
    assert case["final"]["spend"]["verdict"] == "spend-fail"
    assert case["final"]["spend"]["reason"] == finding["reason"]
    assert case["final"]["spend"]["tx"] is None
    assert case["status"] == "finding"


def test_tx_verify_rejecting_the_spend_is_a_spend_fail_attributed_to_the_extractor(run, monkeypatch):
    monkeypatch.setattr(hops, "scan_tweak", lambda *args: TWEAK)
    case = run(SPEND, faults={"tx-verify": "judge:reject"})
    spend_fails = [f for f in case["findings"] if f["class"] == "spend-fail"]
    assert [(f["provider"], f["role"], f["hop"]) for f in spend_fails] == [("fin", "extract", 9)]
    assert case["final"]["spend"]["verdict"] == "spend-fail"
    assert case["final"]["spend"]["tx"] is not None


def test_spend_provider_must_claim_bip376(run):
    with pytest.raises(ConfigurationError, match="must claim the spend role and the bip376 feature"):
        run(ONE_GLOBAL + "spend:\n  provider: judge-a\n  outputs:\n    - {type: p2wpkh, amount_sat: 98000}\n")
