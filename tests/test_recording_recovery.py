import copy
import threading
from types import SimpleNamespace

import pytest

from ableton_live_mcp.cancellation import ToolCancelled, operation_scope
from ableton_live_mcp.cancellation import cancellable_wait as real_wait
from ableton_live_mcp.tools import audio


class FakeConnection:
    def __init__(self, failure=None):
        self.failure = failure
        self.failed = False
        self.commands = []
        self.state = {
            "tempo": 120.0,
            "is_playing": False,
            "record_mode": False,
            "current_song_time": 2.0,
        }
        self.tracks = [{"index": 0, "id": "session:original", "armed": False}]
        self.receipts = {}

    def require_capability(self, capability):
        pass

    def send_command(self, command, params=None, **kwargs):
        params = params or {}
        self.commands.append((command, dict(params)))
        result = {}
        if "expected_track_id" in params:
            assert self.tracks[params["track_index"]]["id"] == params["expected_track_id"]
        if command == "get_session_info":
            return dict(self.state)
        if command == "get_session_snapshot":
            return {"tracks": copy.deepcopy(self.tracks)}
        if command == "create_audio_track":
            self.tracks.append({"index": 1, "id": "session:bounce", "armed": False})
            result = {"index": 1, "id": "session:bounce"}
            self.receipts[kwargs["operation_id"]] = {
                "state": "completed",
                "response": {"result": result},
            }
        if command == "get_operation_status":
            return self.receipts.get(params["operation_id"], {"state": "unknown_or_expired"})
        if command == "set_track_arm":
            self.tracks[params["track_index"]]["armed"] = params["arm"]
        if command == "set_current_song_time":
            self.state["current_song_time"] = params["time"]
            result = {"confirmed": True}
        if command == "set_record_mode":
            self.state["record_mode"] = params["enabled"]
        if command == "set_loop":
            self.state["loop_start"] = params["start"]
            self.state["loop_length"] = params["length"]
            self.state["loop"] = params["enabled"]
            result = {
                "loop_start": params["start"],
                "loop_length": params["length"],
                "loop": params["enabled"],
                "confirmed": True,
            }
        if command == "start_playback":
            self.state["is_playing"] = True
            result = {"confirmed": True}
        if command == "stop_playback":
            self.state["is_playing"] = False
            result = {"confirmed": True}
        if command == "get_arrangement_clips":
            result = {"clips": [{"is_audio_clip": True, "file_path": "/tmp/bounce.wav"}]}
        if command == "get_recording_bounds":
            assert params["recording_track_id"] == "session:bounce"
            result = {
                "confirmed": True,
                "file_path": "/tmp/bounce.wav",
                "raw_file_path": "/tmp/bounce.wav",
                "sample_length": 88200,
                "sample_rate": 44100,
                "start_time": 4,
                "start_marker": 0,
                "warp_markers": [
                    {"beat_time": 0, "sample_time": 0},
                    {"beat_time": 1, "sample_time": 0.5},
                ],
            }
        if command == "delete_track":
            assert self.tracks[params["track_index"]]["id"] == "session:bounce"
            self.tracks.pop(params["track_index"])
        if command == self.failure and not self.failed:
            self.failed = True
            # Emulate a user reorder before recovery; the old index is unsafe.
            self.tracks.reverse()
            for i, track in enumerate(self.tracks):
                track["index"] = i
            raise RuntimeError("simulated lost acknowledgement")
        return result


def _setup_recording(monkeypatch, *, failure=None, on_wait=None, cls=FakeConnection):
    conn = cls(failure) if cls is FakeConnection else cls()
    monkeypatch.setattr(audio, "get_ableton_connection", lambda: conn)
    if on_wait is not None:
        monkeypatch.setattr(audio, "cancellable_wait", on_wait)
    else:
        monkeypatch.setattr(
            audio, "cancellable_wait", lambda _: conn.state.update(current_song_time=8.0)
        )
    return conn


