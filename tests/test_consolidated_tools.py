"""Regression tests for the consolidated 2.0 MCP tool surface."""

from types import SimpleNamespace

import pytest

from ableton_live_mcp.tools import (
    browser,
    clips,
    device_kb,
    devices,
    generators,
    keys,
    motif,
    session,
    tracks,
)


def _recorder():
    calls = []

    def send(cmd, payload=None, operation_id=None):
        calls.append((cmd, payload or {}))
        if cmd == "get_session_info":
            return {
                "tempo": 120.0,
                "loop": True,
                "loop_start": 4.0,
                "loop_length": 32.0,
                "master_track": {"name": "Master", "volume": 0.85, "panning": 0.0},
                "bridge_protocol": 2,
                "capabilities": [
                    "batch_preflight",
                    "confirmed_transport",
                    "confirmed_locator",
                    "write_midi_clip",
                    "chain_device_parameters",
                    "chain_display_values",
                    "unified_device_targets",
                    "bulk_session_notes",
                ],
            }
        if cmd == "batch":
            return {
                "executed": len(payload["commands"]),
                "results": [
                    {"type": c["type"], "original_type": c["type"], "result": {"ok": True}}
                    for c in payload["commands"]
                ],
            }
        if cmd == "create_midi_track":
            return {"index": 2, "name": "3-MIDI", "id": "scope:3"}
        if cmd == "create_return_track":
            return {"index": 2, "return_track_count": 3}
        if cmd == "get_return_tracks":
            return {"return_tracks": [{"index": 0, "name": "A-Reverb"}]}
        if cmd == "get_clip_notes":
            return {
                "clip_name": "Part",
                "notes": [
                    {
                        "pitch": 60,
                        "start_time": 0.0,
                        "duration": 1.0,
                        "velocity": 100,
                        "mute": False,
                    },
                    {
                        "pitch": 64,
                        "start_time": 1.0,
                        "duration": 1.0,
                        "velocity": 100,
                        "mute": False,
                    },
                    {
                        "pitch": 67,
                        "start_time": 2.0,
                        "duration": 1.0,
                        "velocity": 100,
                        "mute": False,
                    },
                ],
            }
        if cmd == "get_session_notes":
            return {
                "notes": [
                    {
                        "pitch": 60,
                        "start_time": 0.0,
                        "duration": 4.0,
                        "velocity": 100,
                        "mute": False,
                    },
                    {
                        "pitch": 64,
                        "start_time": 0.0,
                        "duration": 4.0,
                        "velocity": 100,
                        "mute": False,
                    },
                    {
                        "pitch": 67,
                        "start_time": 0.0,
                        "duration": 4.0,
                        "velocity": 100,
                        "mute": False,
                    },
                ]
            }
        return {"ok": True, "cmd": cmd}

    conn = SimpleNamespace(
        send_command=send,
        require_capability=lambda cap: None,
        supports_capability=lambda cap: True,
    )
    return conn, calls


