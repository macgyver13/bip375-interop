package com.sparrowwallet.coordinator;

import com.google.gson.Gson;
import com.google.gson.JsonArray;
import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import com.sparrowwallet.drongo.KeyDerivation;
import com.sparrowwallet.drongo.Utils;
import com.sparrowwallet.drongo.crypto.ECKey;
import com.sparrowwallet.drongo.protocol.*;
import com.sparrowwallet.drongo.psbt.PSBT;
import com.sparrowwallet.drongo.psbt.PSBTInput;
import com.sparrowwallet.drongo.psbt.PSBTOutput;
import com.sparrowwallet.drongo.psbt.PSBTParseException;
import com.sparrowwallet.drongo.silentpayments.SilentPaymentAddress;

import java.io.FileReader;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.util.*;

public class Main {
    private static final Gson GSON = new Gson();

    public static void main(String[] args) {
        if(args.length < 1) {
            System.err.println("Usage: sparrow-coordinator <create|judge|extract> [args...]");
            System.exit(1);
        }

        String command = args[0];
        try {
            switch(command) {
                case "create":
                    if(args.length < 3) {
                        System.err.println("Usage: sparrow-coordinator create <manifest.json> <out.psbt>");
                        System.exit(1);
                    }
                    create(args[1], args[2]);
                    break;
                case "judge":
                    if(args.length < 2) {
                        System.err.println("Usage: sparrow-coordinator judge <in.psbt>");
                        System.exit(1);
                    }
                    judge(args[1]);
                    break;
                case "extract":
                case "finalize":
                    if(args.length < 4) {
                        System.err.println("Usage: sparrow-coordinator extract <config.json> <in.psbt> <out.tx>");
                        System.exit(1);
                    }
                    extractTx(args[1], args[2], args[3]);
                    break;
                default:
                    System.err.println("Unknown command: " + command);
                    System.exit(1);
            }
        } catch(Exception e) {
            System.err.println("Error executing " + command + ": " + e.getMessage());
            e.printStackTrace();
            System.exit(1);
        }
    }

    private static KeyDerivation keyDerivation(JsonObject derivation) {
        String fingerprint = derivation.has("master_fingerprint_hex")
                ? derivation.get("master_fingerprint_hex").getAsString() : "00000000";
        String path = "m";
        if(derivation.has("path")) {
            JsonElement value = derivation.get("path");
            if(value.isJsonArray()) {
                StringBuilder builder = new StringBuilder("m");
                for(JsonElement element : value.getAsJsonArray()) {
                    long index = element.getAsLong();
                    if(index < 0 || index > 0xFFFFFFFFL) {
                        throw new IllegalArgumentException("Derivation path index must be a uint32");
                    }
                    boolean hardened = index >= 0x80000000L;
                    builder.append("/").append(hardened ? index - 0x80000000L : index);
                    if(hardened) {
                        builder.append("'");
                    }
                }
                path = builder.toString();
            } else {
                path = value.getAsString();
            }
        }
        return new KeyDerivation(fingerprint, path);
    }

    private static ECKey publicKey(String hex) {
        byte[] bytes = Utils.hexToBytes(hex);
        if(bytes.length == 32) {
            bytes = Utils.concat(new byte[]{0x02}, bytes);
        }
        return ECKey.fromPublicOnly(bytes);
    }

