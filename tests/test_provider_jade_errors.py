import pytest

from sp_interop.contract import ProviderRejected
from sp_interop.core.worker import WorkerProtocolError
from sp_interop.providers import jade
from sp_interop.providers.jade import JadeProvider


class FailingClient:
    running = True

    def __init__(self, error: WorkerProtocolError) -> None:
        self.error = error

    def process_psbt(self, raw, phase):
        raise self.error

    def stop(self) -> None:
        pass


def _process(tmp_path, monkeypatch, error: WorkerProtocolError):
    monkeypatch.setattr(jade, "checked_psbt", lambda payload: b"psbt\xff")
    provider = JadeProvider(tmp_path)
    provider.client = FailingClient(error)
    return provider.process({}, "sign")


def test_a_device_refusal_is_rejected(tmp_path, monkeypatch):
    error = WorkerProtocolError("JadeError: -32602 - refused", code="jade_signing_failed")
    with pytest.raises(ProviderRejected, match="refused"):
        _process(tmp_path, monkeypatch, error)


@pytest.mark.parametrize("error", [
    WorkerProtocolError("timed out", code="jade_unresponsive"),
    WorkerProtocolError("worker response timed out"),
])
def test_no_reply_from_the_device_is_not_a_refusal(tmp_path, monkeypatch, error):
    with pytest.raises(Exception, match="timed out") as raised:
        _process(tmp_path, monkeypatch, error)
    assert not isinstance(raised.value, ProviderRejected)
