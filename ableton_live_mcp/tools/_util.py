"""Shared helpers and JSON-schema types for tool modules."""

from typing import Annotated, Literal

from pydantic import Field

from ..connection import AbletonCommandError

# FastMCP preserves Pydantic metadata from ``Annotated`` in each tool's input
# schema.  Keep the conventions here so agents see the same index, unit, and
# range guidance on every tool instead of having to infer it from prose.
TrackIndex = Annotated[
    int,
    Field(ge=0, description="Zero-based index of a regular track in the Live set."),
]
TrackType = Annotated[
    Literal["track", "return", "master"],
    Field(description="Target container: 'track' (default), 'return', or 'master'."),
]
ClipIndex = Annotated[
    int,
    Field(ge=0, description="Zero-based Session-view clip-slot index on the track."),
]
SceneIndex = Annotated[
    int,
    Field(ge=0, description="Zero-based Session-view scene (row) index."),
]
ReturnIndex = Annotated[
    int,
    Field(ge=0, description="Zero-based return-track index; 0 is Return A."),
]
DeviceIndex = Annotated[
    int,
    Field(ge=0, description="Zero-based device position in the target track's device chain."),
]
TrackInsertIndex = Annotated[
    int,
    Field(
        ge=-1,
        description="Insertion position among regular tracks; -1 appends at the end.",
    ),
]
ColorIndex = Annotated[
    int,
    Field(ge=0, le=69, description="Color index in Live's 70-color palette (0-69)."),
]
PanValue = Annotated[
    float,
    Field(ge=-1, le=1, description="Pan position from -1.0 (left) to 1.0 (right)."),
]
CrossfadeAssignment = Annotated[
    int,
    Field(ge=0, le=2, description="Crossfader assignment: 0 is A, 1 is none, 2 is B."),
]
ArrangementBeat = Annotated[
    float,
    Field(ge=0, description="Position in beats from the start of the Arrangement."),
]
OptionalClipBeat = Annotated[
    float | None,
    Field(ge=0, description="Optional position in beats from the start of the clip."),
]
PositiveBeatLength = Annotated[
    float,
    Field(gt=0, description="Positive duration or region length in beats."),
]
DeviceParameter = Annotated[
    str | int,
    Field(
        description=(
            "Parameter name or zero-based parameter index returned by get_device_parameters."
        )
    ),
]
DeviceParameterValue = Annotated[
    float | str,
    Field(
        description=(
            "Native number (clamped/quantized), exact enum label, or display text with "
            "Hz/kHz/ms/s/dB/% units, e.g. '250 Hz'. Unsupported mappings fail before writing."
        )
    ),
]
BrowserItemUri = Annotated[
    str,
    Field(description="Loadable browser-item URI returned by search_browser."),
]
BrowserPath = Annotated[
    str,
    Field(description='Slash-separated Live browser path, such as "drums/acoustic".'),
]
DisplayName = Annotated[str, Field(description="New display name for the Live object.")]
OptionalDisplayName = Annotated[
    str | None,
    Field(description="Optional display name; omit it to keep Live's generated name."),
]
ToggleState = Annotated[
    bool,
    Field(description="True turns the requested state on; false turns it off."),
]
OptionalToggleState = Annotated[
    bool | None,
    Field(description="Optional state change: true turns it on, false turns it off."),
]
TimeSignatureNumerator = Annotated[
    int,
    Field(ge=1, description="Number of beats per bar, such as 4 in 4/4."),
]
TimeSignatureDenominator = Annotated[
    int,
    Field(ge=1, description="Beat-note denominator, such as 4 in 4/4 or 8 in 6/8."),
]


def params(**kw):
    """Build a wire-params dict, dropping None values (omitted optionals)."""
    return {k: v for k, v in kw.items() if v is not None}


def run_settings_commands(
    conn,
    commands: list[tuple[str, dict]],
    context: dict | None = None,
) -> dict:
    """Execute one wire command directly, or multiple via a single batch call."""
    if not commands:
        raise ValueError("Provide at least one setting to update")
    prefix = context or {}
    if len(commands) == 1:
        cmd, payload = commands[0]
        res = conn.send_command(cmd, payload)
        return {**prefix, **res} if isinstance(res, dict) else {**prefix, "result": res}
    batched = conn.send_command(
        "batch",
        {"commands": [{"type": cmd, "params": payload} for cmd, payload in commands]},
    )
    applied: dict = {}
    for entry in batched.get("results", []):
        key = entry.get("original_type") or entry.get("type")
        val = entry.get("result")
        if key in applied:
            applied[key] = applied[key] if isinstance(applied[key], list) else [applied[key]]
            applied[key].append(val)
        else:
            applied[key] = val
    return {**prefix, "applied": applied, "count": len(commands)}


def write_midi_clip(conn, track_index, clip_index, length, notes, expected_track_id=None):
    """Create or resize a Session MIDI clip and replace its notes (1 wire call on 2.0 bridges)."""
    guard = params(expected_track_id=expected_track_id)
    supports = getattr(conn, "supports_capability", None)
    if callable(supports) and supports("write_midi_clip"):
        return conn.send_command(
            "write_midi_clip",
            {
                "track_index": track_index,
                "clip_index": clip_index,
                "length": float(length),
                "notes": notes,
                **guard,
            },
        )
    try:
        conn.send_command(
            "create_clip",
            {"track_index": track_index, "clip_index": clip_index, "length": length, **guard},
        )
    except AbletonCommandError as e:
        if "already" not in str(e).lower() and "has a clip" not in str(e).lower():
            raise
        existing = conn.send_command(
            "get_clip_info", {"track_index": track_index, "clip_index": clip_index, **guard}
        )
        if existing.get("is_midi_clip") is not True:
            raise ValueError("The occupied slot is not a confirmed MIDI clip; no clip was changed")
        conn.send_command(
            "set_clip_loop",
            {
                "track_index": track_index,
                "clip_index": clip_index,
                "start": 0.0,
                "end": float(length),
                "start_marker": 0.0,
                "end_marker": float(length),
                **guard,
            },
        )
    return conn.send_command(
        "add_notes_to_clip",
        {"track_index": track_index, "clip_index": clip_index, "notes": notes, **guard},
    )


def keyed_by_name(tracks):
    """Match saved tracks by literal name and occurrence in track order."""
    seen = {}
    out = {}
    for t in tracks:
        name = t["name"]
        seen[name] = seen.get(name, 0) + 1
        out[name, seen[name]] = t
    return out
