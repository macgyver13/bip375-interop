"""Scriptable provider for hop engine tests: plays every role on synthesized PSBTs.

Run with PYTHONPATH=<repo>/src. No real cryptography: shares, proofs and signatures
are placeholder bytes of the right length, and a silent payment output resolves to
a taproot script hashed from its SP info and position, which ``scan`` recomputes.

Environment:
  FAKE_NAME    implementation name reported in responses (default "fake")
  FAKE_OPS     comma list of operations ``hello`` lists (default: all of them)
  FAKE_FAULTS  comma list of operation:fault, faults:
                 crash          the handler raises (status crashed)
                 mutate-amount  output 0 pays one more satoshi
                 reject         a judge votes reject
                 miss           a receiver finds nothing
                 resolve-early  (sp-contribute) the contribution that gives every input its
                                share also resolves output scripts and signs its inputs
                 sign-early     (sp-contribute) the same contribution signs without resolving
"""

import base64
import hashlib
import os

from embit import bip32, bip39
from embit.transaction import Transaction

from sp_interop.core.psbt_maps import PsbtEntry, PsbtMap, PsbtV2, _encode_compact_size, parse_psbt
from sp_interop.contract import serve
from sp_interop.recipients import sp_info

OPERATIONS = ("hello", "reset", "sp-create", "sp-contribute", "sp-resolve", "sp-sign",
              "sp-spend", "finalize", "extract", "judge", "scan")
FAULTS = dict(item.split(":", 1) for item in os.environ.get("FAKE_FAULTS", "").split(",") if item)
STATE = {"fingerprint": None}


def u32(value):
    return value.to_bytes(4, "little")


def entry(key, value):
    return PsbtEntry(key, value)


def fake_script(info, vout):
    return b"\x51\x20" + hashlib.sha256(b"fake-sp" + info + u32(vout)).digest()


def decode(payload):
    return parse_psbt(base64.b64decode(payload["psbt"]))


def encode(psbt):
    return {"psbt": base64.b64encode(psbt.serialize()).decode()}


def faulted(operation):
    fault = FAULTS.get(operation)
    if fault == "crash":
        raise RuntimeError(f"fake {operation} crashed")
    return fault


def add(item, *entries):
    known = {e.key for e in item.entries}
    return PsbtMap(item.entries + tuple(e for e in entries if e.key not in known))


def owned(psbt):
    """Inputs whose key origin carries the loaded seed's fingerprint."""

    result = []
    for index, item in enumerate(psbt.inputs):
        for e in item.entries:
            fingerprint = (e.value[:4] if e.key_type == 0x06 else
                           e.value[1:5] if e.key_type == 0x16 else None)
            if fingerprint is not None and fingerprint == STATE["fingerprint"]:
                result.append(index)
                break
    return result


def scan_keys(psbt):
    keys = []
    for item in psbt.outputs:
        info = item.get(b"\x09")
        if info is not None and info[:33] not in keys:
            keys.append(info[:33])
    return keys


def shares(prefix_share, prefix_dleq, psbt):
    return [e for key in scan_keys(psbt)
            for e in (entry(prefix_share + key, b"\x02" + hashlib.sha256(key).digest()),
                      entry(prefix_dleq + key, hashlib.sha512(key).digest()))]


def finish(psbt, operation):
    if faulted(operation) == "mutate-amount":
        first = psbt.outputs[0]
        amount = int.from_bytes(first.get(b"\x03"), "little") + 1
        changed = PsbtMap(tuple(entry(e.key, amount.to_bytes(8, "little")) if e.key == b"\x03" else e
                                for e in first.entries))
        psbt = PsbtV2(psbt.globals, psbt.inputs, (changed, *psbt.outputs[1:]))
    return encode(psbt)


