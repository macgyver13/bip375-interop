"""Finalize and extract PSBT snapshots with btclib-wallet.

Runs in btclib-wallet's own venv (see adapters/btclib.py), not the harness's,
so it imports nothing from this package. ``extract_tx`` verifies the scripts
and, for a PSBT with a silent payment output, runs BIP-375's Extractor
checks: share coverage, DLEQ proofs, input eligibility, and every output
script recomputed from the ECDH shares.

usage: python btclib_validate.py <psbt>...
       python btclib_validate.py --finalized-psbt OUT --raw-tx OUT IN.psbt
Prints one JSON line per file: {"file", "ok", "error"}.
"""

import argparse
import json
import sys
from pathlib import Path

from btclib_wallet.psbt.psbt import Psbt, extract_tx, finalize


def validate_one(
    path: str, *, finalized_path: str | None = None, tx_path: str | None = None
) -> str | None:
    stage = "read"
    try:
        raw = Path(path).read_bytes()
        stage = "parse"
        psbt = Psbt.parse(raw)
        stage = "finalize"
        finalized = finalize(psbt)
        stage = "extract_tx"
        tx = extract_tx(finalized)
        if finalized_path is not None and tx_path is not None:
            stage = "serialize"
            finalized_bytes = finalized.serialize()
            tx_bytes = tx.serialize(include_witness=True)
            stage = "write finalized PSBT"
            Path(finalized_path).write_bytes(finalized_bytes)
            stage = "write raw transaction"
            Path(tx_path).write_bytes(tx_bytes)
    except Exception as exc:  # any rejection is a verdict, not a crash
        return f"{stage}: {exc}"
    return None


def main() -> None:
    # Exit 0 regardless of per-file outcome, as spdk-cli and caravan_validate.cjs do.
    args = sys.argv[1:]
    if args and args[0] in ("--finalized-psbt", "--raw-tx"):
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--finalized-psbt", required=True)
        parser.add_argument("--raw-tx", required=True)
        parser.add_argument("psbt")
        extraction = parser.parse_args(args)
        error = validate_one(
            extraction.psbt, finalized_path=extraction.finalized_psbt, tx_path=extraction.raw_tx
        )
        print(json.dumps({"file": extraction.psbt, "ok": error is None, "error": error}))
        return
    for path in args:
        error = validate_one(path)
        print(json.dumps({"file": path, "ok": error is None, "error": error}))


if __name__ == "__main__":
    main()
