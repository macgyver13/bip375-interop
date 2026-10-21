import io
import json
import sys
from pathlib import Path

from sp_interop.contract import PROTOCOL, ProviderClient, ProviderRejected, request, serve

REPO = Path(__file__).resolve().parents[2]
FAKE = Path(__file__).with_name("fake_provider.py")


def _client(tmp_path):
    return ProviderClient([sys.executable, str(FAKE)], REPO, {"PYTHONPATH": str(REPO / "src")},
                          stderr_log=tmp_path / "stderr.log")


def test_roundtrip_statuses(tmp_path):
    with _client(tmp_path) as client:
        hello = client.start()
        assert hello.ok
        assert client.capabilities["operations"] == ["hello", "judge"]
        assert client.implementation["name"] == "fake"

        result = client.call("echo", {"x": 1})
        assert (result.status, result.output) == ("ok", {"echo": {"x": 1}})
        assert result.implementation["name"] == "fake"

        result = client.call("chatty", {"y": 2})
        assert result.output == {"echo": {"y": 2}}

        result = client.call("nope", {})
        assert result.status == "unsupported"
        assert result.error["class"] == "unsupported-operation"

        result = client.call("reject", {})
        assert result.status == "rejected"
        assert result.error == {"class": "commitment-mismatch", "message": "unsigned tx does not match"}

        result = client.call("boom", {})
        assert result.status == "crashed"
        assert result.error["class"] == "ValueError"
        # A handler exception does not take the process down.
        assert client.call("echo", {}).ok
    assert "noise a library printed" in (tmp_path / "stderr.log").read_text()


def test_process_exit_is_crashed(tmp_path):
    client = _client(tmp_path)
    assert client.start().ok
    result = client.call("exit", {})
    assert result.status == "crashed"
    assert "code=3" in result.error["message"]
    assert not client.running
    assert client.call("echo", {}).status == "crashed"


def test_timeout_is_reported_and_stops_the_process(tmp_path):
    client = _client(tmp_path)
    assert client.start().ok
    result = client.call("sleep", {}, timeout=0.5)
    assert result.status == "timeout"
    assert not client.running
    client.stop()


def test_launch_failure_is_crashed(tmp_path):
    client = ProviderClient([str(tmp_path / "missing")], tmp_path)
    result = client.start()
    assert result.status == "crashed"
    assert result.error["class"] == "launch-failed"


def test_serve_answers_with_the_envelope():
    lines = [
        json.dumps(request("1", "hello", {})),
        json.dumps({"protocol": "other/1", "id": "2", "operation": "hello", "payload": {}}),
        "not json",
    ]
    out = io.StringIO()
    before = sys.stdout

    def reject(payload):
        raise ProviderRejected("bad", "no")

    serve({"hello": lambda p: {"capabilities": {}}, "x": reject}, {"name": "t"},
          io.StringIO("\n".join(lines) + "\n"), out)
    assert sys.stdout is before
    first, second, third = (json.loads(line) for line in out.getvalue().splitlines())
    assert first == {"protocol": PROTOCOL, "id": "1", "implementation": {"name": "t"},
                     "status": "ok", "output": {"capabilities": {}}}
    assert second["status"] == "unsupported"
    assert third["status"] == "crashed" and third["id"] is None
