//! Validate BIP-375 PSBT snapshots by finalizing, cryptographically
//! verifying, and extracting each one.
//!
//! `finalize()` only assembles final_script_witness/final_script_sig from
//! whatever signature bytes are present -- it does not check they are
//! valid. `interpreter_check` is the step that actually runs rust-psbt's
//! miniscript interpreter (Schnorr/ECDSA verification against the real
//! sighash) against the finalized result. `extract_tx` is spdk's BIP-375
//! Transaction Extractor: it recomputes every silent payment output script
//! from the ECDH shares and DLEQ proofs, compares it with the PSBT, and then
//! extracts the transaction. A MuSig2 PSBT is the exception, as in spdk: the
//! Finalizer clears the participant shares that derivation needs, so it is
//! extracted with rust-psbt's `Extractor` directly. No embit involved
//! anywhere in this path.
//!
//! Note: an input that already carries PSBT_IN_FINAL_SCRIPTWITNESS (0x08)
//! is treated as already finalized, and `finalize()` passes that field
//! through unchanged rather than rebuilding it from the raw signature
//! field -- interpreter_check still verifies whatever ends up in the
//! final witness either way, so this doesn't weaken the check.
//!
//! usage: spdk-cli <psbt>...
//!        spdk-cli --finalized-psbt OUT --raw-tx OUT IN.psbt
//! Prints one JSON line per file: {"file", "ok", "error"}.

use std::collections::HashMap;
use std::fs;
use std::io::Read;

use psbt::extractor::SpExtractorExt;
use psbt_v2::{Finalizer, Psbt};
use secp256k1::Secp256k1;
use silentpayments::receiving::{Label, Receiver};

fn process_one(path: &str, outputs: Option<(&str, &str)>) -> Result<(), String> {
    // Output derivation multiplies points, so this context also signs.
    let secp = Secp256k1::new();
    let bytes = fs::read(path).map_err(|err| format!("read: {err}"))?;
    let psbt = Psbt::deserialize(&bytes).map_err(|err| format!("deserialize: {err}"))?;
    let musig2 = is_musig2(&psbt);
    // finalize() also runs the interpreter check on every finalized input.
    let finalized = Finalizer::new(psbt)
        .map_err(|err| format!("finalize: {err}"))?
        .finalize(&secp)
        .map_err(|errors| {
            let errors: Vec<String> = errors.iter().map(ToString::to_string).collect();
            format!("finalize: {}", errors.join("; "))
        })?;
    let finalized_bytes = finalized.serialize();
    let tx = if musig2 {
        finalized
            .extractor(&SkipSpOutputCheck)
            .map_err(|err| format!("extract_tx: {err}"))?
            .extract_tx_with_fee_limit(psbt::extractor::MAX_FEE_RATE)
            .map_err(|err| format!("extract_tx: {err}"))?
    } else {
        finalized
            .psbt()
            .extract_tx(&secp)
            .map_err(|err| format!("extract_tx: {err}"))?
    };
    if let Some((finalized_path, tx_path)) = outputs {
        let tx_bytes = psbt_v2::bitcoin::consensus::serialize(&tx);
        fs::write(finalized_path, finalized_bytes)
            .map_err(|err| format!("write finalized PSBT: {err}"))?;
        fs::write(tx_path, tx_bytes).map_err(|err| format!("write raw transaction: {err}"))?;
    }
    Ok(())
}

/// A MuSig2 PSBT's Finalizer clears the participant shares the silent payment
/// output check needs, so its extraction skips that check (see the module docs).
struct SkipSpOutputCheck;

impl psbt_v2::SilentPaymentVerifier for SkipSpOutputCheck {
    type Error = std::convert::Infallible;

    fn verify(&self, _: &Psbt, _: &[usize]) -> Result<(), Self::Error> {
        Ok(())
    }
}

/// PSBT_IN_MUSIG2_PARTICIPANT_PUBKEYS (BIP-373).
fn is_musig2(psbt: &Psbt) -> bool {
    psbt.inputs
        .iter()
        .any(|input| !input.musig2_participant_pubkeys.is_empty())
}

