use std::env;
use std::fs;
use std::str::FromStr;

use anyhow::{Context, Result, anyhow, bail};
use bitcoin::hashes::hex::FromHex;
use bitcoin::secp256k1::{PublicKey, Scalar, SecretKey};
use bitcoin::{Amount, Network, OutPoint, ScriptBuf, TxOut, Txid};
use silentpayments::SilentPaymentCode;
use spdk_core::scanner::DiscoveredOutput;
use spdk_wallet::client::{
    FeeRate, Recipient, RecipientAddress, SpClient, SpendKey, propose_coin_selections,
    propose_drain_selection,
};

#[derive(serde::Deserialize)]
struct ConfigInput {
    txid: String,
    vout: u32,
    amount_sat: u64,
    script_pubkey_hex: String,
    #[serde(default)]
    tweak_hex: Option<String>,
}

#[derive(serde::Deserialize)]
struct ConfigRecipient {
    #[serde(default)]
    address: Option<String>,
    #[serde(default)]
    scan_pubkey_hex: Option<String>,
    #[serde(default)]
    spend_pubkey_hex: Option<String>,
    amount_sat: u64,
}

#[derive(serde::Deserialize)]
struct CreateConfig {
    network: String,
    scan_sk_hex: String,
    spend_pubkey_hex: String,
    inputs: Vec<ConfigInput>,
    recipients: Vec<ConfigRecipient>,
    fee_rate_sat_per_vb: u64,
    #[serde(default)]
    drain: bool,
}

fn parse_network(s: &str) -> Result<Network> {
    match s.to_lowercase().as_str() {
        "regtest" => Ok(Network::Regtest),
        "testnet" | "testnet4" => Ok(Network::Testnet),
        "signet" => Ok(Network::Signet),
        "bitcoin" | "mainnet" => Ok(Network::Bitcoin),
        other => bail!("unsupported network: {other}"),
    }
}

fn build_client(
    scan_sk_hex: &str,
    spend_pubkey_hex: &str,
    network: Network,
) -> Result<SpClient> {
    let scan_sk_bytes = Vec::from_hex(scan_sk_hex).context("invalid scan_sk_hex")?;
    let scan_sk = SecretKey::from_slice(&scan_sk_bytes).context("invalid scan secret key")?;

    let spend_pk_bytes = Vec::from_hex(spend_pubkey_hex).context("invalid spend_pubkey_hex")?;
    let spend_pk = PublicKey::from_slice(&spend_pk_bytes).context("invalid spend public key")?;

    // Initialized as a watch-only / external coordinator client
    SpClient::new(scan_sk, SpendKey::Public(spend_pk), network)
        .context("failed to instantiate SpClient")
}

fn create(manifest_path: &str, output_path: &str) -> Result<()> {
    let raw = fs::read_to_string(manifest_path).with_context(|| format!("read {manifest_path}"))?;
    let cfg: CreateConfig = serde_json::from_str(&raw).context("parse JSON manifest")?;

    let network = parse_network(&cfg.network)?;
    let client = build_client(&cfg.scan_sk_hex, &cfg.spend_pubkey_hex, network)?;

    let mut available_utxos: Vec<(OutPoint, DiscoveredOutput)> = Vec::new();
    for inp in &cfg.inputs {
        let txid = Txid::from_str(&inp.txid).with_context(|| format!("invalid txid {}", inp.txid))?;
        let outpoint = OutPoint::new(txid, inp.vout);

        let spk_bytes = Vec::from_hex(&inp.script_pubkey_hex).context("invalid script_pubkey_hex")?;
        let txout = TxOut {
            value: Amount::from_sat(inp.amount_sat),
            script_pubkey: ScriptBuf::from_bytes(spk_bytes),
        };

        let tweak = if let Some(tweak_hex) = &inp.tweak_hex {
            let tweak_bytes = <[u8; 32]>::from_hex(tweak_hex).context("invalid tweak_hex (must be 32 bytes)")?;
            Scalar::from_be_bytes(tweak_bytes).map_err(|_| anyhow!("invalid secp256k1 scalar for tweak"))?
        } else {
            Scalar::ONE
        };

        available_utxos.push((outpoint, DiscoveredOutput {
            txout,
            tweak,
            label: None,
        }));
    }

    let mut recipients: Vec<Recipient> = Vec::new();
    for r in &cfg.recipients {
        let address = if let (Some(scan_hex), Some(spend_hex)) = (&r.scan_pubkey_hex, &r.spend_pubkey_hex) {
            let scan_bytes = Vec::from_hex(scan_hex).context("invalid scan_pubkey_hex")?;
            let spend_bytes = Vec::from_hex(spend_hex).context("invalid spend_pubkey_hex")?;
            let scan_pk = PublicKey::from_slice(&scan_bytes).context("invalid scan pubkey")?;
            let spend_pk = PublicKey::from_slice(&spend_bytes).context("invalid spend pubkey")?;
            let sp_net = match network {
                Network::Bitcoin => silentpayments::Network::Mainnet,
                Network::Regtest => silentpayments::Network::Regtest,
                Network::Testnet | Network::Signet | Network::Testnet4 => silentpayments::Network::Testnet,
            };
            let sp_code = SilentPaymentCode::new(silentpayments::SpVersion::ZERO, scan_pk, spend_pk, sp_net);
            RecipientAddress::SpCode(sp_code)
        } else if let Some(addr) = &r.address {
            if let Ok(sp_code) = SilentPaymentCode::from_str(addr) {
                RecipientAddress::SpCode(sp_code)
            } else {
                RecipientAddress::try_from(addr.clone())
                    .with_context(|| format!("invalid recipient address {}", addr))?
            }
        } else {
            bail!("recipient must specify either (scan_pubkey_hex and spend_pubkey_hex) or address");
        };

        recipients.push(Recipient {
            address,
            amount: Amount::from_sat(r.amount_sat),
        });
    }

    let fee_rate = FeeRate::from_sat_per_vb(cfg.fee_rate_sat_per_vb as f32);

    let psbt = if cfg.drain {
        if recipients.len() != 1 {
            bail!("drain mode requires exactly 1 recipient");
        }
        let sel = propose_drain_selection(&available_utxos, &recipients[0].address, fee_rate)
            .context("propose_drain_selection failed")?;
        recipients[0].amount = sel.sent();
        client.create_drain_transaction_from_selection(&available_utxos, &recipients, &sel, network)
            .context("create_drain_transaction_from_selection failed")?
    } else {
        let selections = propose_coin_selections(&available_utxos, &recipients, fee_rate)
            .context("propose_coin_selections failed")?;
        let selection = selections.first().ok_or_else(|| anyhow!("no viable coin selection found"))?;
        client.create_transaction_from_selection(&available_utxos, recipients, selection, network)
            .context("create_transaction_from_selection failed")?
    };

    let bytes = psbt.serialize();
    fs::write(output_path, bytes).with_context(|| format!("write {output_path}"))?;
    Ok(())
}

