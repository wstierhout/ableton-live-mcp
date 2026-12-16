"""Unified device, rack, Simpler, sidechain, and VST/AU plugin tools."""

import math
from typing import Annotated, Literal

from mcp.types import ToolAnnotations
from pydantic import Field

from ..app import mcp
from ..connection import get_ableton_connection
from ._util import (
    BrowserItemUri,
    DeviceIndex,
    DeviceParameter,
    DeviceParameterValue,
    ToggleState,
    TrackIndex,
    TrackType,
    params,
)

ParameterQuery = Annotated[
    str | None,
    Field(
        description=(
            "Optional case-insensitive substring filter on parameter name "
            "(e.g. 'filter', 'glide', 'freq', 'gain') to avoid dumping 100+ parameters."
        )
    ),
]
ChainIndex = Annotated[
    int | None,
    Field(
        ge=0,
        description=(
            "Optional rack chain index from get_rack_info to target a nested "
            "chain device (requires chain_device_index)."
        ),
    ),
]
ChainDeviceIndex = Annotated[
    int | None,
    Field(
        ge=0,
        description=(
            "Optional device index inside chain_index from get_rack_info (requires chain_index)."
        ),
    ),
]


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False))
def load_browser_item(
    uri: BrowserItemUri,
    track_index: TrackIndex = 0,
    track_type: TrackType = "track",
    device_index: Annotated[
        int | None,
        Field(
            ge=-1,
            description=(
                "Optional target chain index after loading (-1 appends; 0..N places at "
                "that slot via move_device on Live 12.3+). Omit to keep Live's default slot."
            ),
        ),
    ] = None,
) -> dict:
    """Load a browser preset, instrument, effect, or plugin by URI onto a track, return, or Master.

    Obtain `uri` from search_browser or browse_library. `track_index` is ignored
    when `track_type='master'` (0=Return A for `track_type='return'`). Pass
    `device_index` (Live 12.3+) to place the newly loaded device at a specific
    chain slot in one call. For native Live 12.3+ devices by name without browser
    search, prefer insert_device."""
    if not isinstance(uri, str) or not uri.strip():
        raise ValueError("Provide a non-empty browser URI from search_browser")
    conn = get_ableton_connection()
    if track_type == "return":
        return conn.send_command(
            "load_device_to_return",
            params(return_index=track_index, item_uri=uri, device_index=device_index),
        )
    if track_type == "master":
        return conn.send_command(
            "load_device_to_master", params(item_uri=uri, device_index=device_index)
        )
    return conn.send_command(
        "load_browser_item",
        params(track_index=track_index, item_uri=uri, device_index=device_index),
    )


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def get_device_parameters(
    track_index: TrackIndex,
    device_index: DeviceIndex,
    track_type: TrackType = "track",
    query: ParameterQuery = None,
    chain_index: ChainIndex = None,
    chain_device_index: ChainDeviceIndex = None,
) -> dict:
    """List parameters of a device on a track, return, Master, or inside a rack chain.

    Returns real indices, names, native values/ranges, display strings (plus
    display_min/display_max on <=128 continuous params), and plugin_format when
    applicable. Pass `query` (e.g. 'filter', 'glide', 'gain') on large synths to
    filter by name. Pass `chain_index` + `chain_device_index` (from get_rack_info)
    to inspect a device inside a rack chain. `track_index` is ignored when
    `track_type='master'`."""
    if (chain_index is None) != (chain_device_index is None):
        raise ValueError("Pass both chain_index and chain_device_index to inspect a chain device")
    conn = get_ableton_connection()
    if chain_index is not None:
        conn.require_capability("chain_device_parameters")
        if track_type != "track":
            conn.require_capability("unified_device_targets")
        return conn.send_command(
            "get_device_parameters",
            params(
                track_index=track_index,
                device_index=device_index,
                track_type=track_type if track_type != "track" else None,
                query=query,
                chain_index=chain_index,
                chain_device_index=chain_device_index,
            ),
        )
    if track_type == "return":
        return conn.send_command(
            "get_return_device_parameters",
            params(return_index=track_index, device_index=device_index, query=query),
        )
    if track_type == "master":
        return conn.send_command(
            "get_master_device_parameters",
            params(device_index=device_index, query=query),
        )
    return conn.send_command(
        "get_device_parameters",
        params(track_index=track_index, device_index=device_index, query=query),
    )