#[derive(serde::Deserialize)]
struct ScanPrevout {
    txid: String,
    vout: u32,
    #[allow(dead_code)] // part of the input contract; scanning only needs script_pubkey.
    amount_sat: u64,
    script_pubkey: String,
}

#[derive(serde::Deserialize)]
struct ScanRecipient {
    id: String,
    scan_sk: String,
    spend_pk: String,
    #[serde(default)]
    labels: Vec<u32>,
}

#[derive(serde::Deserialize)]
struct ScanRequest {
    tx: String,
    prevouts: Vec<ScanPrevout>,
    recipients: Vec<ScanRecipient>,
}

#[derive(serde::Serialize)]
struct ScanFound {
    recipient: String,
    vout: usize,
    amount_sat: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    label: Option<u32>,
}

/// Scan a transaction's taproot outputs for every recipient's BIP-352 silent
/// payment outputs. Uses silentpayments' own receiver logic (input pubkey
/// extraction, input hash, ECDH shared secret, output matching and labels)
/// rather than reimplementing BIP-352.
fn scan(request: &ScanRequest) -> Result<Vec<ScanFound>, String> {
    let tx_bytes = hex::decode(&request.tx).map_err(|err| format!("tx hex: {err}"))?;
    let tx: bitcoin::Transaction =
        bitcoin::consensus::deserialize(&tx_bytes).map_err(|err| format!("tx decode: {err}"))?;
    if request.prevouts.len() != tx.input.len() {
        return Err("prevouts length does not match tx input count".to_owned());
    }

    let secp = secp256k1::Secp256k1::new();
    let mut inputs = silentpayments::TransactionInputs::with_capacity(tx.input.len());
    for (input, prevout) in tx.input.iter().zip(&request.prevouts) {
        let outpoint =
            silentpayments::utils::OutPoint::from_txid_and_vout(&prevout.txid, prevout.vout)
                .map_err(|err| format!("prevout outpoint: {err}"))?;
        let script_pubkey =
            hex::decode(&prevout.script_pubkey).map_err(|err| format!("prevout script: {err}"))?;
        let pubkey = silentpayments::utils::receiving::get_pubkey_from_input(
            input.script_sig.as_bytes(),
            &input.witness.to_vec(),
            &script_pubkey,
        )
        .map_err(|err| format!("input pubkey: {err}"))?;
        inputs.push(outpoint, script_pubkey, pubkey);
    }

    let mut output_lookup: HashMap<secp256k1::XOnlyPublicKey, usize> = HashMap::new();
    let mut pubkeys_to_check: Vec<secp256k1::XOnlyPublicKey> = Vec::new();
    for (vout, output) in tx.output.iter().enumerate() {
        if output.script_pubkey.is_p2tr() {
            if let Ok(xonly) =
                secp256k1::XOnlyPublicKey::from_slice(&output.script_pubkey.as_bytes()[2..])
            {
                output_lookup.insert(xonly, vout);
                pubkeys_to_check.push(xonly);
            }
        }
    }

    // No eligible (silent-payment-spendable) inputs means no silent payment
    // output can be derived for this transaction; nothing to find.
    let Ok(tweak_data) = silentpayments::utils::receiving::PublicTweakData::new(&secp, &inputs)
    else {
        return Ok(Vec::new());
    };

    let mut found = Vec::new();
    for recipient in &request.recipients {
        let scan_sk_bytes =
            hex::decode(&recipient.scan_sk).map_err(|err| format!("scan_sk: {err}"))?;
        let scan_sk = secp256k1::SecretKey::from_slice(&scan_sk_bytes)
            .map_err(|err| format!("scan_sk: {err}"))?;
        let spend_pk_bytes =
            hex::decode(&recipient.spend_pk).map_err(|err| format!("spend_pk: {err}"))?;
        let spend_pk = secp256k1::PublicKey::from_slice(&spend_pk_bytes)
            .map_err(|err| format!("spend_pk: {err}"))?;

        // BIP-352 reserves label 0 for change; every receiver tracks it.
        let change_label = Label::new(scan_sk, 0);
        let mut label_values: HashMap<Label, u32> = HashMap::new();
        label_values.insert(change_label.clone(), 0);
        let mut receiver = Receiver::new(
            silentpayments::SpVersion::ZERO,
            scan_sk.public_key(&secp),
            spend_pk,
            change_label,
            silentpayments::Network::Regtest,
        )
        .map_err(|err| format!("recipient {}: {err}", recipient.id))?;
        for &m in &recipient.labels {
            let label = Label::new(scan_sk, m);
            receiver
                .add_label(label.clone())
                .map_err(|err| format!("recipient {}: {err}", recipient.id))?;
            label_values.insert(label, m);
        }

        let shared_secret = silentpayments::TransactionSharedSecret::new_from_public_tweak_data(
            &secp,
            &tweak_data,
            &scan_sk,
        )
        .map_err(|err| format!("recipient {}: {err}", recipient.id))?;
        let matches = receiver
            .scan_transaction(&shared_secret, &pubkeys_to_check)
            .map_err(|err| format!("recipient {}: {err}", recipient.id))?;
        for (label, outputs) in matches {
            for xonly in outputs.keys() {
                let Some(&vout) = output_lookup.get(xonly) else {
                    continue;
                };
                found.push(ScanFound {
                    recipient: recipient.id.clone(),
                    vout,
                    amount_sat: tx.output[vout].value.to_sat(),
                    label: label.as_ref().and_then(|l| label_values.get(l)).copied(),
                });
            }
        }
    }
    Ok(found)
}

