//! Verify every input of a raw transaction against its prevout script using
//! libbitcoinconsensus, with all standard consensus flags including taproot.
//!
//! Input JSON on stdin: `{"tx": "<raw tx hex>", "prevouts": [{"txid", "vout",
//! "amount_sat", "script_pubkey"}]}`. `prevouts` is parallel to the
//! transaction's inputs, in input order.
//!
//! Output JSON on stdout: `{"verdict": "accept"|"reject", "inputs":
//! [{"index", "ok", "error"?}], "reason": "<first failure, or empty>"}`.
//! Exits 0 whenever a verdict was produced (a rejected spend is reported
//! through the verdict, not the exit code), exits 2 on malformed input.

use std::io::{self, Read};

use bitcoin::consensus::deserialize;
use bitcoin::Transaction;
use bitcoinconsensus::{verify_with_flags, Utxo, VERIFY_ALL_PRE_TAPROOT, VERIFY_TAPROOT};
use serde::Deserialize;
use serde_json::{json, Value};

#[derive(Deserialize)]
#[allow(dead_code)] // txid/vout are part of the input contract; not needed by libbitcoinconsensus.
struct Prevout {
    txid: String,
    vout: u32,
    amount_sat: u64,
    script_pubkey: String,
}

#[derive(Deserialize)]
struct Request {
    tx: String,
    prevouts: Vec<Prevout>,
}

/// Decode `input` as a [`Request`] and verify every input, returning the
/// response JSON. `Err(())` means the input was malformed.
fn verify(input: &str) -> Result<Value, ()> {
    let request: Request = serde_json::from_str(input).map_err(|_| ())?;
    let tx_bytes = hex::decode(&request.tx).map_err(|_| ())?;
    let tx: Transaction = deserialize(&tx_bytes).map_err(|_| ())?;
    if request.prevouts.len() != tx.input.len() {
        return Err(());
    }
    let script_pubkeys: Vec<Vec<u8>> = request
        .prevouts
        .iter()
        .map(|prevout| hex::decode(&prevout.script_pubkey))
        .collect::<Result<_, _>>()
        .map_err(|_| ())?;

    let utxos: Vec<Utxo> = request
        .prevouts
        .iter()
        .zip(&script_pubkeys)
        .map(|(prevout, script_pubkey)| Utxo {
            script_pubkey: script_pubkey.as_ptr(),
            script_pubkey_len: script_pubkey.len() as u32,
            value: prevout.amount_sat as i64,
        })
        .collect();

    let flags = VERIFY_ALL_PRE_TAPROOT | VERIFY_TAPROOT;
    let mut reason = String::new();
    let inputs: Vec<Value> = request
        .prevouts
        .iter()
        .zip(&script_pubkeys)
        .enumerate()
        .map(|(index, (prevout, script_pubkey))| {
            match verify_with_flags(
                script_pubkey,
                prevout.amount_sat,
                &tx_bytes,
                Some(&utxos),
                index,
                flags,
            ) {
                Ok(()) => json!({"index": index, "ok": true}),
                Err(err) => {
                    let message = err.to_string();
                    if reason.is_empty() {
                        reason = message.clone();
                    }
                    json!({"index": index, "ok": false, "error": message})
                }
            }
        })
        .collect();

    let verdict = if inputs.iter().all(|result| result["ok"] == true) {
        "accept"
    } else {
        "reject"
    };
    Ok(json!({"verdict": verdict, "inputs": inputs, "reason": reason}))
}

fn main() {
    let mut input = String::new();
    if io::stdin().read_to_string(&mut input).is_err() {
        std::process::exit(2);
    }
    match verify(&input) {
        Ok(response) => println!("{response}"),
        Err(()) => std::process::exit(2),
    }
}

#[cfg(test)]
mod tests {
    use super::verify;

    use bitcoin::absolute::LockTime;
    use bitcoin::hashes::Hash;
    use bitcoin::key::{Keypair, TapTweak};
    use bitcoin::secp256k1::{Message, Secp256k1, SecretKey};
    use bitcoin::sighash::{EcdsaSighashType, Prevouts, SighashCache, TapSighashType};
    use bitcoin::transaction::Version;
    use bitcoin::{
        Amount, CompressedPublicKey, OutPoint, ScriptBuf, Sequence, Transaction, TxIn, TxOut,
        Txid, Witness,
    };
    use serde_json::json;

    /// Fixed, non-secret test keys: deterministic byte-filled scalars.
    fn secret_key(byte: u8) -> SecretKey {
        SecretKey::from_slice(&[byte; 32]).unwrap()
    }

    fn fake_prevout_outpoint() -> OutPoint {
        OutPoint {
            txid: Txid::from_byte_array([0x42; 32]),
            vout: 0,
        }
    }