def _device_param_command(
    track_index: int,
    device_index: int,
    parameter: str | int,
    value: float | str,
    track_type: str,
    chain_index: int | None,
    chain_device_index: int | None,
) -> tuple[str, dict, bool]:
    if isinstance(value, bool):
        raise ValueError("Parameter value must be a number or string, not a boolean")
    if isinstance(value, (int, float)) and not math.isfinite(value):
        raise ValueError("Parameter value must be finite")
    if chain_index is not None:
        needs_chain_display = False
        if isinstance(value, str):
            try:
                native = float(value)
            except ValueError:
                needs_chain_display = True
            else:
                if not math.isfinite(native):
                    raise ValueError("Parameter value must be finite")
        chain_payload = {
            "track_index": track_index,
            "device_index": device_index,
            "chain_index": chain_index,
            "chain_device_index": chain_device_index,
            "parameter": parameter,
            "value": value,
        }
        if track_type != "track":
            chain_payload["track_type"] = track_type
        return ("set_chain_device_parameter", chain_payload, needs_chain_display)
    if track_type == "return":
        return (
            "set_return_device_parameter",
            {
                "return_index": track_index,
                "device_index": device_index,
                "parameter": parameter,
                "value": value,
            },
            False,
        )
    if track_type == "master":
        return (
            "set_master_device_parameter",
            {"device_index": device_index, "parameter": parameter, "value": value},
            False,
        )
    return (
        "set_device_parameter",
        {
            "track_index": track_index,
            "device_index": device_index,
            "parameter": parameter,
            "value": value,
        },
        False,
    )


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, idempotentHint=True))
def set_device_parameter(
    track_index: TrackIndex,
    device_index: DeviceIndex,
    parameter: DeviceParameter | None = None,
    value: DeviceParameterValue | None = None,
    track_type: TrackType = "track",
    chain_index: ChainIndex = None,
    chain_device_index: ChainDeviceIndex = None,
    values: Annotated[
        dict[str, float | str] | None,
        Field(
            description=(
                "Optional batch mapping of parameter names (or stringified indices like '14') "
                "to values, e.g. {'Mix': '35 %', 'Delay Left': '250 ms'}. Runs in one "
                "round-trip; omit `parameter`/`value` when using `values`."
            )
        ),
    ] = None,
) -> dict:
    """Set one or more parameters on a track, return, Master, or nested rack-chain device.

    Read get_device_parameters first. Pass `parameter` + `value` for a single
    parameter, or `values` (`{name_or_index: value, ...}`, up to 128) to patch
    multiple parameters on the same device in one round-trip. Numbers use native
    ranges (clamped); strings accept display units ('250 Hz', '-3 dB', '90 ms',
    '0.3 x', '4:1', '25L', 'C', '-12 st') or exact labels ('Off', enum items).
    Pass `chain_index` + `chain_device_index` from get_rack_info for nested rack
    devices, on a track, return, or Master (a rack's inner devices are enabled or
    bypassed with the `Device On` parameter). `track_index` is ignored when
    `track_type='master'`."""
    if (chain_index is None) != (chain_device_index is None):
        raise ValueError("Pass both chain_index and chain_device_index to target a chain device")
    if values is not None:
        if parameter is not None or value is not None:
            raise ValueError("Pass either parameter+value or values, not both")
        if not values:
            raise ValueError("Provide at least one parameter in values")
        if len(values) > 128:
            raise ValueError("At most 128 parameters may be updated per call")
        items: list[tuple[str | int, float | str]] = []
        for key, val in values.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError("Parameter names in values must be non-empty strings")
            items.append((key, val))
    elif parameter is None or value is None:
        raise ValueError("Provide both parameter and value, or pass a values mapping")
    else:
        items = [(parameter, value)]

    built = [
        _device_param_command(
            track_index,
            device_index,
            param_key,
            param_val,
            track_type,
            chain_index,
            chain_device_index,
        )
        for param_key, param_val in items
    ]
    conn = get_ableton_connection()
    if chain_index is not None and track_type != "track":
        conn.require_capability("unified_chain_targets")
    if any(needs_cap for _, _, needs_cap in built):
        conn.require_capability("chain_display_values")
    if values is None:
        cmd, payload, _ = built[0]
        return conn.send_command(cmd, payload)
    if len(built) == 1:
        cmd, payload, _ = built[0]
        results = [conn.send_command(cmd, payload)]
    else:
        batched = conn.send_command(
            "batch",
            {"commands": [{"type": cmd, "params": payload} for cmd, payload, _ in built]},
        )
        results = [entry.get("result") for entry in batched.get("results", [])]
    device_name = results[0].get("device") if results and isinstance(results[0], dict) else None
    return {"device": device_name, "results": results, "count": len(results)}


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, idempotentHint=True))
def set_device_enabled(
    track_index: TrackIndex,
    device_index: DeviceIndex,
    enabled: ToggleState,
    track_type: TrackType = "track",
) -> dict:
    """Enable (`true`) or bypass (`false`) a device on a track, return, or Master."""
    conn = get_ableton_connection()
    if track_type != "track":
        conn.require_capability("unified_device_targets")
    return conn.send_command(
        "set_device_enabled",
        params(
            track_index=track_index,
            device_index=device_index,
            enabled=enabled,
            track_type=track_type if track_type != "track" else None,
        ),
    )


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def get_rack_info(
    track_index: TrackIndex,
    device_index: DeviceIndex,
    kind: Literal["chains", "drum_pads", "both"] = "chains",
    track_type: TrackType = "track",
) -> dict:
    """Inspect an Instrument/Effect/Drum Rack's chains (and nested devices) and/or occupied drum pads.

    Use the returned `chain_index` and `chain_device_index` with
    get_device_parameters / set_device_parameter, or pad notes with set_drum_pad.
    `track_type` ('track', 'return' or 'master') selects where the rack lives;
    `track_index` is ignored for 'master'. Drum pads are only read on regular tracks."""
    conn = get_ableton_connection()
    payload = {"track_index": track_index, "device_index": device_index}
    if track_type != "track":
        if kind != "chains":
            raise ValueError("drum_pads are only available with track_type='track'")
        conn.require_capability("unified_chain_targets")
        payload["track_type"] = track_type
    if kind == "chains":
        return conn.send_command("get_rack_chains", payload)
    if kind == "drum_pads":
        return conn.send_command("get_drum_pads", payload)
    chains = conn.send_command("get_rack_chains", payload)
    pads = conn.send_command("get_drum_pads", payload)
    return {**chains, "pads": pads.get("pads", [])}


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False))
def set_drum_pad(
    track_index: TrackIndex,
    device_index: DeviceIndex,
    note: int,
    mute: bool | None = None,
    solo: bool | None = None,
    name: str | None = None,
) -> dict:
    """Mute, solo, or rename a Drum Rack pad by its MIDI note (e.g. 36=kick)."""
    return get_ableton_connection().send_command(
        "set_drum_pad",
        params(
            track_index=track_index,
            device_index=device_index,
            note=note,
            mute=mute,
            solo=solo,
            name=name,
        ),
    )


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False))
def rack_variation(
    track_index: TrackIndex,
    device_index: DeviceIndex,
    action: Literal["store", "recall", "randomize"],
    index: int | None = None,
) -> dict:
    """Manage rack macro snapshots: 'store', 'recall' (with `index`), or 'randomize'."""
    return get_ableton_connection().send_command(
        "rack_variation",
        params(track_index=track_index, device_index=device_index, action=action, index=index),
    )


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False))
def set_simpler_playback_mode(
    track_index: TrackIndex,
    device_index: DeviceIndex,
    mode: int,
    chain_index: ChainIndex = None,
    chain_device_index: ChainDeviceIndex = None,
) -> dict:
    """Set a Simpler device's playback mode: 0=Classic, 1=One-Shot, 2=Slicing.

    Pass `chain_index` + `chain_device_index` (from get_rack_info) to target a
    Simpler nested inside a Drum Rack pad or Instrument Rack chain."""
    if (chain_index is None) != (chain_device_index is None):
        raise ValueError("Pass both chain_index and chain_device_index to target a chain device")
    return get_ableton_connection().send_command(
        "set_simpler_playback_mode",
        params(
            track_index=track_index,
            device_index=device_index,
            mode=mode,
            chain_index=chain_index,
            chain_device_index=chain_device_index,
        ),
    )


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True, idempotentHint=True))
def replace_simpler_sample(
    track_index: TrackIndex,
    device_index: DeviceIndex,
    path: str,
    chain_index: ChainIndex = None,
    chain_device_index: ChainDeviceIndex = None,
) -> dict:
    """Replace a Simpler sample with an absolute local audio-file path (Live 12.4+).

    Pass `chain_index` + `chain_device_index` (from get_rack_info) to target a
    Simpler nested inside a Drum Rack pad or Instrument Rack chain. Replaces
    musical content: confirm the target and preserve the original set."""
    if (chain_index is None) != (chain_device_index is None):
        raise ValueError("Pass both chain_index and chain_device_index to target a chain device")
    return get_ableton_connection().send_command(
        "replace_simpler_sample",
        params(
            track_index=track_index,
            device_index=device_index,
            path=path,
            chain_index=chain_index,
            chain_device_index=chain_device_index,
        ),
    )


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def get_device_routing(track_index: TrackIndex, device_index: DeviceIndex) -> dict:
    """Read a sidechain-capable device's audio-input routing (current + available options)."""
    return get_ableton_connection().send_command(
        "get_device_routing", {"track_index": track_index, "device_index": device_index}
    )


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False))
def set_device_routing(
    track_index: TrackIndex,
    device_index: DeviceIndex,
    field: Literal["input_routing_type", "input_routing_channel"],
    display_name: str,
) -> dict:
    """Set a device's sidechain audio input using display_name options from get_device_routing."""
    return get_ableton_connection().send_command(
        "set_device_routing",
        {
            "track_index": track_index,
            "device_index": device_index,
            "field": field,
            "display_name": display_name,
        },
    )


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False))
def insert_device(
    track_index: TrackIndex,
    device_name: Annotated[
        str,
        Field(
            min_length=1,
            description=(
                "Native Live device name (e.g. 'EQ Eight', 'Compressor', 'Reverb', "
                "'Drum Rack', 'Simpler', 'Wavetable', 'Auto Filter', 'Utility')."
            ),
        ),
    ],
    device_index: Annotated[
        int, Field(ge=-1, description="Insertion index in the chain (-1 appends at the end).")
    ] = -1,
    track_type: TrackType = "track",
    rack_index: DeviceIndex | None = None,
    chain_index: Annotated[
        int | None,
        Field(ge=0, description="Optional chain index inside rack_index (requires rack_index)."),
    ] = None,
) -> dict:
    """Insert a native Ableton Live device directly by name at any chain position (Live 12.3+).

    Supports regular tracks, returns, Master, and chains inside racks. For VST/AU
    plug-ins or custom presets, use search_browser + load_browser_item."""
    return get_ableton_connection().send_command(
        "insert_device",
        params(
            track_index=track_index,
            device_name=device_name,
            device_index=device_index,
            track_type=track_type,
            rack_index=rack_index,
            chain_index=chain_index,
        ),
    )


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False))
def move_device(
    src_track_index: TrackIndex,
    src_device_index: DeviceIndex,
    dst_track_index: TrackIndex,
    dst_device_index: Annotated[
        int, Field(ge=-1, description="Destination index in the target chain (-1 appends).")
    ] = -1,
    src_track_type: TrackType = "track",
    dst_track_type: TrackType = "track",
) -> dict:
    """Move or reorder a device within a track or across tracks (Live 12.3+)."""
    return get_ableton_connection().send_command(
        "move_device",
        {
            "src_track_index": src_track_index,
            "src_device_index": src_device_index,
            "dst_track_index": dst_track_index,
            "dst_device_index": dst_device_index,
            "src_track_type": src_track_type,
            "dst_track_type": dst_track_type,
        },
    )


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False))
def insert_rack_chain(
    track_index: TrackIndex,
    device_index: DeviceIndex,
    chain_index: Annotated[int, Field(ge=-1, description="Insert index (-1 appends).")] = -1,
    name: str | None = None,
    in_note: Annotated[
        int | None, Field(ge=0, le=127, description="Drum Rack pad MIDI note (e.g. 36=kick).")
    ] = None,
    out_note: Annotated[int | None, Field(ge=0, le=127)] = None,
    choke_group: Annotated[int | None, Field(ge=0, le=16)] = None,
) -> dict:
    """Add a new chain to an Instrument, Audio Effect, MIDI Effect, or Drum Rack (Live 12.3+)."""
    return get_ableton_connection().send_command(
        "insert_rack_chain",
        params(
            track_index=track_index,
            device_index=device_index,
            chain_index=chain_index,
            name=name,
            in_note=in_note,
            out_note=out_note,
            choke_group=choke_group,
        ),
    )


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def get_plugin_info(
    track_index: TrackIndex,
    device_index: DeviceIndex,
    track_type: TrackType = "track",
) -> dict:
    """Read a third-party VST/AU PluginDevice's preset list (up to 500), current preset, and editor state."""
    return get_ableton_connection().send_command(
        "get_plugin_info",
        {"track_index": track_index, "device_index": device_index, "track_type": track_type},
    )


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, idempotentHint=True))
def set_plugin_state(
    track_index: TrackIndex,
    device_index: DeviceIndex,
    preset_index: Annotated[int | None, Field(ge=0)] = None,
    preset_name: str | None = None,
    editor_open: bool | None = None,
    track_type: TrackType = "track",
) -> dict:
    """Switch a VST/AU PluginDevice's preset (`preset_index` or `preset_name`) and/or GUI window (`editor_open`)."""
    return get_ableton_connection().send_command(
        "set_plugin_state",
        params(
            track_index=track_index,
            device_index=device_index,
            preset_index=preset_index,
            preset_name=preset_name,
            editor_open=editor_open,
            track_type=track_type,
        ),
    )
