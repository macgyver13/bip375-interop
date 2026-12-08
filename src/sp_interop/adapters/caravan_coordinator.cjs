#!/usr/bin/env node
/**
 * Caravan BIP-375 Coordinator script.
 *
 * Implements create and resolve commands using @caravan/psbt's PsbtV2.
 *
 * Usage:
 *   node caravan_coordinator.cjs <dist/index.js> create <manifest.json> <out.psbt>
 *   node caravan_coordinator.cjs <dist/index.js> resolve <config.json> <in.psbt> <out.psbt>
 */

const fs = require("fs");
const path = require("path");

const [distPath, command, ...args] = process.argv.slice(2);

if (!distPath || !command) {
  console.error("Usage: node caravan_coordinator.cjs <dist/index.js> <create|resolve> [args...]");
  process.exit(1);
}

const { PsbtV2 } = require(path.resolve(distPath));

function derivationPathString(pathValue = []) {
  if (typeof pathValue === "string") return pathValue;
  return "m" + pathValue.map((index) => {
    if (!Number.isInteger(index) || index < 0 || index > 0xffffffff) {
      throw new Error("Derivation path index must be a uint32.");
    }
    return index >= 0x80000000 ? `/${index - 0x80000000}'` : `/${index}`;
  }).join("");
}

function xonlyPublicKey(hex) {
  const key = Buffer.from(hex, "hex");
  if (key.length === 32) return key;
  if (key.length === 33 && (key[0] === 2 || key[0] === 3)) return key.subarray(1);
  throw new Error("Taproot public key must be x-only or compressed.");
}

function addInputKeyMetadata(psbt, inputIndex, inp) {
  // The pinned builder rejects root paths and has no BIP-371 setters.
  // Keep map access here and reparse through PsbtV2 before exporting.
  const map = psbt.inputMaps[inputIndex];
  for (const derivation of inp.bip32_derivations || []) {
    if (derivationPathString(derivation.path) === "m") {
      map.set("06" + derivation.pubkey_hex, Buffer.from(derivation.master_fingerprint_hex, "hex"));
    }
  }
  if (inp.taproot_internal_key_hex) {
    map.set("17", xonlyPublicKey(inp.taproot_internal_key_hex));
  }
  for (const derivation of inp.taproot_bip32_derivations || []) {
    const nodes = derivation.path || [];
    const origin = Buffer.alloc(1 + 4 + nodes.length * 4);
    Buffer.from(derivation.master_fingerprint_hex, "hex").copy(origin, 1);
    nodes.forEach((index, position) => origin.writeUInt32LE(index, 5 + position * 4));
    map.set("16" + xonlyPublicKey(derivation.pubkey_hex).toString("hex"), origin);
  }
}

function runCreate(manifestPath, outPath) {
  const manifest = JSON.parse(fs.readFileSync(manifestPath, "utf8"));

  const psbt = new PsbtV2();

  for (const inp of manifest.inputs || []) {
    const previousTxId = Buffer.from(inp.txid, "hex").reverse();
    const outputIndex = parseInt(inp.vout, 10);
    const amount = parseInt(inp.amount_sat, 10);
    const script = Buffer.from(inp.script_pubkey_hex, "hex");
    const sequence = inp.sequence !== undefined ? inp.sequence : 0xffffffff;

    const bip32Derivation = (inp.bip32_derivations || []).map((d) => {
      const pubkey = Buffer.from(d.pubkey_hex, "hex");
      const masterFingerprint = Buffer.from(
        d.master_fingerprint_hex || "00000000",
        "hex"
      );
      const pathStr = derivationPathString(d.path);
      return {
        pubkey,
        masterFingerprint,
        path: pathStr,
      };
    });

    const inputObj = {
      previousTxId,
      outputIndex,
      sequence,
      witnessUtxo: {
        amount,
        script,
      },
      bip32Derivation: bip32Derivation.filter((derivation) => derivation.path !== "m"),
      sighashType: inp.sighash_type !== undefined ? inp.sighash_type : 1, // SIGHASH_ALL
    };

    psbt.addInput(inputObj);
    const inputIndex = psbt.PSBT_GLOBAL_INPUT_COUNT - 1;
    psbt.setInputSequence(inputIndex, sequence);
    addInputKeyMetadata(psbt, inputIndex, inp);
  }

  for (const rec of manifest.recipients || []) {
    const amount = parseInt(rec.amount_sat, 10);
    if (rec.script_pubkey_hex !== undefined) {
      psbt.addOutput({ amount, script: Buffer.from(rec.script_pubkey_hex, "hex") });
    } else {
      psbt.addOutput({
        amount,
        silentPayment: {
          bscan: Buffer.from(rec.scan_pubkey_hex, "hex"),
          bspend: Buffer.from(rec.spend_pubkey_hex, "hex"),
        },
      });
    }
  }

  // Also support any plain outputs if declared
  for (const plainOut of manifest.plain_outputs || []) {
    const amount = parseInt(plainOut.amount_sat, 10);
    const script = Buffer.from(plainOut.script_pubkey_hex, "hex");
    psbt.addOutput({
      amount,
      script,
    });
  }

  const validated = new PsbtV2(Buffer.from(psbt.serialize(), "base64"));
  fs.writeFileSync(outPath, Buffer.from(validated.serialize(), "base64"));
}

function runResolve(configPath, inPath, outPath) {
  const psbtBytes = fs.readFileSync(inPath);
  const psbt = new PsbtV2(psbtBytes);

  if (!psbt.hasCompleteECDHCoverage()) {
    throw new Error(
      "Cannot resolve SP outputs: incomplete ECDH coverage (hardware shares missing)."
    );
  }

  psbt.computeSilentPaymentOutputScripts();

  fs.writeFileSync(outPath, Buffer.from(psbt.serialize(), "base64"));
}

try {
  if (command === "create") {
    const [manifestPath, outPath] = args;
    if (!manifestPath || !outPath) {
      throw new Error("Missing arguments for create: <manifest.json> <out.psbt>");
    }
    runCreate(manifestPath, outPath);
  } else if (command === "resolve") {
    const [configPath, inPath, outPath] = args;
    if (!configPath || !inPath || !outPath) {
      throw new Error("Missing arguments for resolve: <config.json> <in.psbt> <out.psbt>");
    }
    runResolve(configPath, inPath, outPath);
  } else {
    throw new Error(`Unknown command: ${command}`);
  }
} catch (err) {
  console.error(err && err.message ? err.message : String(err));
  process.exit(1);
}
