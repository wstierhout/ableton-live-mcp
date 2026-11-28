"""Recipe system: one call scaffolds a genre-flavored starting point.

A recipe sets the tempo, creates and names tracks, tries to load fitting
instruments (best effort, since it depends on the user's library), and writes
generated parts. Recipes only orchestrate existing tools and the pure generators,
so they add no new Live-API surface.
"""

from mcp.types import ToolAnnotations

from ..app import mcp
from ..connection import AbletonCommandError, get_ableton_connection, logger
from . import generators_advanced as ga
from ._util import params
from .generators import _write_clip


def _try_load(conn, track_index, query, expected_track_id=None):
    """Best-effort: search the browser and load the first fitting item. Search/
    load failures are swallowed so the recipe still completes (the track is just
    silent until an instrument is added) - but a dead connection or stale track
    target is not. Returns the instrument name plus search coverage or a warning."""
    try:
        result = conn.send_command("search_browser", {"query": query, "max_results": 5})
        matches = result.get("matches") if isinstance(result, dict) else None
        loadable = [m for m in (matches or []) if isinstance(m, dict) and m.get("uri")]
        pick = next((m for m in loadable if m.get("is_device")), None) or (
            loadable[0] if loadable else None
        )
        if pick:
            conn.send_command(
                "load_browser_item",
                params(
                    track_index=track_index,
                    item_uri=pick["uri"],
                    expected_track_id=expected_track_id,
                ),
            )
            return {
                "instrument": pick.get("name"),
                "search_partial": bool(result.get("partial")),
                "search_limit_reasons": result.get("limit_reasons", []),
            }
        if isinstance(result, dict) and result.get("partial"):
            return {
                "instrument": None,
                "search_partial": True,
                "search_limit_reasons": result.get("limit_reasons", []),
                "warning": "Browser search incomplete; no instrument selected. Narrow the category/query.",
            }
    except AbletonCommandError as e:
        if "stale track target" in str(e).lower():
            raise
        logger.debug(f"Recipe instrument load skipped ({query!r}): {e}")
        return {"instrument": None, "warning": str(e)}
    return {"instrument": None, "search_partial": False}


def _build(
    conn, tempo, key, scale, bars, *, genre, drum_style, bass_query, chord_query, chord_style
):
    if bars < 1:
        raise ValueError("bars must be at least 1")
    chords = ga.progression_for_genre(genre, key, scale, bars)
    # Validate/generate every part before editing the set.
    drum_bars = min(bars, 2)
    drum_notes = ga.drum_groove(bars=drum_bars, style=drum_style)
    bass_notes = ga.walking_bass(chords, key=key, scale=scale)
    chord_notes = ga.voice_progression(chords, style=chord_style)
    length = bars * 4.0
    parts = (
        ("Drums", "drum", drum_bars * 4.0, drum_notes),
        ("Bass", bass_query, length, bass_notes),
        ("Chords", chord_query, length, chord_notes),
    )
    created = conn.send_command(
        "batch",
        {
            "commands": [{"type": "set_tempo", "params": {"tempo": tempo}}]
            + [{"type": "create_midi_track", "params": {"index": -1}} for _ in parts]
        },
    )
    created_tracks = [(r["result"]["index"], r["result"].get("id")) for r in created["results"][1:]]
    conn.send_command(
        "batch",
        {
            "commands": [
                {
                    "type": "set_track_name",
                    "params": params(track_index=idx, name=name, expected_track_id=tid),
                }
                for (idx, tid), (name, _, _, _) in zip(created_tracks, parts)
            ]
        },
    )
    result = {"genre": genre, "tempo": tempo, "key": key, "progression": chords, "tracks": []}
    for (idx, tid), (name, query, clip_len, notes) in zip(created_tracks, parts):
        loaded = _try_load(conn, idx, query, expected_track_id=tid)
        count = _write_clip(idx, 0, clip_len, notes, expected_track_id=tid)
        result["tracks"].append({"name": name, "index": idx, "note_count": count, **loaded})
    return result


RECIPES = {
    "lofi_beat": {
        "description": "Dusty lofi hip-hop starter: swung drums, walking upright bass, rootless Rhodes chords in a jazzy minor key.",
        "defaults": {"tempo": 82, "key": "F", "scale": "minor", "bars": 4},
        "args": {
            "genre": "lofi",
            "drum_style": "lofi",
            "bass_query": "bass",
            "chord_query": "electric piano",
            "chord_style": "rootless",
        },
    },
    "house_groove": {
        "description": "Four-on-the-floor house starter: driving drums, offbeat bass, shell-voiced piano stabs.",
        "defaults": {"tempo": 124, "key": "A", "scale": "minor", "bars": 4},
        "args": {
            "genre": "house",
            "drum_style": "house",
            "bass_query": "bass",
            "chord_query": "piano",
            "chord_style": "shell",
        },
    },
}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def list_recipes() -> dict:
    """List the built-in composition recipes (name, description, and default
    tempo/key/scale/bars), for use with apply_recipe."""
    return {
        n: {"description": r["description"], "defaults": r["defaults"]} for n, r in RECIPES.items()
    }


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
def apply_recipe(
    name: str,
    tempo: float | None = None,
    key: str | None = None,
    scale: str | None = None,
    bars: int | None = None,
) -> dict:
    """Scaffold a genre starter in one call: set the tempo, add Drums, Bass, and
    Chords MIDI tracks, try to load fitting instruments, and write generated
    parts. `name` is one from list_recipes (e.g. "lofi_beat", "house_groove").
    tempo/key/scale/bars override the recipe defaults. Adds new tracks; it does
    not overwrite existing ones."""
    recipe = RECIPES.get(name)
    if recipe is None:
        raise ValueError(f"Unknown recipe '{name}'. Options: {sorted(RECIPES)}")
    d = recipe["defaults"]
    result = _build(
        get_ableton_connection(),
        tempo if tempo is not None else d["tempo"],
        key or d["key"],
        scale or d["scale"],
        bars if bars is not None else d["bars"],
        **recipe["args"],
    )
    return result
