"""spdk provider: spdk-coordinator for create and resolve, spdk-cli for the rest.

Both binaries are this harness's wrappers around the spdk / rust-psbt checkout
(see ``sp_interop.adapters.spdk``), built under the shared Rust target dir.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from pathlib import Path

from ..contract import ProviderRejected, serve
from ..manifest import rust_target
from . import checked_psbt, checkout_dir, decode_psbt, encode_psbt, fully_signed, git, hello, implementation, verdict

OPERATIONS = ("hello", "reset", "sp-create", "sp-resolve", "finalize", "extract", "judge", "scan")
SCRIPT_TYPES = ("p2wpkh", "p2tr-keypath")
FEATURES = ("global-share", "per-input-share", "co-owner", "sighash-default",
            "label-recipient", "multi-recipient")
# spdk-coordinator needs a coordinator wallet to instantiate its SpClient; resolution
# never uses its keys, so any valid pair serves (prepare_manifest uses the same scan key).
_COORDINATOR_KEYS = {
    "network": "regtest", "scan_sk_hex": "11" * 32,
    "spend_pubkey_hex": "0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798",
}


def _binary(name: str) -> Path:
    return rust_target() / "release" / name


def _run(argv: list[str], stdin: str | None = None) -> subprocess.CompletedProcess:
    if not Path(argv[0]).is_file():
        raise RuntimeError(f"{argv[0]} is not built")
    return subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=120)


def create(payload: dict) -> dict:
    manifest = payload.get("manifest")
    if not isinstance(manifest, dict):
        raise ProviderRejected("invalid-request", "sp-create needs a manifest object")
    with tempfile.TemporaryDirectory() as tmp:
        manifest_path, out = Path(tmp, "manifest.json"), Path(tmp, "created.psbt")
        manifest_path.write_text(json.dumps({**_COORDINATOR_KEYS, **manifest}))
        result = _run([str(_binary("spdk-coordinator")), "create", str(manifest_path), str(out)])
        if result.returncode != 0:
            raise ProviderRejected("create-refused", result.stderr.strip())
        return {"psbt": encode_psbt(out.read_bytes())}


def resolve(payload: dict) -> dict:
    raw = checked_psbt(payload)
    with tempfile.TemporaryDirectory() as tmp:
        config, source, out = Path(tmp, "config.json"), Path(tmp, "in.psbt"), Path(tmp, "out.psbt")
        config.write_text(json.dumps(_COORDINATOR_KEYS))
        source.write_bytes(raw)
        result = _run([str(_binary("spdk-coordinator")), "resolve", str(config), str(source), str(out)])
        if result.returncode != 0:
            raise ProviderRejected("resolve-refused", result.stderr.strip())
        return {"psbt": encode_psbt(out.read_bytes())}


def _finalize_extract(raw: bytes) -> tuple[bytes, bytes]:
    """spdk-cli's Finalizer and Extractor: the finalized PSBT and the raw transaction."""

    with tempfile.TemporaryDirectory() as tmp:
        source, finalized, tx = Path(tmp, "in.psbt"), Path(tmp, "final.psbt"), Path(tmp, "final.tx")
        source.write_bytes(raw)
        result = _run([str(_binary("spdk-cli")), "--finalized-psbt", str(finalized),
                       "--raw-tx", str(tx), str(source)])
        if result.returncode != 0:
            raise RuntimeError(f"spdk-cli crashed: {result.stderr.strip()}")
        verdict_line = json.loads(result.stdout.strip().splitlines()[-1])
        if not verdict_line.get("ok"):
            raise ProviderRejected("finalize-refused", str(verdict_line.get("error")))
        return finalized.read_bytes(), tx.read_bytes()


def finalize(payload: dict) -> dict:
    # TODO: spdk-coordinator finalize writes only the raw transaction, so the
    # finalized PSBT comes from spdk-cli's Finalizer (the same rust-psbt code).
    return {"psbt": encode_psbt(_finalize_extract(decode_psbt(payload))[0])}


def extract(payload: dict) -> dict:
    return {"tx": _finalize_extract(decode_psbt(payload))[1].hex()}


