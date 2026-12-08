"""Session, transport, settings, scenes, locators, history, and batch tools."""

from typing import Annotated, Literal

from mcp.types import ToolAnnotations
from pydantic import Field

from ..app import mcp
from ..connection import get_ableton_connection
from ._util import (
    ArrangementBeat,
    OptionalDisplayName,
    OptionalToggleState,
    PositiveBeatLength,
    SceneIndex,
    TimeSignatureDenominator,
    TimeSignatureNumerator,
    params,
    run_settings_commands,
)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def get_session_snapshot() -> dict:
    """One-call overview of the whole set: tempo, time signature, play state, and
    for every track its id, name, type, mute/solo/arm, volume, Session-slot clip
    count, and device names, plus return-track names. Arrangement clips are not
    counted; inspect get_arrangement_clips before deleting a track. Prefer this
    over calling get_track_info on every track."""
    return get_ableton_connection().send_command("get_session_snapshot")


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True))
def get_session_info(
    operation_id: Annotated[
        str | None,
        Field(description="Optional receipt ID from an uncertain command or batch error."),
    ] = None,
    include_locators: bool = False,
    include_scale: bool = False,
    include_grooves: bool = False,
) -> dict:
    """Return global Live-set and transport state without modifying the set.

    Includes tempo, time signature, playback position/state, Arrangement loop,
    track/return/scene counts, scene names, key/scale, record mode, launch
    quantization, Master volume/pan, and bridge version/capabilities. Pass
    `operation_id` to inspect a retained receipt, or set `include_locators`,
    `include_scale` (scale intervals & tuning), or `include_grooves` (Groove Pool)."""
    ableton = get_ableton_connection()
    result = ableton.send_command("get_session_info")
    from .. import __version__

    result["server_version"] = __version__
    result["bridge_update_required"] = result.get("bridge_protocol", 1) < 2
    if operation_id:
        ableton.require_capability("operation_receipts")
        result["operation"] = ableton.send_command(
            "get_operation_status", {"operation_id": operation_id}
        )
    if include_locators:
        result["locators"] = ableton.send_command("get_locators")
    if include_scale:
        result["scale"] = ableton.send_command("get_scale_info")
    if include_grooves:
        result["grooves"] = ableton.send_command("get_grooves")
    return result