    private static void create(String manifestPath, String outPath) throws Exception {
        JsonObject manifest = GSON.fromJson(new FileReader(manifestPath), JsonObject.class);

        Transaction tx = new Transaction();
        tx.setVersion(2);

        JsonArray inputs = manifest.getAsJsonArray("inputs");
        if(inputs != null) {
            for(JsonElement elem : inputs) {
                JsonObject inp = elem.getAsJsonObject();
                String txidHex = inp.get("txid").getAsString();
                long vout = inp.get("vout").getAsLong();
                long sequence = inp.has("sequence") ? inp.get("sequence").getAsLong() : 0xFFFFFFFFL;

                Sha256Hash prevHash = Sha256Hash.wrap(txidHex);
                TransactionOutPoint outpoint = new TransactionOutPoint(prevHash, vout);
                TransactionInput txIn = new TransactionInput(tx, outpoint, new byte[0]);
                txIn.setSequenceNumber(sequence);
                tx.addInput(txIn);
            }
        }

        JsonArray recipients = manifest.getAsJsonArray("recipients");
        if(recipients != null) {
            for(JsonElement elem : recipients) {
                JsonObject rec = elem.getAsJsonObject();
                long amount = rec.get("amount_sat").getAsLong();
                byte[] outputScript = rec.has("script_pubkey_hex")
                        ? Utils.hexToBytes(rec.get("script_pubkey_hex").getAsString()) : new byte[0];
                tx.addOutput(amount, new Script(outputScript));
            }
        }

        JsonArray plainOutputs = manifest.getAsJsonArray("plain_outputs");
        if(plainOutputs != null) {
            for(JsonElement elem : plainOutputs) {
                JsonObject out = elem.getAsJsonObject();
                long amount = out.get("amount_sat").getAsLong();
                byte[] scriptBytes = Utils.hexToBytes(out.get("script_pubkey_hex").getAsString());
                tx.addOutput(amount, new Script(scriptBytes));
            }
        }

        PSBT psbt = new PSBT(tx);

        if(inputs != null) {
            for(int i = 0; i < inputs.size(); i++) {
                JsonObject inp = inputs.get(i).getAsJsonObject();
                PSBTInput psbtIn = psbt.getPsbtInputs().get(i);

                long amount = inp.get("amount_sat").getAsLong();
                byte[] spk = Utils.hexToBytes(inp.get("script_pubkey_hex").getAsString());
                psbtIn.setWitnessUtxo(new TransactionOutput(null, amount, new Script(spk)));

                if(inp.has("sighash_type")) {
                    psbtIn.setSigHash(SigHash.fromByte((byte)inp.get("sighash_type").getAsInt()));
                }

                if(inp.has("taproot_internal_key_hex")) {
                    psbtIn.setTapInternalKey(publicKey(inp.get("taproot_internal_key_hex").getAsString()));
                }

                if(inp.has("bip32_derivations")) {
                    for(JsonElement derElem : inp.getAsJsonArray("bip32_derivations")) {
                        JsonObject der = derElem.getAsJsonObject();
                        psbtIn.getDerivedPublicKeys().put(publicKey(der.get("pubkey_hex").getAsString()), keyDerivation(der));
                    }
                }
                if(inp.has("taproot_bip32_derivations")) {
                    for(JsonElement derElem : inp.getAsJsonArray("taproot_bip32_derivations")) {
                        JsonObject der = derElem.getAsJsonObject();
                        psbtIn.getTapDerivedPublicKeys().put(publicKey(der.get("pubkey_hex").getAsString()),
                                Map.of(keyDerivation(der), Collections.emptyList()));
                    }
                }
            }
        }

        int outIdx = 0;
        if(recipients != null) {
            for(JsonElement elem : recipients) {
                JsonObject rec = elem.getAsJsonObject();
                PSBTOutput psbtOut = psbt.getPsbtOutputs().get(outIdx++);

                if(rec.has("script_pubkey_hex")) {
                    psbtOut.setScript(new Script(Utils.hexToBytes(rec.get("script_pubkey_hex").getAsString())));
                } else {
                    ECKey scanKey = publicKey(rec.get("scan_pubkey_hex").getAsString());
                    ECKey spendKey = publicKey(rec.get("spend_pubkey_hex").getAsString());
                    psbtOut.setSilentPaymentAddress(new SilentPaymentAddress(scanKey, spendKey));
                    psbtOut.setScript(null);
                }
            }
        }

        if(plainOutputs != null) {
            for(JsonElement elem : plainOutputs) {
                JsonObject out = elem.getAsJsonObject();
                PSBTOutput psbtOut = psbt.getPsbtOutputs().get(outIdx++);
                byte[] spk = Utils.hexToBytes(out.get("script_pubkey_hex").getAsString());
                psbtOut.setScript(new Script(spk));
            }
        }

        Files.write(Paths.get(outPath), psbt.serialize());
    }

    private static void judge(String inPath) throws Exception {
        byte[] psbtBytes = Files.readAllBytes(Paths.get(inPath));
        JsonObject result = new JsonObject();
        try {
            PSBT psbt = new PSBT(psbtBytes);
            if(psbt.isFinalized()) {
                // extractTransaction() invokes Drongo's validateSilentPayments(finalTransaction)
                // when the PSBT has silent payment outputs.
                psbt.extractTransaction();
                result.addProperty("verdict", "accept");
                result.addProperty("reason", "drongo: parsed and validateSilentPayments passed on finalized PSBT");
            } else {
                // Drongo validates an unfinalized PSBT's silent payment fields only against the
                // input keys of a wallet (Wallet.verifySilentPaymentScripts), so parsing is all
                // it judges here.
                result.addProperty("verdict", "n/a");
                result.addProperty("reason", "drongo: PSBT parsed; unfinalized silent payment fields need a wallet to validate");
            }
        } catch(PSBTParseException | IllegalArgumentException | IllegalStateException e) {
            result.addProperty("verdict", "reject");
            String msg = e.getMessage() != null ? e.getMessage() : e.getClass().getSimpleName();
            result.addProperty("reason", "drongo: " + msg);
        }
        System.out.println(GSON.toJson(result));
    }

    private static void extractTx(String configPath, String inPath, String outPath) throws Exception {
        byte[] psbtBytes = Files.readAllBytes(Paths.get(inPath));
        PSBT psbt = new PSBT(psbtBytes);

        Transaction tx = psbt.extractTransaction();
        Files.write(Paths.get(outPath), tx.bitcoinSerialize());
    }
}
