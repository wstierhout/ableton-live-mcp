"""FastMCP application instance and server lifecycle."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import anyio.to_thread

from . import __version__
from .connection import disconnect_ableton, get_ableton_connection
from .execution import WorkerMCP, finish_cleanup

logger = logging.getLogger("AbletonMCPServer")


async def _connect_on_startup() -> None:
    """Best-effort connection warm-up; every tool call lazily connects anyway."""
    try:
        await anyio.to_thread.run_sync(
            lambda: get_ableton_connection().send_command("get_session_info")
        )
        logger.info("Successfully connected to Ableton on startup")
    except Exception as e:
        logger.warning(f"Could not connect to Ableton on startup: {str(e)}")
        logger.warning("Make sure the Ableton Remote Script is running")


@asynccontextmanager
async def server_lifespan(server: WorkerMCP) -> AsyncIterator[dict[str, Any]]:
    """Warm up the Ableton connection on startup and clean up on shutdown."""
    logger.info("AbletonMCP server starting up")
    # Fire-and-forget: connect retries take up to ~17 s when Live is closed and
    # must not delay the MCP handshake.
    warmup = asyncio.ensure_future(_connect_on_startup())
    try:
        yield {}
    finally:

        async def shutdown():
            await server.drain_workers()
            # A cancelled to_thread await cannot stop the underlying connector.
            # Join it before disconnecting so it cannot reconnect after shutdown.
            await asyncio.gather(warmup, return_exceptions=True)
            await anyio.to_thread.run_sync(disconnect_ableton)

        await finish_cleanup(shutdown())
        logger.info("AbletonMCP server shut down")


INSTRUCTIONS = """Control Ableton Live locally, following the user's intent and workflow. Read
session/target state before editing and verify changes afterwards. Replacing
notes, samples or arrangement regions can destroy musical content; preserve the
original and confirm targets. A timeout is not proof an edit failed: inspect
state before retrying. Offline .als/.adg tools work with Live closed.

Key capabilities & typical workflow:
- Keeping parts as native Live tracks, instruments/effects, presets, racks, and
  MIDI clips preserves editability; external audio files can be imported anytime
  with create_clip(audio_path=...).
- Core tools:
  1. Inspect with get_session_snapshot / get_track_info (compact by default;
     supports track/return/master + optional routing/meters/group).
  2. Add tracks with create_track(kind='midi'|'audio'|'return', name=...) and
     update multiple track properties in one call via set_track_settings (or
     scaffold with setup_session / apply_recipe).
  3. Add native Live 12.3+ instruments/FX by name with insert_device ("Wavetable",
     "Drift", "Analog", "Simpler", "Drum Rack", "EQ Eight", "Compressor",
     "Auto Filter", "Vocoder", "Chorus-Ensemble", "Reverb", "Utility", etc.),
     plus insert_rack_chain, move_device, and get_plugin_info / set_plugin_state
     for VST/AU plugins. Use search_browser + load_browser_item for library
     presets, kits, or third-party plugins.
  4. Write and read MIDI with write_clip_notation / read_clip_notation (compact
     bar|beat syntax supporting chords, drum names, velocity/probability/vd/rv)
     or generators (generate_drums/chords/bass/melody/process). Use edit_notes
     for targeted raw note edits and set_clip_settings for clip metadata/loop/warp.
  5. Inspect parameters with get_device_parameters(..., query="freq") (supports
     track/return/master and nested rack chains via chain_index + chain_device_index
     from get_rack_info) and set them with set_device_parameter (single parameter
     or batch `values={...}` patch, using display units like "250 Hz", "-3 dB" or
     native values); use write_automation / read_automation for clip envelopes.
  6. Control transport with transport(action='play'|'stop'|'seek'|...) and global
     settings (tempo, meter, loop, scale, metronome, record) in one call via
     set_session_settings.
- Audio capture & analysis ("AI Ears"):
  - record_section captures Live's output via Resampling in 1x real time
    (wrapping Arrangement loops are paused and restored automatically). Short
    sections return in one call; captures longer than wait_seconds (default 45 s)
    return status='recording' with a job_id so you can poll with
    record_section(job_id=...) or abort cleanly with cancel=true without hitting
    client timeouts. Live has no offline export API (Cmd+Shift+R in Live is the
    fastest path when an offline full-song render is needed).
  - Local analysis tools run directly without external CLI tools:
    analyze_audio_file (calibrated BS.1770-4 LUFS, 4x true peak, 7-band FFT
    spectrum, stereo image, start_seconds slicing), compare_audio_files
    (section-aligned A/B deltas), and visualize_audio_file (inline spectrogram +
    waveform PNG). analyze_mix checks structural session state, not audio.

Conventions:
- ALL indices are 0-based: track_index, clip_index (session slot), scene_index,
  device_index (position in chain; track_index is 0=Return A when track_type='return').
- Times, lengths, and positions are in BEATS (quarter notes), floats allowed.
- Volume faders use Live's normalized 0.0-1.0 range where 0.85 = 0 dB unity.
- MIDI notes: pitch 0-127 (60 = C3 in Live's naming), velocity 1-127,
  start_time/duration in beats relative to clip start.
- write_clip_notation (replace=true) and edit_notes (replace=true) REPLACE the
  clip's notes; duplicate_to_arrangement OVERWRITES overlapping arrangement clips;
  delete_track / delete_arrangement_clip shift later indices (pass
  expected_track_id from get_session_snapshot to guard against track shifts).
- transport(action='play'|'stop'|'seek'), create_locator, and loop updates report
  requested and observed states after a later Live tick; only confirmed=true means
  the state was observed.
- Use batch_commands to reduce round-trips. Live can split batches into multiple
  native Undo steps; call history(action='undo') once and reread rather than
  replaying a fixed count.
- If every command suddenly times out, a modal dialog is open in Live (e.g.
  trial nag or recovery prompt) — ask the user to dismiss it in Live, then retry.
- Third-party plugins (VST/AU): Live's API only sees host-exposed automatable
  parameters and host presets (custom-UI-only controls, internal preset
  browsers, and >64-param plugins before Live's Configure mode aren't visible).
  Plugins may also have an internal bypass separate from Live's Device On, and a
  confirmed parameter write reflects Live's host state rather than audible DSP.
- history(action='undo'|'redo') operates on Live's native history.
  require_single_undo batches reject unsupported multi-edit requests before applying.
"""

mcp = WorkerMCP("Ableton Live MCP Server", lifespan=server_lifespan, instructions=INSTRUCTIONS)
# FastMCP 1.x otherwise advertises the MCP SDK's version during initialize.
mcp._mcp_server.version = __version__
