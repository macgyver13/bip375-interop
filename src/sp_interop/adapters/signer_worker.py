"""Persistent JSON-lines workers for software signer checkouts."""

from __future__ import annotations

import argparse
import base64
import importlib
import json
import sys
from dataclasses import dataclass
from typing import Any, Callable, Mapping, TextIO


PROTOCOL_VERSION = 1


class WorkerRequestError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class RuntimeCapabilities:
    backend: str
    plain_bip375: bool
    musig2_sp: bool
    persistent: bool
    unavailable_reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "protocol_version": PROTOCOL_VERSION,
            "backend": self.backend,
            "plain_bip375": self.plain_bip375,
            "musig2_sp": self.musig2_sp,
            "persistent": self.persistent,
            "unavailable_reason": self.unavailable_reason,
        }


Loader = Callable[[str], Any]


class SeedSignerWorker:
    """Use upstream SeedSigner's existing embit signer for plain BIP-375."""

    backend = "seedsigner"

    def __init__(self, loader: Loader = importlib.import_module) -> None:
        self._loader = loader
        self._modules: tuple[Any, Any, Any] | None = None
        self._load_error: str | None = None
        try:
            self._modules = self._load_modules()
        except (ImportError, AttributeError) as exc:
            self._load_error = str(exc)

    def _load_modules(self) -> tuple[Any, Any, Any]:
        sp = self._loader("embit.silent_payments")
        bip32 = self._loader("embit.bip32")
        bip39 = self._loader("embit.bip39")
        getattr(sp, "SilentPaymentsPSBT")
        getattr(bip32, "HDKey")
        getattr(bip39, "mnemonic_to_seed")
        return sp, bip32, bip39

    def capabilities(self) -> RuntimeCapabilities:
        return RuntimeCapabilities(
            backend=self.backend,
            plain_bip375=self._modules is not None,
            musig2_sp=False,
            persistent=True,
            unavailable_reason=self._load_error,
        )

    def process(self, request: Mapping[str, Any]) -> dict[str, Any]:
        suite = _required_string(request, "suite")
        if suite != "bip375":
            raise WorkerRequestError(
                "unsupported", "upstream SeedSigner supports plain BIP-375 only"
            )
        if self._modules is None:
            raise WorkerRequestError(
                "unsupported", self._load_error or "BIP-375 runtime is unavailable"
            )
        sp, bip32, bip39 = self._modules
        psbt = _parse_psbt(request, sp.SilentPaymentsPSBT)
        root = _root_from_request(request, bip32, bip39)
        signatures_added = psbt.sign_with(root)
        return {
            "psbt": _encode_psbt(psbt),
            "signatures_added": int(signatures_added),
            "stage": "signed",
        }


class BtclibWorker:
    """Sign plain BIP-375 sends with btclib-wallet's PSBT Signer role.

    Runs in btclib-wallet's own venv. btclib's `sign` does not write ECDH
    shares, so this does what a device does per phase: shares and DLEQ proofs
    for the inputs it owns (contribute, resolve-sign), the silent payment
    output scripts once every input is covered (resolve-sign), and signatures
    (resolve-sign, sign). One owner of every eligible input writes the global
    share instead, as the harness expects of a single-owner send.
    """

    backend = "btclib"

    def __init__(self, loader: Loader = importlib.import_module) -> None:
        self._loader = loader
        self._modules: dict[str, Any] | None = None
        self._load_error: str | None = None
        try:
            self._modules = {
                name: loader(module) for name, module in (
                    ("psbt", "btclib_wallet.psbt.psbt"),
                    ("sp", "btclib_wallet.psbt.silent_payments"),
                    ("bip39", "btclib_wallet.mnemonic.bip39"),
                    ("signer", "btclib_wallet.psbt_signer"),
                    ("taproot", "btclib.script.taproot"),
                    ("curves", "btclib_ecc.curves"),
                    ("exceptions", "btclib.exceptions"),
                )
            }
            try:
                self._modules["bip32"] = loader("bip32_descriptors.bip32.bip32")
            except ImportError:  # btclib-wallet before bd720c7 (2026-11-19) carried its own bip32
                self._modules["bip32"] = loader("btclib_wallet.bip32.bip32")
        except ImportError as exc:
            self._modules = None
            self._load_error = str(exc)

    def capabilities(self) -> RuntimeCapabilities:
        return RuntimeCapabilities(
            backend=self.backend,
            plain_bip375=self._modules is not None,
            musig2_sp=False,
            persistent=True,
            unavailable_reason=self._load_error,
        )

    def process(self, request: Mapping[str, Any]) -> dict[str, Any]:
        if _required_string(request, "suite") != "bip375":
            raise WorkerRequestError("unsupported", "the btclib signer supports plain BIP-375 only")
        if self._modules is None:
            raise WorkerRequestError("unsupported", self._load_error or "btclib-wallet is unavailable")
        m = self._modules
        phase = _required_string(request, "phase")
        # btclib refuses a bad PSBT with these; anything else is a parser bug
        refusals = (m["exceptions"].BTClibValueError, m["exceptions"].BTClibTypeError)
        psbt = _parse_psbt(request, m["psbt"].Psbt, refusals)
        try:
            root = m["bip39"].mxprv_from_mnemonic(_required_string(request, "mnemonic"))
        except Exception as exc:
            raise WorkerRequestError("invalid_signer", f"failed to derive signer seed: {exc}") from exc
        keys = self._owned_keys(psbt, root)
        if any(output.sp_v0_info for output in psbt.outputs) and phase in {"contribute", "resolve-sign"}:
            eligible = m["sp"].eligible_pub_keys(psbt)
            if phase == "resolve-sign" and eligible and eligible.keys() <= keys.keys():
                m["sp"].set_global_share(psbt, [keys[vin] for vin in eligible])
            else:
                for vin in eligible.keys() & keys.keys():
                    m["sp"].set_input_share(psbt, vin, keys[vin])
            if phase == "resolve-sign":
                m["sp"].set_output_scripts(psbt)
        signed: list[int] = []
        if phase != "contribute":
            # The harness's fixtures carry witness UTXOs only.
            psbt, signed = m["psbt"].sign(
                psbt, m["signer"].SoftwareSigner(root), require_non_witness_utxo=False
            )
        return {
            "psbt": base64.b64encode(psbt.serialize()).decode("ascii"),
            "signatures_added": len(signed),
            "stage": "shares" if phase == "contribute" else "signed",
        }

    def _owned_keys(self, psbt: Any, root: str) -> dict[int, int]:
        """Private key of each input this seed owns: the tweaked output key for taproot."""

        m = self._modules
        bip32 = m["bip32"]
        mine = bip32.fingerprint(root)
        keys = {}
        for vin, psbt_in in enumerate(psbt.inputs):
            origins = [(pub, origin) for pub, origin in psbt_in.hd_key_paths.items()]
            origins += [(pub, origin) for pub, (_, origin) in psbt_in.taproot_hd_key_paths.items()]
            for pub, origin in origins:
                if origin.master_fingerprint != mine:
                    continue
                xprv = bip32.derive(root, origin.der_path)
                prv = bip32.prv_keyinfo_from_xprv(xprv)[0]
                xpub = bip32.BIP32KeyData.b58decode(bip32.xpub_from_xprv(xprv)).key
                if pub == xpub:
                    keys[vin] = prv
                elif pub == xpub[1:] and pub == psbt_in.taproot_internal_key:
                    tweaked = m["taproot"].output_prvkey_from_merkle_root(
                        prv, psbt_in.taproot_merkle_root or b""
                    )
                    # BIP-352 counts the x-only output key, so the even-y one.
                    curves = m["curves"]
                    if curves.mult(tweaked)[1] % 2:
                        tweaked = curves.secp256k1.n - tweaked
                    keys[vin] = tweaked
        return keys


