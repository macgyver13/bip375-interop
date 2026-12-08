from pathlib import Path

import pytest
from embit.transaction import Transaction

from sp_interop.core.errors import ConfigurationError
from sp_interop.case import CaseSpec
from sp_interop.prevouts import SATS_PER_BTC, ChainVerdict, OfflineBackend, backend_for
from sp_interop.wallets import input_script

REPO = Path(__file__).resolve().parents[1]
SEEDS = {"coldcard-a": "test-a", "jade-b": "test-b"}

TWO_OWNERS = """
seed: 7
participants:
  - {name: coldcard-a, provider: coldcard, seed_id: test-a}
  - {name: jade-b, provider: jade, seed_id: test-b}
coordinator: btclib
finalizer: spdk
extractor: spdk
inputs:
  - {owner: coldcard-a, type: p2wpkh, amount_sat: 60000}
  - {owner: jade-b, type: p2tr-keypath, amount_sat: 50000, sighash: default}
outputs:
  - {type: silent-payment, recipient: rcpt-1, label: 3, amount_sat: 99000}
  - {type: p2tr, amount_sat: 500}
"""

ONE_OWNER_TWO_INPUTS = """
seed: 11
participants:
  - {name: coldcard-a, provider: coldcard, seed_id: test-a}
coordinator: btclib
finalizer: spdk
extractor: spdk
inputs:
  - {owner: coldcard-a, type: p2wpkh, amount_sat: 60000}
  - {owner: coldcard-a, type: p2tr-keypath, amount_sat: 50000}
outputs:
  - {type: p2tr, amount_sat: 100000}
"""


def test_offline_parent_txid_matches_embit():
    prevouts = OfflineBackend().fund(CaseSpec.from_yaml(TWO_OWNERS))
    parent = Transaction.parse(prevouts[0].parent_tx)
    assert parent.serialize() == prevouts[0].parent_tx  # no witness in the offline parent
    assert parent.txid().hex() == prevouts[0].txid
    for prevout in prevouts:
        assert prevout.txid == prevouts[0].txid
        assert prevout.parent_tx == prevouts[0].parent_tx
        assert parent.vout[prevout.vout].value == prevout.amount_sat
        assert parent.vout[prevout.vout].script_pubkey.data == prevout.script_pubkey


def test_offline_prevouts_pay_each_owner_input_script():
    spec = CaseSpec.from_yaml(TWO_OWNERS)
    prevouts = OfflineBackend().fund(spec)
    assert [p.vout for p in prevouts] == [0, 1]
    for index, (item, prevout) in enumerate(zip(spec.inputs, prevouts)):
        assert prevout.script_pubkey == input_script(SEEDS[item.owner], item.type, index)
        assert prevout.amount_sat == item.amount_sat


def test_offline_is_deterministic_per_case_and_differs_between_cases():
    spec = CaseSpec.from_yaml(TWO_OWNERS)
    assert OfflineBackend().fund(spec) == OfflineBackend().fund(spec)
    other = CaseSpec.from_yaml(TWO_OWNERS.replace("seed: 7", "seed: 8"))
    assert OfflineBackend().fund(other)[0].txid != OfflineBackend().fund(spec)[0].txid


def test_offline_settle_has_no_chain():
    assert OfflineBackend().settle(b"", ()) == ChainVerdict(mempool=None, mined=None, reason="offline")


def test_backend_for_offline_and_unknown_names():
    assert isinstance(backend_for("offline"), OfflineBackend)
    with pytest.raises(ConfigurationError, match="unknown prevout backend"):
        backend_for("mainnet")


def test_regtest_needs_a_bitcoind(monkeypatch, tmp_path):
    monkeypatch.delenv("BITCOIND", raising=False)
    with pytest.raises(ConfigurationError, match="regtest needs bitcoind"):
        backend_for("regtest", tmp_path / "interop.yaml")


def test_regtest_rejects_a_missing_bitcoind(monkeypatch, tmp_path):
    monkeypatch.setenv("BITCOIND", str(tmp_path / "bitcoind"))
    with pytest.raises(ConfigurationError, match="bitcoind not found"):
        backend_for("regtest")


@pytest.mark.regtest
def test_regtest_funds_two_inputs_from_mined_parent():
    spec = CaseSpec.from_yaml(ONE_OWNER_TWO_INPUTS)
    backend = backend_for("regtest", REPO / "interop.yaml")
    try:
        prevouts = backend.fund(spec)
        assert len(prevouts) == 2
        for item, prevout in zip(spec.inputs, prevouts):
            info = backend.rpc("getrawtransaction", [prevout.txid, True])
            assert info["txid"] == prevout.txid
            assert info["confirmations"] > 0
            assert Transaction.parse(prevout.parent_tx).txid().hex() == prevout.txid
            out = info["vout"][prevout.vout]
            assert out["scriptPubKey"]["hex"] == prevout.script_pubkey.hex()
            assert round(out["value"] * SATS_PER_BTC) == item.amount_sat == prevout.amount_sat
    finally:
        backend.close()
