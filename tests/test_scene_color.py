"""Scene color through the real bridge dispatcher, with simulated scenes."""

from types import SimpleNamespace

import pytest

from ableton_live_mcp.tools import session


@pytest.fixture
def scenes(bridge):
    bridge._song.scenes = [SimpleNamespace(color_index=1), SimpleNamespace(color_index=2)]
    return bridge._song.scenes


def test_color_action_changes_only_the_target_scene(bridge_connection, scenes, monkeypatch):
    monkeypatch.setattr(session, "get_ableton_connection", lambda: bridge_connection)
    result = session.manage_scene("color", scene_index=1, color_index=69)
    assert result == {"scene_index": 1, "color_index": 69}
    assert [s.color_index for s in scenes] == [1, 69]


@pytest.mark.parametrize("scene_index, color_index", [(2, 5), (-1, 5), (0, 70), (0, -1)])
def test_invalid_scene_color_edits_nothing(bridge, scenes, scene_index, color_index):
    reply = bridge.dispatch(
        {
            "type": "set_scene_color",
            "params": {"scene_index": scene_index, "color_index": color_index},
        }
    )
    assert reply["status"] == "error", reply
    assert reply["details"]["may_have_applied"] is False
    assert [s.color_index for s in scenes] == [1, 2]


def test_scene_color_passes_batch_preflight_and_runs(bridge, scenes):
    command = {"type": "set_scene_color", "params": {"scene_index": 0, "color_index": 13}}
    reply = bridge.dispatch({"type": "batch", "params": {"commands": [command]}})
    assert reply["status"] == "success", reply
    assert scenes[0].color_index == 13


@pytest.mark.parametrize("kwargs", [{"color_index": 3}, {"scene_index": 0}])
def test_color_action_requires_scene_and_color(monkeypatch, kwargs):
    monkeypatch.setattr(session, "get_ableton_connection", lambda: SimpleNamespace())
    with pytest.raises(ValueError, match="requires"):
        session.manage_scene("color", **kwargs)
