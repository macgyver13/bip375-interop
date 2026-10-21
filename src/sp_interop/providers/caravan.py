"""Caravan provider: PsbtV2 coordinator for create and resolve, and a judge.

Coordination runs ``caravan_coordinator.cjs`` and judging runs ``caravan_validate.cjs``,
both through node. ``PsbtV2`` runs Caravan's BIP-375 validation: field shapes, DLEQ
proofs and output script derivation. The checkout comes from CARAVAN_CHECKOUT, set by
the manifest, and needs its caravan-psbt dist built.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import subprocess
import tempfile
from pathlib import Path

import bip375_interop
from bip375_interop.adapters.caravan import CaravanCoordinatorAdapter, CaravanCoordinatorError

from sp_interop.contract import ProviderRejected, serve
from sp_interop.providers import checked_psbt, encode_psbt, hello
from sp_interop.providers._judge import implementation, judge

CHECKOUT_ENV = "CARAVAN_CHECKOUT"
DIST = Path("packages/caravan-psbt/dist/index.js")
VALIDATOR = Path(bip375_interop.__file__).resolve().parent / "caravan_validate.cjs"
OPERATIONS = ("hello", "sp-create", "sp-resolve", "judge")
SCRIPT_TYPES = ("p2wpkh", "p2tr-keypath")
FEATURES = ()


def _judge_psbt_with(checkout: Path):
    def judge_psbt(text: str) -> tuple[bool, str]:
        try:
            raw = base64.b64decode(text, validate=True)
        except binascii.Error:
            return False, "caravan: PSBT is not base64"
        with tempfile.TemporaryDirectory() as scratch:
            snapshot = Path(scratch) / "snapshot.psbt"
            snapshot.write_bytes(raw)
            done = subprocess.run(
                ["node", str(VALIDATOR), str(checkout / DIST), str(snapshot)],
                capture_output=True, text=True, check=False,
            )
        if done.returncode != 0:
            raise RuntimeError(f"caravan validator crashed: {done.stderr.strip()}")
        result = json.loads(done.stdout.splitlines()[0])
        if result["ok"]:
            return True, "caravan: PsbtV2 accepted the PSBT"
        return False, f"caravan: {result['error']}"

    return judge_psbt


def create(adapter: CaravanCoordinatorAdapter, payload: dict) -> dict:
    manifest = payload.get("manifest")
    if not isinstance(manifest, dict):
        raise ProviderRejected("invalid-request", "sp-create needs a manifest object")
    with tempfile.TemporaryDirectory() as tmp:
        manifest_path, out = Path(tmp, "manifest.json"), Path(tmp, "created.psbt")
        manifest_path.write_text(json.dumps(manifest))
        try:
            adapter.create(manifest_path, out)
        except CaravanCoordinatorError as exc:
            raise ProviderRejected("create-refused", str(exc)) from None
        return {"psbt": encode_psbt(out.read_bytes())}


def resolve(adapter: CaravanCoordinatorAdapter, payload: dict) -> dict:
    raw = checked_psbt(payload)
    with tempfile.TemporaryDirectory() as tmp:
        # caravan_coordinator.cjs resolve reads no config; the argument keeps the adapter's shape.
        config, source, out = Path(tmp, "config.json"), Path(tmp, "in.psbt"), Path(tmp, "out.psbt")
        config.write_text("{}")
        source.write_bytes(raw)
        try:
            adapter.resolve(config, source, out)
        except CaravanCoordinatorError as exc:
            raise ProviderRejected("resolve-refused", str(exc)) from None
        return {"psbt": encode_psbt(out.read_bytes())}


if __name__ == "__main__":
    checkout = Path(os.environ[CHECKOUT_ENV])
    version = json.loads((checkout / DIST.parent.parent / "package.json").read_text())["version"]
    adapter = CaravanCoordinatorAdapter(checkout)
    judge_psbt = _judge_psbt_with(checkout)
    serve(
        {
            "hello": lambda _payload: hello(OPERATIONS, SCRIPT_TYPES, FEATURES),
            "sp-create": lambda payload: create(adapter, payload),
            "sp-resolve": lambda payload: resolve(adapter, payload),
            "judge": lambda payload: judge(payload, judge_psbt),
        },
        implementation("caravan-psbt", version, Path(__file__), checkout),
    )
