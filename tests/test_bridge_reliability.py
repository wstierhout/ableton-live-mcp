"""Exercise real bridge dispatch against a simulated, delayed Live main thread."""

import json
import sys
import threading
import time
from types import SimpleNamespace

import pytest


@pytest.fixture(params=["extended", "legacy"])
def midi_clip(request, bridge, monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "Live",
        SimpleNamespace(Clip=SimpleNamespace(MidiNoteSpecification=SimpleNamespace)),
    )
    old_note = SimpleNamespace(pitch=50, start_time=0.0, duration=1.0, velocity=90, mute=False)
    clip = SimpleNamespace(
        name="Phrase", length=4.0, is_midi_clip=True, notes=[old_note], writes=[]
    )

    def clear(*args):
        clip.writes.append("clear")
        clip.notes.clear()

    if request.param == "extended":
        clip.remove_notes_extended = clear
        clip.add_new_notes = lambda notes: clip.notes.extend(notes)
        clip.get_all_notes_extended = lambda: clip.notes
        clip.get_notes_extended = lambda *args: clip.notes
    else:
        fields = ("pitch", "start_time", "duration", "velocity", "mute")
        clip.remove_notes = clear
        clip.set_notes = lambda notes: clip.notes.extend(
            SimpleNamespace(**dict(zip(fields, n))) for n in notes
        )
        clip.get_notes = lambda *args: [tuple(getattr(n, k) for k in fields) for n in clip.notes]
    bridge._song.tracks = [SimpleNamespace(clip_slots=[SimpleNamespace(has_clip=True, clip=clip)])]
    return clip


def test_batch_changes_volume_and_replaces_notes(bridge, bridge_connection, midi_clip):
    volume = SimpleNamespace(value=0.2, min=0.0, max=1.0)
    bridge._song.tracks[0].mixer_device = SimpleNamespace(volume=volume)
    note = {"pitch": 60, "start_time": 0.0, "duration": 1.0, "velocity": 100}
    bridge_connection.send_command(
        "batch",
        {
            "commands": [
                {"type": "set_track_volume", "params": {"track_index": 0, "volume": 0.7}},
                {
                    "type": "add_notes_to_clip",
                    "params": {"track_index": 0, "clip_index": 0, "notes": [note]},
                },
            ]
        },
    )
    observed = bridge_connection.send_command("get_clip_notes", {"track_index": 0, "clip_index": 0})
    assert volume.value == 0.7
    assert [{key: n[key] for key in note} for n in observed["notes"]] == [note]


@pytest.mark.parametrize(
    "command, payload",
    [
        ("add_notes_to_clip", {"notes": [{"pitch": "bad"}]}),
        (
            "edit_notes",
            {"remove": [{"pitch": 50, "start_time": 0}], "add": [{"duration": "bad"}]},
        ),
        ("edit_notes", {"remove": [{"pitch": 50, "start_time": 0}, {"pitch": 60}]}),
    ],
)
def test_invalid_note_edit_preserves_old_contents(bridge, midi_clip, command, payload):
    original = list(midi_clip.notes)
    reply = bridge.dispatch(
        {"type": command, "params": {"track_index": 0, "clip_index": 0, **payload}}
    )
    assert reply["status"] == "error", reply
    assert midi_clip.notes == original
    assert midi_clip.writes == []


def test_automation_prepares_every_point_before_clear(automation):
    original = list(automation.envelope.steps)
    for invalid in ({"time": "bad", "value": 0.8}, {"time": 1, "value": 2}):
        response = automation.dispatch(
            "write_automation", points=[{"time": 0, "value": 0.2}, invalid]
        )
        assert response["status"] == "error", response
        assert automation.envelope.steps == original
        automation.assert_untouched()
    response = automation.dispatch(
        "write_automation", points=[{"time": 0, "value": 0.2}, {"time": 1, "value": 0.8}]
    )
    assert response["status"] == "success", response
    assert [(t, v) for t, _, v in automation.envelope.steps] == [(-1e-6, 0.2), (1.0, 0.8)]


@pytest.mark.parametrize(
    "bad",
    [
        {"type": "load_instrument_or_effect", "params": {"track_index": 0}},
        {"type": "set_tempo", "params": {"tempo": "120"}},
        {"type": "set_tempo", "params": {"tempo": 0}},
        {"type": "set_track_name", "params": {"track_index": -1, "name": "bad"}},
        {"type": "set_track_name", "params": {"track_index": 0, "name": "ok", "typo": 1}},
        {"type": "create_locator", "params": {"time": 16}},
        {"type": "batch_commands", "params": {"commands": []}},
        {"type": "save_set"},
        {"type": "record_section"},
        {
            "type": "add_notes_to_clip",
            "params": {"track_index": 0, "clip_index": 0, "notes": [{"probability": 2}]},
        },
        {
            "type": "clip_operation",
            "params": {
                "track_index": 0,
                "clip_index": 0,
                "op": "duplicate_loop",
                "params": {"typo_key": 5},
            },
        },
        {
            "type": "clip_operation",
            "params": {"track_index": 0, "clip_index": 0, "op": "duplicate_region"},
        },
    ],
)
def test_batch_preflight_makes_no_edits(bridge, bad):
    response = bridge.dispatch(
        {"type": "batch", "params": {"commands": [{"type": "create_midi_track"}, bad]}}
    )
    assert response["status"] == "error"
    assert response["details"]["failed_step"] == 2
    assert response["details"]["completed_count"] == 0
    assert bridge.edits == []


def test_batch_aliases_shapes_and_create_then_target(bridge):
    bridge._create_midi_track = lambda index: bridge.edits.append("create") or {"index": 0}
    bridge._load_browser_item = lambda index, uri: bridge.edits.append((index, uri)) or {}
    bridge._clip_op = lambda *args: bridge.edits.append(args) or {}
    commands = [
        {"type": "create_midi_track"},
        {"type": "load_instrument_or_effect", "params": {"track_index": 0, "uri": "device:x"}},
        {"type": "load_browser_item", "params": {"track_index": 0, "item_uri": "device:y"}},
        {
            "type": "clip_operation",
            "params": {
                "track_index": 0,
                "clip_index": 0,
                "op": "duplicate_region",
                "region_start": 0,
                "region_length": 4,
                "destination_time": 8,
            },
        },
    ]
    response = bridge.dispatch({"type": "batch", "params": {"commands": commands}})
    assert response["status"] == "success", response
    assert bridge.edits == [
        "begin",
        "create",
        (0, "device:x"),
        (0, "device:y"),
        (0, 0, "duplicate_region", {"region_start": 0, "region_length": 4, "destination_time": 8}),
        "end",
    ]