def test_capture_deadline_retains_partial_audio_and_reports_raw_path(monkeypatch):
    conn = _setup_recording(
        monkeypatch, on_wait=lambda _: conn.state.update(current_song_time=5, tempo=60)
    )
    clock = iter([0.0, 100.0])
    monkeypatch.setattr(audio, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    with pytest.raises(RuntimeError, match="bounded capture time") as caught:
        audio.record_section(4, 8)
    recovery = caught.value.details["recording_recovery"]
    assert not recovery["cleaned_up"] and recovery["raw_file_path"] == "/tmp/bounce.wav"
    assert recovery["transport_recovery"]["confirmed_stopped"]
    assert len(conn.tracks) == 2 and not conn.tracks[1]["armed"]
    assert not any(name == "delete_track" for name, _ in conn.commands)


def test_persistent_ownership_conflict_has_an_explicit_still_recording_error(monkeypatch):
    def intervene(_):
        conn.tracks[0]["armed"] = True
        conn.state["current_song_time"] = 8

    conn = _setup_recording(monkeypatch, on_wait=intervene)
    send = conn.send_command

    def guarded(name, params=None, **kwargs):
        if conn.tracks[0]["armed"] and (
            (name == "set_record_mode" and params["enabled"] is False) or name == "stop_playback"
        ):
            raise RuntimeError("Recording ownership changed; global transport was left untouched")
        return send(name, params, **kwargs)

    monkeypatch.setattr(conn, "send_command", guarded)
    with pytest.raises(RuntimeError, match="Live is still recording") as caught:
        audio.record_section(4, 8)
    recovery = caught.value.details["recording_recovery"]
    assert not recovery["transport_recovery"]["confirmed_stopped"]
    assert recovery["transport_recovery"]["record_mode"] is True
    assert conn.tracks[0]["armed"] and not conn.tracks[1]["armed"]
    assert not recovery["cleaned_up"] and recovery["raw_file_path"]


@pytest.mark.parametrize(
    "failure",
    [
        "create_audio_track",
        "set_track_name",
        "set_track_routing",
        "set_track_monitoring",
        "set_track_arm",
        "set_current_song_time",
        "set_record_mode",
        "start_playback",
    ],
)
def test_failure_recovers_only_owned_track(monkeypatch, failure):
    conn = _setup_recording(monkeypatch, failure=failure)
    with pytest.raises(RuntimeError, match="simulated"):
        audio.record_section(4, 8)
    assert [track["id"] for track in conn.tracks] == ["session:original"]
    assert conn.state["record_mode"] is False
    assert conn.state["is_playing"] is False


@pytest.mark.parametrize("mode", ["clip_read_failed", "clip_not_exposed"])
def test_completed_take_retained_when_clip_discovery_fails(monkeypatch, mode):
    conn = _setup_recording(
        monkeypatch, failure="get_arrangement_clips" if mode == "clip_read_failed" else None
    )
    send = conn.send_command

    def command(name, params=None, **kwargs):
        result = send(name, params, **kwargs)
        if name == "get_arrangement_clips" and mode == "clip_not_exposed":
            return {"clips": []}
        return result

    monkeypatch.setattr(conn, "send_command", command)
    with pytest.raises(RuntimeError) as caught:
        audio.record_section(4, 8)
    retained = next(t for t in conn.tracks if t["id"] == "session:bounce")
    assert not retained["armed"]
    assert {t["id"] for t in conn.tracks} == {"session:original", "session:bounce"}
    recovery = caught.value.details["recording_recovery"]
    assert recovery["cleaned_up"] is False
    assert recovery["track_id"] == "session:bounce"
    assert recovery["cleanup_skipped_reason"]
    assert recovery["transport_recovery"]["confirmed_stopped"]
    assert not recovery["cleanup_errors"]
    assert not any(name == "delete_track" for name, _ in conn.commands)


def test_retained_track_is_disarmed_after_success(monkeypatch):
    monkeypatch.setattr(
        audio,
        "extract_recording",
        lambda *args: {
            "file_path": "/tmp/bounce-cropped.wav",
            "sample_length": 88200,
            "sample_rate": 44100,
            "source_start_sample": 2000,
            "source_end_sample": 90200,
        },
    )
    conn = _setup_recording(monkeypatch)
    result = audio.record_section(4, 8, cleanup=False)
    assert result["file_path"] == "/tmp/bounce-cropped.wav"
    assert result["raw_file_path"] == "/tmp/bounce.wav"
    assert result["capture"]["duration_seconds"] == 2
    assert conn.tracks[1]["armed"] is False
    assert conn.state == {
        "tempo": 120.0,
        "is_playing": False,
        "record_mode": False,
        "current_song_time": 8.0,
    }


def test_extraction_failure_returns_raw_take_and_retains_disarmed_track(monkeypatch):
    conn = _setup_recording(monkeypatch, failure="get_recording_bounds")
    result = audio.record_section(4, 8)
    assert result["file_path"] == result["raw_file_path"] == "/tmp/bounce.wav"
    assert result["capture"]["cropped"] is False and result["warning"]
    assert not result["cleaned_up"]
    assert next(t for t in conn.tracks if t["id"] == "session:bounce")["armed"] is False
    assert not conn.state["is_playing"] and not conn.state["record_mode"]


def test_tempo_change_keeps_raw_take_instead_of_claiming_exact_delivery(monkeypatch):
    conn = _setup_recording(
        monkeypatch, on_wait=lambda _: conn.state.update(current_song_time=8, tempo=90)
    )
    monkeypatch.setattr(
        audio,
        "extract_recording",
        lambda *a, **kw: pytest.fail("No exact extraction after tempo change"),
    )
    result = audio.record_section(4, 8)
    assert result["capture"]["cropped"] is False and "Tempo changed" in result["capture"]["reason"]
    assert not result["cleaned_up"] and len(conn.tracks) == 2


def test_cancel_after_recording_finishes_keeps_the_disarmed_take(monkeypatch):
    conn = _setup_recording(monkeypatch)

    def cancel(*args, **kwargs):
        raise ToolCancelled("late cancellation")

    monkeypatch.setattr(audio, "extract_recording", cancel)
    with pytest.raises(ToolCancelled) as error:
        audio.record_section(4, 8)
    assert len(conn.tracks) == 2 and not conn.tracks[1]["armed"]
    assert error.value.details["recording_recovery"]["raw_file_path"] == "/tmp/bounce.wav"
    assert not conn.state["is_playing"] and not conn.state["record_mode"]


def test_refuses_other_armed_tracks_before_mutation(monkeypatch):
    conn = _setup_recording(monkeypatch)
    conn.tracks[0]["armed"] = True
    with pytest.raises(ValueError, match="Disarm"):
        audio.record_section(4, 8)
    assert all(command.startswith("get_") for command, _ in conn.commands)


@pytest.mark.parametrize("loop_start,loop_length,start,end", [(4, 4, 4, 8), (0, 4, 2, 6)])
def test_loop_wrap_is_rejected_when_disable_loop_false(
    monkeypatch, loop_start, loop_length, start, end
):
    conn = _setup_recording(monkeypatch)
    conn.state.update(loop=True, loop_start=loop_start, loop_length=loop_length)
    with pytest.raises(ValueError, match="loop would wrap"):
        audio.record_section(start, end, disable_loop=False)
    assert all(command.startswith("get_") for command, _ in conn.commands)


def test_wrapping_loop_is_disabled_during_capture_and_restored_after(monkeypatch):
    monkeypatch.setattr(
        audio,
        "extract_recording",
        lambda *args: {
            "file_path": "/tmp/bounce-cropped.wav",
            "sample_length": 88200,
            "sample_rate": 44100,
            "source_start_sample": 0,
            "source_end_sample": 88200,
        },
    )
    conn = _setup_recording(monkeypatch)
    conn.state.update(loop=True, loop_start=4.0, loop_length=4.0)
    result = audio.record_section(4, 8)
    assert result["loop_restored"] is True
    assert conn.state["loop"] is True
    loop_calls = [params["enabled"] for cmd, params in conn.commands if cmd == "set_loop"]
    assert loop_calls == [False, True]

    # Also restores loop on mid-setup failure.
    conn2 = _setup_recording(monkeypatch, failure="start_playback")
    conn2.state.update(loop=True, loop_start=4.0, loop_length=4.0)
    with pytest.raises(RuntimeError, match="simulated"):
        audio.record_section(4, 8)
    assert conn2.state["loop"] is True


def test_lost_final_ack_stops_playback_beyond_capture_range(monkeypatch):
    class LostAck(FakeConnection):
        lost = False

        def send_command(self, command, params=None, **kwargs):
            result = super().send_command(command, params, **kwargs)
            if command == "set_record_mode" and params["enabled"] is False and not self.lost:
                self.lost = True
                self.state["current_song_time"] = 38.0
                raise RuntimeError("lost final acknowledgement")
            return result

    conn = _setup_recording(monkeypatch, cls=LostAck)
    with pytest.raises(RuntimeError, match="lost final") as error:
        audio.record_section(4, 8)
    assert conn.state["is_playing"] is False
    assert conn.state["record_mode"] is False
    assert error.value.details["recording_recovery"]["transport_recovery"]["confirmed_stopped"]
    assert not error.value.details["recording_recovery"]["cleaned_up"]
    assert error.value.details["recording_recovery"]["raw_file_path"] == "/tmp/bounce.wav"
    assert len(conn.tracks) == 2 and not conn.tracks[1]["armed"]


def test_unconfirmed_stop_is_retried_and_failure_is_reported(monkeypatch):
    class LateStop(FakeConnection):
        stops = 0
        always_fail = False

        def send_command(self, command, params=None, **kwargs):
            if command == "stop_playback":
                self.stops += 1
                if self.stops == 1 or self.always_fail:
                    self.state["current_song_time"] += 5
                    return {"confirmed": False}
            return super().send_command(command, params, **kwargs)

    for always_fail in (False, True):
        conn = _setup_recording(monkeypatch, cls=LateStop)
        conn.always_fail = always_fail
        with pytest.raises(RuntimeError, match="not confirmed") as error:
            audio.record_section(4, 8)
        assert conn.stops == 2
        recovery = error.value.details["recording_recovery"]
        assert not recovery["cleaned_up"] and len(conn.tracks) == 2
        assert not conn.tracks[1]["armed"]
        assert recovery["raw_file_path"] == "/tmp/bounce.wav"
        assert recovery["transport_recovery"]["is_playing"] is always_fail
        if always_fail:
            assert "Playback stop was not confirmed" in recovery["cleanup_errors"]


@pytest.mark.parametrize("failure", ["record_off_guard", "record_off_cancel", "stop_ack"])
def test_requested_end_keeps_take_through_stop_window_failures(monkeypatch, failure):
    conn = _setup_recording(monkeypatch)
    send = conn.send_command
    failed = False

    def command(name, params=None, **kwargs):
        nonlocal failed
        at_off = name == "set_record_mode" and params["enabled"] is False
        at_stop = name == "stop_playback"
        if not failed and (
            (at_off and failure != "stop_ack") or (at_stop and failure == "stop_ack")
        ):
            failed = True
            if failure == "record_off_cancel":
                raise ToolCancelled("cancel during stopping")
            if failure == "record_off_guard":
                raise ValueError("recording owner guard refused")
            send(name, params, **kwargs)
            raise RuntimeError("lost stop acknowledgement")
        return send(name, params, **kwargs)

    monkeypatch.setattr(conn, "send_command", command)
    with pytest.raises((RuntimeError, ValueError)) as caught:
        audio.record_section(4, 8)
    result = caught.value.details["recording_recovery"]
    assert failed and len(conn.tracks) == 2 and not conn.tracks[1]["armed"]
    assert not result["cleaned_up"] and result["raw_file_path"] == "/tmp/bounce.wav"
    assert result["transport_recovery"]["confirmed_stopped"]
    assert not any(name == "delete_track" for name, _ in conn.commands)


def test_early_cancellation_still_cleans_owned_temporary_track(monkeypatch):
    def cancel(_):
        raise ToolCancelled("before requested end")

    conn = _setup_recording(monkeypatch, on_wait=cancel)
    with pytest.raises(ToolCancelled) as caught:
        audio.record_section(4, 8)
    assert [t["id"] for t in conn.tracks] == ["session:original"]
    assert caught.value.details["recording_recovery"]["cleaned_up"]


@pytest.mark.parametrize("position", [6.0, 100.0])
def test_manual_seek_is_never_rewound_by_recovery(monkeypatch, position):
    def stop_and_seek(_):
        conn.state.update(current_song_time=position, is_playing=False, record_mode=False)
        raise ToolCancelled("user cancelled")

    conn = _setup_recording(monkeypatch, on_wait=stop_and_seek)
    with pytest.raises(ToolCancelled):
        audio.record_section(4, 8, cleanup=False)
    assert conn.state["current_song_time"] == position
    assert conn.tracks[1]["armed"] is False
    assert [
        params["time"] for command, params in conn.commands if command == "set_current_song_time"
    ] == [4]


def test_long_capture_polls_to_completion_and_rejects_overlap(monkeypatch):
    started_wait = threading.Event()
    release_end = threading.Event()

    def gated_wait(seconds):
        if release_end.is_set():
            conn.state["current_song_time"] = 200.0
            real_wait(min(seconds, 0.01))
            return
        if conn.state.get("is_playing"):
            conn.state["current_song_time"] = 50.0
            started_wait.set()
        real_wait(min(seconds, 0.01))

    monkeypatch.setattr(
        audio,
        "extract_recording",
        lambda *args: {
            "file_path": "/tmp/long-cropped.wav",
            "sample_length": 4410000,
            "sample_rate": 44100,
            "source_start_sample": 0,
            "source_end_sample": 4410000,
        },
    )
    conn = _setup_recording(monkeypatch, on_wait=gated_wait)
    orig_send = conn.send_command

    def send_long(command, params=None, **kwargs):
        res = orig_send(command, params, **kwargs)
        if command == "get_recording_bounds":
            res["sample_length"] = 4410000
            res["start_time"] = 0
            res["warp_markers"] = [
                {"beat_time": 0, "sample_time": 0},
                {"beat_time": 200, "sample_time": 100.0},
            ]
        return res

    monkeypatch.setattr(conn, "send_command", send_long)
    conn.state.update(loop=True, loop_start=0.0, loop_length=16.0)

    # 200 beats at 120 BPM = 100s > wait_seconds=0.05 -> returns live job handle.
    first = audio.record_section(0, 200, wait_seconds=0.05)
    assert first["status"] == "recording"
    job_id = first["job_id"]
    assert started_wait.wait(2.0)

    # Second concurrent capture is refused before touching Live.
    with pytest.raises(ValueError, match="already recording"):
        audio.record_section(0, 8)

    # Mid-flight poll reports progress without blocking past wait_seconds.
    mid = audio.record_section(job_id=job_id, wait_seconds=0.02)
    assert mid["status"] == "recording" and mid["progress"] == pytest.approx(0.25, abs=0.01)

    # Release recording to finish and collect final cropped WAV + loop restore.
    release_end.set()
    done = audio.record_section(job_id=job_id, wait_seconds=5.0)
    assert done["status"] == "completed" and done["job_id"] == job_id
    assert done["file_path"] == "/tmp/long-cropped.wav"
    assert done["loop_restored"] is True and conn.state["loop"] is True
    assert [t["id"] for t in conn.tracks] == ["session:original"]


def test_background_capture_cancel_and_shutdown_drain(monkeypatch):
    def hold_wait(seconds):
        real_wait(min(seconds, 0.02))

    conn = _setup_recording(monkeypatch, on_wait=hold_wait)
    conn.state.update(loop=True, loop_start=0.0, loop_length=16.0)

    # Explicit cancel via job_id cleans up temp track and restores loop.
    started = audio.record_section(0, 200, wait_seconds=0.02)
    assert started["status"] == "recording"
    cancelled = audio.record_section(job_id=started["job_id"], cancel=True)
    assert cancelled["status"] == "cancelled"
    assert cancelled["recording_recovery"]["cleaned_up"] is True
    assert cancelled["recording_recovery"]["loop_restored"] is True
    assert conn.state["is_playing"] is False and conn.state["record_mode"] is False
    assert [t["id"] for t in conn.tracks] == ["session:original"]

    # Shutdown hook cancels and joins an active capture cleanly.
    conn2 = _setup_recording(monkeypatch, on_wait=hold_wait)
    started2 = audio.record_section(0, 200, wait_seconds=0.02)
    assert started2["status"] == "recording"
    audio.drain_capture_jobs()
    assert conn2.state["is_playing"] is False and conn2.state["record_mode"] is False
    assert [t["id"] for t in conn2.tracks] == ["session:original"]

    # Parameter validation guards.
    with pytest.raises(ValueError, match="cancel=true requires job_id"):
        audio.record_section(cancel=True)
    with pytest.raises(ValueError, match="not both"):
        audio.record_section(0, 8, job_id=started["job_id"])
    with pytest.raises(ValueError, match="Unknown or expired"):
        audio.record_section(job_id="rec_missing")


def test_background_capture_edge_cases_and_playhead_stall_cleanup(monkeypatch):
    # snapshot() always reports 'recording' even if status transitions before done.set().
    snap_job = audio._CaptureJob("rec_snap", 0, 100, 50.0, "Resampling")
    snap_job.status = "completed"
    assert snap_job.snapshot()["status"] == "recording"

    # cancel=True on an already-failed job re-raises the error rather than claiming 'cancelled'.
    failed_job = audio._CaptureJob("rec_failed", 0, 100, 50.0, "Resampling")
    failed_job.status = "failed"
    failed_job.error = RuntimeError("Live is still recording")
    failed_job.done.set()
    audio._register_job(failed_job)
    with pytest.raises(RuntimeError, match="Live is still recording"):
        audio.record_section(job_id="rec_failed", cancel=True)

    # cancel=True raises if cleanup thread did not finish before join timeout.
    stuck_job = audio._CaptureJob("rec_stuck", 0, 100, 50.0, "Resampling")
    stuck_job.stop = lambda: None  # simulates join timeout leaving done unset
    audio._register_job(stuck_job)
    try:
        with pytest.raises(RuntimeError, match="cleanup did not finish"):
            audio.record_section(job_id="rec_stuck", cancel=True)
    finally:
        stuck_job.done.set()

    # wait_seconds=0 with an already-cancelled caller must not spawn an orphan background job.
    conn0 = _setup_recording(monkeypatch)
    cancel_evt = threading.Event()
    orig_snap = conn0.send_command

    def cancel_after_snap(command, params=None, **kwargs):
        res = orig_snap(command, params, **kwargs)
        if command == "get_session_snapshot":
            cancel_evt.set()
        return res

    monkeypatch.setattr(conn0, "send_command", cancel_after_snap)
    with operation_scope(cancel_evt):
        with pytest.raises(ToolCancelled):
            audio.record_section(0, 200, wait_seconds=0)
    assert all(j.done.is_set() for j in audio._JOBS.values())

    # Playhead stall (Audio Engine off) aborts early and cleans up empty Bounce track.
    monkeypatch.setattr(audio, "STALL_TIMEOUT_SECONDS", 0.05)

    def stalled_wait(seconds):
        real_wait(min(seconds, 0.015))

    conn_stall = _setup_recording(monkeypatch, on_wait=stalled_wait)
    orig_stall_send = conn_stall.send_command

    def empty_clips_send(command, params=None, **kwargs):
        res = orig_stall_send(command, params, **kwargs)
        if command == "get_arrangement_clips":
            return {"clips": []}
        return res

    monkeypatch.setattr(conn_stall, "send_command", empty_clips_send)
    with pytest.raises(RuntimeError, match="playhead did not advance") as caught:
        audio.record_section(108, 136, wait_seconds=5.0)
    recovery = caught.value.details["recording_recovery"]
    assert recovery["cleaned_up"] is True
    assert [t["id"] for t in conn_stall.tracks] == ["session:original"]

    # If stop is not confirmed on stall, keep Bounce track rather than deleting a live recording.
    conn_unstopped = _setup_recording(monkeypatch, on_wait=stalled_wait)
    orig_unstopped = conn_unstopped.send_command

    def unstopped_send(command, params=None, **kwargs):
        if command == "stop_playback":
            raise RuntimeError("Recording ownership changed")
        res = orig_unstopped(command, params, **kwargs)
        if command == "get_arrangement_clips":
            return {"clips": []}
        return res

    monkeypatch.setattr(conn_unstopped, "send_command", unstopped_send)
    with pytest.raises(RuntimeError, match="playhead did not advance") as caught2:
        audio.record_section(108, 136, wait_seconds=5.0)
    assert caught2.value.details["recording_recovery"]["cleaned_up"] is False
    assert len(conn_unstopped.tracks) == 2
