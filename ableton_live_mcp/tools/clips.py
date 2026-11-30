"""Clip creation, MIDI notation/notes, playback, properties, and structural operations."""

from typing import Annotated, Literal

from mcp.types import ToolAnnotations
from pydantic import Field

from ..app import mcp
from ..connection import get_ableton_connection
from ._notation import format_notation, parse_notation
from ._util import (
    ClipIndex,
    ColorIndex,
    OptionalClipBeat,
    OptionalDisplayName,
    OptionalToggleState,
    TimeSignatureDenominator,
    TimeSignatureNumerator,
    TrackIndex,
    params,
    run_settings_commands,
    write_midi_clip,
)

# Quantize grids, mirroring the Remote Script's _Q_BASE keys (sync-tested in
# test_dispatch.py). The client pre-check saves a round trip on typos.
VALID_GRIDS = (
    "quarter",
    "eighth",
    "eighth_triplet",
    "sixteenth",
    "sixteenth_triplet",
    "thirtysecond",
)


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False))
def create_clip(
    track_index: TrackIndex,
    clip_index: ClipIndex,
    length: Annotated[
        float, Field(gt=0, description="MIDI clip length in beats (4.0 = one 4/4 bar).")
    ] = 4.0,
    audio_path: Annotated[
        str | None,
        Field(
            description=(
                "Absolute path to an audio file (.wav, etc.) to import into an audio track slot "
                "(Live 12.0.5+). Omit to create an empty MIDI clip."
            )
        ),
    ] = None,
) -> dict:
    """Create an empty MIDI clip, or import an audio file when `audio_path` is provided.

    Fails if the slot already has a clip. Tip: write_clip_notation creates/resizes
    a MIDI clip automatically in one call."""
    conn = get_ableton_connection()
    if audio_path is not None:
        return conn.send_command(
            "create_audio_clip",
            {"track_index": track_index, "clip_index": clip_index, "path": audio_path},
        )
    return conn.send_command(
        "create_clip", {"track_index": track_index, "clip_index": clip_index, "length": length}
    )


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def get_clip_info(track_index: TrackIndex, clip_index: ClipIndex) -> dict:
    """Full Session clip state: loop points, markers, playing position, per-clip time
    signature; for audio clips also file path, gain display, and warp markers."""
    return get_ableton_connection().send_command(
        "get_clip_info", {"track_index": track_index, "clip_index": clip_index}
    )


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True))
def get_clip_notes(track_index: TrackIndex, clip_index: ClipIndex) -> dict:
    """Return every raw MIDI note dict in a Session clip (up to 32,000; larger clips fail).

    Prefer read_clip_notation for compact human/LLM-readable bar|beat notation."""
    return get_ableton_connection().send_command(
        "get_clip_notes", {"track_index": track_index, "clip_index": clip_index}
    )


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True))
def read_clip_notation(
    track_index: TrackIndex,
    clip_index: ClipIndex,
    beats_per_bar: Annotated[
        float,
        Field(gt=0, le=32, description="Beats per bar for bar|beat formatting (default 4.0)."),
    ] = 4.0,
) -> dict:
    """Read a MIDI clip formatted as compact bar|beat notation (grouping chords on
    one line, omitting default v100). Much smaller than raw get_clip_notes JSON and
    round-trips directly back into write_clip_notation."""
    raw = get_ableton_connection().send_command(
        "get_clip_notes", {"track_index": track_index, "clip_index": clip_index}
    )
    text = format_notation(raw.get("notes", []), beats_per_bar=beats_per_bar)
    return {
        "clip_name": raw.get("clip_name"),
        "length": raw.get("length"),
        "beats_per_bar": beats_per_bar,
        "note_count": raw.get("note_count", len(raw.get("notes", []))),
        "notation": text,
    }


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
def write_clip_notation(
    track_index: TrackIndex,
    clip_index: ClipIndex,
    notation: Annotated[
        str,
        Field(
            min_length=1,
            description=(
                "Compact bar|beat MIDI lines (1-indexed, Live C3=60). Syntax: "
                "`<bar[-end]>|<beat[+num/den][,beat...]> <pitches|drum_names> "
                "[d<beats>|n/<val>[.|t]] [v<1-127>] [p<0-1>] [mute]`. "
                "Use decimals like `1|3.75` for exact beat fractions; `+num/den` adds "
                "a musical note value (whole note = 4 beats, so `+1/16` = +0.25 beats, "
                "`+1/8` = +0.5 beats). Example: `1|1 C3 E3 G3 d4 v72\\n1-4|1,3 kick n/16 v105`."
            ),
        ),
    ],
    length: Annotated[
        float | None,
        Field(gt=0, description="Clip length in beats (auto-inferred to full bars when omitted)."),
    ] = None,
    beats_per_bar: Annotated[
        float, Field(gt=0, le=32, description="Beats per bar for bar|beat math (default 4.0).")
    ] = 4.0,
    replace: Annotated[
        bool,
        Field(description="True replaces/creates the clip; False layers onto an existing clip."),
    ] = True,
) -> dict:
    """Write MIDI notes using compact bar|beat notation instead of verbose note JSON.

    Cuts token usage 3-5x and avoids float-beat errors. Creates or resizes the
    clip automatically when replace=true."""
    notes, inferred_length = parse_notation(notation, beats_per_bar=beats_per_bar)
    clip_len = float(length) if length is not None else inferred_length
    conn = get_ableton_connection()
    if not replace:
        written = conn.send_command(
            "edit_notes", {"track_index": track_index, "clip_index": clip_index, "add": notes}
        )
        return {
            "mode": "append",
            "added_count": len(notes),
            "note_count": written.get("note_count"),
        }
    written = write_midi_clip(conn, track_index, clip_index, clip_len, notes)
    out = {
        "mode": "replace",
        "length": clip_len,
        "bars": round(clip_len / beats_per_bar, 4),
        "submitted_note_count": len(notes),
        **written,
    }
    oob = sum(1 for n in notes if float(n["start_time"]) >= clip_len)
    if oob:
        out["out_of_bounds_count"] = oob
        oob_msg = (
            f"{oob} note(s) start at or past clip length {clip_len} beats "
            "(check bar|beat positions or omit length to auto-size)"
        )
        out["warning"] = "; ".join(part for part in (out.get("warning"), oob_msg) if part)
    return out


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
def edit_notes(
    track_index: TrackIndex,
    clip_index: ClipIndex,
    add: list[dict] | None = None,
    remove: list[dict] | None = None,
    replace: Annotated[
        bool,
        Field(
            description=(
                "False (default) adds/removes a subset; True REPLACES all notes in the clip with `add`."
            )
        ),
    ] = False,
) -> dict:
    """Add, remove, or replace raw MIDI notes in an existing Session clip.

    `add`: [{pitch (0-127, 60=C3), start_time, duration, velocity (1-127), mute}].
    `remove`: [{pitch, start_time}] (matched by pitch+start, when replace=false).
    Prefer write_clip_notation for authoring new parts."""
    conn = get_ableton_connection()
    if replace:
        if remove:
            raise ValueError(
                "Cannot combine replace=true with `remove`; pass full note list in `add`"
            )
        return conn.send_command(
            "add_notes_to_clip",
            {"track_index": track_index, "clip_index": clip_index, "notes": add or []},
        )
    return conn.send_command(
        "edit_notes",
        {
            "track_index": track_index,
            "clip_index": clip_index,
            "add": add or [],
            "remove": remove or [],
        },
    )


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, idempotentHint=True))
def set_clip_settings(
    track_index: TrackIndex,
    clip_index: ClipIndex,
    name: OptionalDisplayName = None,
    color_index: ColorIndex | None = None,
    loop_start: OptionalClipBeat = None,
    loop_end: OptionalClipBeat = None,
    start_marker: OptionalClipBeat = None,
    looping: OptionalToggleState = None,
    gain: Annotated[float | None, Field(ge=0, le=1, description="Audio clip gain (0-1).")] = None,
    pitch_coarse: Annotated[
        int | None, Field(ge=-48, le=48, description="Audio clip pitch shift in semitones.")
    ] = None,
    pitch_fine: Annotated[
        float | None, Field(ge=-50, le=50, description="Audio clip fine pitch in cents.")
    ] = None,
    warping: OptionalToggleState = None,
    warp_mode: Annotated[
        int | None,
        Field(description="0=Beats, 1=Tones, 2=Texture, 3=Re-Pitch, 4=Complex, 6=Complex Pro."),
    ] = None,
    signature_numerator: TimeSignatureNumerator | None = None,
    signature_denominator: TimeSignatureDenominator | None = None,
    groove_index: Annotated[
        int | None,
        Field(
            ge=-1,
            description=(
                "Groove Pool index from get_session_info(include_grooves=true); pass -1 to clear."
            ),
        ),
    ] = None,
) -> dict:
    """Update one or more Session clip properties (name, color, loop, audio/warp, meter, groove) in one call.

    Omitted fields stay unchanged. Multiple properties execute together in one batch."""
    if (signature_numerator is None) != (signature_denominator is None):
        raise ValueError("Provide both signature_numerator and signature_denominator together")

    base = {"track_index": track_index, "clip_index": clip_index}
    cmds: list[tuple[str, dict]] = []
    if name is not None:
        cmds.append(("set_clip_name", {**base, "name": name}))
    if color_index is not None:
        cmds.append(("set_clip_color", {**base, "color_index": color_index}))
    loop_opts = params(start=loop_start, end=loop_end, start_marker=start_marker, looping=looping)
    if loop_opts:
        cmds.append(("set_clip_loop", {**base, **loop_opts}))
    audio_opts = params(
        gain=gain,
        pitch_coarse=pitch_coarse,
        pitch_fine=pitch_fine,
        warping=warping,
        warp_mode=warp_mode,
    )
    if audio_opts:
        cmds.append(("set_clip_audio", {**base, **audio_opts}))
    if signature_numerator is not None:
        cmds.append(
            (
                "set_clip_signature",
                {
                    **base,
                    "numerator": signature_numerator,
                    "denominator": signature_denominator,
                },
            )
        )
    if groove_index is not None:
        groove_payload = dict(base)
        if groove_index >= 0:
            groove_payload["groove_index"] = groove_index
        cmds.append(("set_clip_groove", groove_payload))
    return run_settings_commands(
        get_ableton_connection(),
        cmds,
        context={"track_index": track_index, "clip_index": clip_index},
    )


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False))
def clip_playback(
    track_index: TrackIndex,
    clip_index: ClipIndex,
    action: Literal["fire", "stop"],
) -> dict:
    """Launch (`fire`) or stop (`stop`) one Session-view clip."""
    cmd = "fire_clip" if action == "fire" else "stop_clip"
    return get_ableton_connection().send_command(
        cmd, {"track_index": track_index, "clip_index": clip_index}
    )


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
def clip_operation(
    track_index: TrackIndex,
    clip_index: ClipIndex,
    op: Literal["quantize", "duplicate_to", "duplicate_loop", "crop", "duplicate_region"],
    grid: str = "sixteenth",
    amount: Annotated[float, Field(ge=0, le=1)] = 1.0,
    dst_track: TrackIndex | None = None,
    dst_scene: ClipIndex | None = None,
    region_start: float | None = None,
    region_length: float | None = None,
    destination_time: float | None = None,
    pitch: int | None = None,
    transposition_amount: int | None = None,
) -> dict:
    """Structural and rhythmic edits on a Session clip.

    - quantize: snap MIDI notes toward `grid` (quarter/eighth/eighth_triplet/sixteenth/
      sixteenth_triplet/thirtysecond) by `amount` (0-1).
    - duplicate_to: copy clip to `(dst_track, dst_scene)` (overwrites destination).
    - duplicate_loop: double the loop length and duplicate its notes.
    - crop: discard material outside the loop braces.
    - duplicate_region: copy notes from `(region_start, region_length)` to `destination_time`,
      optionally transposing (`pitch=-1` = all pitches)."""
    conn = get_ableton_connection()
    if op == "quantize":
        if grid not in VALID_GRIDS:
            raise ValueError(f"Unknown grid '{grid}'. Valid: {', '.join(VALID_GRIDS)}")
        return conn.send_command(
            "quantize_clip",
            {"track_index": track_index, "clip_index": clip_index, "grid": grid, "amount": amount},
        )
    if op == "duplicate_to":
        if dst_track is None or dst_scene is None:
            raise ValueError("op='duplicate_to' requires `dst_track` and `dst_scene`")
        return conn.send_command(
            "duplicate_clip_to",
            {
                "src_track": track_index,
                "src_scene": clip_index,
                "dst_track": dst_track,
                "dst_scene": dst_scene,
            },
        )
    op_params = {}
    if op == "duplicate_region":
        missing = [
            k
            for k, v in (
                ("region_start", region_start),
                ("region_length", region_length),
                ("destination_time", destination_time),
            )
            if v is None
        ]
        if missing:
            raise ValueError(f"duplicate_region requires: {', '.join(missing)}")
        op_params = params(
            region_start=region_start,
            region_length=region_length,
            destination_time=destination_time,
            pitch=pitch,
            transposition_amount=transposition_amount,
        )
    return conn.send_command(
        "clip_op",
        {"track_index": track_index, "clip_index": clip_index, "op": op, "params": op_params},
    )


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
def delete_clip(track_index: TrackIndex, clip_index: ClipIndex) -> dict:
    """Delete the existing Session-view clip in a slot, leaving the slot empty."""
    return get_ableton_connection().send_command(
        "delete_clip", {"track_index": track_index, "clip_index": clip_index}
    )
