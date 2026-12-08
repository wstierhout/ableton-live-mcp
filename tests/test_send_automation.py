"""Send envelopes reuse the clip automation commands; Live objects are simulated."""

from types import SimpleNamespace

import pytest

from ableton_live_mcp.tools import arrangement

CLIP = {"track_index": 0, "clip_index": 0}


@pytest.fixture
def send(bridge, automation):
    """The shared automation double, reachable only as the track's Send A."""
    track = SimpleNamespace(mixer_device=SimpleNamespace(sends=[automation.parameter]))
    bridge._get_track = lambda index: track
    bridge._get_device = lambda *args: pytest.fail("A send target must not look up a device")
    return automation


def run(bridge, command, **params):
    return bridge.dispatch({"type": command, "params": {**CLIP, **params}})


def test_server_tools_write_read_and_clear_a_send(bridge_connection, send, monkeypatch):
    monkeypatch.setattr(arrangement, "get_ableton_connection", lambda: bridge_connection)
    written = arrangement.write_automation(0, 0, send_index=0, points=[{"time": 1, "value": 0.8}])
    assert written["send_index"] == 0 and "device" not in written
    assert send.envelope.steps == [(1.0, 3.0, 0.8)]
    read = arrangement.read_automation(0, 0, send_index=0, times=[2])
    assert read["samples"][0]["value"] == 0.8
    assert arrangement.clear_automation(0, 0, send_index=0)["cleared"] is True
    assert send.envelope.steps == []


def test_send_writes_keep_the_beat_zero_handling(bridge, send):
    reply = run(bridge, "write_automation", send_index=0, points=[{"time": 0, "value": 0.2}])
    assert reply["status"] == "success", reply
    assert send.envelope.steps == [(-1e-6, 4.0 + 1e-6, 0.2)]


@pytest.mark.parametrize(
    "target",
    [
        {"send_index": 1},
        {"send_index": -1},
        {"send_index": 0, "device_index": 0},
        {"send_index": 0, "parameter": "Gain"},
        {},
        {"device_index": 0},
    ],
)
def test_bad_targets_edit_nothing(bridge, send, target):
    for command, extra in (
        ("write_automation", {"points": [{"time": 1, "value": 0.5}]}),
        ("clear_automation", {}),
    ):
        reply = run(bridge, command, **target, **extra)
        assert reply["status"] == "error", reply
        assert reply["details"]["may_have_applied"] is False
    send.assert_untouched()


def test_batch_accepts_a_send_target(bridge, send):
    command = {
        "type": "write_automation",
        "params": {**CLIP, "send_index": 0, "points": [{"time": 1, "value": 0.8}]},
    }
    reply = bridge.dispatch({"type": "batch", "params": {"commands": [command]}})
    assert reply["status"] == "success", reply
    assert send.envelope.steps == [(1.0, 3.0, 0.8)]


def test_batch_rejects_a_missing_target_before_any_edit(bridge, send):
    commands = [
        {"type": "clear_automation", "params": {**CLIP, "send_index": 0}},
        {"type": "clear_automation", "params": CLIP},
    ]
    reply = bridge.dispatch({"type": "batch", "params": {"commands": commands}})
    assert reply["status"] == "error", reply
    send.assert_untouched()


def test_stale_bridge_receives_no_send_command(monkeypatch):
    def require_capability(name):
        if name == "send_automation":
            raise RuntimeError("Install the matching Remote Script")

    connection = SimpleNamespace(
        require_capability=require_capability,
        send_command=lambda *args: pytest.fail("An old bridge must not receive the command"),
    )
    monkeypatch.setattr(arrangement, "get_ableton_connection", lambda: connection)
    with pytest.raises(RuntimeError, match="matching Remote Script"):
        arrangement.clear_automation(0, 0, send_index=0)