def judge(payload: dict) -> dict:
    if not payload.get("psbt"):
        return verdict("n/a", "spdk judges PSBTs, not bare transactions")
    try:
        raw = decode_psbt(payload)
        signed = payload.get("stage") == "final" or fully_signed(raw)
    except Exception as exc:  # noqa: BLE001 - an unparseable PSBT is a verdict
        return verdict("reject", f"parse: {exc}")
    if not signed:
        # rust-psbt's Finalizer needs every signature, so earlier stages always fail.
        return verdict("n/a", "spdk validates fully signed PSBTs only")
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp, "judge.psbt")
        source.write_bytes(raw)
        result = _run([str(_binary("spdk-cli")), str(source)])
    if result.returncode != 0:
        raise RuntimeError(f"spdk-cli crashed: {result.stderr.strip()}")
    line = json.loads(result.stdout.strip().splitlines()[-1])
    if line.get("ok"):
        return verdict("accept", "finalized and extracted by rust-psbt")
    return verdict("reject", str(line.get("error")))


def scan(payload: dict) -> dict:
    request = {"tx": payload["tx"], "prevouts": payload["prevouts"],
               "recipients": [{**item, "labels": item.get("labels") or []}
                              for item in payload["recipients"]]}
    result = _run([str(_binary("spdk-cli")), "scan"], stdin=json.dumps(request))
    if result.returncode != 0:
        raise RuntimeError(f"spdk-cli scan failed (exit {result.returncode}): {result.stderr.strip()}")
    output = json.loads(result.stdout)
    if "found" not in output:
        # An spdk-cli without the scan subcommand validates a file named "scan".
        raise RuntimeError("spdk-cli has no scan subcommand; rebuild spdk-cli")
    return {"found": output["found"]}



_REPO = Path(__file__).resolve().parents[3]


def built_revisions(cargo_lock: Path = _REPO / "spdk-cli" / "Cargo.lock") -> dict[str, str]:
    """The spdk and rust-psbt revisions spdk-cli last resolved, from its Cargo.lock.

    A git dependency records its commit; one patched to a local checkout (a
    development build) records no source, and is reported as "local".
    """

    if not cargo_lock.is_file():
        return {}
    revisions = {}
    for block in cargo_lock.read_text().split("[[package]]"):
        name = re.search(r'^name = "([^"]+)"', block, re.M)
        if not name or name.group(1) not in ("psbt", "psbt-v2"):
            continue
        label = "spdk" if name.group(1) == "psbt" else "rust-psbt"
        source = re.search(r'^source = "[^"]*#([0-9a-f]+)"', block, re.M)
        revisions[label] = source.group(1) if source else "local"
    return revisions


def compiled_revisions(
    binary: Path | None = None,
    cargo_lock: Path = _REPO / "spdk-cli" / "Cargo.lock",
) -> tuple[dict[str, str], str]:
    """Return ``(revisions, origin)`` for spdk-cli.

    Prefers the build stamp recorded beside the binary (``origin == "stamp"``) so local
    patch builds report the exact compiled commit SHAs rather than ``"local"`` or stale
    Cargo.lock pins. Falls back to ``Cargo.lock`` (``origin == "cargo_lock"``) when the
    binary was built outside the harness.
    """

    from sp_interop.core.stamp import read_revisions

    target = binary if binary is not None else _binary("spdk-cli")
    stamped = read_revisions(target)
    if stamped:
        return stamped, "stamp"
    return built_revisions(cargo_lock), "cargo_lock"


def pinned_implementation(checkout: Path | None = None) -> dict:
    revisions, _origin = compiled_revisions(_binary("spdk-cli"))
    block = implementation("spdk", None, artifact=_binary("spdk-cli"))
    names = []
    for name in ("rust-psbt", "spdk"):
        rev = revisions.get(name)
        if not rev:
            continue
        if rev == "local" and name == "spdk" and checkout is not None:
            # A manual local development build without a recorded commit: name the checkout's own state.
            rev = "local:" + (git(checkout, "describe", "--tags", "--always", "--dirty") or "unknown")
        names.append(f"{name}@{rev if rev.startswith('local') else rev[:8]}")
    block["version"] = " ".join(names)
    spdk = revisions.get("spdk")
    block["sourceRevision"] = (git(checkout, "rev-parse", "HEAD") if spdk == "local" and checkout is not None
                               else spdk)
    return block

def main() -> None:
    checkout = checkout_dir()
    handlers = {
        "hello": lambda payload: hello(OPERATIONS, SCRIPT_TYPES, FEATURES),
        "reset": lambda payload: {},
        "sp-create": create,
        "sp-resolve": resolve,
        "finalize": finalize,
        "extract": extract,
        "judge": judge,
        "scan": scan,
    }
    serve(handlers, pinned_implementation(checkout))


if __name__ == "__main__":
    main()