def test_session_transport_settings_scenes_history_and_notation_batch(monkeypatch):
    conn, calls = _recorder()
    monkeypatch.setattr(session, "get_ableton_connection", lambda: conn)

    # transport routes confirmed & utility actions cleanly
    session.transport("play")
    session.transport("seek", time=16.0)
    session.transport("jump_to_cue", direction="prev")
    session.transport("arrangement_view")
    assert [c[0] for c in calls[:4]] == [
        "start_playback",
        "set_current_song_time",
        "jump_to_cue",
        "switch_to_arrangement_view",
    ]
    assert calls[2][1] == {"direction": -1}
    with pytest.raises(ValueError, match="time"):
        session.transport("seek")

    # set_session_settings batches non-loop fields & preserves untouched loop bounds
    calls.clear()
    res = session.set_session_settings(tempo=94.0, metronome=True, loop_enabled=False)
    assert res["count"] == 2
    assert calls[0][0] == "batch"
    assert [c["type"] for c in calls[0][1]["commands"]] == ["set_tempo", "set_metronome"]
    assert calls[1][0] == "get_session_info"
    assert calls[2] == ("set_loop", {"start": 4.0, "length": 32.0, "enabled": False})

    # batch_commands auto-compiles write_clip_notation into write_midi_clip / edit_notes
    calls.clear()
    session.batch_commands(
        [
            {
                "type": "write_clip_notation",
                "params": {"track_index": 0, "clip_index": 0, "notation": "1|1 C3 E3 G3 d4"},
            },
            {
                "type": "write_clip_notation",
                "params": {
                    "track_index": 0,
                    "clip_index": 0,
                    "notation": "1|2 D3 d1",
                    "replace": False,
                },
            },
        ]
    )
    batch_cmds = calls[0][1]["commands"]
    assert [c["type"] for c in batch_cmds] == ["write_midi_clip", "edit_notes"]
    assert len(batch_cmds[0]["params"]["notes"]) == 3
    assert batch_cmds[1]["params"]["add"][0]["pitch"] == 62

    # history & manage_scene
    calls.clear()
    session.history("undo")
    session.manage_scene("fire", scene_index=1)
    assert calls == [("undo", {}), ("fire_scene", {"scene_index": 1})]


def test_tracks_and_devices_unified_targets_and_multi_field_patch(monkeypatch):
    conn, calls = _recorder()
    monkeypatch.setattr(tracks, "get_ableton_connection", lambda: conn)
    monkeypatch.setattr(devices, "get_ableton_connection", lambda: conn)

    # create_track with immediate rename
    created = tracks.create_track(kind="midi", name="Synth")
    assert created["name"] == "Synth"
    assert calls[0] == ("create_midi_track", {"index": -1})
    assert calls[1] == (
        "set_track_name",
        {"track_index": 2, "name": "Synth", "expected_track_id": "scope:3"},
    )

    # set_track_settings batches multiple properties in one call
    calls.clear()
    res = tracks.set_track_settings(
        track_index=1,
        volume=0.72,
        pan=-0.2,
        mute=False,
        sends={0: 0.35},
        expected_track_id="id:1",
    )
    assert res["count"] == 4
    assert calls[0][0] == "batch"
    assert [c["type"] for c in calls[0][1]["commands"]] == [
        "set_track_volume",
        "set_track_pan",
        "set_track_mute",
        "set_send",
    ]
    assert all(c["params"]["expected_track_id"] == "id:1" for c in calls[0][1]["commands"])

    # Master patch rejects track-only fields before sending
    calls.clear()
    with pytest.raises(ValueError, match="volume and crossfader"):
        tracks.set_track_settings(track_type="master", mute=True)
    assert calls == []
    tracks.set_track_settings(track_type="master", volume=0.85, crossfader=0.0)
    assert calls[0][0] == "batch"

    # Return track creation with immediate rename + return mixer settings
    calls.clear()
    tracks.create_track(kind="return", name="Tape Bus")
    assert calls[0] == ("create_return_track", {})
    assert calls[1] == (
        "set_track_name",
        {"track_index": 2, "name": "Tape Bus", "track_type": "return"},
    )
    calls.clear()
    with pytest.raises(ValueError, match="track_type='return'"):
        tracks.set_track_settings(track_index=0, track_type="return", arm=True)
    assert calls == []
    tracks.set_track_settings(track_index=0, track_type="return", name="A-Verb", volume=0.7)
    assert calls[0][0] == "batch"
    assert all(c["params"]["track_type"] == "return" for c in calls[0][1]["commands"])

    # Unified device parameter & enable/delete routing
    calls.clear()
    devices.get_device_parameters(0, 0, track_type="master", query="ceiling")
    devices.set_device_parameter(0, 1, "Gain", "-3 dB", track_type="return")
    devices.set_device_parameter(2, 0, "Glide Time", "90 ms", chain_index=0, chain_device_index=1)
    devices.set_device_enabled(0, 0, False, track_type="master")
    tracks.delete_device(0, 0, track_type="return")
    assert [c[0] for c in calls] == [
        "get_master_device_parameters",
        "set_return_device_parameter",
        "set_chain_device_parameter",
        "set_device_enabled",
        "delete_device",
    ]
    assert calls[3][1]["track_type"] == "master"
    assert calls[4][1]["track_type"] == "return"

    # Rack chain devices on Master/return carry track_type; regular tracks do not.
    calls.clear()
    devices.set_device_parameter(
        0, 1, "Device On", 1, track_type="master", chain_index=0, chain_device_index=2
    )
    devices.set_device_parameter(
        1, 0, "Mix", 0.5, track_type="return", chain_index=0, chain_device_index=0
    )
    devices.get_rack_info(0, 1, track_type="master")
    devices.get_rack_info(3, 0)
    assert [c[0] for c in calls] == [
        "set_chain_device_parameter",
        "set_chain_device_parameter",
        "get_rack_chains",
        "get_rack_chains",
    ]
    assert calls[0][1]["track_type"] == "master" and calls[0][1]["chain_device_index"] == 2
    assert calls[1][1]["track_type"] == "return"
    assert calls[2][1]["track_type"] == "master"
    assert "track_type" not in calls[3][1]
    assert "devices" in device_kb.describe_device()