fn run_scan() {
    let mut input = String::new();
    if std::io::stdin().read_to_string(&mut input).is_err() {
        std::process::exit(2);
    }
    let request: ScanRequest = match serde_json::from_str(&input) {
        Ok(request) => request,
        Err(_) => std::process::exit(2),
    };
    match scan(&request) {
        Ok(found) => println!("{}", serde_json::json!({"found": found})),
        Err(_) => std::process::exit(2),
    }
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.first().map(String::as_str) == Some("scan") {
        run_scan();
        return;
    }
    // Exit 0 regardless of per-file outcome, matching caravan_validate.cjs's
    // contract: a rejected PSBT is reported through the "ok" field, not the
    // process exit code, so callers can distinguish "the validator crashed"
    // from "the validator ran and rejected a PSBT".
    if matches!(
        args.first().map(String::as_str),
        Some("--finalized-psbt" | "--raw-tx")
    ) {
        let (path, finalized_path, tx_path) = match args.as_slice() {
            [first, finalized, second, tx, path]
                if first == "--finalized-psbt" && second == "--raw-tx" =>
            {
                (path, finalized, tx)
            }
            [first, tx, second, finalized, path]
                if first == "--raw-tx" && second == "--finalized-psbt" =>
            {
                (path, finalized, tx)
            }
            _ => {
                eprintln!("usage: spdk-cli --finalized-psbt OUT --raw-tx OUT IN.psbt");
                std::process::exit(2);
            }
        };
        let error = process_one(path, Some((finalized_path, tx_path))).err();
        println!(
            "{}",
            serde_json::json!({"file": path, "ok": error.is_none(), "error": error})
        );
        return;
    }
    for path in args {
        let error = process_one(&path, None).err();
        println!(
            "{}",
            serde_json::json!({"file": path, "ok": error.is_none(), "error": error})
        );
    }
}

#[cfg(test)]
mod scan_tests {
    use super::{scan, Receiver, ScanPrevout, ScanRecipient, ScanRequest};

