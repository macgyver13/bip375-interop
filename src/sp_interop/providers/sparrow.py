"""Sparrow provider: Sparrow/Drongo coordinator for create and resolve.

Runs ``sparrow-coordinator`` (this repo's Gradle jar, built with ``./gradlew jar`` in
``sparrow-coordinator/``) through java, via ``SparrowCoordinatorAdapter``. The registry
reports the provider as not installed until that jar exists.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from bip375_interop.adapters.sparrow import SparrowCoordinatorAdapter, SparrowCoordinatorError

from ..contract import ProviderRejected, serve
from . import checked_psbt, checkout_dir, encode_psbt, hello, implementation

OPERATIONS = ("hello", "sp-create", "sp-resolve")
SCRIPT_TYPES = ("p2wpkh", "p2tr-keypath")
FEATURES = ("per-input-share", "co-owner", "multi-recipient")


def create(adapter: SparrowCoordinatorAdapter, payload: dict) -> dict:
    manifest = payload.get("manifest")
    if not isinstance(manifest, dict):
        raise ProviderRejected("invalid-request", "sp-create needs a manifest object")
    with tempfile.TemporaryDirectory() as tmp:
        manifest_path, out = Path(tmp, "manifest.json"), Path(tmp, "created.psbt")
        manifest_path.write_text(json.dumps(manifest))
        try:
            adapter.create(manifest_path, out)
        except SparrowCoordinatorError as exc:
            raise ProviderRejected("create-refused", str(exc)) from None
        return {"psbt": encode_psbt(out.read_bytes())}


def resolve(adapter: SparrowCoordinatorAdapter, payload: dict) -> dict:
    raw = checked_psbt(payload)
    with tempfile.TemporaryDirectory() as tmp:
        # sparrow-coordinator resolve reads no config; the argument keeps the adapter's shape.
        config, source, out = Path(tmp, "config.json"), Path(tmp, "in.psbt"), Path(tmp, "out.psbt")
        config.write_text("{}")
        source.write_bytes(raw)
        try:
            adapter.resolve(config, source, out)
        except SparrowCoordinatorError as exc:
            raise ProviderRejected("resolve-refused", str(exc)) from None
        return {"psbt": encode_psbt(out.read_bytes())}


def main() -> None:
    checkout = checkout_dir()
    if checkout is None:
        raise SystemExit("SP_INTEROP_CHECKOUT must name the sparrow checkout")
    adapter = SparrowCoordinatorAdapter(checkout)
    serve({
        "hello": lambda payload: hello(OPERATIONS, SCRIPT_TYPES, FEATURES),
        "sp-create": lambda payload: create(adapter, payload),
        "sp-resolve": lambda payload: resolve(adapter, payload),
    }, implementation("sparrow", checkout, artifact=adapter.jar))


if __name__ == "__main__":
    main()
