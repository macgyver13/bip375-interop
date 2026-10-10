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

function parseDerivationPath(pathStr) {
  if (!pathStr || pathStr === "m" || pathStr === "") return [];
  const parts = pathStr.replace(/^m\//, "").split("/");
  return parts.map((part) => {
    const hardened = part.endsWith("h") || part.endsWith("'");
    const num = parseInt(hardened ? part.slice(0, -1) : part, 10);
    return hardened ? num + 0x80000000 : num;
  });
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
      const pathStr = typeof d.path === "string" ? d.path : "m/0";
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
      bip32Derivation: bip32Derivation.length > 0 ? bip32Derivation : undefined,
      sighashType: inp.sighash_type !== undefined ? inp.sighash_type : 1, // SIGHASH_ALL
    };

    psbt.addInput(inputObj);
  }

  for (const rec of manifest.recipients || []) {
    const amount = parseInt(rec.amount_sat, 10);
    const bscan = Buffer.from(rec.scan_pubkey_hex, "hex");
    const bspend = Buffer.from(rec.spend_pubkey_hex, "hex");

    psbt.addOutput({
      amount,
      silentPayment: {
        bscan,
        bspend,
      },
    });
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

  fs.writeFileSync(outPath, Buffer.from(psbt.serialize(), "base64"));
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
