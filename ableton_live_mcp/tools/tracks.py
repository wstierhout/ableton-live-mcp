"""Track lifecycle, inspection, routing, mixer, and device-deletion tools."""

from typing import Annotated, Literal

from mcp.types import ToolAnnotations
from pydantic import Field

from ..app import mcp
from ..connection import get_ableton_connection
from ._util import (
    ColorIndex,
    CrossfadeAssignment,
    DeviceIndex,
    OptionalDisplayName,
    OptionalToggleState,
    PanValue,
    TrackIndex,
    TrackInsertIndex,
    TrackType,
    params,
    run_settings_commands,
)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True))
def get_track_info(
    track_index: TrackIndex | None = None,
    track_type: TrackType = "track",
    include_empty_slots: Annotated[
        bool,
        Field(description="Include empty clip slots in clip_slots (default false = compact)."),
    ] = False,
    include_routing: Annotated[
        bool,
        Field(description="Also include track input/output routing options and monitoring state."),
    ] = False,
    include_meters: Annotated[
        bool,
        Field(description="Also include normalized, smoothed output meters (0-1, not LUFS/dBFS)."),
    ] = False,
    include_group: Annotated[
        bool,
        Field(description="Also include group/fold state and parent group name."),
    ] = False,
) -> dict:
    """Inspect a regular track, return tracks, or Master without modifying the set.

    - track_type='track' (default, requires `track_index`): name/type, mixer,
      sends, populated Session clip_slots, device chain, plus optional routing,
      meters, and group info.
    - track_type='return': lists all return tracks (or filters to `track_index`).
    - track_type='master': returns Master volume/pan and smoothed output meters."""
    conn = get_ableton_connection()
    if track_type == "return":
        returns = conn.send_command("get_return_tracks")
        if track_index is not None:
            items = returns.get("return_tracks", [])
            if track_index >= len(items):
                raise IndexError(f"Return track index {track_index} out of range")
            return items[track_index]
        return returns
    if track_type == "master":
        session = conn.send_command("get_session_info")
        result = dict(session.get("master_track", {"name": "Master"}))
        result["meters"] = conn.send_command("get_master_meters")
        return result
    if track_index is None:
        raise ValueError("track_index is required when track_type='track'")
    result = conn.send_command(
        "get_track_info",
        params(
            track_index=track_index,
            include_empty_slots=True if include_empty_slots else None,
        ),
    )
    if include_routing:
        result["routing"] = conn.send_command("get_track_routing", {"track_index": track_index})
    if include_meters:
        result["meters"] = conn.send_command("get_track_meters", {"track_index": track_index})
    if include_group:
        result["group"] = conn.send_command("get_group_info", {"track_index": track_index})
    return result


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, idempotentHint=False))
def create_track(
    kind: Literal["midi", "audio", "return", "take_lane"] = "midi",
    index: TrackInsertIndex = -1,
    track_index: Annotated[
        TrackIndex | None,
        Field(description="Target track index when kind='take_lane'."),
    ] = None,
    name: OptionalDisplayName = None,
) -> dict:
    """Create a new MIDI track, audio track, return track, or comping take lane.

    - kind='midi' | 'audio': inserts at `index` (-1 appends) and optionally
      renames it when `name` is provided.
    - kind='return': appends a new Return send bus.
    - kind='take_lane': adds a comping take lane to `track_index`."""
    conn = get_ableton_connection()
    if kind == "take_lane":
        if track_index is None:
            raise ValueError("kind='take_lane' requires `track_index`")
        if name is not None:
            raise ValueError("kind='take_lane' does not accept `name`")
        return conn.send_command("create_take_lane", {"track_index": track_index})
    if kind == "return":
        if name is not None:
            raise ValueError("kind='return' does not support immediate rename")
        return conn.send_command("create_return_track")
    cmd = "create_midi_track" if kind == "midi" else "create_audio_track"
    created = conn.send_command(cmd, {"index": index})
    if name is not None and "index" in created:
        conn.send_command(
            "set_track_name",
            params(
                track_index=created["index"],
                name=name,
                expected_track_id=created.get("id"),
            ),
        )
        created["name"] = name
    return created


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, idempotentHint=False))
def duplicate_track(track_index: TrackIndex) -> dict:
    """Insert a copy of one regular track, including its devices and clips.

    Increases track count and shifts later track indices up by one."""
    return get_ableton_connection().send_command("duplicate_track", {"track_index": track_index})


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, idempotentHint=True))
def set_track_settings(
    track_index: TrackIndex | None = None,
    track_type: Literal["track", "master"] = "track",
    name: OptionalDisplayName = None,
    volume: Annotated[
        float | None, Field(ge=0, le=1, description="Fader volume 0.0-1.0 where 0.85 = 0 dB unity.")
    ] = None,
    pan: PanValue | None = None,
    mute: OptionalToggleState = None,
    solo: OptionalToggleState = None,
    arm: OptionalToggleState = None,
    color_index: ColorIndex | None = None,
    monitoring: Annotated[
        int | None, Field(ge=0, le=2, description="Input monitoring: 0=In, 1=Auto, 2=Off.")
    ] = None,
    crossfade_assign: CrossfadeAssignment | None = None,
    folded: Annotated[
        bool | None, Field(description="Fold (true) or unfold (false) a group track.")
    ] = None,
    sends: Annotated[
        dict[int, float] | None,
        Field(description="Map of send_index (0=Return A) -> send level 0.0-1.0."),
    ] = None,
    input_routing_type: str | None = None,
    input_routing_channel: str | None = None,
    output_routing_type: str | None = None,
    output_routing_channel: str | None = None,
    crossfader: Annotated[
        float | None,
        Field(ge=-1, le=1, description="Master A/B crossfader when track_type='master'."),
    ] = None,
    expected_track_id: Annotated[
        str | None,
        Field(description="Optional stable track id from get_session_snapshot to guard edits."),
    ] = None,
) -> dict:
    """Update one or more mixer, routing, or display properties on a track (or Master) in one call.

    Omitted fields stay unchanged. For track_type='master', supports `volume`
    and `crossfader`. Get valid routing display names from
    get_track_info(track_index, include_routing=true)."""
    conn = get_ableton_connection()
    if track_type == "master":
        track_only = [
            k
            for k, v in (
                ("name", name),
                ("pan", pan),
                ("mute", mute),
                ("solo", solo),
                ("arm", arm),
                ("color_index", color_index),
                ("monitoring", monitoring),
                ("crossfade_assign", crossfade_assign),
                ("folded", folded),
                ("sends", sends),
                ("input_routing_type", input_routing_type),
                ("input_routing_channel", input_routing_channel),
                ("output_routing_type", output_routing_type),
                ("output_routing_channel", output_routing_channel),
            )
            if v is not None
        ]
        if track_only:
            raise ValueError(
                f"track_type='master' supports only volume and crossfader; got {', '.join(track_only)}"
            )
        cmds: list[tuple[str, dict]] = []
        if volume is not None:
            cmds.append(("set_master_volume", {"volume": volume}))
        if crossfader is not None:
            cmds.append(("set_crossfader", {"value": crossfader}))
        return run_settings_commands(conn, cmds, context={"track_type": "master"})

    if track_index is None:
        raise ValueError("track_index is required when track_type='track'")
    if crossfader is not None:
        raise ValueError(
            "crossfader is a Master setting; use track_type='master' or set_session_settings"
        )

    base = params(track_index=track_index, expected_track_id=expected_track_id)
    cmds = []
    if name is not None:
        cmds.append(("set_track_name", {**base, "name": name}))
    if volume is not None:
        cmds.append(("set_track_volume", {**base, "volume": volume}))
    if pan is not None:
        cmds.append(("set_track_pan", {**base, "pan": pan}))
    if mute is not None:
        cmds.append(("set_track_mute", {**base, "mute": mute}))
    if solo is not None:
        cmds.append(("set_track_solo", {**base, "solo": solo}))
    if arm is not None:
        cmds.append(("set_track_arm", {**base, "arm": arm}))
    if color_index is not None:
        cmds.append(("set_track_color", {**base, "color_index": color_index}))
    if monitoring is not None:
        cmds.append(("set_track_monitoring", {**base, "state": monitoring}))
    if crossfade_assign is not None:
        cmds.append(("set_crossfade_assign", {**base, "assign": crossfade_assign}))
    if folded is not None:
        cmds.append(("set_fold_state", {**base, "folded": folded}))
    if sends is not None:
        for send_idx, val in sends.items():
            cmds.append(("set_send", {**base, "send_index": int(send_idx), "value": float(val)}))
    for field_name, display_name in (
        ("input_routing_type", input_routing_type),
        ("input_routing_channel", input_routing_channel),
        ("output_routing_type", output_routing_type),
        ("output_routing_channel", output_routing_channel),
    ):
        if display_name is not None:
            cmds.append(
                ("set_track_routing", {**base, "field": field_name, "display_name": display_name})
            )
    return run_settings_commands(conn, cmds, context={"track_index": track_index})


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
def delete_track(
    track_index: TrackIndex,
    track_type: Literal["track", "return"] = "track",
    expected_track_id: str | None = None,
) -> dict:
    """Delete a regular track (and its Session & Arrangement content) or a return track.

    Inspect get_arrangement_clips before deleting a regular track, and pass
    `expected_track_id` from get_session_snapshot to refuse a stale index.
    Later track indices shift down by one."""
    conn = get_ableton_connection()
    if track_type == "return":
        return conn.send_command("delete_return_track", {"return_index": track_index})
    return conn.send_command(
        "delete_track", params(track_index=track_index, expected_track_id=expected_track_id)
    )


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
def delete_device(
    track_index: TrackIndex,
    device_index: DeviceIndex,
    track_type: TrackType = "track",
) -> dict:
    """Delete a device from a regular track, return track, or Master chain (0-based).

    Shifts indices of later devices down by one, so re-read the chain afterwards."""
    conn = get_ableton_connection()
    if track_type != "track":
        conn.require_capability("unified_device_targets")
    return conn.send_command(
        "delete_device",
        params(
            track_index=track_index,
            device_index=device_index,
            track_type=track_type if track_type != "track" else None,
        ),
    )