    use bitcoin::absolute::LockTime;
    use bitcoin::hashes::Hash;
    use bitcoin::transaction::Version;
    use bitcoin::{
        Amount, OutPoint, ScriptBuf, Sequence, Transaction, TxIn, TxOut, Txid, Witness,
    };
    use silentpayments::receiving::Label;
    use silentpayments::sending::generate_recipient_pubkeys;
    use silentpayments::utils::receiving::{generate_script_pubkey_from_output_key, PublicTweakData};
    use silentpayments::{SilentPaymentKeyMaterial, SpVersion, TransactionInputs, TransactionSharedSecret};
    use std::collections::HashMap;

    /// Fixed, non-secret test keys: deterministic byte-filled scalars.
    fn sk(byte: u8) -> secp256k1::SecretKey {
        secp256k1::SecretKey::from_slice(&[byte; 32]).unwrap()
    }

    /// A single P2WPKH input spending a fixed input key, and its matching
    /// prevout entry, shared by every test below.
    fn fixed_input() -> (TxIn, ScanPrevout) {
        let secp = secp256k1::Secp256k1::new();
        let input_sk = sk(0x01);
        let input_pk = input_sk.public_key(&secp);
        let wpkh = bitcoin::PublicKey::new(input_pk).wpubkey_hash().unwrap();
        let spk = ScriptBuf::new_p2wpkh(&wpkh);
        let witness = Witness::from_slice(&[vec![0u8; 64], input_pk.serialize().to_vec()]);
        let tx_in = TxIn {
            previous_output: OutPoint {
                txid: Txid::from_byte_array([0x22; 32]),
                vout: 0,
            },
            script_sig: ScriptBuf::new(),
            sequence: Sequence::ZERO,
            witness,
        };
        let prevout = ScanPrevout {
            txid: "22".repeat(32),
            vout: 0,
            amount_sat: 50_000,
            script_pubkey: hex::encode(spk.as_bytes()),
        };
        (tx_in, prevout)
    }

    fn build_tx(tx_in: TxIn, outputs: Vec<ScriptBuf>) -> Transaction {
        Transaction {
            version: Version::TWO,
            lock_time: LockTime::ZERO,
            input: vec![tx_in],
            output: outputs
                .into_iter()
                .map(|script_pubkey| TxOut {
                    value: Amount::from_sat(1_000),
                    script_pubkey,
                })
                .collect(),
        }
    }

    /// The shared secret a receiver with `scan_sk` would compute for a
    /// transaction with this single input, built here with a known scan key
    /// purely to derive test fixtures.
    fn shared_secret_for(
        tx_in: &TxIn,
        prevout: &ScanPrevout,
        scan_sk: secp256k1::SecretKey,
    ) -> TransactionSharedSecret {
        let secp = secp256k1::Secp256k1::new();
        let outpoint =
            silentpayments::utils::OutPoint::from_txid_and_vout(&prevout.txid, prevout.vout)
                .unwrap();
        let script_pubkey = hex::decode(&prevout.script_pubkey).unwrap();
        let pubkey = silentpayments::utils::receiving::get_pubkey_from_input(
            tx_in.script_sig.as_bytes(),
            &tx_in.witness.to_vec(),
            &script_pubkey,
        )
        .unwrap();
        let mut inputs = TransactionInputs::with_capacity(1);
        inputs.push(outpoint, script_pubkey, pubkey);
        let tweak_data = PublicTweakData::new(&secp, &inputs).unwrap();
        TransactionSharedSecret::new_from_public_tweak_data(&secp, &tweak_data, &scan_sk).unwrap()
    }