TransportAction = Literal[
    "play",
    "stop",
    "continue",
    "seek",
    "jump_by",
    "jump_to_cue",
    "jump_to_locator",
    "stop_all_clips",
    "back_to_arranger",
    "re_enable_automation",
    "capture_midi",
    "tap_tempo",
    "arrangement_view",
]


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False))
def transport(
    action: TransportAction,
    time: ArrangementBeat | None = None,
    beats: Annotated[
        float | None,
        Field(description="Relative beat offset for action='jump_by' (negative moves back)."),
    ] = None,
    direction: Annotated[
        Literal["next", "prev"] | None,
        Field(description="Direction for action='jump_to_cue' (default 'next')."),
    ] = None,
    locator_index: Annotated[
        int | None,
        Field(ge=0, description="Zero-based locator index for action='jump_to_locator'."),
    ] = None,
) -> dict:
    """Control Live's transport, playhead, and global playback actions.

    - play / stop / seek (requires `time` in beats): confirmed after a later Live tick.
    - continue: resume from current playhead without rewinding.
    - jump_by (requires `beats`), jump_to_cue (`direction`: 'next'|'prev'),
      jump_to_locator (requires `locator_index` from get_session_info(include_locators=true)).
    - stop_all_clips, back_to_arranger, re_enable_automation, capture_midi,
      tap_tempo, arrangement_view (switch Live's main window to Arrangement view)."""
    conn = get_ableton_connection()
    if action == "play":
        conn.require_capability("confirmed_transport")
        return conn.send_command("start_playback")
    if action == "stop":
        conn.require_capability("confirmed_transport")
        return conn.send_command("stop_playback")
    if action == "seek":
        if time is None:
            raise ValueError("action='seek' requires `time` (beats)")
        conn.require_capability("confirmed_transport")
        return conn.send_command("set_current_song_time", {"time": time})
    if action == "continue":
        return conn.send_command("continue_playing")
    if action == "jump_by":
        if beats is None:
            raise ValueError("action='jump_by' requires `beats`")
        return conn.send_command("jump_by", {"beats": beats})
    if action == "jump_to_cue":
        return conn.send_command("jump_to_cue", {"direction": -1 if direction == "prev" else 1})
    if action == "jump_to_locator":
        if locator_index is None:
            raise ValueError("action='jump_to_locator' requires `locator_index`")
        return conn.send_command("jump_to_locator", {"locator_index": locator_index})
    if action == "arrangement_view":
        return conn.send_command("switch_to_arrangement_view")
    return conn.send_command(action)


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, idempotentHint=True))
def set_session_settings(
    tempo: Annotated[float | None, Field(gt=0, description="Session tempo in BPM.")] = None,
    signature_numerator: TimeSignatureNumerator | None = None,
    signature_denominator: TimeSignatureDenominator | None = None,
    loop_start: ArrangementBeat | None = None,
    loop_length: PositiveBeatLength | None = None,
    loop_enabled: OptionalToggleState = None,
    root_note: Annotated[
        int | None, Field(ge=0, le=11, description="Song scale root pitch class (0=C .. 11=B).")
    ] = None,
    scale_name: Annotated[
        str | None, Field(description="Song scale name, e.g. 'Major', 'Minor', 'Dorian'.")
    ] = None,
    metronome: OptionalToggleState = None,
    groove_amount: Annotated[
        float | None, Field(ge=0, le=1, description="Global Groove Pool amount (0.0-1.0).")
    ] = None,
    swing_amount: Annotated[
        float | None, Field(ge=0, le=1, description="Global quantize swing amount (0.0-1.0).")
    ] = None,
    clip_trigger_quantization: Annotated[
        int | None,
        Field(
            ge=0,
            description="Global launch quantization: 0=None, 4=1 bar, 7=1/4 note, 13=1/32.",
        ),
    ] = None,
    ableton_link: OptionalToggleState = None,
    record_mode: OptionalToggleState = None,
    session_record: OptionalToggleState = None,
    arrangement_overdub: OptionalToggleState = None,
    session_automation_record: OptionalToggleState = None,
    trigger_session_record: Annotated[
        bool,
        Field(description="Start Session recording into armed tracks (optionally fixed length)."),
    ] = False,
    record_length: Annotated[
        float | None,
        Field(gt=0, description="Fixed loop length in beats when trigger_session_record=true."),
    ] = None,
    crossfader: Annotated[
        float | None,
        Field(ge=-1, le=1, description="Master A/B crossfader (-1.0=A, 0.0=center, 1.0=B)."),
    ] = None,
) -> dict:
    """Update one or more global session settings in a single call.

    Omitted fields stay unchanged. Updating any `loop_*` field preserves the
    other loop bounds automatically and waits for Live's confirmed loop readback.
    Non-loop settings are sent together in one batch when multiple are provided."""
    if (signature_numerator is None) != (signature_denominator is None):
        raise ValueError("Provide both signature_numerator and signature_denominator together")
    if record_length is not None and not trigger_session_record:
        trigger_session_record = True

    cmds: list[tuple[str, dict]] = []
    if tempo is not None:
        cmds.append(("set_tempo", {"tempo": tempo}))
    if signature_numerator is not None:
        cmds.append(
            (
                "set_time_signature",
                {"numerator": signature_numerator, "denominator": signature_denominator},
            )
        )
    if root_note is not None or scale_name is not None:
        cmds.append(("set_song_scale", params(root_note=root_note, scale_name=scale_name)))
    if metronome is not None:
        cmds.append(("set_metronome", {"enabled": metronome}))
    if groove_amount is not None:
        cmds.append(("set_groove_amount", {"amount": groove_amount}))
    if swing_amount is not None:
        cmds.append(("set_swing_amount", {"amount": swing_amount}))
    if clip_trigger_quantization is not None:
        cmds.append(("set_clip_trigger_quantization", {"value": clip_trigger_quantization}))
    if ableton_link is not None:
        cmds.append(("set_ableton_link", {"enabled": ableton_link}))
    if record_mode is not None:
        cmds.append(("set_record_mode", {"enabled": record_mode}))
    if session_record is not None:
        cmds.append(("set_session_record", {"enabled": session_record}))
    if arrangement_overdub is not None:
        cmds.append(("set_arrangement_overdub", {"enabled": arrangement_overdub}))
    if session_automation_record is not None:
        cmds.append(("set_session_automation_record", {"enabled": session_automation_record}))
    if trigger_session_record:
        cmds.append(("trigger_session_record", params(record_length=record_length)))
    if crossfader is not None:
        cmds.append(("set_crossfader", {"value": crossfader}))

    has_loop = any(v is not None for v in (loop_start, loop_length, loop_enabled))
    if not cmds and not has_loop:
        raise ValueError("Provide at least one session setting to update")

    conn = get_ableton_connection()
    result: dict = {}
    if cmds:
        result = run_settings_commands(conn, cmds)
    if has_loop:
        start_val, len_val, enabled_val = loop_start, loop_length, loop_enabled
        if start_val is None or len_val is None or enabled_val is None:
            current = conn.send_command("get_session_info")
            if start_val is None:
                start_val = float(current.get("loop_start", 0.0))
            if len_val is None:
                len_val = float(current.get("loop_length", 16.0))
            if enabled_val is None:
                enabled_val = bool(current.get("loop", True))
        loop_res = conn.send_command(
            "set_loop", {"start": start_val, "length": len_val, "enabled": enabled_val}
        )
        if not cmds:
            return loop_res
        result["loop"] = loop_res
    return result


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False))
def create_locator(time: ArrangementBeat, name: OptionalDisplayName = None) -> dict:
    """Create or rename an Arrangement locator at an absolute beat position.

    Requires stopped playback for exact placement. SIDE EFFECT: moves the
    Arrangement playhead to `time` first. If a locator already exists there,
    it is reused and renamed when `name` is provided."""
    conn = get_ableton_connection()
    conn.require_capability("confirmed_locator")
    return conn.send_command("create_locator", params(time=time, name=name))


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False))
def manage_scene(
    action: Literal["create", "fire", "rename", "duplicate", "capture_and_insert", "color"],
    scene_index: SceneIndex | None = None,
    index: Annotated[
        int, Field(ge=-1, description="Insert index for action='create' (-1 appends).")
    ] = -1,
    name: OptionalDisplayName = None,
    color_index: Annotated[
        int | None, Field(ge=0, le=69, description="Live palette color for action='color'.")
    ] = None,
) -> dict:
    """Create, launch, rename, color, duplicate, or capture playing clips into a Session scene.

    - create: inserts an empty scene at `index` (-1 appends); optionally pass `name`.
    - fire / duplicate: requires `scene_index`.
    - rename: requires `scene_index` and `name`.
    - color: requires `scene_index` and `color_index` (0-69, Live's palette).
      Colors only the scene, not its clips.
    - capture_and_insert: snapshots currently playing Session clips into a new scene.
    Use delete_scene to remove a scene."""
    conn = get_ableton_connection()
    if action == "create":
        created = conn.send_command("create_scene", {"index": index})
        if name is not None and "index" in created:
            conn.send_command("set_scene_name", {"scene_index": created["index"], "name": name})
            created["name"] = name
        return created
    if action == "capture_and_insert":
        return conn.send_command("capture_and_insert_scene")
    if scene_index is None:
        raise ValueError(f"action='{action}' requires `scene_index`")
    if action == "fire":
        return conn.send_command("fire_scene", {"scene_index": scene_index})
    if action == "duplicate":
        return conn.send_command("duplicate_scene", {"scene_index": scene_index})
    if action == "color":
        if color_index is None:
            raise ValueError("action='color' requires `color_index`")
        return conn.send_command(
            "set_scene_color", {"scene_index": scene_index, "color_index": color_index}
        )
    if not name:
        raise ValueError("action='rename' requires `name`")
    return conn.send_command("set_scene_name", {"scene_index": scene_index, "name": name})


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
def delete_scene(scene_index: SceneIndex) -> dict:
    """Delete a Session scene (row). Later scene indices shift down by one."""
    return get_ableton_connection().send_command("delete_scene", {"scene_index": scene_index})


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
def history(action: Literal["undo", "redo"]) -> dict:
    """Revert (`undo`) or reapply (`redo`) the top entry in Live's native Undo history.

    A native batch can split into multiple Live Undo steps: inspect state after
    each undo rather than blindly replaying a fixed count."""
    return get_ableton_connection().send_command(action)


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
def batch_commands(
    commands: list[dict],
    operation_id: str | None = None,
    require_single_undo: Annotated[
        bool,
        Field(
            strict=True,
            description=(
                "Reject any batch except reads and at most one verified rename, pan, "
                "or inactive native Utility Gain/Output action."
            ),
        ),
    ] = False,
) -> dict:
    """Preflight 1–128 wire commands, then execute them in one round-trip (no automatic rollback).

    Native Live Undo can split a batch into multiple steps; inspect after one
    history(action='undo') before deciding whether another is needed. Supply
    `operation_id` to deduplicate retries within the last 256 mutation receipts.
    Track commands accept `expected_track_id` from get_session_snapshot.

    `commands = [{"type": "<wire_cmd>", "params": {...}}, ...]` uses Live bridge
    command names, e.g. `set_tempo`, `create_midi_track`, `create_audio_track`,
    `set_track_name`, `set_track_volume`, `set_track_pan`, `set_track_mute`,
    `set_track_solo`, `set_send`, `create_clip`, `write_midi_clip`, `edit_notes`,
    `set_device_parameter`, `insert_device`, `move_device`, `duplicate_to_arrangement`,
    `get_arrangement_clips`, `get_device_parameters`. Transport, locators, save,
    undo/redo, search_browser, and composite tools require standalone calls."""
    conn = get_ableton_connection()
    conn.require_capability("batch_preflight")
    compiled_commands = commands
    if isinstance(commands, list):
        from ._notation import parse_notation

        compiled_commands = []
        for command in commands:
            if not isinstance(command, dict):
                compiled_commands.append(command)
                continue
            name = command.get("type")
            if name == "write_automation":
                conn.require_capability("automation_v2")
            elif name == "read_automation":
                conn.require_capability("automation_readback")
            elif name == "write_clip_notation":
                conn.require_capability("write_midi_clip")
                p = command.get("params") or {}
                if not isinstance(p, dict) or not isinstance(p.get("notation"), str):
                    raise ValueError("write_clip_notation batch step requires params.notation")
                if p.get("track_index") is None or p.get("clip_index") is None:
                    raise ValueError(
                        "write_clip_notation batch step requires params.track_index and params.clip_index"
                    )
                beats_per_bar = float(p.get("beats_per_bar", 4.0))
                notes, inferred = parse_notation(p["notation"], beats_per_bar=beats_per_bar)
                clip_len = float(p["length"]) if p.get("length") is not None else inferred
                replace = bool(p.get("replace", True))
                if not replace:
                    compiled_commands.append(
                        {
                            "type": "edit_notes",
                            "params": {
                                "track_index": p["track_index"],
                                "clip_index": p["clip_index"],
                                "add": notes,
                                **params(expected_track_id=p.get("expected_track_id")),
                            },
                        }
                    )
                else:
                    compiled_commands.append(
                        {
                            "type": "write_midi_clip",
                            "params": {
                                "track_index": p["track_index"],
                                "clip_index": p["clip_index"],
                                "length": clip_len,
                                "notes": notes,
                                **params(expected_track_id=p.get("expected_track_id")),
                            },
                        }
                    )
                continue
            compiled_commands.append(command)
    arguments: dict = {"commands": compiled_commands}
    if require_single_undo:
        conn.require_capability("bounded_batch_undo")
        arguments["require_single_undo"] = True
    result = conn.send_command("batch", arguments, operation_id=operation_id)
    result.setdefault(
        "undo",
        {
            "policy": "native",
            "max_steps": None,
            "note": "Live may require multiple Undo steps; inspect after each Undo.",
        },
    )
    return result


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
def save_set() -> dict:
    """Save the current set if Live exposes its native save API.

    Most Ableton Live versions do not expose a Python save method; in that case
    this returns `available: false` and the user should save manually in Live
    (Cmd+S / Ctrl+S)."""
    return get_ableton_connection().send_command("try_save_project")
