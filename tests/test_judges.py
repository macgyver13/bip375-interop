"""Judge shims driven through ProviderClient against the BIP-375 test vectors.

The reference judge must agree with the vectors. embit and Caravan are only
required to answer every vector: their disagreements are findings, recorded
in the run report, not failures.
"""

import json
from contextlib import contextmanager
from pathlib import Path

import pytest

from sp_interop.core.config import load_config
from sp_interop.core.models import HarnessConfig
from sp_interop.contract import ProviderClient
from sp_interop.manifest import Registry
from sp_interop.providers._judge import judge
from sp_interop.vectors import hoist_task

REPO = Path(__file__).resolve().parents[1]
CONFIG = REPO / "interop.yaml"
VECTORS = Path("bip-0375/bip375_test_vectors.json")
REFERENCE = "bip375-reference"
# A fail_sign vector may pass every PSBT check and fail only when the Signer holding its keys
# refuses it (BIP-375 1.3.0), so the sign cells score those, not the reference's vote.
INVALID_TASKS = ("fail_deserialize", "fail_extract")
# A snapshot a signer hop produces; every vector's psbt is judged as one.
STAGE = "sign"
# FIXME: valid vector 0 is validated only for input eligibility by its own `checks`
# list. The judge payload has no checks field, so the full sequence rejects it
# (output_scripts). Drop this exclusion once the judge contract can carry that override.
REFERENCE_SKIPPED_VALID = {0}


@pytest.fixture(scope="module")
def config() -> HarnessConfig:
    if CONFIG.exists():
        return load_config(CONFIG)
    return HarnessConfig(Path("artifacts"), {})


@pytest.fixture(scope="module")
def vectors(config):
    checkout = config.checkouts.get(REFERENCE)
    path = checkout.path / VECTORS if checkout is not None else None
    if path is None or not path.is_file():
        pytest.skip(f"bips checkout with {VECTORS} is not configured")
    data = json.loads(path.read_text())
    hoist_task(data)
    return data


@contextmanager
def _provider(config, provider_id):
    registry = Registry.load(REPO, config)
    entry = registry.get(provider_id)
    if not entry.installed:
        pytest.skip(f"{provider_id}: {entry.reason}")
    argv, cwd, env = registry.launch_argv_env(entry.manifest)
    with ProviderClient(argv, cwd, env) as client:
        hello = client.start()
        assert hello.ok, hello.error
        assert "judge" in client.capabilities["roles"]
        yield client


def _verdict(client, vector, stage=STAGE):
    result = client.call("judge", {"psbt": vector["psbt"], "stage": stage})
    assert result.status == "ok", result.error
    return result.output


def test_judge_routes_stages_without_a_process():
    def accept(_text):
        return True, "ok"

    assert judge({"stage": "extract", "tx": "00"}, accept) == {
        "verdict": "n/a", "reason": "stage 'extract' is not one this judge checks"}
    assert judge({"stage": "sign"}, accept)["verdict"] == "n/a"
    assert judge({"stage": "sign", "psbt": "x"}, accept) == {"verdict": "accept", "reason": "ok"}
    assert judge({"stage": "sign", "psbt": "x"}, lambda _t: (False, "bad"))["verdict"] == "reject"
    assert judge({"stage": "finalize", "psbt": "x"}, accept, ("sign",))["verdict"] == "n/a"


def test_reference_accepts_valid_vectors(config, vectors):
    with _provider(config, REFERENCE) as client:
        assert client.implementation["artifactDigest"].startswith("sha256:")
        for index, vector in enumerate(vectors["valid"]):
            if index in REFERENCE_SKIPPED_VALID:
                continue
            verdict = _verdict(client, vector)["verdict"]
            assert verdict != "reject", f"valid {index}: {vector['description']}"


def test_reference_rejects_invalid_vectors(config, vectors):
    with _provider(config, REFERENCE) as client:
        for index, vector in enumerate(vectors["invalid"]):
            if vector.get("task") not in INVALID_TASKS:
                continue
            verdict = _verdict(client, vector)["verdict"]
            assert verdict == "reject", f"invalid {index}: {vector['description']}"


def test_reference_runs_the_role_checks_of_the_vector(config, vectors):
    with _provider(config, REFERENCE) as client:
        if "workflows" not in vectors:
            pytest.skip("role checks need bips 1.3.0 or later")
        for vector in vectors["valid"] + vectors["workflows"]:
            if vector["task"] not in ("update", "sign", "finalize"):
                continue
            result = client.call("judge", {"psbt": vector["expected"]["psbt"], "stage": STAGE, "vector": vector})
            assert result.output["verdict"] == "accept", (vector["description"], result.output)
            assert ("role checks passed" in result.output["reason"]
                    or "the vector discloses no key" in result.output["reason"])
        # The finalize role check refuses an output the Finalizer changed.
        finalize = next(vector for vector in vectors["valid"] if vector["task"] == "finalize")
        changed = {**finalize, "expected": {"psbt": next(
            v for v in vectors["valid"] if v["task"] == "finalize" and v["psbt"] != finalize["psbt"])["psbt"]}}
        result = client.call("judge", {"psbt": changed["expected"]["psbt"], "stage": "finalize", "vector": changed})
        assert result.output["verdict"] == "reject"
        assert "finalize role check failed" in result.output["reason"]


@pytest.mark.parametrize("provider_id", ["embit", "caravan"])
def test_answers_every_vector(config, vectors, provider_id):
    with _provider(config, provider_id) as client:
        for vector in vectors["valid"] + vectors["invalid"]:
            output = _verdict(client, vector)
            assert output["verdict"] in ("accept", "reject", "n/a")
            assert output["reason"]


def test_embit_judges_finalize_stage_via_upstream_validate_sp(config, vectors):
    with _provider(config, "embit") as client:
        output = _verdict(client, vectors["valid"][1], stage="finalize")
        assert output["verdict"] == "accept"
        assert "validate_sp" in output["reason"]
