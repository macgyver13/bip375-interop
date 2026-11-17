use std::env;
use std::fs;
use std::str::FromStr;

use anyhow::{bail, Context, Result};
use bitcoin::bip32::{ChildNumber, DerivationPath, Fingerprint, KeySource};
use bitcoin::hashes::hex::FromHex;
use bitcoin::secp256k1::{PublicKey, SecretKey, XOnlyPublicKey};
use bitcoin::{Amount, CompressedPublicKey, Network, OutPoint, ScriptBuf, Sequence, TxOut, Txid};
use psbt::signer::SpSignerExt;
use psbt_v2::{Constructor, Input, Modifiable, Output, PsbtSighashType, SpV0Info};
use spdk_wallet::client::{SpClient, SpendKey};

#[derive(serde::Deserialize)]
struct ConfigDerivation {
    pubkey_hex: String,
    master_fingerprint_hex: String,
    path: Vec<u32>,
}

impl ConfigDerivation {
    fn key_source(&self) -> Result<KeySource> {
        let fingerprint = Fingerprint::from_str(&self.master_fingerprint_hex)
            .context("invalid master_fingerprint_hex")?;
        let path = DerivationPath::from(
            self.path
                .iter()
                .copied()
                .map(ChildNumber::from)
                .collect::<Vec<_>>(),
        );
        Ok((fingerprint, path))
    }
}

fn parse_xonly_key(hex: &str) -> Result<XOnlyPublicKey> {
    let bytes = Vec::from_hex(hex).context("invalid taproot public key hex")?;
    if bytes.len() == 32 {
        Ok(XOnlyPublicKey::from_slice(&bytes).context("invalid x-only public key")?)
    } else {
        Ok(PublicKey::from_slice(&bytes)
            .context("invalid compressed public key")?
            .x_only_public_key()
            .0)
    }
}

#[derive(serde::Deserialize)]
struct ConfigInput {
    txid: String,
    vout: u32,
    amount_sat: u64,
    script_pubkey_hex: String,
    sequence: u32,
    sighash_type: u32,
    #[serde(default)]
    bip32_derivations: Vec<ConfigDerivation>,
    #[serde(default)]
    taproot_internal_key_hex: Option<String>,
    #[serde(default)]
    taproot_bip32_derivations: Vec<ConfigDerivation>,
}

#[derive(serde::Deserialize)]
struct ConfigRecipient {
    #[serde(default)]
    scan_pubkey_hex: Option<String>,
    #[serde(default)]
    spend_pubkey_hex: Option<String>,
    #[serde(default)]
    script_pubkey_hex: Option<String>,
    amount_sat: u64,
}

#[derive(serde::Deserialize)]
struct CreateConfig {
    network: String,
    scan_sk_hex: String,
    spend_pubkey_hex: String,
    inputs: Vec<ConfigInput>,
    recipients: Vec<ConfigRecipient>,
}

fn parse_network(s: &str) -> Result<Network> {
    match s.to_lowercase().as_str() {
        "regtest" => Ok(Network::Regtest),
        "testnet" => Ok(Network::Testnet),
        "testnet4" => Ok(Network::Testnet4),
        "signet" => Ok(Network::Signet),
        "bitcoin" | "mainnet" => Ok(Network::Bitcoin),
        other => bail!("unsupported network: {other}"),
    }
}

fn build_client(scan_sk_hex: &str, spend_pubkey_hex: &str, network: Network) -> Result<SpClient> {
    let scan_sk_bytes = Vec::from_hex(scan_sk_hex).context("invalid scan_sk_hex")?;
    let scan_sk = SecretKey::from_slice(&scan_sk_bytes).context("invalid scan secret key")?;
    let spend_pk_bytes = Vec::from_hex(spend_pubkey_hex).context("invalid spend_pubkey_hex")?;
    let spend_pk = PublicKey::from_slice(&spend_pk_bytes).context("invalid spend public key")?;

    SpClient::new(scan_sk, SpendKey::Public(spend_pk), network)
        .context("failed to instantiate SpClient")
}