def test_batch_conflict_and_runtime_receipt(bridge, bridge_module):
    with pytest.raises(ValueError, match="Conflicting"):
        bridge._normalize_batch_command(
            {
                "type": "load_instrument_or_effect",
                "params": {"track_index": 0, "uri": "x", "item_uri": "y"},
            }
        )
    bridge._create_midi_track = lambda index: bridge.edits.append("create") or {"index": 0}
    bridge._load_browser_item = lambda *args: (_ for _ in ()).throw(
        bridge_module.CommandFailure("Missing device", {"may_have_applied": False})
    )
    command = {
        "type": "batch",
        "operation_id": "retry-this",
        "params": {
            "commands": [
                {"type": "create_midi_track"},
                {
                    "type": "load_instrument_or_effect",
                    "params": {"track_index": 0, "uri": "missing"},
                },
            ]
        },
    }
    response = bridge.dispatch(command)
    details = response["details"]
    assert details["failed_index"] == 1 and details["failed_step"] == 2
    assert details["completed_count"] == 1
    assert details["may_have_applied"] is True
    assert details["completed_results"][0]["result"] == {"index": 0}
    assert bridge.dispatch(command) == response
    assert bridge.edits.count("create") == 1
    command["params"]["commands"] = [{"type": "create_midi_track"}]
    assert "another command" in bridge.dispatch(command)["message"]


def test_timeout_before_start_never_applies_late(bridge):
    bridge._COMMAND_TIMEOUTS = {"create_midi_track": 0.01}
    bridge._create_midi_track = lambda index: bridge.edits.append("create")
    replies = []
    thread = threading.Thread(
        target=lambda: replies.append(bridge._process_command({"type": "create_midi_track"}))
    )
    thread.start()
    thread.join(1)
    assert replies[0]["details"]["state"] == "cancelled_before_start"
    bridge.pending.pop(0)()
    assert bridge.edits == []


def test_timeout_after_start_reports_uncertain_then_receipt_completes(bridge):
    bridge._COMMAND_TIMEOUTS = {"create_midi_track": 0.01}

    def slow(index):
        time.sleep(0.04)
        return {"index": 0}

    bridge._create_midi_track = slow
    response = bridge.dispatch({"type": "create_midi_track", "operation_id": "slow"})
    assert response["details"]["may_have_applied"] is True
    assert bridge._get_operation_status("slow")["state"] == "completed"


def test_transport_and_locator_wait_for_later_ticks(bridge):
    song = bridge._song
    song.start_playing = lambda: bridge.schedule_message(
        1, lambda: setattr(song, "is_playing", True)
    )
    response = bridge.dispatch({"type": "start_playback"})
    assert response["result"]["confirmed"] is True
    assert response["result"]["playing"] is True
    song.is_playing = False
    song.cue_points = []

    def create_cue():
        bridge.schedule_message(
            1,
            lambda: song.cue_points.append(
                SimpleNamespace(time=song.current_song_time, name="Untitled")
            ),
        )

    song.set_or_delete_cue = create_cue
    response = bridge.dispatch({"type": "create_locator", "params": {"time": 16, "name": "Chorus"}})
    assert response["result"]["confirmed"] is True
    assert song.cue_points[0].time == 16 and song.cue_points[0].name == "Chorus"
    bridge.dispatch({"type": "create_locator", "params": {"time": 16, "name": "Hook"}})
    assert len(song.cue_points) == 1 and song.cue_points[0].name == "Hook"


def test_stale_track_guard_including_bridge_restart(bridge):
    first, second = object(), object()
    bridge._song.tracks = [first, second]
    ids = bridge._snapshot_track_ids(bridge._song.tracks)
    bridge._song.tracks.reverse()
    with pytest.raises(ValueError, match="Stale"):
        bridge._guard_target({"track_index": 0, "expected_track_id": ids[0]})
    assert bridge._guard_target({"track_index": 1, "expected_track_id": ids[0]}) == {
        "track_index": 1
    }
    del bridge._snapshot_scope
    with pytest.raises(ValueError, match="Stale"):
        bridge._guard_target({"track_index": 1, "expected_track_id": ids[0]})


def test_browser_scan_is_bounded_and_reports_partial(bridge):
    leaf = SimpleNamespace(name="Piano", uri="x", is_loadable=True, is_folder=False, is_device=True)
    root = SimpleNamespace(children=[leaf] * 60000)
    bridge.application = lambda: SimpleNamespace(browser=SimpleNamespace(instruments=root))
    result = bridge.dispatch(
        {
            "type": "search_browser",
            "params": {"query": "no match", "category": "instruments", "max_results": 10},
        },
    )["result"]
    assert result["visited"] <= bridge._BROWSER_NODE_LIMIT
    assert result["partial"] is True


def test_seek_does_not_confirm_old_state_and_eventually_times_out(bridge):
    song = bridge._song

    class DelayedSong:
        is_playing = False
        tempo = 120
        current = 2.0

        @property
        def current_song_time(self):
            return self.current

        @current_song_time.setter
        def current_song_time(self, value):
            bridge.schedule_message(
                1, lambda: bridge.schedule_message(1, lambda: setattr(self, "current", value))
            )

    bridge._song = DelayedSong()
    response = bridge.dispatch({"type": "set_current_song_time", "params": {"time": 16}})
    assert response["result"]["confirmed"] is True
    assert response["result"]["observed"]["current_song_time"] == 16
    results = []
    bridge._later_readback(
        lambda: {"playing": False}, lambda value: value["playing"], {"playing": True}, timeout=0
    ).start(lambda result=None, error=None: results.append(result))
    bridge.pending.pop(0)()
    assert results[0]["confirmed"] is False
    assert results[0]["status"] == "requested_unconfirmed"
    bridge._song = song