#[derive(serde::Deserialize)]
struct CoordinatorKeys {
    scan_sk_hex: String,
    spend_pubkey_hex: String,
    network: String,
}

fn resolve(
    config_path: &str,
    psbt_path: &str,
    output_path: &str,
) -> Result<()> {
    let raw = fs::read_to_string(config_path).with_context(|| format!("read config {config_path}"))?;
    let cfg: CoordinatorKeys = serde_json::from_str(&raw).context("parse config JSON")?;
    let network = parse_network(&cfg.network)?;
    let client = build_client(&cfg.scan_sk_hex, &cfg.spend_pubkey_hex, network)?;

    let bytes = fs::read(psbt_path).with_context(|| format!("read {psbt_path}"))?;
    let psbt = psbt_v2::Psbt::deserialize(&bytes).context("deserialize PSBT")?;

    // Precondition: assert external hardware shares exist.
    // If not, commit_sp_outputs will attempt self.try_secret_spend_key() and fail
    // (since we configured SpendKey::Public), which protects against missing shares.
    let resolved = client.commit_sp_outputs(psbt)
        .context("commit_sp_outputs failed (external hardware shares missing or invalid)")?;

    let out_bytes = resolved.serialize();
    fs::write(output_path, out_bytes).with_context(|| format!("write {output_path}"))?;
    Ok(())
}