def test_clips_browser_keys_and_generators_consolidation(monkeypatch):
    conn, calls = _recorder()
    monkeypatch.setattr(clips, "get_ableton_connection", lambda: conn)
    monkeypatch.setattr(browser, "get_ableton_connection", lambda: conn)
    monkeypatch.setattr(keys, "get_ableton_connection", lambda: conn)
    monkeypatch.setattr(generators, "get_ableton_connection", lambda: conn)
    monkeypatch.setattr(motif, "get_ableton_connection", lambda: conn)

    # clips: audio create, multi-field settings patch (incl. clear groove), playback, quantize
    clips.create_clip(0, 0, audio_path="/tmp/loop.wav")
    clips.set_clip_settings(0, 0, name="Hook", color_index=12, looping=True, groove_index=-1)
    clips.clip_playback(0, 0, "fire")
    clips.clip_operation(0, 0, "quantize", grid="eighth", amount=0.5)
    clips.edit_notes(
        0, 0, add=[{"pitch": 60, "start_time": 0, "duration": 1, "velocity": 90}], replace=True
    )
    assert calls[0] == (
        "create_audio_clip",
        {"track_index": 0, "clip_index": 0, "path": "/tmp/loop.wav"},
    )
    assert calls[1][0] == "batch"
    assert [c["type"] for c in calls[1][1]["commands"]] == [
        "set_clip_name",
        "set_clip_color",
        "set_clip_loop",
        "set_clip_groove",
    ]
    assert "groove_index" not in calls[1][1]["commands"][3]["params"]
    assert calls[2][0] == "fire_clip"
    assert calls[3][0] == "quantize_clip"
    assert calls[4][0] == "add_notes_to_clip"

    # browser preview start/stop
    calls.clear()
    browser.preview_browser("uri:sample")
    browser.preview_browser()
    assert calls == [
        ("preview_browser_item", {"item_uri": "uri:sample"}),
        ("stop_browser_preview", {}),
    ]

    # detect_key scopes
    calls.clear()
    assert keys.detect_key(scope="session")["key"] == "C major"
    assert keys.detect_key(scope="clip", track_index=0, clip_index=0)["key"] == "C major"
    with pytest.raises(ValueError, match="scope must be"):
        keys.detect_key(scope="bad")

    # consolidated generators & transform_clip(op="humanize") & generate_process
    calls.clear()
    assert "hits" in generators.generate_drums(0, 0, mode="grid", grid="kick: X...x...")
    assert "voicings" in generators.generate_chords(0, 1, mode="voiced", progression="Dm7-G7-Cmaj7")
    assert "walking" in generators.generate_bass(0, 2, progression="Dm7-G7", mode="walking")
    assert "humanized" in motif.transform_clip(0, 0, op="humanize", seed=1)
    assert "additive" in motif.generate_process(0, 3, mode="additive", pitches="60 62 64")


