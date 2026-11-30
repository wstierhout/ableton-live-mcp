"""Capture internal audio to a file without the GUI Export dialog.

`record_section` uses only the Live API: it creates a temporary audio track,
routes its input to the master (Resampling) or another track, arms it, and records
the arrangement over a time range in real time. Short captures complete in one
call; longer captures run as a managed background job with bounded long-polling
(`wait_seconds`, default 45 s) so they never hit 60-120 s MCP client timeouts.
"""

import math
import threading
import time
import uuid
from collections import OrderedDict
from typing import Annotated

from mcp.types import ToolAnnotations
from pydantic import Field

from .._capture import extract_recording, sample_bounds
from ..app import mcp
from ..cancellation import (
    ToolCancelled,
    cancellable_wait,
    check_cancelled,
    cleanup_scope,
    operation_scope,
)
from ..connection import get_ableton_connection

# Real-time recording runs at 1x playback speed; cap at 5 minutes so typos do
# not record for hours.
MAX_RECORD_SECONDS = 300.0
DEFAULT_WAIT_SECONDS = 45.0
MAX_WAIT_SECONDS = 90.0
STALL_TIMEOUT_SECONDS = 8.0
_MAX_RETAINED_JOBS = 16
_STOP_JOIN_TIMEOUT = 15.0


class _CaptureJob:
    """Managed background recording job for captures longer than one poll window."""

    def __init__(self, job_id, start_beat, end_beat, duration, source):
        self.id = job_id
        self.start_beat = float(start_beat)
        self.end_beat = float(end_beat)
        self.duration = float(duration)
        self.source = source
        self.started_at = time.monotonic()
        self.current_beat = float(start_beat)
        self.status = "recording"
        self.result = None
        self.error = None
        self.cancel = threading.Event()
        self.done = threading.Event()
        self.thread = None

    def update_beat(self, beat):
        self.current_beat = float(beat)

    def stop(self):
        self.cancel.set()
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=_STOP_JOIN_TIMEOUT)

    def terminal_result(self):
        if self.status == "cancelled":
            recovery = getattr(self.error, "details", {}).get("recording_recovery", {})
            return {"status": "cancelled", "job_id": self.id, "recording_recovery": recovery}
        if self.error is not None:
            raise self.error
        return {"status": "completed", "job_id": self.id, **self.result}

    def snapshot(self):
        beat = self.current_beat
        span = max(1e-9, self.end_beat - self.start_beat)
        progress = max(0.0, min(1.0, (beat - self.start_beat) / span))
        elapsed = max(0.0, time.monotonic() - self.started_at)
        remaining = max(0.0, self.duration * (1.0 - progress))
        return {
            "status": "recording",
            "job_id": self.id,
            "source": self.source,
            "start_beat": self.start_beat,
            "end_beat": self.end_beat,
            "current_beat": round(beat, 3),
            "progress": round(progress, 3),
            "elapsed_seconds": round(elapsed, 1),
            "expected_seconds": round(self.duration, 1),
            "remaining_seconds": round(remaining, 1),
            "next_action": (
                f"Call record_section(job_id='{self.id}') to wait for completion, "
                f"or record_section(job_id='{self.id}', cancel=true) to abort cleanly."
            ),
        }


_JOBS_LOCK = threading.Lock()
_JOBS: OrderedDict[str, _CaptureJob] = OrderedDict()


def _raise_if_active_locked() -> None:
    for existing in _JOBS.values():
        if not existing.done.is_set():
            raise ValueError(
                f"Capture job '{existing.id}' is already recording; "
                "poll it with job_id or cancel it first"
            )


def _register_job(job: _CaptureJob) -> None:
    with _JOBS_LOCK:
        _raise_if_active_locked()
        _JOBS[job.id] = job
        while len(_JOBS) > _MAX_RETAINED_JOBS:
            oldest_key = next((k for k, v in _JOBS.items() if v.done.is_set()), None)
            if oldest_key is None:
                break
            del _JOBS[oldest_key]


def _get_job(job_id: str) -> _CaptureJob:
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
    if job is None:
        raise ValueError(f"Unknown or expired capture job_id '{job_id}'")
    return job


