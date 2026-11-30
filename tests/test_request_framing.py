"""Reject poisoned connections without interpreting later bytes as fresh commands."""

import json

import pytest


class ChunkedClient:
    def __init__(self, chunks):
        self.chunks = iter([*chunks, b""])
        self.responses = []
        self.closed = False

    def settimeout(self, _timeout):
        pass

    def recv(self, _size):
        return next(self.chunks)

    def sendall(self, payload):
        self.responses.append(json.loads(payload))

    def close(self):
        self.closed = True


def run_handler(bridge_module, chunks):
    client = ChunkedClient(chunks)
    bridge = bridge_module.AbletonMCP.__new__(bridge_module.AbletonMCP)
    bridge.running = True
    bridge.client_sockets = [client]
    bridge.log_message = lambda _message: None
    dispatched = []

    def dispatch(command):
        dispatched.append(command)
        return {"status": "success", "result": {"probe_only": True}}

    bridge._process_command = dispatch
    bridge._handle_client(client)
    assert client.closed
    assert not bridge.client_sockets
    return dispatched, client.responses


@pytest.mark.parametrize(
    "prefix",
    [
        b"POST / HTTP/1.1\r\nHost: localhost\r\nContent-Type: text/plain\r\n\r\n",
        b"GET / HTTP/1.1\r\nUpgrade: websocket\r\n\r\n",
        b"not-json",
        b"\xff",
        b"[]",
        b"null",
    ],
)
def test_invalid_prefix_closes_before_a_later_json_body(bridge_module, prefix):
    body = b'{"type":"get_session_info","params":{}}'
    dispatched, responses = run_handler(bridge_module, [prefix, body])
    assert dispatched == []
    assert len(responses) == 1 and responses[0]["status"] == "error"


def test_oversized_prefix_does_not_resynchronize_on_later_json(bridge_module, monkeypatch):
    monkeypatch.setattr(bridge_module, "MAX_REQUEST_BYTES", 64)
    dispatched, responses = run_handler(
        bridge_module, [b'{"padding":"' + b"x" * 65, b'{"type":"get_session_info"}']
    )
    assert dispatched == []
    assert len(responses) == 1 and "too large" in responses[0]["message"]


def test_valid_utf8_can_span_reads_and_commands_can_coalesce(bridge_module):
    first = {"type": "get_session_info", "params": {"label": "café"}}
    second = {"type": "get_session_snapshot", "params": {}}
    payload = json.dumps(first, ensure_ascii=False).encode()
    split = payload.index(b"\xc3") + 1
    dispatched, responses = run_handler(
        bridge_module,
        [b" \r\n" + payload[:split], payload[split:] + b" \n" + json.dumps(second).encode()],
    )
    assert dispatched == [first, second]
    assert [r["status"] for r in responses] == ["success", "success"]


def test_non_object_cannot_smuggle_a_coalesced_command(bridge_module):
    dispatched, responses = run_handler(
        bridge_module, [b'[]{"type":"get_session_info","params":{}}']
    )
    assert dispatched == []
    assert len(responses) == 1 and responses[0]["status"] == "error"
