"""Hand-built coordinator manifests and prevouts for the provider shim tests."""

TXID = "a1" * 32
AMOUNT = 100_000


def sp_output(recipient_id, amount_sat, label=None):
    from sp_interop.recipients import sp_info

    info = sp_info(recipient_id, label)
    return {"amount_sat": amount_sat, "scan_pubkey_hex": info[:33].hex(),
            "spend_pubkey_hex": info[33:].hex()}


def single_owner_manifest(recipients):
    """A coordinator manifest in prepare_manifest's shape: one test-a p2wpkh input."""

    from sp_interop.wallets import input_key, input_script

    key = input_key("test-a", "p2wpkh", 0)
    derivation = {"pubkey_hex": key.pubkey.hex(), "master_fingerprint_hex": key.fingerprint.hex(),
                  "path": list(key.path)}
    return {
        "network": "regtest", "scan_sk_hex": "11" * 32, "spend_pubkey_hex": key.pubkey.hex(),
        "inputs": [{"txid": TXID, "vout": 0, "amount_sat": AMOUNT,
                    "script_pubkey_hex": input_script("test-a", "p2wpkh", 0).hex(),
                    "sequence": 0xFFFFFFFE, "sighash_type": 1,
                    "bip32_derivations": [derivation]}],
        "recipients": list(recipients), "fee_rate_sat_per_vb": 2,
    }


def prevouts_for(tx_hex):
    """Prevouts parallel to the transaction's inputs, read back from the transaction."""

    from embit.transaction import Transaction
    from sp_interop.wallets import input_script

    tx = Transaction.from_string(tx_hex)
    assert len(tx.vin) == 1
    return [{"txid": tx.vin[0].txid.hex(), "vout": tx.vin[0].vout, "amount_sat": AMOUNT,
             "script_pubkey": input_script("test-a", "p2wpkh", 0).hex()}]


def btclib_send(client, recipients):
    """create, contribute, resolve, sign, finalize and extract on one btclib provider.

    Returns each step's PSBT (base64) and the raw transaction (hex).
    """

    import base64

    from sp_interop.core.test_seeds import mnemonic_for
    from sp_interop.commitment import commitment

    assert client.call("reset", {"mnemonic": mnemonic_for("test-a"), "network": "regtest"}).ok
    steps = {}
    result = client.call("sp-create", {"manifest": single_owner_manifest(recipients)})
    assert result.ok, result.error
    steps["create"] = psbt = result.output["psbt"]
    expected = commitment(base64.b64decode(psbt))
    for operation in ("sp-contribute", "sp-resolve", "sp-sign"):
        result = client.call(operation, {"psbt": psbt, "commitment": expected})
        assert result.ok, (operation, result.error)
        steps[operation] = psbt = result.output["psbt"]
    result = client.call("finalize", {"psbt": psbt})
    assert result.ok, result.error
    steps["finalize"] = result.output["psbt"]
    result = client.call("extract", {"psbt": steps["finalize"]})
    assert result.ok, result.error
    steps["tx"] = result.output["tx"]
    return steps
