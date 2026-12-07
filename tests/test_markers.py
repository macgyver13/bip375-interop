import os

import pytest


@pytest.mark.device
def test_device_tests_run_only_when_enabled():
    assert os.environ.get("SP_INTEROP_DEVICES") == "1"