def test_rack_parameter_matches_top_level_conversion(bridge):
    class Parameter:
        name = "Gain"
        min, max = 0.0, 1.0
        value = 0.5
        is_enabled = True
        is_quantized = False

        def str_for_value(self, value):
            return f"{value * 24 - 12:.3f} dB"

    parameter = Parameter()
    device = SimpleNamespace(name="Utility", parameters=[parameter])
    rack = SimpleNamespace(
        name="Rack", can_have_chains=True, chains=[SimpleNamespace(devices=[device])]
    )
    bridge._get_device = lambda *args: rack
    result = bridge._set_chain_device_parameter(0, 0, 0, 0, "Gain", "2 dB")
    assert result["requested"] == "2 dB"
    assert float(result["display"].split()[0]) == pytest.approx(2.0, abs=0.01)
    result = bridge._set_chain_device_parameter(0, 0, 0, 0, "Gain", 2.0)
    assert result["native"] == 1.0 and result["warning"]
    parameter.is_enabled = False
    with pytest.raises(Exception, match="disabled") as exc_info:
        bridge._set_chain_device_parameter(0, 0, 0, 0, "Gain", 0.0)
    assert exc_info.value.details["may_have_applied"] is False
    assert parameter.value == 1.0


def test_bulk_notes_reports_partial_coverage(bridge):
    note = SimpleNamespace(pitch=60, start_time=0.0, duration=1.0, velocity=100, mute=False)
    clip = SimpleNamespace(is_midi_clip=True, get_all_notes_extended=lambda: [note] * 32005)
    bridge._song.tracks = [
        SimpleNamespace(has_midi_input=True, clip_slots=[SimpleNamespace(has_clip=True, clip=clip)])
    ]
    result = bridge.dispatch({"type": "get_session_notes"})["result"]
    assert len(result["notes"]) == 32000
    assert result["partial"] is True
    assert result["tracks_analyzed"] == 1


def test_recording_guard_preserves_another_tracks_recording(bridge):
    original = SimpleNamespace(can_be_armed=True, arm=False)
    owned = SimpleNamespace(can_be_armed=True, arm=True)
    bridge._song.tracks = [original, owned]
    owner = bridge._snapshot_track_ids(bridge._song.tracks)[1]
    assert bridge._guard_target({"expected_recording_track_id": owner, "enabled": False}) == {
        "enabled": False
    }
    original.arm = True
    with pytest.raises(ValueError, match="ownership changed"):
        bridge._guard_target({"expected_recording_track_id": owner, "enabled": False})
    bridge._song.tracks = [original]
    with pytest.raises(ValueError, match="ownership changed"):
        bridge._guard_target({"expected_recording_track_id": owner, "enabled": False})


def test_browser_reaches_later_roots_and_yields(bridge):
    leaf = SimpleNamespace(
        name="Other", uri="other", is_loadable=True, is_folder=False, is_device=True
    )
    reverb = SimpleNamespace(
        name="Reverb", uri="reverb", is_loadable=True, is_folder=False, is_device=True
    )
    bridge.application = lambda: SimpleNamespace(
        browser=SimpleNamespace(
            sounds=SimpleNamespace(children=[leaf] * 2600),
            audio_effects=SimpleNamespace(children=[reverb]),
        )
    )
    callbacks = []

    def schedule(delay, callback):
        callbacks.append(delay)
        bridge.pending.append(callback)

    bridge.schedule_message = schedule
    result = bridge.dispatch(
        {"type": "search_browser", "params": {"query": "reverb", "max_results": 5}}
    )["result"]
    assert result["matches"] == [{"name": "Reverb", "uri": "reverb", "is_device": True}]
    assert result["partial"] is False
    assert len(callbacks) > 2


@pytest.mark.parametrize("requested,expected", [(200, 200), (2000, 1000), (0, 0)])
def test_browser_legacy_queries_have_bounded_results(bridge, requested, expected):
    leaf = SimpleNamespace(name="Item", uri="x", is_loadable=True, is_folder=False, is_device=True)
    bridge.application = lambda: SimpleNamespace(
        browser=SimpleNamespace(instruments=SimpleNamespace(children=[leaf] * 1100))
    )
    result = bridge.dispatch(
        {"type": "search_browser", "params": {"query": "", "max_results": requested}}
    )["result"]
    assert len(result["matches"]) == expected
    assert result["requested_max_results"] == requested
    assert result["partial"] is True


