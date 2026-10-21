import pytest

from sp_interop.manifest import rust_target

from .shim_cases import btclib_send, prevouts_for, sp_output

needs_binary = pytest.mark.skipif(not (rust_target() / "release/tx-verify").is_file(),
                                  reason="tx-verify is not built")


def test_hello_and_psbt_stages_are_not_judged(start_provider):
    client = start_provider("tx-verify")
    assert client.capabilities["roles"] == ["judge"]
    assert client.implementation["name"] == "tx-verify"
    result = client.call("judge", {"psbt": "cHNidP8=", "stage": "final"})
    assert result.output["verdict"] == "n/a"


@needs_binary
def test_final_tx_verdicts(start_provider):
    verifier, btclib = start_provider("tx-verify"), start_provider("btclib")
    tx = btclib_send(btclib, [sp_output("recipient-a", 99_000)])["tx"]
    prevouts = prevouts_for(tx)
    result = verifier.call("judge", {"tx": tx, "prevouts": prevouts, "stage": "final-tx"})
    assert result.ok, result.error
    assert result.output["verdict"] == "accept", result.output

    wrong_amount = [{**prevouts[0], "amount_sat": prevouts[0]["amount_sat"] + 1}]
    result = verifier.call("judge", {"tx": tx, "prevouts": wrong_amount, "stage": "final-tx"})
    assert result.output["verdict"] == "reject"
    assert result.output["reason"]