def drain_capture_jobs() -> None:
    """Cancel and join any active background capture job on server shutdown."""
    with _JOBS_LOCK:
        active = [job for job in _JOBS.values() if not job.done.is_set()]
    for job in active:
        job.stop()


mcp.register_shutdown_hook(drain_capture_jobs)


def _execute_record_section(
    conn,
    before,
    tempo,
    duration,
    start_beat,
    end_beat,
    source,
    cleanup,
    will_disable_loop,
    check_loop,
    progress_cb=None,
) -> dict:
    creation_id = uuid.uuid4().hex
    owned_id = None
    saved_loop = None
    recording_requested = playback_requested = False
    result = {"source": source, "cleanup_errors": []}
    failure = None
    retain_raw_track = False
    reached_end = False
    recording_started = False
    playhead_moved = False
    tempo_changed = False

    def target():
        current = conn.send_command("get_session_snapshot")
        track = next((t for t in current.get("tracks", []) if t.get("id") == owned_id), None)
        if track is None:
            raise RuntimeError("The bounce track was removed; no other track will be edited")
        return {"track_index": track["index"], "expected_track_id": owned_id}

    def owned(command, **params):
        return conn.send_command(command, {**target(), **params})

    def transport(command, **params):
        return conn.send_command(command, {"expected_recording_track_id": owned_id, **params})

    try:
        if will_disable_loop:
            loop_start = float(before.get("loop_start", 0.0))
            loop_length = float(before.get("loop_length", 16.0))
            loop_reply = conn.send_command(
                "set_loop", {"start": loop_start, "length": loop_length, "enabled": False}
            )
            saved_loop = (loop_start, loop_length)
            # Tolerate pre-confirmed bridges where song.loop settles on the next Live tick.
            if loop_reply.get("loop") is not False:
                cancellable_wait(0.05)
        created = conn.send_command("create_audio_track", {"index": -1}, operation_id=creation_id)
        owned_id = created.get("id")
        if not owned_id:
            raise RuntimeError("Bridge did not return a stable bounce-track identity")
        result.update({"track_index": created["index"], "track_id": owned_id})
        owned("set_track_name", name="Bounce")
        owned("set_track_routing", field="input_routing_type", display_name=source)
        owned("set_track_monitoring", state=2)
        owned("set_track_arm", arm=True)
        # Recheck after setup: a user may have armed a different track meanwhile.
        ready = conn.send_command("get_session_snapshot")
        if any(t.get("armed") and t.get("id") != owned_id for t in ready.get("tracks", [])):
            raise RuntimeError("Another track was armed during setup; recording was not started")
        ready_state = conn.send_command("get_session_info")
        if ready_state.get("is_playing") or ready_state.get("record_mode"):
            raise RuntimeError("Transport changed during setup; recording was not started")
        if not math.isclose(ready_state.get("tempo", tempo), tempo, rel_tol=1e-8):
            raise RuntimeError("Tempo changed during setup; recording was not started")
        check_loop(ready_state)
        seek = transport("set_current_song_time", time=start_beat)
        if not seek.get("confirmed"):
            raise RuntimeError("Start position was not confirmed; recording was not started")
        recording_requested = True
        transport("set_record_mode", enabled=True)
        playback_requested = True
        started = transport("start_playback")
        if not started.get("confirmed"):
            raise RuntimeError("Playback was not confirmed")
        recording_started = True
        last_beat = float(start_beat)
        last_advance = time.monotonic()
        # Keep a bounded grace period for count-in and the final polling tick;
        # the five-minute limit describes requested audio, not zero transport slack.
        deadline = last_advance + min(MAX_RECORD_SECONDS + 30, duration * 2 + 30)
        while True:
            cancellable_wait(0.2)
            state = conn.send_command("get_session_info")
            tempo_changed = tempo_changed or not math.isclose(
                state.get("tempo", tempo), tempo, rel_tol=1e-8
            )
            if not state.get("is_playing") or not state.get("record_mode"):
                raise RuntimeError("Playback/recording changed during the bounce")
            check_loop(state)
            beat = state["current_song_time"]
            if progress_cb is not None:
                progress_cb(beat)
            if beat >= end_beat:
                reached_end = True
                break
            now = time.monotonic()
            if abs(beat - last_beat) > 1e-4:
                playhead_moved = True
                last_beat = beat
                last_advance = now
            elif now - last_advance >= STALL_TIMEOUT_SECONDS:
                raise RuntimeError(
                    f"Live's playhead did not advance during capture (stuck at beat {beat:.2f}). "
                    "Check Live's Audio Engine / Audio Output Device, Count-In, or any open dialog."
                )
            if now >= deadline:
                raise RuntimeError("Recording exceeded its bounded capture time")
        transport("set_record_mode", enabled=False)
        recording_requested = False
        stopped = transport("stop_playback")
        if not stopped.get("confirmed"):
            raise RuntimeError("Recording stopped, but playback stop was not confirmed")
        playback_requested = False
        clips = owned("get_arrangement_clips").get("clips", [])
        recorded = [c for c in clips if c.get("is_audio_clip") and c.get("file_path")]
        result["raw_file_path"] = recorded[-1]["file_path"] if recorded else None
        if not result["raw_file_path"]:
            raise RuntimeError(
                "No recorded file was exposed by Live; inspect the retained audio files"
            )
        try:
            if tempo_changed:
                raise ValueError("Tempo changed during capture; exact mapping is unverified")
            mapping = owned(
                "get_recording_bounds",
                source_path=result["raw_file_path"],
                start=start_beat,
                end=end_beat,
                recording_track_id=owned_id,
            )
            if not mapping.get("confirmed"):
                raise RuntimeError("Recording sample mapping was not confirmed")
            first, last = sample_bounds(mapping, start_beat, end_beat)
            expected_frames = duration * mapping["sample_rate"]
            if abs((last - first) - expected_frames) > 2:
                raise ValueError("Live's sample mapping disagrees with constant-tempo duration")
            cropped = extract_recording(mapping, start_beat, end_beat)
            result["file_path"] = cropped["file_path"]
            result["capture"] = {
                "requested_start_beat": start_beat,
                "requested_end_beat": end_beat,
                "method": "live_warp_sample_copy",
                "source_start_sample": cropped["source_start_sample"],
                "source_end_sample": cropped["source_end_sample"],
                "cropped": True,
                "sample_rate": cropped["sample_rate"],
                "sample_length": cropped["sample_length"],
                "duration_seconds": cropped["sample_length"] / cropped["sample_rate"],
                "expected_duration_seconds": duration,
                "observed_tempo_constant": True,
            }
        except ToolCancelled:
            raise
        except Exception as exc:
            # Preserve a successful take in the set if exact extraction is
            # unavailable. Never present this padded raw file as exact-length.
            retain_raw_track = True
            result["file_path"] = result["raw_file_path"]
            result["capture"] = {
                "cropped": False,
                "method": "raw_retained",
                "requested_start_beat": start_beat,
                "requested_end_beat": end_beat,
                "reason": str(exc),
            }
            result["warning"] = (
                "Exact sample extraction failed; the raw take and disarmed track were retained. The file may contain pre/post-roll."
            )
    except Exception as exc:
        failure = exc
        # Keep completed takes and unexpected partial failures. Only an explicit
        # early cancellation opts into discarding the temporary take track.
        if reached_end or (recording_started and not isinstance(exc, ToolCancelled)):
            retain_raw_track = True
        raise
    finally:
        # Cancellation must not cancel the recovery commands themselves.
        with cleanup_scope():

            def recover(action):
                try:
                    return action()
                except Exception as exc:
                    result["cleanup_errors"].append(str(exc))
                    return None

            if owned_id is None:
                receipt = recover(
                    lambda: conn.send_command("get_operation_status", {"operation_id": creation_id})
                )
                owned_id = (((receipt or {}).get("response") or {}).get("result") or {}).get("id")
            # Always disarm the track we created, even when retaining it.
            if owned_id:
                recover(lambda: owned("set_track_arm", arm=False))
            current = recover(lambda: conn.send_command("get_session_info"))
            if recording_requested and (current is None or current.get("record_mode")):
                recover(lambda: transport("set_record_mode", enabled=False))
            if playback_requested and (current is None or current.get("is_playing")):
                stopped = recover(lambda: transport("stop_playback"))
                if stopped is not None and not stopped.get("confirmed"):
                    result["cleanup_errors"].append("Playback stop was not confirmed")
            settled = recover(lambda: conn.send_command("get_session_info"))
            result["transport_recovery"] = {
                "is_playing": settled.get("is_playing") if settled else None,
                "record_mode": settled.get("record_mode") if settled else None,
                "confirmed_stopped": bool(
                    settled and not settled.get("is_playing") and not settled.get("record_mode")
                ),
            }
            if retain_raw_track and owned_id and not result.get("raw_file_path"):
                # Best-effort read under cleanup_scope: cancellation must not
                # prevent discovering a completed take's file for recovery.
                retained = recover(lambda: owned("get_arrangement_clips"))
                raw_clips = [
                    clip
                    for clip in (retained or {}).get("clips", [])
                    if clip.get("is_audio_clip") and clip.get("file_path")
                ]
                if raw_clips:
                    result["raw_file_path"] = raw_clips[-1]["file_path"]
                elif (
                    not reached_end
                    and not playhead_moved
                    and result["transport_recovery"]["confirmed_stopped"]
                    and retained is not None
                    and not retained.get("clips")
                ):
                    # Playhead never advanced and Live confirmed stopped with zero clips.
                    retain_raw_track = False
            # Never rewind during recovery. Position alone cannot establish
            # ownership of a user's intervening seek, even inside the range.
            if cleanup and owned_id and not retain_raw_track:
                removed = recover(lambda: owned("delete_track"))
                result["cleaned_up"] = removed is not None
            else:
                result["cleaned_up"] = False
                if cleanup and retain_raw_track:
                    result["cleanup_skipped_reason"] = (
                        "Preserving recorded audio after recording or finalization was interrupted"
                    )
            if saved_loop is not None:
                restored = recover(
                    lambda: conn.send_command(
                        "set_loop",
                        {"start": saved_loop[0], "length": saved_loop[1], "enabled": True},
                    )
                )
                result["loop_restored"] = restored is not None
            if failure is not None:
                failure.details = {**getattr(failure, "details", {}), "recording_recovery": result}
                if settled and settled.get("record_mode"):
                    failure.args = (
                        str(failure)
                        + "; Live is still recording. Stop recording in Live before continuing. "
                        "Recovery did not change transport after ownership became uncertain.",
                    )
    return result