def test_slow_bulk_reads_continue_on_later_ticks(bridge, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    note = {"pitch": 60, "start_time": 0.0, "duration": 1.0, "velocity": 100}
    clip = SimpleNamespace(is_midi_clip=True)
    bridge._song.tracks = [
        SimpleNamespace(
            has_midi_input=True,
            clip_slots=[SimpleNamespace(has_clip=True, clip=clip) for _ in range(50)],
        )
    ]

    def read_notes(clip, max_notes=None):
        clock[0] += 0.004
        return [dict(note)]

    bridge._read_all_notes = read_notes
    response = bridge.dispatch({"type": "get_session_notes"})
    assert response["result"]["clips_analyzed"] == 50
    assert response["result"]["partial"] is False
    assert clock[0] > 0.05  # The former entire-scan budget must not truncate this.


def test_read_polling_does_not_evict_mutation_receipts(bridge):
    bridge._create_midi_track = lambda index: bridge.edits.append("create") or {"index": 0}
    bridge._get_session_info = lambda: {"tempo": 120}
    command = {"type": "create_midi_track", "operation_id": "edit-X"}
    original = bridge.dispatch(command)
    for index in range(300):
        bridge.dispatch({"type": "get_session_info", "operation_id": f"poll-{index}"})
    assert len(bridge._receipts) == 1
    assert bridge.dispatch(command) == original
    assert bridge.edits == ["create"]


def test_cancelled_queued_attempt_can_retry_without_reviving_old_callback(bridge):
    bridge._COMMAND_TIMEOUTS = {"create_midi_track": 0.01}
    bridge._create_midi_track = lambda index: bridge.edits.append("create") or {}
    command = {"type": "create_midi_track", "operation_id": "retry-cancelled"}
    replies = []
    thread = threading.Thread(target=lambda: replies.append(bridge._process_command(command)))
    thread.start()
    thread.join(1)
    assert replies[0]["details"]["state"] == "cancelled_before_start"
    bridge._COMMAND_TIMEOUTS = {"create_midi_track": 1.0}
    assert bridge.dispatch(command)["status"] == "success"
    assert bridge.edits == ["create"]


def test_large_receipts_do_not_serialize_on_main_thread(bridge, monkeypatch):
    import json

    original = json.dumps

    def checked(*args, **kwargs):
        assert threading.current_thread() is not bridge._main_thread
        return original(*args, **kwargs)

    monkeypatch.setattr(json, "dumps", checked)
    bridge._create_midi_track = lambda index: {"notes": [{}] * 100000}
    result = bridge.dispatch({"type": "create_midi_track", "operation_id": "large"})
    assert result["status"] == "success"
    receipt = bridge._get_operation_status("large")
    assert receipt["response"]["details"] == {"state": "completed", "result_retained": False}


def test_large_failed_receipt_does_not_claim_success(bridge, bridge_module):
    def fail(index):
        raise bridge_module.CommandFailure("Edit failed", {"data": "x" * 70000})

    bridge._create_midi_track = fail
    bridge.dispatch({"type": "create_midi_track", "operation_id": "failed"})
    receipt = bridge._get_operation_status("failed")["response"]
    assert "Operation failed" in receipt["message"]
    assert receipt["details"]["state"] == "failed"


def test_bridge_works_without_crypto_module(bridge, bridge_module, monkeypatch):
    monkeypatch.setattr(bridge_module, "_sha256", None)
    bridge._create_midi_track = lambda index: bridge.edits.append("create") or {}
    command = {"type": "create_midi_track", "operation_id": "no-crypto"}
    first = bridge.dispatch(command)
    assert first["status"] == "success"
    assert bridge.dispatch(command) == first
    assert bridge.edits == ["create"]
    huge = {"type": "create_midi_track", "operation_id": "opaque", "params": {"extra": "x" * 40000}}
    assert bridge.dispatch(huge)["status"] == "success"
    assert bridge.dispatch(huge)["status"] == "error"
    assert bridge.edits == ["create", "create"]


def test_chain_readback_failure_preserves_applied_success_and_numeric_strings(bridge):
    class Parameter:
        min, max, value = 0.0, 1.0, 0.0
        name, is_enabled, is_quantized = "Gain", True, False

        def str_for_value(self, value):
            raise RuntimeError("display unavailable")

    parameter = Parameter()
    device = SimpleNamespace(name="Utility", parameters=[parameter])
    rack = SimpleNamespace(
        name="Rack", can_have_chains=True, chains=[SimpleNamespace(devices=[device])]
    )
    bridge._get_device = lambda *args: rack
    result = bridge._set_chain_device_parameter(0, 0, 0, 0, "Gain", "0.5")
    assert result["native"] == parameter.value == 0.5
    assert result["requested"] == "0.5"
    assert result["display"] is None
    assert "Value applied" in result["warning"]


def test_identity_lookup_scales_linearly_for_hashable_proxy_replacements(bridge):
    comparisons = [0]

    class Track:
        def __init__(self, key):
            self.key = key

        def __hash__(self):
            return self.key

        def __eq__(self, other):
            comparisons[0] += 1
            return self.key == other.key

    original = bridge._snapshot_track_ids([Track(key) for key in range(1000)])
    assert bridge._snapshot_track_ids([Track(key) for key in range(999, -1, -1)]) == original[::-1]
    assert comparisons[0] <= 2000


def test_unhashable_replacement_proxies_keep_their_identity(bridge):
    class Track:
        __hash__ = None

        def __init__(self, key):
            self.key = key

        def __eq__(self, other):
            return self.key == other.key

    first = bridge._snapshot_track_ids([Track(1), Track(2)])
    assert bridge._snapshot_track_ids([Track(2), Track(1)]) == first[::-1]


def test_set_clip_loop_moves_forward_without_inverting_bounds(bridge):
    class StrictClip:
        def __init__(self):
            self._loop_start, self._loop_end = 0.0, 4.0
            self._start_marker, self._end_marker = 0.0, 4.0

        @property
        def loop_start(self):
            return self._loop_start

        @loop_start.setter
        def loop_start(self, value):
            if value >= self._loop_end:
                raise ValueError("loop_start must be before loop_end")
            self._loop_start = value

        @property
        def loop_end(self):
            return self._loop_end

        @loop_end.setter
        def loop_end(self, value):
            if value <= self._loop_start:
                raise ValueError("loop_end must be after loop_start")
            self._loop_end = value

        @property
        def start_marker(self):
            return self._start_marker

        @start_marker.setter
        def start_marker(self, value):
            if value >= self._end_marker:
                raise ValueError("start_marker must be before end_marker")
            self._start_marker = value

        @property
        def end_marker(self):
            return self._end_marker

        @end_marker.setter
        def end_marker(self, value):
            if value <= self._start_marker:
                raise ValueError("end_marker must be after start_marker")
            self._end_marker = value

    clip = StrictClip()
    bridge._get_clip = lambda *args: clip
    reply = bridge.dispatch(
        {
            "type": "set_clip_loop",
            "params": {
                "track_index": 0,
                "clip_index": 0,
                "start": 8.0,
                "end": 12.0,
                "start_marker": 8.0,
                "end_marker": 12.0,
            },
        }
    )
    assert reply["status"] == "success", reply
    assert (clip.loop_start, clip.loop_end, clip.start_marker, clip.end_marker) == (
        8.0,
        12.0,
        8.0,
        12.0,
    )


def test_send_response_rejects_nonfinite_floats(bridge):
    sent = []
    client = SimpleNamespace(sendall=sent.append)
    bridge._send_response(client, {"status": "success", "result": {"peak": float("nan")}})
    reply = json.loads(sent[0].decode("utf-8"))
    assert reply["status"] == "error" and "unserializable" in reply["message"]


def test_batch_allows_rack_variation_with_null_index(bridge):
    stored = []
    rack = SimpleNamespace(store_variation=lambda: stored.append("store"), variation_count=1)
    bridge._get_device = lambda *args: rack
    reply = bridge.dispatch(
        {
            "type": "batch",
            "params": {
                "commands": [
                    {
                        "type": "rack_variation",
                        "params": {
                            "track_index": 0,
                            "device_index": 0,
                            "action": "store",
                            "index": None,
                        },
                    }
                ]
            },
        }
    )
    assert reply["status"] == "success", reply
    assert stored == ["store"]


def test_schedule_main_uses_timer_queue_or_nonzero_delay_fallback(bridge):
    delays = []
    bridge.schedule_message = lambda delay, cb: delays.append(delay) or bridge.pending.append(cb)
    ran = []
    bridge._schedule_main(lambda: ran.append("fallback"))
    assert delays == [1]  # Never 0: ControlSurface.schedule_message(0) stalls ~400 ms.
    bridge.pending.pop(0)()
    assert ran == ["fallback"]

    # When a Live.Base.Timer is active, _drain_main_queue runs one tick's batch only.
    from collections import deque

    bridge._main_queue = deque()
    bridge._main_queue_lock = threading.Lock()
    bridge._dispatch_timer = SimpleNamespace(stop=lambda: None)
    bridge._schedule_main(
        lambda: (ran.append("tick1"), bridge._schedule_main(lambda: ran.append("tick2")))
    )
    bridge._drain_main_queue()
    assert ran == ["fallback", "tick1"]
    bridge._drain_main_queue()
    assert ran == ["fallback", "tick1", "tick2"]


def test_write_midi_clip_creates_resizes_and_rejects_audio(bridge):
    written = []

    class FakeClip:
        def __init__(self, length, midi=True):
            self.name = "Clip"
            self.length = length
            self.is_midi_clip = midi
            self.loop_start = 0.0
            self.loop_end = length
            self.start_marker = 0.0
            self.end_marker = length

    class FakeSlot:
        def __init__(self, clip=None):
            self.clip = clip

        @property
        def has_clip(self):
            return self.clip is not None

        def create_clip(self, length):
            self.clip = FakeClip(length, midi=True)

    bridge._replace_all_notes = lambda clip, notes: written.append((clip.length, len(notes)))
    bridge._read_all_notes = lambda clip, max_notes=None: [{}] * written[-1][1]
    slots = [FakeSlot(), FakeSlot(FakeClip(4.0, midi=True)), FakeSlot(FakeClip(4.0, midi=False))]
    bridge._song.tracks = [SimpleNamespace(clip_slots=slots)]
    note = [{"pitch": 60, "start_time": 0.0, "duration": 1.0, "velocity": 100}]

    r1 = bridge.dispatch(
        {
            "type": "write_midi_clip",
            "params": {"track_index": 0, "clip_index": 0, "length": 8.0, "notes": note},
        }
    )
    assert r1["status"] == "success" and r1["result"]["note_count"] == 1
    assert slots[0].clip.length == 8.0

    r2 = bridge.dispatch(
        {
            "type": "write_midi_clip",
            "params": {"track_index": 0, "clip_index": 1, "length": 16.0, "notes": note},
        }
    )
    assert r2["status"] == "success" and slots[1].clip.loop_end == 16.0

    r3 = bridge.dispatch(
        {
            "type": "write_midi_clip",
            "params": {"track_index": 0, "clip_index": 2, "length": 8.0, "notes": note},
        }
    )
    assert r3["status"] == "error" and "not a confirmed MIDI clip" in r3["message"]


def test_compact_track_info_and_filtered_device_parameters(bridge):
    clip = SimpleNamespace(name="Lead", length=8.0, is_playing=False, is_recording=False)
    slots = [
        SimpleNamespace(has_clip=False, clip=None),
        SimpleNamespace(has_clip=True, clip=clip),
        SimpleNamespace(has_clip=False, clip=None),
    ]
    mixer = SimpleNamespace(
        volume=SimpleNamespace(value=0.85), panning=SimpleNamespace(value=0.0), sends=[]
    )
    params = [
        SimpleNamespace(
            name="Device On",
            value=1.0,
            min=0.0,
            max=1.0,
            is_quantized=True,
            is_enabled=True,
            value_items=("Off", "On"),
            str_for_value=lambda v: "On",
        ),
        SimpleNamespace(
            name="Filter Freq",
            value=0.5,
            min=0.0,
            max=1.0,
            is_quantized=False,
            is_enabled=True,
            str_for_value=lambda v: "1.0 kHz",
        ),
        SimpleNamespace(
            name="Filter Res",
            value=0.2,
            min=0.0,
            max=1.0,
            is_quantized=False,
            is_enabled=True,
            str_for_value=lambda v: "20 %",
        ),
    ]
    device = SimpleNamespace(
        name="Wavetable",
        class_name="InstrumentVector",
        can_have_drum_pads=False,
        can_have_chains=False,
        parameters=params,
    )
    track = SimpleNamespace(
        name="Synth",
        has_audio_input=False,
        has_midi_input=True,
        mute=False,
        solo=False,
        can_be_armed=True,
        arm=False,
        mixer_device=mixer,
        clip_slots=slots,
        devices=[device],
    )
    bridge._song.tracks = [track]
    bridge._get_device_type = lambda d: "instrument"

    compact = bridge.dispatch({"type": "get_track_info", "params": {"track_index": 0}})["result"]
    assert compact["slot_count"] == 3 and compact["empty_slots_omitted"] is True
    assert [s["index"] for s in compact["clip_slots"]] == [1]

    full = bridge.dispatch(
        {"type": "get_track_info", "params": {"track_index": 0, "include_empty_slots": True}}
    )["result"]
    assert full["slot_count"] == 3 and full["empty_slots_omitted"] is False
    assert len(full["clip_slots"]) == 3

    filtered = bridge.dispatch(
        {
            "type": "get_device_parameters",
            "params": {"track_index": 0, "device_index": 0, "query": "filter"},
        }
    )["result"]
    assert filtered["total_parameter_count"] == 3 and filtered["parameter_count"] == 2
    assert [(p["index"], p["name"]) for p in filtered["parameters"]] == [
        (1, "Filter Freq"),
        (2, "Filter Res"),
    ]


def test_device_assembly_and_plugin_state_commands(bridge):
    bridge._get_device_type = lambda d: (
        "rack" if getattr(d, "can_have_chains", False) else "audio_effect"
    )

    class FakeChain:
        def __init__(self, name="Chain"):
            self.name = name
            self.devices = []
            self.in_note = 36
            self.out_note = 60
            self.choke_group = 0

        def insert_device(self, name, index=-1):
            dev = SimpleNamespace(
                name=name, class_name=name, can_have_chains=False, can_have_drum_pads=False
            )
            pos = len(self.devices) if index == -1 else index
            self.devices.insert(pos, dev)
            return dev

    class FakeRack:
        name = "Drum Rack"
        class_name = "DrumGroupDevice"
        can_have_chains = True
        can_have_drum_pads = True

        def __init__(self):
            self.chains = []

        def insert_chain(self, index=-1):
            ch = FakeChain(f"Chain {len(self.chains)}")
            pos = len(self.chains) if index == -1 else index
            self.chains.insert(pos, ch)
            return ch

    class FakeTrack:
        def __init__(self):
            self.devices = []

        def insert_device(self, name, index=-1):
            dev = (
                FakeRack()
                if name == "Drum Rack"
                else SimpleNamespace(
                    name=name, class_name=name, can_have_chains=False, can_have_drum_pads=False
                )
            )
            pos = len(self.devices) if index == -1 else index
            self.devices.insert(pos, dev)
            return dev

    track = FakeTrack()
    bridge._song.tracks = [track]

    def move_device(device, dst_track, target_idx):
        old_idx = track.devices.index(device)
        track.devices.insert(target_idx, device)
        del track.devices[old_idx + (1 if target_idx <= old_idx else 0)]

    bridge._song.move_device = move_device

    r_eq = bridge.dispatch(
        {"type": "insert_device", "params": {"track_index": 0, "device_name": "EQ Eight"}}
    )["result"]
    assert r_eq["index"] == 0 and r_eq["name"] == "EQ Eight"
    r_rack = bridge.dispatch(
        {"type": "insert_device", "params": {"track_index": 0, "device_name": "Drum Rack"}}
    )["result"]
    assert r_rack["index"] == 1

    # Move EQ Eight from 0 -> final index 1 (right of Drum Rack)
    moved = bridge.dispatch(
        {
            "type": "move_device",
            "params": {
                "src_track_index": 0,
                "src_device_index": 0,
                "dst_track_index": 0,
                "dst_device_index": 1,
            },
        }
    )["result"]
    assert moved["new_index"] == 1
    assert [d["name"] for d in moved["devices"]] == ["Drum Rack", "EQ Eight"]

    # Insert a Drum Rack chain with in_note=38 and insert Simpler into it
    chain = bridge.dispatch(
        {
            "type": "insert_rack_chain",
            "params": {"track_index": 0, "device_index": 0, "name": "Snare", "in_note": 38},
        }
    )["result"]
    assert chain["chain_index"] == 0 and chain["name"] == "Snare" and chain["in_note"] == 38
    simpler = bridge.dispatch(
        {
            "type": "insert_device",
            "params": {
                "track_index": 0,
                "device_name": "Simpler",
                "rack_index": 0,
                "chain_index": 0,
            },
        }
    )["result"]
    assert simpler["name"] == "Simpler" and simpler["index"] == 0

    # PluginDevice preset info & switching + editor window
    plugin = SimpleNamespace(
        name="Serum 2",
        class_name="PluginDevice",
        presets=("Init", "Warm Pad", "Acid Lead"),
        selected_preset_index=0,
        is_editor_open=False,
    )
    track.devices.append(plugin)
    info = bridge.dispatch(
        {"type": "get_plugin_info", "params": {"track_index": 0, "device_index": 2}}
    )["result"]
    assert info["selected_preset_name"] == "Init" and info["editor_open"] is False
    updated = bridge.dispatch(
        {
            "type": "set_plugin_state",
            "params": {
                "track_index": 0,
                "device_index": 2,
                "preset_name": "acid",
                "editor_open": True,
            },
        }
    )["result"]
    assert updated["selected_preset_index"] == 2
    assert updated["selected_preset_name"] == "Acid Lead"
    assert updated["editor_open"] is True


def test_invalid_track_type_rejected_by_bridge_and_mcp(bridge):
    import asyncio

    from mcp.server.fastmcp.exceptions import ToolError

    from ableton_live_mcp.app import mcp

    inserted = []
    bridge._song.tracks = [
        SimpleNamespace(devices=[], insert_device=lambda n, *a: inserted.append(n))
    ]
    reply = bridge.dispatch(
        {
            "type": "insert_device",
            "params": {"track_index": 0, "track_type": "returns", "device_name": "Utility"},
        }
    )
    assert reply["status"] == "error" and "track_type" in reply["message"]
    assert inserted == []

    with pytest.raises(ToolError, match="track_type"):
        asyncio.run(
            mcp.call_tool(
                "insert_device",
                {"track_index": 0, "track_type": "returns", "device_name": "Utility"},
            )
        )


def test_recipe_and_setup_session_guard_against_track_reorder(
    bridge, bridge_connection, monkeypatch
):
    from ableton_live_mcp.tools import generators, recipes

    class Track:
        def __init__(self, name):
            self.name = name
            self.devices = []
            self.clip_slots = [SimpleNamespace(has_clip=False, clip=None)]
            self.mixer_device = SimpleNamespace(
                volume=SimpleNamespace(value=0.85, min=0.0, max=1.0),
                panning=SimpleNamespace(value=0.0, min=-1.0, max=1.0),
                sends=[],
            )

    existing = Track("User Vocal")
    bridge._song.tracks = [existing]

    def create_midi(index):
        t = Track(f"MIDI {len(bridge._song.tracks)}")
        bridge._song.tracks.append(t if index == -1 else t)

    def create_audio(index):
        t = Track(f"Audio {len(bridge._song.tracks)}")
        bridge._song.tracks.append(t)

    bridge._song.create_midi_track = create_midi
    bridge._song.create_audio_track = create_audio
    bridge._song.view = SimpleNamespace(selected_track=None)
    bridge._search_browser = lambda *a, **k: {"matches": []}

    reordered = [False]
    orig_send = bridge_connection.send_command

    def racing_send(cmd, params=None):
        res = orig_send(cmd, params)
        if cmd == "batch" and not reordered[0]:
            # Simulate user dragging their track to the end right after track creation.
            if any(
                c.get("type") == "create_midi_track" for c in (params or {}).get("commands", [])
            ):
                reordered[0] = True
                bridge._song.tracks.append(bridge._song.tracks.pop(0))
        return res

    racing_conn = SimpleNamespace(send_command=racing_send)
    monkeypatch.setattr(recipes, "get_ableton_connection", lambda: racing_conn)
    monkeypatch.setattr(generators, "get_ableton_connection", lambda: racing_conn)

    with pytest.raises(Exception, match="Stale track target"):
        recipes.apply_recipe("lofi_beat", key="C", bars=2)
    assert existing.name == "User Vocal"

    # Reset and test setup_session too.
    existing2 = Track("User Bass")
    bridge._song.tracks = [existing2]
    reordered[0] = False
    with pytest.raises(Exception, match="Stale track target"):
        generators.setup_session(120, [{"name": "Synth"}])
    assert existing2.name == "User Bass"


def test_device_preflight_atomic_validation_and_legacy_write_guard(bridge):
    # Batch preflight rejects invalid in_note before earlier set_tempo executes.
    batch_res = bridge.dispatch(
        {
            "type": "batch",
            "params": {
                "commands": [
                    {"type": "set_tempo", "params": {"tempo": 133}},
                    {
                        "type": "insert_rack_chain",
                        "params": {"track_index": 0, "device_index": 0, "in_note": 250},
                    },
                ]
            },
        }
    )
    assert batch_res["status"] == "error" and batch_res["details"]["completed_count"] == 0
    assert bridge._song.tempo == 120

    # Effect Rack rejects Drum Rack chain params BEFORE calling insert_chain.
    effect_rack = SimpleNamespace(
        name="Audio Effect Rack",
        can_have_chains=True,
        can_have_drum_pads=False,
        chains=[],
        insert_chain=lambda *a: effect_rack.chains.append(SimpleNamespace(name="Leaked")),
    )
    # Plugin without is_editor_open validates before mutating preset; whitespace preset rejected.
    plugin = SimpleNamespace(name="Synth", presets=("Init", "Acid"), selected_preset_index=0)
    track0 = SimpleNamespace(devices=[effect_rack, plugin])
    track1 = SimpleNamespace(devices=[])
    bridge._song.tracks = [track0, track1]
    bridge._song.move_device = lambda dev, dst, idx: None  # no-op move fails readback

    r_eff = bridge.dispatch(
        {
            "type": "insert_rack_chain",
            "params": {"track_index": 0, "device_index": 0, "in_note": 36},
        }
    )
    assert r_eff["status"] == "error" and effect_rack.chains == []

    r_ws = bridge.dispatch(
        {
            "type": "set_plugin_state",
            "params": {"track_index": 0, "device_index": 1, "preset_name": "   "},
        }
    )
    assert r_ws["status"] == "error" and plugin.selected_preset_index == 0

    r_atomic = bridge.dispatch(
        {
            "type": "set_plugin_state",
            "params": {
                "track_index": 0,
                "device_index": 1,
                "preset_name": "Acid",
                "editor_open": True,
            },
        }
    )
    assert r_atomic["status"] == "error" and plugin.selected_preset_index == 0

    r_move = bridge.dispatch(
        {
            "type": "move_device",
            "params": {
                "src_track_index": 0,
                "src_device_index": 0,
                "dst_track_index": 1,
                "dst_device_index": 0,
            },
        }
    )
    assert r_move["status"] == "error" and "without observing" in r_move["message"]

    # Legacy write_midi_clip rejects extended expression BEFORE resizing loop_end.
    clip = SimpleNamespace(
        name="Legacy",
        length=4.0,
        is_midi_clip=True,
        loop_start=0.0,
        loop_end=4.0,
        start_marker=0.0,
        end_marker=4.0,
        remove_notes=lambda *a: None,
        set_notes=lambda *a: None,
        get_notes=lambda *a: [],
    )
    bridge._song.tracks = [SimpleNamespace(clip_slots=[SimpleNamespace(has_clip=True, clip=clip)])]
    r_leg = bridge.dispatch(
        {
            "type": "write_midi_clip",
            "params": {
                "track_index": 0,
                "clip_index": 0,
                "length": 16.0,
                "notes": [{"pitch": 60, "start_time": 0.0, "duration": 1.0, "probability": 0.3}],
            },
        }
    )
    assert r_leg["status"] == "error" and clip.loop_end == 4.0


def test_disconnect_rejects_and_wakes_queued_waiters(bridge, bridge_module, monkeypatch):
    from collections import deque

    monkeypatch.setattr(
        bridge_module, "ControlSurface", SimpleNamespace(disconnect=lambda self: None)
    )
    bridge._main_queue = deque()
    bridge._main_queue_lock = threading.Lock()
    bridge._disconnected = False
    stopped = []
    bridge._dispatch_timer = SimpleNamespace(stop=lambda: stopped.append(True))
    bridge.server = None
    bridge.server_thread = None
    bridge.client_threads = []
    bridge.client_sockets = []
    bridge._client_sockets_lock = threading.Lock()
    bridge._COMMAND_TIMEOUTS = {"set_tempo": 5.0}

    replies = []
    worker = threading.Thread(
        target=lambda: replies.append(
            bridge._process_command({"type": "set_tempo", "params": {"tempo": 130}})
        )
    )
    worker.start()
    deadline = time.monotonic() + 1.0
    while len(bridge._main_queue) == 0 and time.monotonic() < deadline:
        time.sleep(0.001)
    assert len(bridge._main_queue) == 1

    t0 = time.monotonic()
    bridge.disconnect()
    worker.join(1.0)
    elapsed = time.monotonic() - t0
    assert not worker.is_alive() and elapsed < 0.5
    assert stopped == [True]
    assert replies[0]["status"] == "error"
    assert replies[0]["details"]["may_have_applied"] is False

    # Post-disconnect commands also fail immediately without queueing.
    after = []
    w2 = threading.Thread(
        target=lambda: after.append(
            bridge._process_command({"type": "set_tempo", "params": {"tempo": 131}})
        )
    )
    w2.start()
    w2.join(1.0)
    assert not w2.is_alive() and after[0]["status"] == "error" and not bridge._main_queue


def test_set_loop_confirms_delayed_live_tick_and_automation_preflight_marks_untouched(
    bridge, automation
):
    song = bridge._song

    class DelayedLoopSong:
        def __init__(self):
            self._loop_start = 0.0
            self._loop_length = 16.0
            self._loop = True

        @property
        def loop_start(self):
            return self._loop_start

        @loop_start.setter
        def loop_start(self, v):
            self._loop_start = v

        @property
        def loop_length(self):
            return self._loop_length

        @loop_length.setter
        def loop_length(self, v):
            self._loop_length = v

        @property
        def loop(self):
            return self._loop

        @loop.setter
        def loop(self, v):
            bridge.schedule_message(1, lambda: setattr(self, "_loop", v))

    bridge._song = DelayedLoopSong()
    res = bridge.dispatch(
        {"type": "set_loop", "params": {"start": 0.0, "length": 80.0, "enabled": False}}
    )
    assert res["status"] == "success", res
    assert res["result"]["confirmed"] is True and res["result"]["loop"] is False
    bridge._song = song

    # Pre-mutation automation failures (missing param or active beat-0 state)
    # must report may_have_applied=False.
    missing = bridge.dispatch(
        {
            "type": "write_automation",
            "params": {
                **automation.target,
                "parameter": "Output",
                "points": [{"time": 0, "value": 0.5}],
            },
        }
    )
    assert missing["status"] == "error" and missing["details"]["may_have_applied"] is False
    automation.parameter.automation_state = 1
    active = automation.dispatch("write_automation", points=[{"time": 0, "value": 0.5}])
    assert active["status"] == "error" and active["details"]["may_have_applied"] is False
    automation.assert_untouched()


def test_chain_device_parameters_and_parameter_error_hints(bridge, bridge_connection, monkeypatch):
    from ableton_live_mcp.tools import devices as device_tools

    class Param:
        def __init__(self, name, value=0.5, enabled=True):
            self.name = name
            self.value = value
            self.min = 0.0
            self.max = 1.0
            self.is_quantized = False
            self.is_enabled = enabled
            self.automation_state = 0

        def str_for_value(self, value):
            return f"{value * 100:.0f} ms"

    simpler = SimpleNamespace(
        name="808 Drifter",
        parameters=[
            Param("Device On", 1.0),
            Param("Glide Mode", 0.0),
            Param("Glide Time", 0.2),
            Param("Transpose", 0.5, enabled=False),
        ],
    )
    rack = SimpleNamespace(
        name="808 Pure",
        can_have_chains=True,
        parameters=[Param("Macro 1", 0.5)],
        chains=[
            SimpleNamespace(
                name="808 Drifter", devices=[SimpleNamespace(name="MPE", parameters=[]), simpler]
            )
        ],
    )
    bridge._song.tracks = [SimpleNamespace(devices=[rack])]
    monkeypatch.setattr(device_tools, "get_ableton_connection", lambda: bridge_connection)

    # Collapsed chain inspection on get_device_parameters supports query filtering.
    found = device_tools.get_device_parameters(
        track_index=0, device_index=0, chain_index=0, chain_device_index=1, query="glide"
    )
    assert found["device"] == "808 Drifter"
    assert found["chain_index"] == 0 and found["chain_device_index"] == 1
    assert found["total_parameter_count"] == 4
    assert [p["name"] for p in found["parameters"]] == ["Glide Mode", "Glide Time"]

    # Partial chain coordinates are rejected before hitting Live.
    with pytest.raises(ValueError, match="chain_index and chain_device_index"):
        device_tools.get_device_parameters(track_index=0, device_index=0, chain_index=0)

    # Missing/disabled/out-of-range parameter lookups report may_have_applied=False + hints.
    miss = bridge.dispatch(
        {
            "type": "set_chain_device_parameter",
            "params": {
                "track_index": 0,
                "device_index": 0,
                "chain_index": 0,
                "chain_device_index": 1,
                "parameter": "Glide",
                "value": 0.4,
            },
        }
    )
    assert miss["status"] == "error"
    assert miss["details"]["may_have_applied"] is False
    assert "Did you mean: Glide Mode, Glide Time?" in miss["message"]

    disabled = bridge.dispatch(
        {
            "type": "set_chain_device_parameter",
            "params": {
                "track_index": 0,
                "device_index": 0,
                "chain_index": 0,
                "chain_device_index": 1,
                "parameter": "Transpose",
                "value": 0.4,
            },
        }
    )
    assert disabled["status"] == "error" and disabled["details"]["may_have_applied"] is False

    bad_chain = bridge.dispatch(
        {
            "type": "set_chain_device_parameter",
            "params": {
                "track_index": 0,
                "device_index": 0,
                "chain_index": 5,
                "chain_device_index": 0,
                "parameter": "Glide Time",
                "value": 0.4,
            },
        }
    )
    assert bad_chain["status"] == "error" and bad_chain["details"]["may_have_applied"] is False

    bad_top = bridge.dispatch(
        {
            "type": "set_device_parameter",
            "params": {
                "track_index": 0,
                "device_index": 9,
                "parameter": "Macro 1",
                "value": 0.4,
            },
        }
    )
    assert bad_top["status"] == "error" and bad_top["details"]["may_have_applied"] is False

    # create_locator preflight refusal while playing reports may_have_applied=False.
    bridge._song.is_playing = True
    loc_err = bridge.dispatch({"type": "create_locator", "params": {"time": 16.0, "name": "Drop"}})
    assert loc_err["status"] == "error" and loc_err["details"]["may_have_applied"] is False
    bridge._song.is_playing = False


def test_set_loop_orders_writes_within_song_length_and_rolls_back_on_error(bridge):
    song = bridge._song

    class BoundedLoopSong:
        def __init__(self, song_length=232.0):
            self.song_length = song_length
            self._loop_start = 0.0
            self._loop_length = 208.0
            self._loop = True

        @property
        def loop_start(self):
            return self._loop_start

        @loop_start.setter
        def loop_start(self, v):
            if v + self._loop_length > self.song_length:
                raise RuntimeError("Cannot set the Loopstart behind the Songlength")
            self._loop_start = v

        @property
        def loop_length(self):
            return self._loop_length

        @loop_length.setter
        def loop_length(self, v):
            if self._loop_start + v > self.song_length:
                raise RuntimeError("Cannot set the Looplength behind the Songlength")
            self._loop_length = v

        @property
        def loop(self):
            return self._loop

        @loop.setter
        def loop(self, v):
            self._loop = v

    bounded = BoundedLoopSong()
    bridge._song = bounded
    try:
        # Moving forward while shrinking (0, 208) -> (144, 8) shrinks length first.
        fwd = bridge.dispatch(
            {"type": "set_loop", "params": {"start": 144.0, "length": 8.0, "enabled": True}}
        )
        assert fwd["status"] == "success", fwd
        assert (bounded.loop_start, bounded.loop_length, bounded.loop) == (144.0, 8.0, True)

        # Moving backward while expanding (144, 8) -> (0, 208) moves start first.
        back = bridge.dispatch(
            {"type": "set_loop", "params": {"start": 0.0, "length": 208.0, "enabled": False}}
        )
        assert back["status"] == "success", back
        assert (bounded.loop_start, bounded.loop_length, bounded.loop) == (0.0, 208.0, False)

        # Genuinely out-of-bounds loop rolls back cleanly and reports may_have_applied=False.
        oob = bridge.dispatch(
            {"type": "set_loop", "params": {"start": 240.0, "length": 8.0, "enabled": True}}
        )
        assert oob["status"] == "error" and oob["details"]["may_have_applied"] is False
        assert (bounded.loop_start, bounded.loop_length, bounded.loop) == (0.0, 208.0, False)
    finally:
        bridge._song = song