def _required_string(request: Mapping[str, Any], name: str) -> str:
    value = request.get(name)
    if not isinstance(value, str) or not value:
        raise WorkerRequestError("invalid_request", f"{name} must be a non-empty string")
    return value


def _parse_psbt(
    request: Mapping[str, Any],
    psbt_type: Any,
    refusals: tuple[type[Exception], ...] = (Exception,),
) -> Any:
    encoded = _required_string(request, "psbt")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except ValueError as exc:
        raise WorkerRequestError("invalid_psbt", f"failed to parse PSBT: {exc}") from exc
    try:
        return psbt_type.parse(raw)
    except refusals as exc:
        raise WorkerRequestError("invalid_psbt", f"failed to parse PSBT: {exc}") from exc


def _root_from_request(request: Mapping[str, Any], bip32: Any, bip39: Any) -> Any:
    mnemonic = _required_string(request, "mnemonic")
    try:
        return bip32.HDKey.from_seed(bip39.mnemonic_to_seed(mnemonic))
    except Exception as exc:
        raise WorkerRequestError("invalid_signer", f"failed to derive signer seed: {exc}") from exc


def _encode_psbt(psbt: Any) -> str:
    return base64.b64encode(psbt.serialize()).decode("ascii")


def handle_request(worker: Any, request: Any) -> dict[str, Any]:
    request_id = request.get("id") if isinstance(request, Mapping) else None
    try:
        if not isinstance(request, Mapping):
            raise WorkerRequestError("invalid_request", "request must be a JSON object")
        operation = _required_string(request, "op")
        if operation == "capabilities":
            result = worker.capabilities().as_dict()
        elif operation == "process_psbt":
            result = worker.process(request)
        else:
            raise WorkerRequestError("unsupported", f"unsupported operation: {operation}")
        return {"id": request_id, "ok": True, "result": result}
    except WorkerRequestError as exc:
        return {
            "id": request_id,
            "ok": False,
            "error": {"code": exc.code, "message": str(exc)},
        }
    except Exception as exc:
        return {
            "id": request_id,
            "ok": False,
            "error": {"code": "processing_error", "message": str(exc)},
        }


def serve(worker: Any, input_stream: TextIO, output_stream: TextIO) -> None:
    for line in input_stream:
        try:
            request = json.loads(line)
            response = handle_request(worker, request)
        except json.JSONDecodeError as exc:
            response = {
                "id": None,
                "ok": False,
                "error": {"code": "invalid_json", "message": str(exc)},
            }
        output_stream.write(json.dumps(response, separators=(",", ":")) + "\n")
        output_stream.flush()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sp-interop-signer-worker")
    parser.add_argument("--backend", choices=("seedsigner", "btclib"), required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    worker = {"seedsigner": SeedSignerWorker, "btclib": BtclibWorker}[args.backend]()
    serve(worker, sys.stdin, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