def test_set_device_parameter_values_batch_and_load_browser_item_device_index(monkeypatch):
    conn, calls = _recorder()
    monkeypatch.setattr(devices, "get_ableton_connection", lambda: conn)

    # Multi-parameter patch sends a single batch call (track, return, master, rack chain)
    res = devices.set_device_parameter(
        0, 1, values={"Mix": "35 %", "Delay Left": "250 ms", "14": 0.5}
    )
    assert res["count"] == 3 and len(calls) == 1 and calls[0][0] == "batch"
    assert [c["type"] for c in calls[0][1]["commands"]] == ["set_device_parameter"] * 3
    assert calls[0][1]["commands"][2]["params"]["parameter"] == "14"

    # Single-item values mapping skips batch wrapper and still returns results/count
    calls.clear()
    single = devices.set_device_parameter(0, 1, track_type="return", values={"Gain": "-3 dB"})
    assert single["count"] == 1 and calls == [
        (
            "set_return_device_parameter",
            {"return_index": 0, "device_index": 1, "parameter": "Gain", "value": "-3 dB"},
        )
    ]

    # Master + chain batching
    calls.clear()
    devices.set_device_parameter(
        0, 0, track_type="master", values={"Ceiling": "-1 dB", "Gain": 0.5}
    )
    assert calls[0][0] == "batch"
    assert [c["type"] for c in calls[0][1]["commands"]] == ["set_master_device_parameter"] * 2

    calls.clear()
    devices.set_device_parameter(
        2, 0, chain_index=0, chain_device_index=1, values={"Cutoff": "500 Hz", "Res": 0.2}
    )
    assert calls[0][0] == "batch"
    assert [c["type"] for c in calls[0][1]["commands"]] == ["set_chain_device_parameter"] * 2

    # Validation errors fail before sending anything
    calls.clear()
    for bad_kwargs in (
        {"parameter": "Mix"},
        {"value": 0.5},
        {"parameter": "Mix", "value": 0.5, "values": {"Mix": 0.5}},
        {"values": {}},
        {"values": {f"p{i}": 0.1 for i in range(129)}},
        {"values": {"  ": 0.5}},
        {"values": {"Mix": float("nan")}},
        {"values": {"Mix": True}},
        {"chain_index": 0, "values": {"Mix": 0.5}},
    ):
        with pytest.raises(ValueError):
            devices.set_device_parameter(0, 0, **bad_kwargs)
    assert calls == []

    # load_browser_item forwards optional device_index on all track types
    calls.clear()
    devices.load_browser_item("plugin:one", track_index=1, device_index=0)
    devices.load_browser_item("plugin:two", track_index=0, track_type="return", device_index=1)
    devices.load_browser_item("plugin:three", track_type="master", device_index=-1)
    assert calls == [
        ("load_browser_item", {"track_index": 1, "item_uri": "plugin:one", "device_index": 0}),
        ("load_device_to_return", {"return_index": 0, "item_uri": "plugin:two", "device_index": 1}),
        ("load_device_to_master", {"item_uri": "plugin:three", "device_index": -1}),
    ]