fn finalize(
    config_path: &str,
    psbt_path: &str,
    output_path: &str,
) -> Result<()> {
    let raw = fs::read_to_string(config_path).with_context(|| format!("read config {config_path}"))?;
    let cfg: CoordinatorKeys = serde_json::from_str(&raw).context("parse config JSON")?;
    let network = parse_network(&cfg.network)?;
    let client = build_client(&cfg.scan_sk_hex, &cfg.spend_pubkey_hex, network)?;

    let bytes = fs::read(psbt_path).with_context(|| format!("read {psbt_path}"))?;
    let psbt = psbt_v2::Psbt::deserialize(&bytes).context("deserialize PSBT")?;

    let finalized_psbt = client.finalize_inputs(psbt).context("finalize_inputs failed")?;
    let tx = client.extract_transaction(finalized_psbt).context("extract_transaction failed")?;

    use bitcoin::consensus::Encodable;
    let mut raw_tx = Vec::new();
    tx.consensus_encode(&mut raw_tx).context("encode transaction")?;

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
    use bitcoin::hashes::hex::DisplayHex;
    use bitcoin::secp256k1::Secp256k1;
    use psbt::signer::{ShareMode, SpSignerExt};
    use bitcoin::key::TapTweak;
    use silentpayments::receiving::{Label, Receiver};
    use silentpayments::SpVersion;
    use tempfile::NamedTempFile;

    #[test]
    fn test_coordinator_lifecycle() -> Result<()> {
        let secp = Secp256k1::new();

        // Coordinator keys (watch-only / coordinator state)
        let scan_sk = SecretKey::from_slice(&[0x11; 32])?;
        let spend_sk = SecretKey::from_slice(&[0x22; 32])?;
        let spend_pk = spend_sk.public_key(&secp);

        // Recipient Silent Payment address
        let rcpt_scan_sk = SecretKey::from_slice(&[0x33; 32])?;
        let rcpt_spend_sk = SecretKey::from_slice(&[0x44; 32])?;
        let rcpt_receiver = Receiver::new(
            SpVersion::ZERO,
            rcpt_scan_sk.public_key(&secp),
            rcpt_spend_sk.public_key(&secp),
            Label::new(rcpt_scan_sk, 0),
            silentpayments::Network::Regtest,
        )?;
        let rcpt_code = rcpt_receiver.receiving_code().to_string();

        // Input: P2TR BIP-376 spend input
        let tweak = Scalar::ONE;
        let tweaked_sk = spend_sk.add_tweak(&tweak)?;
        let (xonly, _) = tweaked_sk.x_only_public_key(&secp);
        let p2tr_spk = ScriptBuf::new_p2tr_tweaked(xonly.dangerous_assume_tweaked());

        let manifest_file = NamedTempFile::new()?;
        let created_psbt_file = NamedTempFile::new()?;
        let resolved_psbt_file = NamedTempFile::new()?;
        let final_tx_file = NamedTempFile::new()?;

        let manifest_json = serde_json::json!({
            "network": "regtest",
            "scan_sk_hex": scan_sk.secret_bytes().as_hex().to_string(),
            "spend_pubkey_hex": spend_pk.serialize().as_hex().to_string(),
            "inputs": [
                {
                    "txid": "1111111111111111111111111111111111111111111111111111111111111111",
                    "vout": 0,
                    "amount_sat": 50000,
                    "script_pubkey_hex": p2tr_spk.to_bytes().as_hex().to_string(),
                    "tweak_hex": tweak.to_be_bytes().as_hex().to_string()
                }
            ],
            "recipients": [
                {
                    "address": rcpt_code,
                    "amount_sat": 40000
                }
            ],
            "fee_rate_sat_per_vb": 2,
            "drain": false
        });

        fs::write(manifest_file.path(), serde_json::to_string_pretty(&manifest_json)?)?;

        // 1. Create PSBT
        create(
            manifest_file.path().to_str().unwrap(),
            created_psbt_file.path().to_str().unwrap(),
        )?;

        // Inspect created PSBT
        let created_bytes = fs::read(created_psbt_file.path())?;
        let mut psbt = psbt_v2::Psbt::deserialize(&created_bytes)?;
        assert_eq!(psbt.inputs.len(), 1);
        assert!(!psbt.outputs.is_empty());
        let sp_output = psbt.outputs.iter().find(|o| o.sp_v0_info.is_some()).expect("must have SP output");
        assert!(sp_output.script_pubkey.is_empty(), "SP scriptPubkey must be unresolved at creation");

        // 2. Precondition: resolve without external shares MUST fail
        let resolve_res_no_shares = resolve(
            manifest_file.path().to_str().unwrap(),
            created_psbt_file.path().to_str().unwrap(),
            resolved_psbt_file.path().to_str().unwrap(),
        );
        assert!(
            resolve_res_no_shares.is_err(),
            "resolve without external hardware shares must fail"
        );

        // 3. Hardware Signer simulates adding shares (e.g. Coldcard/Jade contribute round)
        let mut rng = secp256k1::rand::thread_rng();
        psbt.add_ecdh_shares(&secp, &mut rng, &spend_sk, ShareMode::Global)?;
        fs::write(created_psbt_file.path(), psbt.serialize())?;

        // 4. Resolve with external shares
        resolve(
            manifest_file.path().to_str().unwrap(),
            created_psbt_file.path().to_str().unwrap(),
            resolved_psbt_file.path().to_str().unwrap(),
        )?;

        let resolved_bytes = fs::read(resolved_psbt_file.path())?;
        let resolved_psbt = psbt_v2::Psbt::deserialize(&resolved_bytes)?;
        let resolved_sp_output = resolved_psbt.outputs.iter().find(|o| o.sp_v0_info.is_some()).unwrap();
        assert!(
            !resolved_sp_output.script_pubkey.is_empty(),
            "SP scriptPubkey must be resolved"
        );
        assert_eq!(
            resolved_psbt.global.tx_modifiable_flags,
            0,
            "modifiable flags must be cleared after resolve"
        );

        // 5. Hardware Signer adds signature (resolve-sign / sign round)
        let (signed_psbt, _) = psbt_v2::Signer::new(resolved_psbt)?
            .sign_silent_payment_inputs(&spend_sk, &secp)?;
        fs::write(resolved_psbt_file.path(), signed_psbt.serialize())?;

        // 6. Finalize & extract
        finalize(
            manifest_file.path().to_str().unwrap(),
            resolved_psbt_file.path().to_str().unwrap(),
            final_tx_file.path().to_str().unwrap(),
        )?;

        let tx_bytes = fs::read(final_tx_file.path())?;
        assert!(!tx_bytes.is_empty(), "extracted raw transaction must not be empty");
        Ok(())
    }
}