fn create(manifest_path: &str, output_path: &str) -> Result<()> {
    let raw = fs::read_to_string(manifest_path).with_context(|| format!("read {manifest_path}"))?;
    let cfg: CreateConfig = serde_json::from_str(&raw).context("parse JSON manifest")?;
    build_client(
        &cfg.scan_sk_hex,
        &cfg.spend_pubkey_hex,
        parse_network(&cfg.network)?,
    )?;

    // SpClient's wallet builder assumes BIP-376 coins. The constructor accepts
    // ordinary wallet inputs and preserves the exact declared transaction.
    let mut constructor = Constructor::<Modifiable>::default();
    for inp in &cfg.inputs {
        let txid = Txid::from_str(&inp.txid).context("invalid txid")?;
        let mut input = Input::new(&OutPoint::new(txid, inp.vout));
        input.sequence = Some(Sequence(inp.sequence));
        input.sighash_type = Some(PsbtSighashType::from_u32(inp.sighash_type));
        input.witness_utxo = Some(TxOut {
            value: Amount::from_sat(inp.amount_sat),
            script_pubkey: ScriptBuf::from_bytes(
                Vec::from_hex(&inp.script_pubkey_hex).context("invalid script_pubkey_hex")?,
            ),
        });
        for derivation in &inp.bip32_derivations {
            let key = bitcoin::PublicKey::from_str(&derivation.pubkey_hex)
                .context("invalid BIP32 public key")?;
            input
                .bip32_derivations
                .insert(key, derivation.key_source()?);
        }
        if let Some(key) = &inp.taproot_internal_key_hex {
            input.tap_internal_key = Some(parse_xonly_key(key)?);
        }
        for derivation in &inp.taproot_bip32_derivations {
            input.tap_key_origins.insert(
                parse_xonly_key(&derivation.pubkey_hex)?,
                (Vec::new(), derivation.key_source()?),
            );
        }
        constructor = constructor.input(input)?;
    }

    for recipient in &cfg.recipients {
        let (script_pubkey, sp_v0_info) = match (
            &recipient.scan_pubkey_hex,
            &recipient.spend_pubkey_hex,
            &recipient.script_pubkey_hex,
        ) {
            (Some(scan), Some(spend), None) => (
                ScriptBuf::new(),
                Some(SpV0Info::new(
                    CompressedPublicKey::from_str(scan).context("invalid scan public key")?,
                    CompressedPublicKey::from_str(spend).context("invalid spend public key")?,
                )),
            ),
            (None, None, Some(script)) => (
                ScriptBuf::from_bytes(Vec::from_hex(script).context("invalid recipient script")?),
                None,
            ),
            _ => bail!("recipient must specify SP keys or a plain script"),
        };
        let mut output = Output::new(TxOut {
            value: Amount::from_sat(recipient.amount_sat),
            script_pubkey,
        });
        output.sp_v0_info = sp_v0_info;
        constructor = constructor.output(output)?;
    }

    // Export before share generation or resolution, retaining modifiable flags 03.
    let psbt = constructor.psbt();
    fs::write(output_path, psbt.serialize()).with_context(|| format!("write {output_path}"))?;
    Ok(())
}

#[derive(serde::Deserialize)]
struct CoordinatorKeys {
    scan_sk_hex: String,
    spend_pubkey_hex: String,
    network: String,
}

fn resolve(config_path: &str, psbt_path: &str, output_path: &str) -> Result<()> {
    let raw =
        fs::read_to_string(config_path).with_context(|| format!("read config {config_path}"))?;
    let cfg: CoordinatorKeys = serde_json::from_str(&raw).context("parse config JSON")?;
    let network = parse_network(&cfg.network)?;
    let client = build_client(&cfg.scan_sk_hex, &cfg.spend_pubkey_hex, network)?;

    let bytes = fs::read(psbt_path).with_context(|| format!("read {psbt_path}"))?;
    let psbt = psbt_v2::Psbt::deserialize_unresolved(&bytes).context("deserialize PSBT")?;

    if psbt
        .outputs
        .iter()
        .any(|output| output.sp_v0_info.is_some())
        && psbt.global.sp_ecdh_shares.is_empty()
        && psbt
            .inputs
            .iter()
            .all(|input| input.sp_ecdh_shares.is_empty())
    {
        bail!("precondition failed: missing external hardware ECDH shares on PSBT");
    }
    // SpClient returns already resolved PSBTs unchanged. Verify their scripts
    // independently before accepting them, without replacing signed outputs.
    if psbt
        .outputs
        .iter()
        .any(|output| output.sp_v0_info.is_some() && !output.script_pubkey.is_empty())
    {
        let secp = bitcoin::secp256k1::Secp256k1::new();
        for (index, expected_script) in psbt.derive_sp_output_scripts(&secp)? {
            let actual_script = &psbt.outputs[index].script_pubkey;
            if !actual_script.is_empty() && *actual_script != expected_script {
                bail!("resolved SP output {index} does not match hardware ECDH shares");
            }
        }
    }
    let resolved = client
        .commit_sp_outputs(psbt)
        .context("commit_sp_outputs failed (external hardware shares missing or invalid)")?;

    let out_bytes = resolved.serialize();
    fs::write(output_path, out_bytes).with_context(|| format!("write {output_path}"))?;
    Ok(())
}