def test_qa_polish_notation_oob_simpler_chain_and_inspect_als_filter(monkeypatch):
    from ableton_live_mcp.tools import offline

    conn, calls = _recorder()
    monkeypatch.setattr(clips, "get_ableton_connection", lambda: conn)
    monkeypatch.setattr(devices, "get_ableton_connection", lambda: conn)

    # write_clip_notation warns when explicit length clips trailing notes
    oob = clips.write_clip_notation(0, 0, "1|1 C3 d1\n2|1 E3 d1", length=4.0)
    assert oob["out_of_bounds_count"] == 1
    assert "warning" in oob

    # Simpler tools forward optional chain_index + chain_device_index
    calls.clear()
    devices.set_simpler_playback_mode(0, 0, 1, chain_index=0, chain_device_index=0)
    devices.replace_simpler_sample(0, 0, "/tmp/kick.wav", chain_index=0, chain_device_index=0)
    assert calls == [
        (
            "set_simpler_playback_mode",
            {
                "track_index": 0,
                "device_index": 0,
                "mode": 1,
                "chain_index": 0,
                "chain_device_index": 0,
            },
        ),
        (
            "replace_simpler_sample",
            {
                "track_index": 0,
                "device_index": 0,
                "path": "/tmp/kick.wav",
                "chain_index": 0,
                "chain_device_index": 0,
            },
        ),
    ]

    # inspect_als honors track_index filtering on view="tracks" and view="details"
    fake_data = {
        "path": "/tmp/test.als",
        "creator": "Ableton Live 12.4.16",
        "minor_version": "12.0",
        "tempo": 120.0,
        "time_signature": "4/4",
        "scenes": [],
        "locators": [],
        "tracks": [
            {
                "index": 0,
                "kind": "midi",
                "name": "Keys",
                "muted": False,
                "soloed": False,
                "devices": [],
                "clips": [],
                "note_count": 0,
                "volume": 0.85,
                "pan": 0.0,
                "automation_lanes": 0,
            },
            {
                "index": 1,
                "kind": "midi",
                "name": "Bass",
                "muted": False,
                "soloed": False,
                "devices": [],
                "clips": [],
                "note_count": 0,
                "volume": 0.7,
                "pan": 0.0,
                "automation_lanes": 1,
            },
        ],
    }
    monkeypatch.setattr(offline, "_load", lambda *a, **kw: (fake_data, None))
    details = offline.inspect_als("/tmp/test.als", view="details", track_index=1)
    assert [t["name"] for t in details["tracks"]] == ["Bass"]
    tracks_view = offline.inspect_als("/tmp/test.als", view="tracks", track_index=0)
    assert [t["name"] for t in tracks_view["tracks"]] == ["Keys"]
    with pytest.raises(ValueError, match="No track at index 9"):
        offline.inspect_als("/tmp/test.als", view="details", track_index=9)

    # describe_device KB matches Live 12 real parameter names
    eq = device_kb.describe_device("EQ Eight")
    assert any(p["name"] == "1 Q A" for p in eq["params"])
    util = device_kb.describe_device("Utility")
    assert any(p["name"] == "Output" for p in util["params"])


def test_patch_201_genre_humanize_and_batch_notation_validation(monkeypatch):
    from ableton_live_mcp.tools import generators, generators_advanced

    seen = {}

    def fake_voice(chords, **kwargs):
        seen.update(kwargs)
        return [{"pitch": 60, "start_time": 0.0, "duration": 1.0, "velocity": 80}]

    monkeypatch.setattr(generators_advanced, "voice_progression", fake_voice)
    monkeypatch.setattr(generators, "_write_clip", lambda *a, **kw: 1)
    generators.generate_chords(0, 0, mode="genre", genre="lofi", humanize=0)
    assert seen["humanize"] == 0

    conn, _ = _recorder()
    monkeypatch.setattr(session, "get_ableton_connection", lambda: conn)
    with pytest.raises(ValueError, match="track_index"):
        session.batch_commands([{"type": "write_clip_notation", "params": {"notation": "1|1 C3"}}])
    with pytest.raises(ValueError, match="track_index"):
        session.batch_commands(
            [
                {
                    "type": "write_clip_notation",
                    "params": {"notation": "1|1 C3", "track_index": None, "clip_index": 0},
                }
            ]
        )