    fn request_json(tx: &Transaction, spk: &ScriptBuf, amount_sat: u64) -> String {
        let prevouts = vec![json!({
            "txid": "42".repeat(32),
            "vout": 0,
            "amount_sat": amount_sat,
            "script_pubkey": hex::encode(spk.as_bytes()),
        })];
        serde_json::to_string(&json!({
            "tx": bitcoin::consensus::encode::serialize_hex(tx),
            "prevouts": prevouts,
        }))
        .unwrap()
    }

    #[test]
    fn accepts_valid_p2wpkh_spend() {
        let secp = Secp256k1::new();
        let sk = secret_key(0x01);
        let pk = CompressedPublicKey(sk.public_key(&secp));
        let spk = ScriptBuf::new_p2wpkh(&pk.wpubkey_hash());

        let mut tx = Transaction {
            version: Version::TWO,
            lock_time: LockTime::ZERO,
            input: vec![TxIn {
                previous_output: fake_prevout_outpoint(),
                script_sig: ScriptBuf::new(),
                sequence: Sequence::MAX,
                witness: Witness::new(),
            }],
            output: vec![TxOut {
                value: Amount::from_sat(90_000),
                script_pubkey: spk.clone(),
            }],
        };

        let amount = Amount::from_sat(100_000);
        let sighash = SighashCache::new(&tx)
            .p2wpkh_signature_hash(0, &spk, amount, EcdsaSighashType::All)
            .unwrap();
        let signature = secp.sign_ecdsa(&Message::from(sighash), &sk);
        let mut sig_bytes = signature.serialize_der().to_vec();
        sig_bytes.push(EcdsaSighashType::All as u8);
        tx.input[0].witness = Witness::from_slice(&[sig_bytes, pk.0.serialize().to_vec()]);

        let result = verify(&request_json(&tx, &spk, 100_000)).unwrap();
        assert_eq!(result["verdict"], "accept");
        assert_eq!(result["inputs"][0]["ok"], true);
    }

    #[test]
    fn accepts_valid_p2tr_keypath_spend() {
        let secp = Secp256k1::new();
        let sk = secret_key(0x02);
        let keypair = Keypair::from_secret_key(&secp, &sk);
        let (internal_key, _) = keypair.x_only_public_key();
        let spk = ScriptBuf::new_p2tr(&secp, internal_key, None);

        let mut tx = Transaction {
            version: Version::TWO,
            lock_time: LockTime::ZERO,
            input: vec![TxIn {
                previous_output: fake_prevout_outpoint(),
                script_sig: ScriptBuf::new(),
                sequence: Sequence::MAX,
                witness: Witness::new(),
            }],
            output: vec![TxOut {
                value: Amount::from_sat(90_000),
                script_pubkey: spk.clone(),
            }],
        };
        let prev_txout = TxOut {
            value: Amount::from_sat(100_000),
            script_pubkey: spk.clone(),
        };

        let sighash = SighashCache::new(&tx)
            .taproot_key_spend_signature_hash(
                0,
                &Prevouts::All(&[prev_txout]),
                TapSighashType::Default,
            )
            .unwrap();
        let tweaked = keypair.tap_tweak(&secp, None);
        let signature =
            secp.sign_schnorr_no_aux_rand(&Message::from(sighash), &tweaked.to_keypair());
        tx.input[0].witness = Witness::from_slice(&[signature.as_ref().to_vec()]);

        let result = verify(&request_json(&tx, &spk, 100_000)).unwrap();
        assert_eq!(result["verdict"], "accept");
        assert_eq!(result["inputs"][0]["ok"], true);
    }

    #[test]
    fn rejects_flipped_signature_byte() {
        let secp = Secp256k1::new();
        let sk = secret_key(0x01);
        let pk = CompressedPublicKey(sk.public_key(&secp));
        let spk = ScriptBuf::new_p2wpkh(&pk.wpubkey_hash());

        let mut tx = Transaction {
            version: Version::TWO,
            lock_time: LockTime::ZERO,
            input: vec![TxIn {
                previous_output: fake_prevout_outpoint(),
                script_sig: ScriptBuf::new(),
                sequence: Sequence::MAX,
                witness: Witness::new(),
            }],
            output: vec![TxOut {
                value: Amount::from_sat(90_000),
                script_pubkey: spk.clone(),
            }],
        };

        let amount = Amount::from_sat(100_000);
        let sighash = SighashCache::new(&tx)
            .p2wpkh_signature_hash(0, &spk, amount, EcdsaSighashType::All)
            .unwrap();
        let signature = secp.sign_ecdsa(&Message::from(sighash), &sk);
        let mut sig_bytes = signature.serialize_der().to_vec();
        sig_bytes.push(EcdsaSighashType::All as u8);
        // Flip a byte inside the DER signature to break verification.
        sig_bytes[10] ^= 0xff;
        tx.input[0].witness = Witness::from_slice(&[sig_bytes, pk.0.serialize().to_vec()]);

        let result = verify(&request_json(&tx, &spk, 100_000)).unwrap();
        assert_eq!(result["verdict"], "reject");
        assert_eq!(result["inputs"][0]["ok"], false);
    }
}
