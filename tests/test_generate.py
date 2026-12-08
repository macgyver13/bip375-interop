import pytest

from sp_interop.core.errors import ConfigurationError
from sp_interop.core.models import HarnessConfig
from sp_interop import generate as gen
from sp_interop.case import CaseSpec
from sp_interop.manifest import Launch, ProviderEntry, ProviderManifest, Registry
from sp_interop.roles import Role

FULL = ["global-share", "per-input-share", "co-owner", "sighash-default", "label-recipient",
        "multi-recipient"]
# id: (roles, features, installed)
PROVIDERS = {
    "btc": (["create", "contribute", "resolve", "sign", "finalize", "extract", "judge", "receive"],
            FULL + ["resolve-signs"], True),
    "cold": (["contribute", "resolve", "sign", "spend"],
             ["global-share", "per-input-share", "co-owner", "sighash-default", "resolve-signs",
              "bip376"], True),
    "seed": (["contribute", "resolve", "sign"], ["per-input-share", "sighash-default", "resolve-signs"],
             True),
    "spdk": (["create", "resolve", "finalize", "extract", "judge", "receive"], FULL, True),
    "judge": (["judge"], [], True),
    "sparrow": (["create", "resolve"], ["per-input-share", "co-owner", "multi-recipient"], False),
    "judge-two": (["judge"], [], False),
}


def registry(tmp_path, providers=PROVIDERS):
    entries = {}
    for provider_id, (roles, features, installed) in providers.items():
        manifest = ProviderManifest(
            id=provider_id, name=provider_id, kind="library", kit=False, checkout=None,
            launch=Launch(argv=("true",)), roles=tuple(Role(r) for r in roles),
            features=tuple(features))
        reason = None if installed else "not built"
        entries[provider_id] = ProviderEntry(manifest, installed, reason)
    return Registry(tmp_path, HarnessConfig(tmp_path, {}), entries)


def pair_set(rows):
    return set().union(*(gen._pairs(row) for row in rows))


def test_every_coverable_pair_is_covered(tmp_path):
    reg = registry(tmp_path)
    coverable = pair_set(gen.valid_rows(reg))
    assert len(coverable) > 100
    rows = gen.covering_rows(reg)
    catalog = gen.Catalog.of(reg)
    assert all(not gen.reject_reasons(row, catalog) for row in rows)
    assert coverable <= pair_set(rows)


def test_focus_keeps_its_rows_and_covers_its_pairs(tmp_path):
    reg = registry(tmp_path)
    rows = gen.covering_rows(reg, "cold")
    assert rows
    assert all("cold" in [row[name] for name in gen.PROVIDER_DIMENSIONS] for row in rows)
    focus_pairs = {pair for pair in pair_set(gen.valid_rows(reg, "cold"))
                   if any(name in gen.PROVIDER_DIMENSIONS and value == "cold"
                          for name, value in pair)}
    assert focus_pairs <= pair_set(rows)
    # the focus is not the whole space: pairs with no focus value are not required
    assert len(rows) < len(gen.valid_rows(reg, "cold"))


def test_seed_is_reproducible_and_ids_follow_generation_order(tmp_path):
    reg = registry(tmp_path)
    first = [case.to_yaml() for case in gen.pairwise(reg, "btc", 7)]
    assert first == [case.to_yaml() for case in gen.pairwise(reg, "btc", 7)]
    ids = [case.case_id for case in gen.pairwise(reg, "btc")]
    assert ids == [f"pairwise-{n}" for n in range(1, len(ids) + 1)]


def test_specs_round_trip_and_balance_the_fee(tmp_path):
    for case in gen.pairwise(registry(tmp_path), "btc"):
        assert CaseSpec.from_yaml(case.to_yaml()).canonical() == case.canonical()
        spent = sum(item.amount_sat for item in case.inputs)
        assert spent - sum(out.amount_sat for out in case.outputs) == gen.FEE
        assert all(item.amount_sat == gen.INPUT_AMOUNT for item in case.inputs)


