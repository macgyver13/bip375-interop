"""Judge shim over the BIP-375 reference validator in the bips checkout.

The checkout comes from BIP375_REFERENCE_CHECKOUT, set by the manifest. The
reference tree (bip-0375/) is put on sys.path inside this process only, with
the same roots test_runner.py uses. The reference runs every check on every
PSBT stage, as its own workflow does: each check passes an unfinished PSBT
unless the data it reads is already present.

When the request carries the vector a role ran, the role's output must also pass the
BIP's checks for that vector's task (test_runner.run_vector, from 1.3.0).
"""

from __future__ import annotations

import contextlib
import copy
import os
import sys
from pathlib import Path

from sp_interop.contract import serve
from sp_interop.providers._judge import CAPABILITIES, implementation, judge

# Tasks whose expected.psbt a role produces; run_vector checks the role output in its place.
ROLE_TASKS = ("create", "update", "sign", "finalize")

CHECKOUT_ENV = "BIP375_REFERENCE_CHECKOUT"
REFERENCE_DIR = "bip-0375"


def _reference_judge(checkout: Path):
    reference = checkout / REFERENCE_DIR
    for root in (reference, reference / "deps", reference / "deps" / "secp256k1lab" / "src"):
        sys.path.insert(0, str(root))
    try:
        from validator.validate_psbt import validate_bip375_psbt
    except ImportError:
        try:
            # Later revisions keep it in test_runner.py; their checks raise instead of returning.
            from test_runner import validate_bip375_psbt
        except ImportError:
            validate_bip375_psbt = _sequential_checks()

    def judge_psbt(text: str) -> tuple[bool, str]:
        ok, message, failing_check = validate_bip375_psbt(text)
        if ok:
            return True, "reference: all BIP-375 checks passed"
        return False, f"reference: {failing_check} failed: {message}"

    return judge_psbt


def _sequential_checks():
    """The reference before it exported validate_bip375_psbt (bips master): run its four
    checks in order, as that revision's test_runner.py does."""

    from validator.psbt_bip375 import BIP375PSBT
    from validator.validate_psbt import (
        validate_ecdh_coverage,
        validate_input_eligibility,
        validate_output_scripts,
        validate_psbt_structure,
    )

    checks = (("psbt_structure", validate_psbt_structure), ("ecdh_coverage", validate_ecdh_coverage),
              ("input_eligibility", validate_input_eligibility), ("output_scripts", validate_output_scripts))

    def validate(text: str) -> tuple[bool, str, str | None]:
        psbt = BIP375PSBT.from_base64(text)
        for name, check in checks:
            ok, message = check(psbt)
            if not ok:
                return False, message, name
        return True, "All checks passed", None

    return validate


def _role_check():
    """A function returning the BIP's failures for a role output on a vector, or None
    before 1.3.0, whose test_runner.py has no run_vector."""

    try:
        from test_runner import run_vector
        from validator.psbt_bip375 import PSBT_GLOBAL_SP_DLEQ, PSBT_IN_SP_DLEQ, BIP375PSBT
        from validator.roles import SignerInput, sign_sp_psbt
    except ImportError:
        return None

    def same_proofs(vector: dict, output: str) -> str:
        """The output with each DLEQ proof replaced by the proof the reference Signer makes
        for the same key with the vector's randomness, which is what run_vector compares.
        The project's own proofs used other randomness; the PSBT checks verified them."""

        supplementary = vector.get("supplementary") or {}
        keys = [SignerInput(item["input_index"], bytes.fromhex(item["private_key"]))
                for item in supplementary.get("inputs") or [] if item.get("private_key")]
        aux_rand = {(bytes.fromhex(item["scan_key"]), item.get("input_index")): bytes.fromhex(item["aux_rand"])
                    for item in supplementary.get("dleq_aux_rand") or []}
        try:
            ref = sign_sp_psbt(BIP375PSBT.from_base64(vector["psbt"]), keys, aux_rand)
        except ValueError:
            return output
        got = BIP375PSBT.from_base64(output)
        pairs = [(ref.g, got.g, PSBT_GLOBAL_SP_DLEQ)]
        pairs += [(r, g, PSBT_IN_SP_DLEQ) for r, g in zip(ref.i, got.i)]
        for ref_map, got_map, key_type in pairs:
            for key_data, value in ref_map.get_all_by_type(key_type):
                if got_map.get_by_key(key_type, key_data) is not None:
                    got_map.set_by_key(key_type, key_data, value)
        return got.to_base64()

    def check(vector: dict, output: str) -> list[str]:
        if vector.get("task") == "sign":
            output = same_proofs(vector, output)
        trial = copy.deepcopy(vector)
        trial["expected"] = {**(trial.get("expected") or {}), "psbt": output}
        # run_vector prints warnings, and stdout carries the provider protocol.
        with contextlib.redirect_stdout(sys.stderr):
            return run_vector(trial)

    return check


def _judge_role(judge_psbt, role_check):
    def answer(payload: dict) -> dict:
        vote = judge(payload, judge_psbt)
        vector = payload.get("vector")
        if vote["verdict"] != "accept" or not isinstance(vector, dict) or vector.get("task") not in ROLE_TASKS:
            return vote
        if role_check is None:
            return {**vote, "reason": vote["reason"] + "; role checks need bips 1.3.0 or later"}
        inputs = (vector.get("supplementary") or {}).get("inputs") or []
        if vector["task"] == "sign" and not any(item.get("private_key") for item in inputs):
            # The reference Signer acts with the vector's keys; with none it adds nothing to compare.
            return {**vote, "reason": vote["reason"] + "; no sign role check: the vector discloses no key"}
        try:
            failures = role_check(vector, payload["psbt"])
        except Exception as exc:  # noqa: BLE001 - a role check that cannot run rejects
            failures = [f"{type(exc).__name__}: {exc}"]
        if failures:
            return {"verdict": "reject", "reason": f"reference: {vector['task']} role check failed: "
                    + "; ".join(failures)}
        return {**vote, "reason": f"reference: all BIP-375 checks and {vector['task']} role checks passed"}

    return answer


if __name__ == "__main__":
    checkout = Path(os.environ[CHECKOUT_ENV])
    judge_psbt = _reference_judge(checkout)
    serve(
        {
            "hello": lambda _payload: {"capabilities": CAPABILITIES},
            "judge": _judge_role(judge_psbt, _role_check()),
        },
        implementation("bip375-reference", "unversioned", Path(__file__), checkout),
    )