def create(payload):
    faulted("sp-create")
    manifest = payload["manifest"]
    inputs, outputs = [], []
    for item in manifest["inputs"]:
        script = bytes.fromhex(item["script_pubkey_hex"])
        entries = [entry(b"\x00", bytes.fromhex(item["prev_tx_hex"])),
                   entry(b"\x01", item["amount_sat"].to_bytes(8, "little")
                         + _encode_compact_size(len(script)) + script),
                   entry(b"\x03", u32(item["sighash_type"]))]
        for d in item.get("bip32_derivations", []):
            origin = bytes.fromhex(d["master_fingerprint_hex"]) + b"".join(u32(i) for i in d["path"])
            entries.append(entry(b"\x06" + bytes.fromhex(d["pubkey_hex"]), origin))
        for d in item.get("taproot_bip32_derivations", []):
            origin = bytes.fromhex(d["master_fingerprint_hex"]) + b"".join(u32(i) for i in d["path"])
            entries.append(entry(b"\x16" + bytes.fromhex(d["pubkey_hex"])[1:], b"\x00" + origin))
        if "taproot_internal_key_hex" in item:
            entries.append(entry(b"\x17", bytes.fromhex(item["taproot_internal_key_hex"])))
        entries += [entry(b"\x0e", bytes.fromhex(item["txid"])[::-1]),
                    entry(b"\x0f", u32(item["vout"])), entry(b"\x10", u32(item["sequence"]))]
        inputs.append(PsbtMap(tuple(entries)))
    for item in manifest["recipients"]:
        destination = (entry(b"\x04", bytes.fromhex(item["script_pubkey_hex"]))
                       if "script_pubkey_hex" in item else
                       entry(b"\x09", bytes.fromhex(item["scan_pubkey_hex"] + item["spend_pubkey_hex"])))
        outputs.append(PsbtMap((entry(b"\x03", item["amount_sat"].to_bytes(8, "little")), destination)))
    globals_map = PsbtMap((entry(b"\xfb", u32(2)), entry(b"\x02", u32(2)), entry(b"\x03", u32(0)),
                           entry(b"\x04", _encode_compact_size(len(inputs))),
                           entry(b"\x05", _encode_compact_size(len(outputs)))))
    return finish(PsbtV2(globals_map, tuple(inputs), tuple(outputs)), "sp-create")


def with_scripts(outputs):
    return tuple(add(item, entry(b"\x04", fake_script(item.get(b"\x09"), vout)))
                 if item.get(b"\x09") is not None else item
                 for vout, item in enumerate(outputs))


def contribute(payload):
    psbt = decode(payload)
    mine = owned(psbt)
    inputs = tuple(add(item, *shares(b"\x1d", b"\x1e", psbt)) if index in mine else item
                   for index, item in enumerate(psbt.inputs))
    psbt = PsbtV2(psbt.globals, inputs, psbt.outputs)
    # The last contributor is the one whose share completes every input.
    last = all(any(e.key_type == 0x1d for e in item.entries) for item in inputs)
    if last and FAULTS.get("sp-contribute") == "sign-early":
        psbt = sign_inputs(psbt)
    if last and FAULTS.get("sp-contribute") == "resolve-early":
        psbt = sign_inputs(PsbtV2(psbt.globals, psbt.inputs, with_scripts(psbt.outputs)))
    return finish(psbt, "sp-contribute")


def sign_inputs(psbt):
    mine = owned(psbt)
    inputs = []
    for index, item in enumerate(psbt.inputs):
        if index in mine:
            if item.get(b"\x01")[9:11] == b"\x00\x14":
                pubkey = next(e.key[1:] for e in item.entries if e.key_type == 0x06)
                item = add(item, entry(b"\x02" + pubkey, b"\x30" * 70 + b"\x01"))
            else:
                item = add(item, entry(b"\x13", b"\x40" * 64))
        inputs.append(item)
    return PsbtV2(psbt.globals, tuple(inputs), psbt.outputs)


def resolve(payload):
    psbt = decode(payload)
    mine = owned(psbt)
    globals_map, inputs = psbt.globals, psbt.inputs
    if mine and len(mine) == len(psbt.inputs):
        globals_map = add(globals_map, *shares(b"\x07", b"\x08", psbt))
    elif mine:
        inputs = tuple(add(item, *shares(b"\x1d", b"\x1e", psbt)) if index in mine else item
                       for index, item in enumerate(inputs))
    return finish(sign_inputs(PsbtV2(globals_map, inputs, with_scripts(psbt.outputs))), "sp-resolve")