def test_one_participant_global_and_two_participant_shapes(tmp_path):
    specs = gen.pairwise(registry(tmp_path), "btc")
    assert any(case.contribution_mode == "global" and len(case.participants) == 1 for case in specs)
    two = [case for case in specs if len(case.participants) == 2]
    assert all(case.contribution_mode == "per-input" for case in two)
    shapes = {tuple(out.recipient for out in case.outputs if out.type == "silent-payment")
              for case in specs}
    assert ("rcpt-1", "rcpt-2") in shapes and ("rcpt-1",) in shapes


def test_sighash_default_only_on_taproot_inputs(tmp_path):
    rows = gen.valid_rows(registry(tmp_path))
    assert rows and not any(row["input-1-type"] == "p2wpkh" and row["input-1-sighash"] == "default"
                            for row in rows)


BASE = {
    "coordinator": "btc", "participants": 1, "signer-1": "cold", "signer-2": None,
    "resolver": "last", "mode": "per-input", "input-1-type": "p2wpkh", "input-1-sighash": "all",
    "input-2-type": None, "input-2-sighash": None, "outputs": "sp-1", "finalizer": "btc",
    "extractor": "btc", "spend": "none",
}
RESOLVE_ONLY = (["resolve"], ["global-share", "sighash-default", "resolve-signs"], True)
SMALL = {
    "btc": PROVIDERS["btc"], "cold": PROVIDERS["cold"], "seed": PROVIDERS["seed"],
    "plain": (["create", "resolve"], [], True),
    "creator": (["create"], [], True),
    "bare": (["contribute", "resolve", "sign"], [], True),
    "dealer": (["contribute", "sign"], ["per-input-share"], True),
}
REJECTIONS = [
    # (providers, row changes, the reason the filter must give)
    ({"btc": PROVIDERS["btc"], "seed": PROVIDERS["seed"]},
     {"signer-1": "seed", "participants": 2, "signer-2": "seed", "input-2-type": "p2wpkh",
      "input-2-sighash": "all"}, "co-owner"),
    ({"btc": PROVIDERS["btc"], "seed": PROVIDERS["seed"]},
     {"signer-1": "seed", "mode": "global"}, "global-share"),
    ({"btc": PROVIDERS["btc"], "cold": PROVIDERS["cold"]},
     {"participants": 2, "signer-2": "cold", "input-2-type": "p2wpkh", "input-2-sighash": "all",
      "mode": "global"}, "global-participants"),
    ({"btc": PROVIDERS["btc"], "bare": SMALL["bare"]},
     {"signer-1": "bare"}, "per-input-share"),
    ({"btc": PROVIDERS["btc"], "bare": SMALL["bare"]},
     {"signer-1": "bare", "input-1-type": "p2tr-keypath", "input-1-sighash": "default"},
     "sighash-default"),
    ({"btc": PROVIDERS["btc"], "cold": PROVIDERS["cold"]},
     {"input-1-type": "p2wpkh", "input-1-sighash": "default"}, "sighash-type"),
    ({"btc": PROVIDERS["btc"], "plain": SMALL["plain"], "cold": PROVIDERS["cold"]},
     {"coordinator": "plain", "outputs": "sp-1-label"}, "label-recipient"),
    ({"btc": PROVIDERS["btc"], "plain": SMALL["plain"], "cold": PROVIDERS["cold"]},
     {"coordinator": "plain", "outputs": "sp-2", "participants": 2, "signer-2": "cold",
      "input-2-type": "p2wpkh", "input-2-sighash": "all"}, "multi-recipient"),
    ({"btc": PROVIDERS["btc"], "creator": SMALL["creator"], "cold": PROVIDERS["cold"]},
     {"coordinator": "creator", "resolver": "coordinator"}, "resolver-coordinator"),
    ({"btc": PROVIDERS["btc"], "dealer": SMALL["dealer"]},
     {"signer-1": "dealer"}, "resolver-participant"),
    ({"btc": PROVIDERS["btc"], "cold": PROVIDERS["cold"]},
     {"resolver": "first"}, "resolver-first"),
    ({"btc": PROVIDERS["btc"], "seed": RESOLVE_ONLY},
     {"signer-1": "seed", "mode": "global", "resolver": "coordinator"}, "contribute-sign"),
]