    /// Build a one-input, one-output transaction whose output is the BIP-352
    /// silent payment output for `scan_pk`/`m_pubkey`, derived with
    /// silentpayments' own sender-side `generate_recipient_pubkeys`.
    fn build_sp_tx(scan_sk: secp256k1::SecretKey, m_pubkey: secp256k1::PublicKey) -> (Transaction, ScanPrevout) {
        let secp = secp256k1::Secp256k1::new();
        let (tx_in, prevout) = fixed_input();
        let scan_pk = scan_sk.public_key(&secp);
        let shared_secret = shared_secret_for(&tx_in, &prevout, scan_sk);
        let key_material = SilentPaymentKeyMaterial::new_v0(scan_pk, m_pubkey);
        let mut shared_secrets = HashMap::new();
        shared_secrets.insert(scan_pk, shared_secret);
        let outputs = generate_recipient_pubkeys(&secp, [key_material], &shared_secrets).unwrap();
        let xonly = outputs.get(&key_material).unwrap()[0];
        let output_script = ScriptBuf::from(generate_script_pubkey_from_output_key(xonly).to_vec());
        (build_tx(tx_in, vec![output_script]), prevout)
    }

    #[test]
    fn finds_unlabeled_output_for_known_recipient() {
        let secp = secp256k1::Secp256k1::new();
        let scan_sk = sk(0x02);
        let spend_sk = sk(0x03);
        let spend_pk = spend_sk.public_key(&secp);
        let (tx, prevout) = build_sp_tx(scan_sk, spend_pk);

        let request = ScanRequest {
            tx: hex::encode(bitcoin::consensus::serialize(&tx)),
            prevouts: vec![prevout],
            recipients: vec![ScanRecipient {
                id: "rcpt".to_owned(),
                scan_sk: hex::encode(scan_sk.secret_bytes()),
                spend_pk: hex::encode(spend_pk.serialize()),
                labels: vec![],
            }],
        };

        let found = scan(&request).unwrap();
        assert_eq!(found.len(), 1);
        assert_eq!(found[0].recipient, "rcpt");
        assert_eq!(found[0].vout, 0);
        assert_eq!(found[0].amount_sat, 1_000);
        assert_eq!(found[0].label, None);
    }

    #[test]
    fn different_scan_key_finds_nothing() {
        let secp = secp256k1::Secp256k1::new();
        let scan_sk = sk(0x02);
        let spend_sk = sk(0x03);
        let spend_pk = spend_sk.public_key(&secp);
        let (tx, prevout) = build_sp_tx(scan_sk, spend_pk);

        let other_scan_sk = sk(0x09);
        let request = ScanRequest {
            tx: hex::encode(bitcoin::consensus::serialize(&tx)),
            prevouts: vec![prevout],
            recipients: vec![ScanRecipient {
                id: "rcpt".to_owned(),
                scan_sk: hex::encode(other_scan_sk.secret_bytes()),
                spend_pk: hex::encode(spend_pk.serialize()),
                labels: vec![],
            }],
        };

        assert!(scan(&request).unwrap().is_empty());
    }

    #[test]
    fn finds_labeled_output_with_label_one() {
        let secp = secp256k1::Secp256k1::new();
        let scan_sk = sk(0x05);
        let spend_sk = sk(0x06);
        let scan_pk = scan_sk.public_key(&secp);
        let spend_pk = spend_sk.public_key(&secp);

        let change_label = Label::new(scan_sk, 0);
        let mut receiver = Receiver::new(
            SpVersion::ZERO,
            scan_pk,
            spend_pk,
            change_label,
            silentpayments::Network::Regtest,
        )
        .unwrap();
        let label1 = Label::new(scan_sk, 1);
        receiver.add_label(label1.clone()).unwrap();
        let m_pubkey = receiver.receiving_code_for_label(&label1).unwrap().m_pubkey();

        let (tx, prevout) = build_sp_tx(scan_sk, m_pubkey);
        let request = ScanRequest {
            tx: hex::encode(bitcoin::consensus::serialize(&tx)),
            prevouts: vec![prevout],
            recipients: vec![ScanRecipient {
                id: "rcpt".to_owned(),
                scan_sk: hex::encode(scan_sk.secret_bytes()),
                spend_pk: hex::encode(spend_pk.serialize()),
                labels: vec![1],
            }],
        };

        let found = scan(&request).unwrap();
        assert_eq!(found.len(), 1);
        assert_eq!(found[0].vout, 0);
        assert_eq!(found[0].label, Some(1));
    }
}
