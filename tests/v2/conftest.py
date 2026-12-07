import os
from pathlib import Path

import pytest


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "device: needs an emulator or device; runs only with SP_INTEROP_DEVICES=1",
    )
    config.addinivalue_line(
        "markers", "regtest: needs bitcoind on regtest; runs only with SP_INTEROP_REGTEST=1",
    )


def pytest_runtest_setup(item):
    if item.get_closest_marker("device") and os.environ.get("SP_INTEROP_DEVICES") != "1":
        pytest.skip("device test (set SP_INTEROP_DEVICES=1)")
    if item.get_closest_marker("regtest") and os.environ.get("SP_INTEROP_REGTEST") != "1":
        pytest.skip("regtest test (set SP_INTEROP_REGTEST=1)")


REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="session")
def registry():
    """The repo's provider registry under the local interop.yaml."""

    from sp_interop.core.config import load_config
    from sp_interop.manifest import Registry

    config = REPO / "interop.yaml"
    if not config.is_file():
        pytest.skip("no interop.yaml in the repo root")
    return Registry.load(REPO, load_config(config))


@pytest.fixture
def start_provider(registry, tmp_path):
    """Start an installed provider through ProviderClient; skip when it is not installed."""

    from sp_interop.contract import ProviderClient

    clients = []

    def start(provider_id):
        entry = registry.get(provider_id)
        if not entry.installed:
            pytest.skip(f"{provider_id} not installed: {entry.reason}")
        argv, cwd, env = registry.launch_argv_env(entry.manifest)
        client = ProviderClient(argv, cwd, env, stderr_log=tmp_path / f"{provider_id}.stderr.log")
        clients.append(client)
        result = client.start()
        assert result.ok, result.error
        return client

    yield start
    for client in clients:
        client.stop()