fn finalize(config_path: &str, psbt_path: &str, output_path: &str) -> Result<()> {
    let raw =
        fs::read_to_string(config_path).with_context(|| format!("read config {config_path}"))?;
    let cfg: CoordinatorKeys = serde_json::from_str(&raw).context("parse config JSON")?;
    let network = parse_network(&cfg.network)?;
    let client = build_client(&cfg.scan_sk_hex, &cfg.spend_pubkey_hex, network)?;

    let bytes = fs::read(psbt_path).with_context(|| format!("read {psbt_path}"))?;
    let psbt = psbt_v2::Psbt::deserialize_unresolved(&bytes).context("deserialize PSBT")?;

    let finalized_psbt = client
        .finalize_inputs(psbt)
        .context("finalize_inputs failed")?;
    let tx = client
        .extract_transaction(finalized_psbt)
        .context("extract_transaction failed")?;

    use bitcoin::consensus::Encodable;
    let mut raw_tx = Vec::new();
    tx.consensus_encode(&mut raw_tx)
        .context("encode transaction")?;

    fs::write(output_path, raw_tx).with_context(|| format!("write {output_path}"))?;
    Ok(())
}

fn main() -> Result<()> {
    let args: Vec<String> = env::args().collect();
    if args.len() < 2 {
        eprintln!("Usage: spdk-coordinator <create|resolve|finalize> [args...]");
        std::process::exit(1);
    }

    match args[1].as_str() {
        "create" => {
            if args.len() != 4 {
                bail!("Usage: spdk-coordinator create <config.json> <out.psbt>");
            }
            create(&args[2], &args[3])?;
        }
        "resolve" => {
            if args.len() != 5 {
                bail!("Usage: spdk-coordinator resolve <config.json> <in.psbt> <out.psbt>");
            }
            resolve(&args[2], &args[3], &args[4])?;
        }
        "finalize" => {
            if args.len() != 5 {
                bail!("Usage: spdk-coordinator finalize <config.json> <in.psbt> <out.tx>");
            }
            finalize(&args[2], &args[3], &args[4])?;
        }
        other => bail!("Unknown command: {other}"),
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use bitcoin::bip32::Xpriv;
    use bitcoin::consensus::deserialize;
    use bitcoin::hashes::hex::DisplayHex;
    use bitcoin::key::TapTweak;
    use bitcoin::secp256k1::Keypair;
    use bitcoin::secp256k1::Secp256k1;
    use bitcoin::Transaction;
    use psbt::signer::ShareMode;
    use tempfile::NamedTempFile;

    #[test]
    fn ordinary_wallet_lifecycles() -> Result<()> {
        let secp = Secp256k1::new();
        let root = Xpriv::new_master(Network::Regtest, &[0x22; 32])?;
        for purpose in [84, 86] {
            let path = vec![0x80000000 + purpose, 0x80000001, 0x80000000, 0, 7];
            let derivation = DerivationPath::from(
                path.iter()
                    .copied()
                    .map(ChildNumber::from)
                    .collect::<Vec<_>>(),
            );
            let child = root.derive_priv(&secp, &derivation)?;
            let pubkey = child.private_key.public_key(&secp);
            let compressed = CompressedPublicKey(pubkey);
            let script = if purpose == 84 {
                ScriptBuf::new_p2wpkh(&compressed.wpubkey_hash())
            } else {
                ScriptBuf::new_p2tr(&secp, pubkey.x_only_public_key().0, None)
            };
            let txid_hex = (0u8..32)
                .map(|byte| format!("{byte:02x}"))
                .collect::<String>();
            let origin = serde_json::json!({
                "pubkey_hex": compressed.to_string(),
                "master_fingerprint_hex": root.fingerprint(&secp).to_string(),
                "path": path,
            });
            let mut input = serde_json::json!({
                "txid": txid_hex, "vout": 3, "amount_sat": 50000,
                "script_pubkey_hex": script.to_bytes().as_hex().to_string(),
                "sequence": 0xfffffffd_u32, "sighash_type": 1,
                "bip32_derivations": [],
            });
            if purpose == 84 {
                input["bip32_derivations"] = serde_json::json!([origin]);
            } else {
                input["taproot_internal_key_hex"] =
                    serde_json::json!(pubkey.x_only_public_key().0.to_string());
                input["taproot_bip32_derivations"] = serde_json::json!([origin]);
            }
            let manifest = serde_json::json!({
                "network": "regtest", "scan_sk_hex": "11".repeat(32),
                "spend_pubkey_hex": compressed.to_string(), "inputs": [input],
                "recipients": [
                    {"amount_sat": 1000, "script_pubkey_hex": script.to_bytes().as_hex().to_string()},
                    {"amount_sat": 40000,
                     "scan_pubkey_hex": SecretKey::from_slice(&[0x33; 32])?.public_key(&secp).to_string(),
                     "spend_pubkey_hex": SecretKey::from_slice(&[0x44; 32])?.public_key(&secp).to_string()},
                ],
                "fee_rate_sat_per_vb": 2,
            });
            let config = NamedTempFile::new()?;
            let created = NamedTempFile::new()?;
            let resolved = NamedTempFile::new()?;
            let extracted = NamedTempFile::new()?;
            fs::write(config.path(), serde_json::to_vec(&manifest)?)?;
            create(
                config.path().to_str().unwrap(),
                created.path().to_str().unwrap(),
            )?;
            let mut psbt = psbt_v2::Psbt::deserialize_unresolved(&fs::read(created.path())?)?;
            assert_eq!(psbt.global.tx_modifiable_flags, psbt_v2::TxModifiableFlags(3));
            assert_eq!(psbt.outputs.len(), 2);
            assert_eq!(psbt.outputs[0].script_pubkey, script);
            assert_eq!(psbt.outputs[1].amount, Amount::from_sat(40000));
            assert!(psbt.outputs[1].script_pubkey.is_empty());
            assert_eq!(psbt.inputs[0].previous_txid, Txid::from_str(&txid_hex)?);
            assert_eq!(psbt.inputs[0].sequence, Some(Sequence(0xfffffffd)));
            assert_eq!(psbt.inputs[0].sighash_type, Some(PsbtSighashType::ALL));
            assert!(psbt.global.sp_ecdh_shares.is_empty());
            assert!(psbt.inputs[0].sp_ecdh_shares.is_empty());
            assert!(psbt.inputs[0].sp_spend_bip32_derivations.is_empty());
            assert!(psbt.inputs[0].sp_tweak.is_none());
            let source = (root.fingerprint(&secp), derivation);
            if purpose == 84 {
                assert_eq!(
                    psbt.inputs[0].bip32_derivations[&bitcoin::PublicKey::from(compressed)],
                    source
                );
            } else {
                assert_eq!(
                    psbt.inputs[0].tap_key_origins[&pubkey.x_only_public_key().0],
                    (vec![], source)
                );
            }
            assert!(resolve(
                config.path().to_str().unwrap(),
                created.path().to_str().unwrap(),
                resolved.path().to_str().unwrap()
            )
            .is_err());
            let mut rng = secp256k1::rand::thread_rng();
            // The pinned Taproot share/sign APIs request the output key directly.
            let output_key = Keypair::from_secret_key(&secp, &child.private_key)
                .tap_tweak(&secp, None)
                .to_keypair()
                .secret_key();
            let output_key =
                if output_key.x_only_public_key(&secp).1 == bitcoin::secp256k1::Parity::Odd {
                    output_key.negate()
                } else {
                    output_key
                };
            if purpose == 84 {
                psbt.add_ecdh_shares(&secp, &mut rng, &root, ShareMode::Global)?;
            } else {
                psbt.add_ecdh_shares(&secp, &mut rng, &output_key, ShareMode::Global)?;
            }
            fs::write(created.path(), psbt.serialize())?;
            resolve(
                config.path().to_str().unwrap(),
                created.path().to_str().unwrap(),
                resolved.path().to_str().unwrap(),
            )?;
            let psbt = psbt_v2::Psbt::deserialize(&fs::read(resolved.path())?)?;
            assert_eq!(psbt.global.tx_modifiable_flags, psbt_v2::TxModifiableFlags(0));
            let mut signer = psbt_v2::Signer::new(psbt);
            let verifier = psbt::signer::SpOutputVerifier { secp: &secp };
            let sigs = signer
                .session(&verifier, &[0], |mut session| {
                    // The test built these inputs itself; P2WPKH carries no non_witness_utxo.
                    let inputs = session.assume_checked_inputs().map_err(|errors| {
                        anyhow::anyhow!("signing failed: {errors:?}")
                    })?;
                    Ok::<_, anyhow::Error>(if purpose == 84 {
                        session.get_all(&inputs, &root, &secp)
                    } else {
                        session.get_all(&inputs, &output_key, &secp)
                    })
                })
                .map_err(|error| anyhow::anyhow!("signing failed: {error:?}"))??;
            assert!(!sigs[0].is_empty());
            let signed = signer.apply(sigs)?.psbt();
            fs::write(resolved.path(), signed.serialize())?;
            finalize(
                config.path().to_str().unwrap(),
                resolved.path().to_str().unwrap(),
                extracted.path().to_str().unwrap(),
            )?;
            let tx: Transaction = deserialize(&fs::read(extracted.path())?)?;
            assert!(!tx.input[0].witness.is_empty());
            assert_eq!(
                tx.input[0].previous_output,
                OutPoint::new(Txid::from_str(&txid_hex)?, 3)
            );
            assert_eq!(tx.output.len(), 2);
        }
        Ok(())
    }
}
