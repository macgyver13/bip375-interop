import os

import pytest


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "device: needs an emulator or device; runs only with SP_INTEROP_DEVICES=1",
    )


def pytest_runtest_setup(item):
    if item.get_closest_marker("device") and os.environ.get("SP_INTEROP_DEVICES") != "1":
        pytest.skip("device test (set SP_INTEROP_DEVICES=1)")