@pytest.mark.parametrize("providers, changes, reason", REJECTIONS)
def test_filter_rejects_each_constraint(tmp_path, providers, changes, reason):
    catalog = gen.Catalog.of(registry(tmp_path, providers))
    row = {**BASE, **changes}
    assert reason in gen.reject_reasons(row, catalog)


def test_filter_keeps_a_row_every_manifest_can_play(tmp_path):
    providers = {"btc": PROVIDERS["btc"], "cold": PROVIDERS["cold"]}
    catalog = gen.Catalog.of(registry(tmp_path, providers))
    assert gen.reject_reasons(BASE, catalog) == []
    assert gen.reject_reasons({**BASE, "resolver": "coordinator"}, catalog) == []


def test_focus_must_be_installed_and_play_a_slot(tmp_path):
    reg = registry(tmp_path)
    with pytest.raises(ConfigurationError, match="not installed"):
        gen.covering_rows(reg, "sparrow")
    with pytest.raises(ConfigurationError, match="plays no role"):
        gen.covering_rows(reg, "judge")


def test_resolve_only_provider_is_the_sole_resolving_participant(tmp_path):
    reg = registry(tmp_path, {**PROVIDERS, "seed": RESOLVE_ONLY})
    rows = gen.covering_rows(reg, "seed")
    assert rows
    assert all(row["signer-1"] == "seed" and row["participants"] == 1
               and row["mode"] == "global" and row["resolver"] == "last" for row in rows)


def test_resolve_only_provider_never_shares_a_two_participant_row(tmp_path):
    rows = gen.valid_rows(registry(tmp_path, {**PROVIDERS, "seed": RESOLVE_ONLY}))
    assert any(row["signer-1"] == "seed" for row in rows)
    assert not any(row["participants"] == 2 and "seed" in (row["signer-1"], row["signer-2"])
                   for row in rows)


def test_gaps_name_uninstalled_providers_with_what_they_add(tmp_path):
    gaps = {gap["provider"]: gap for gap in gen.coverage_gaps(registry(tmp_path), "btc")}
    assert set(gaps) == {"sparrow", "judge-two"}
    assert gaps["sparrow"]["reason"] == "not built"
    assert gaps["sparrow"]["would_add"] > 0
    assert gaps["judge-two"]["would_add"] == 0


def test_a_keyless_coordinator_never_resolves_as_a_participant(tmp_path):
    rows = gen.valid_rows(registry(tmp_path))
    assert not any(row[f"signer-{n}"] == "spdk"
                   for row in rows for n in range(1, row["participants"] + 1))


def test_spend_dimension_values_are_none_and_installed_bip376_spenders(tmp_path):
    catalog = gen.Catalog.of(registry(tmp_path))
    assert catalog.spenders == ("cold",)
    values = {row["spend"] for row in gen.valid_rows(registry(tmp_path))}
    assert values == {"none", "cold"}


def test_every_output_shape_can_carry_a_spend(tmp_path):
    # Each shape pays rcpt-1 or rcpt-2, so the spend-output constraint keeps all of them today.
    catalog = gen.Catalog.of(registry(tmp_path))
    assert all(gen.reject_reasons({**BASE, "spend": "cold", "outputs": shape}, catalog) == []
               for shape in gen.OUTPUT_SHAPES)


def test_spend_cases_spend_the_smallest_silent_payment_output(tmp_path):
    specs = [case for case in gen.pairwise(registry(tmp_path), "cold") if case.spend is not None]
    assert specs and {case.spend.provider for case in specs} == {"cold"}
    for case in specs:
        smallest = min(out.amount_sat for out in case.outputs if out.type == "silent-payment")
        assert [out.amount_sat for out in case.spend.outputs] == [smallest - gen.FEE]


def test_focus_on_a_spender_covers_its_spend_rows(tmp_path):
    rows = gen.covering_rows(registry(tmp_path), "cold")
    assert any(row["spend"] == "cold" for row in rows)
    assert all("cold" in [row[name] for name in gen.PROVIDER_DIMENSIONS] for row in rows)
