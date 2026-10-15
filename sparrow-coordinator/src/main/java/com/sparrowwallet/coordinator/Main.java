package com.sparrowwallet.coordinator;

import com.google.gson.Gson;
import com.google.gson.JsonArray;
import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import com.sparrowwallet.drongo.KeyDerivation;
import com.sparrowwallet.drongo.policy.PolicyType;
import com.sparrowwallet.drongo.Utils;
import com.sparrowwallet.drongo.address.Address;
import com.sparrowwallet.drongo.crypto.ECKey;
import com.sparrowwallet.drongo.protocol.*;
import com.sparrowwallet.drongo.psbt.PSBT;
import com.sparrowwallet.drongo.psbt.PSBTInput;
import com.sparrowwallet.drongo.psbt.PSBTOutput;
import com.sparrowwallet.drongo.silentpayments.SilentPayment;
import com.sparrowwallet.drongo.silentpayments.SilentPaymentAddress;
import com.sparrowwallet.drongo.silentpayments.SilentPaymentUtils;

import java.io.FileReader;
import java.math.BigInteger;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.util.*;
import java.util.stream.Collectors;

public class Main {
    private static final String BIP_0352_SHARED_SECRET_TAG = "BIP0352/SharedSecret";

    public static void main(String[] args) {
        if(args.length < 1) {
            System.err.println("Usage: sparrow-coordinator <create|resolve|finalize> [args...]");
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
                case "resolve":
                    if(args.length < 4) {
                        System.err.println("Usage: sparrow-coordinator resolve <config.json> <in.psbt> <out.psbt>");
                        System.exit(1);
                    }
                    resolve(args[1], args[2], args[3]);
                    break;
                case "finalize":
                    if(args.length < 4) {
                        System.err.println("Usage: sparrow-coordinator finalize <config.json> <in.psbt> <out.tx>");
                        System.exit(1);
                    }
                    finalizeTx(args[1], args[2], args[3]);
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
        JsonObject manifest = new Gson().fromJson(new FileReader(manifestPath), JsonObject.class);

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

        try {
            java.lang.reflect.Field modField = PSBT.class.getDeclaredField("modifiable");
            modField.setAccessible(true);
            modField.set(psbt, (byte)0x03);
        } catch(Exception e) {
            throw new RuntimeException("Could not set modifiable field", e);
        }

        Files.write(Paths.get(outPath), psbt.serialize());
    }

    private static void resolve(String configPath, String inPath, String outPath) throws Exception {
        byte[] psbtBytes = Files.readAllBytes(Paths.get(inPath));
        PSBT psbt = new PSBT(psbtBytes);

        boolean hasSpOutputs = psbt.getPsbtOutputs().stream().anyMatch(o -> o.getSilentPaymentAddress() != null);
        if(!hasSpOutputs) {
            Files.write(Paths.get(outPath), psbt.serialize());
            return;
        }

        // Enforce hardware share precondition
        boolean hasGlobalShare = !psbt.getSilentPaymentsEcdhShares().isEmpty();
        boolean hasInputShares = psbt.getPsbtInputs().stream().anyMatch(in -> !in.getSilentPaymentsEcdhShares().isEmpty());
        if(!hasGlobalShare && !hasInputShares) {
            System.err.println("precondition failed: missing external hardware ECDH shares on PSBT");
            System.exit(1);
        }

        // Map inputs to eligible public keys using ScriptType semantics and parity normalization
        Map<TransactionInput, ECKey> inputPublicKeys = new LinkedHashMap<>();
        Transaction transaction = psbt.getTransaction();

        Set<HashIndex> outpoints = psbt.getPsbtInputs().stream()
                .map(in -> new HashIndex(in.getPrevTxid(), in.getPrevIndex()))
                .collect(Collectors.toCollection(LinkedHashSet::new));

        List<ECKey> eligiblePubKeys = new ArrayList<>();
        for(int i = 0; i < psbt.getPsbtInputs().size(); i++) {
            PSBTInput in = psbt.getPsbtInputs().get(i);
            TransactionInput txIn = transaction.getInputs().get(i);
            ECKey pk = null;

            if(in.getWitnessUtxo() != null) {
                Script s = in.getWitnessUtxo().getScript();
                if(ScriptType.P2WPKH.isScriptType(s)) {
                    if(!in.getDerivedPublicKeys().isEmpty()) {
                        ECKey rawKey = in.getDerivedPublicKeys().keySet().iterator().next();
                        pk = ScriptType.P2WPKH.getOutputKey(PolicyType.SINGLE_HD, rawKey);
                    }
                } else if(ScriptType.P2TR.isScriptType(s)) {
                    if(in.getSilentPaymentsTweak() != null && !in.getSilentPaymentsSpendDerivations().isEmpty()) {
                        ECKey spendPubKey = in.getSilentPaymentsSpendDerivations().keySet().iterator().next();
                        ECKey tweakKey = ECKey.fromPrivate(in.getSilentPaymentsTweak());
                        pk = spendPubKey.add(tweakKey, true);
                    } else if(in.getTapInternalKey() != null) {
                        pk = in.getTapInternalKey().getTweakedOutputKey();
                    } else if(!in.getDerivedPublicKeys().isEmpty()) {
                        ECKey internalKey = in.getDerivedPublicKeys().keySet().iterator().next();
                        pk = internalKey.getTweakedOutputKey();
                    } else {
                        byte[] prog = s.getProgram();
                        byte[] xonly = Arrays.copyOfRange(prog, 2, 34);
                        pk = ECKey.fromPublicOnly(Utils.concat(new byte[]{0x02}, xonly));
                    }
                    if(pk != null && pk.hasOddYCoord()) {
                        pk = pk.negate();
                    }
                }
            }

            if(pk != null) {
                eligiblePubKeys.add(pk);
                inputPublicKeys.put(txIn, pk);
            }
        }

        ECKey summedPublicKey = SilentPaymentUtils.getSummedPublicKey(eligiblePubKeys);
        if(summedPublicKey == null) {
            throw new IllegalStateException("Cannot resolve silent payment outputs: unable to determine summed public key from inputs");
        }

        BigInteger inputHash = SilentPaymentUtils.getInputHash(outpoints, summedPublicKey);

        // Group outputs into SilentPayment objects and sort per BIP-352 using SilentPaymentUtils
        List<SilentPayment> silentPaymentsList = new ArrayList<>();
        for(PSBTOutput out : psbt.getPsbtOutputs()) {
            if(out.getSilentPaymentAddress() != null) {
                silentPaymentsList.add(new SilentPayment(out.getSilentPaymentAddress(), "", out.getAmount(), false));
            }
        }

        Map<ECKey, List<SilentPayment>> scanKeyGroups = SilentPaymentUtils.getScanKeyGroups(silentPaymentsList);

        for(Map.Entry<ECKey, List<SilentPayment>> entry : scanKeyGroups.entrySet()) {
            ECKey scanKey = entry.getKey();
            List<SilentPayment> spGroup = entry.getValue();

            ECKey ecdhShare = null;
            if(psbt.getSilentPaymentsEcdhShares().containsKey(scanKey)) {
                ecdhShare = psbt.getSilentPaymentsEcdhShares().get(scanKey);
            } else {
                List<ECKey> inShares = psbt.getPsbtInputs().stream()
                        .filter(in -> in.getSilentPaymentsEcdhShares().containsKey(scanKey))
                        .map(in -> in.getSilentPaymentsEcdhShares().get(scanKey))
                        .collect(Collectors.toList());
                ecdhShare = SilentPaymentUtils.getSummedPublicKey(inShares);
            }

            if(ecdhShare == null) {
                throw new IllegalStateException("precondition failed: missing ECDH share for scan key: " + scanKey);
            }

            ECKey sharedSecret = ecdhShare.multiply(inputHash, true);

            int k = 0;
            for(SilentPayment sp : spGroup) {
                ByteBuffer bb = ByteBuffer.allocate(4).order(ByteOrder.BIG_ENDIAN).putInt(k);
                BigInteger tk = new BigInteger(1, Utils.taggedHash(BIP_0352_SHARED_SECRET_TAG, Utils.concat(sharedSecret.getPubKey(true), bb.array())));
                if(tk.equals(BigInteger.ZERO) || tk.compareTo(ECKey.CURVE.getN()) >= 0) {
                    throw new IllegalStateException("The tk value is invalid for the eligible silent payments inputs");
                }
                ECKey spendKey = sp.getSilentPaymentAddress().getSpendKey();
                ECKey pkm = spendKey.add(ECKey.fromPublicOnly(ECKey.publicPointFromPrivate(tk).getEncoded(true)), true);
                Address p2trAddress = ScriptType.P2TR.getAddress(pkm.getPubKeyXCoord());
                sp.setAddress(p2trAddress);
                k++;
            }
        }

        // Apply computed scripts to the PSBT outputs
        int spIdx = 0;
        for(PSBTOutput out : psbt.getPsbtOutputs()) {
            if(out.getSilentPaymentAddress() != null) {
                SilentPayment sp = silentPaymentsList.get(spIdx++);
                Script expectedScript = sp.getAddress().getOutputScript();
                if(out.getScript() != null && !Arrays.equals(out.getScript().getProgram(), expectedScript.getProgram())) {
                    throw new IllegalStateException("Resolved SP output does not match hardware ECDH shares");
                }
                out.setScript(expectedScript);
            }
        }

        // Validate cryptographically with Drongo's validateSilentPayments (verifies DLEQ proofs and scripts)
        psbt.validateSilentPayments(inputPublicKeys);

        // Clear modifiable flags upon resolution
        try {
            java.lang.reflect.Field modField = PSBT.class.getDeclaredField("modifiable");
            modField.setAccessible(true);
            modField.set(psbt, (byte)0x00);
        } catch(Exception e) {
            throw new RuntimeException("Could not clear modifiable field", e);
        }

        Files.write(Paths.get(outPath), psbt.serialize());
    }

    private static void finalizeTx(String configPath, String inPath, String outPath) throws Exception {
        byte[] psbtBytes = Files.readAllBytes(Paths.get(inPath));
        PSBT psbt = new PSBT(psbtBytes);

        Transaction tx = psbt.extractTransaction();
        Files.write(Paths.get(outPath), tx.bitcoinSerialize());
    }
}