def _await_job(job: _CaptureJob, wait_seconds: float, *, cancel_job_on_abort: bool = False) -> dict:
    deadline = time.monotonic() + float(wait_seconds)
    try:
        check_cancelled()
        while not job.done.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            cancellable_wait(min(0.1, remaining))
    except ToolCancelled:
        if cancel_job_on_abort and not job.done.is_set():
            job.stop()
        raise
    if job.done.is_set():
        return job.terminal_result()
    return job.snapshot()


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
def record_section(
    start_beat: float | None = None,
    end_beat: float | None = None,
    source: str = "Resampling",
    cleanup: bool = True,
    disable_loop: bool = True,
    wait_seconds: Annotated[
        float,
        Field(
            ge=0,
            le=MAX_WAIT_SECONDS,
            description=(
                "Max seconds to block before returning status='recording' + job_id "
                "(default 45 s, safely under 60-120 s MCP client timeouts)."
            ),
        ),
    ] = DEFAULT_WAIT_SECONDS,
    job_id: Annotated[
        str | None,
        Field(description="Poll or cancel an in-progress capture returned by an earlier call."),
    ] = None,
    cancel: Annotated[
        bool,
        Field(description="With job_id, stop and cleanly recover an active background capture."),
    ] = False,
) -> dict:
    """Bounce an Arrangement range to a WAV via Resampling (1x real time; up to 5 min).

    Short captures finish in one call. Captures longer than `wait_seconds`
    (default 45 s) run in a background job and return `status="recording"` with
    a `job_id` so they stay well under MCP client timeouts — poll with
    `record_section(job_id="...")` until `status="completed"`, or stop cleanly
    with `cancel=true`. Live has no offline export API (Cmd+Shift+R in Live
    renders offline when a fast full-song export is wanted).

    Uses Live's warp/sample mapping to copy `[start_beat, end_beat]` while
    preserving `raw_file_path`. When `disable_loop=True` (default), temporarily
    pauses a wrapping Arrangement loop and restores it afterwards. Requires
    stopped transport and other tracks disarmed."""
    if job_id is not None:
        if start_beat is not None or end_beat is not None:
            raise ValueError("Pass either start_beat/end_beat (new capture) or job_id, not both")
        job = _get_job(job_id)
        if cancel:
            job.stop()
            if not job.done.is_set():
                raise RuntimeError(
                    f"Cancellation requested for capture job '{job.id}', but cleanup did not "
                    f"finish within {_STOP_JOIN_TIMEOUT:.0f}s; poll job_id or inspect Live transport"
                )
            return job.terminal_result()
        return _await_job(job, wait_seconds)

    if cancel:
        raise ValueError("cancel=true requires job_id")
    if start_beat is None or end_beat is None:
        raise ValueError(
            "Provide start_beat and end_beat to start a capture, or job_id to poll/cancel one"
        )
    if (
        not all(math.isfinite(x) for x in (start_beat, end_beat))
        or start_beat < 0
        or end_beat <= start_beat
    ):
        raise ValueError("Use finite beats with 0 <= start_beat < end_beat")
    if not math.isfinite(wait_seconds) or not 0 <= wait_seconds <= MAX_WAIT_SECONDS:
        raise ValueError(f"wait_seconds must be finite in 0..{MAX_WAIT_SECONDS:.0f}")

    with _JOBS_LOCK:
        _raise_if_active_locked()

    conn = get_ableton_connection()
    conn.require_capability("stable_track_guards")
    conn.require_capability("confirmed_transport")
    conn.require_capability("recording_sample_bounds")
    before = conn.send_command("get_session_info")
    if before.get("is_playing") or before.get("record_mode"):
        raise ValueError("Stop playback and recording before bouncing a section")

    def loop_wraps(state):
        loop_end = state.get("loop_start", 0.0) + state.get("loop_length", 0.0)
        return bool(state.get("loop")) and start_beat < loop_end <= end_beat

    def check_loop(state):
        if loop_wraps(state):
            raise ValueError(
                "The Arrangement loop would wrap during capture; disable it or choose a range ending before the loop end"
            )

    will_disable_loop = loop_wraps(before)
    if will_disable_loop and not disable_loop:
        check_loop(before)
    snapshot = conn.send_command("get_session_snapshot")
    if any(track.get("armed") for track in snapshot.get("tracks", [])):
        raise ValueError(
            "Disarm other tracks before bouncing; arrangement recording would also record those tracks"
        )
    tempo = before.get("tempo", 120.0)
    if not math.isfinite(tempo) or tempo <= 0:
        raise ValueError("Live returned an invalid tempo")
    duration = (end_beat - start_beat) * 60.0 / tempo
    if duration > MAX_RECORD_SECONDS:
        raise ValueError(
            f"Section is {duration:.0f}s; the recording cap is {MAX_RECORD_SECONDS:.0f}s"
        )

    # Short captures run directly on this worker with zero thread overhead.
    if wait_seconds > 0 and duration <= wait_seconds:
        return _execute_record_section(
            conn,
            before,
            tempo,
            duration,
            start_beat,
            end_beat,
            source,
            cleanup,
            will_disable_loop,
            check_loop,
        )

    # Longer captures run in a managed background job with bounded long-polling.
    check_cancelled()
    job = _CaptureJob(f"rec_{uuid.uuid4().hex[:10]}", start_beat, end_beat, duration, source)
    _register_job(job)

    def runner():
        with operation_scope(job.cancel, finish_started_edits=False):
            try:
                job.result = _execute_record_section(
                    conn,
                    before,
                    tempo,
                    duration,
                    start_beat,
                    end_beat,
                    source,
                    cleanup,
                    will_disable_loop,
                    check_loop,
                    progress_cb=job.update_beat,
                )
                job.status = "completed"
            except ToolCancelled as exc:
                job.error = exc
                job.status = "cancelled"
            except Exception as exc:
                job.error = exc
                job.status = "failed"
            finally:
                job.done.set()

    job.thread = threading.Thread(target=runner, name=f"ableton-{job.id}", daemon=True)
    try:
        job.thread.start()
    except BaseException as exc:
        job.error = exc
        job.status = "failed"
        job.done.set()
        raise
    return _await_job(job, wait_seconds, cancel_job_on_abort=True)