def sign(payload):
    return finish(sign_inputs(decode(payload)), "sp-sign")


def witness(item):
    sig = next(e for e in item.entries if e.key_type in (0x02, 0x13))
    stack = [sig.value, sig.key[1:]] if sig.key_type == 0x02 else [sig.value]
    return _encode_compact_size(len(stack)) + b"".join(_encode_compact_size(len(x)) + x for x in stack)


def spend(payload):
    faulted("sp-spend")
    psbt = decode(payload)
    # A BIP-376 input carries its spend key's derivation (0x1f): signing it is all the spender does.
    inputs = tuple(add(item, entry(b"\x13", b"\x40" * 64))
                   if any(e.key_type == 0x1F for e in item.entries) else item
                   for item in psbt.inputs)
    return finish(PsbtV2(psbt.globals, inputs, psbt.outputs), "sp-spend")


def finalize(payload):
    psbt = decode(payload)
    inputs = tuple(add(item, entry(b"\x08", witness(item))) for item in psbt.inputs)
    return finish(PsbtV2(psbt.globals, inputs, psbt.outputs), "finalize")


def extract(payload):
    faulted("extract")
    psbt = decode(payload)
    tx = bytearray(psbt.globals.get(b"\x02") + b"\x00\x01")
    tx += _encode_compact_size(len(psbt.inputs))
    for item in psbt.inputs:
        tx += item.get(b"\x0e") + item.get(b"\x0f") + b"\x00" + item.get(b"\x10")
    tx += _encode_compact_size(len(psbt.outputs))
    for item in psbt.outputs:
        script = item.get(b"\x04")
        tx += item.get(b"\x03") + _encode_compact_size(len(script)) + script
    for item in psbt.inputs:
        tx += item.get(b"\x08")
    # PSBT_GLOBAL_FALLBACK_LOCKTIME is optional and omitted when zero, as embit's spend builder does.
    locktime = psbt.globals.get(b"\x03")
    tx += locktime if locktime is not None else b"\x00\x00\x00\x00"
    return {"tx": bytes(tx).hex()}


def judge(payload):
    if faulted("judge") == "reject":
        return {"verdict": "reject", "reason": f"fake rejects {payload['stage']}"}
    return {"verdict": "accept", "reason": ""}


def scan(payload):
    if faulted("scan") == "miss":
        return {"found": []}
    tx = Transaction.parse(bytes.fromhex(payload["tx"]))
    found = []
    for item in payload["recipients"]:
        for label in [None, *item["labels"]]:
            info = sp_info(item["id"], label)
            for vout, out in enumerate(tx.vout):
                if out.script_pubkey.data == fake_script(info, vout):
                    found.append({"recipient": item["id"], "vout": vout, "amount_sat": out.value,
                                  "label": label})
    return {"found": found}


def reset(payload):
    faulted("reset")
    root = bip32.HDKey.from_seed(bip39.mnemonic_to_seed(payload["mnemonic"]))
    STATE["fingerprint"] = root.my_fingerprint
    return {}


HANDLERS = {"reset": reset, "sp-create": create, "sp-contribute": contribute, "sp-resolve": resolve,
            "sp-sign": sign, "sp-spend": spend, "finalize": finalize, "extract": extract,
            "judge": judge, "scan": scan}
ENABLED = os.environ.get("FAKE_OPS", ",".join(OPERATIONS)).split(",")


def hello(payload):
    return {"capabilities": {"operations": ENABLED, "roles": [], "psbtVersions": [2],
                             "scriptTypes": ["p2wpkh", "p2tr-keypath"], "features": []}}


serve({"hello": hello, **{op: fn for op, fn in HANDLERS.items() if op in ENABLED}},
      {"name": os.environ.get("FAKE_NAME", "fake"), "version": "0", "sourceRevision": None,
       "artifactDigest": None})
