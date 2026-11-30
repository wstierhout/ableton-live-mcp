"""Ableton browser navigation, search, auditioning, and drum-kit loading."""

from mcp.types import ToolAnnotations

from ..app import mcp
from ..connection import AbletonCommandError, get_ableton_connection
from ._util import BrowserItemUri, BrowserPath, TrackIndex, params


def _browser_result(ableton, command, arguments):
    result = ableton.send_command(command, arguments)
    if result.get("error"):  # Older bridges returned lookup failures as successful payloads.
        raise AbletonCommandError(str(result["error"]), {"may_have_applied": False})
    return result


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
def browse_library(path: str | None = None, category_type: str = "all") -> dict:
    """Browse Live's library tree without searching.

    - Omit `path` to list top-level browser roots (`category_type`: 'all' or e.g.
      instruments, sounds, drums, audio_effects, midi_effects, plugins, user_library,
      packs, samples, clips, grooves).
    - Pass `path` (e.g. 'drums/acoustic') to list immediate items inside that folder.
    Prefer search_browser when you already know a name."""
    conn = get_ableton_connection()
    if path is not None and path.strip():
        return _browser_result(conn, "get_browser_items_at_path", {"path": path})
    result = _browser_result(conn, "get_browser_tree", {"category_type": category_type})
    result["category_count"] = len(result.get("categories", []))
    if category_type != "all" and not result["category_count"] and not result.get("partial"):
        raise AbletonCommandError(f"Browser category '{category_type}' is unavailable")
    return result


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
def search_browser(
    query: str,
    category: str | None = None,
    max_results: int = 25,
    refresh: bool = False,
) -> dict:
    """Search Ableton's browser by display name (case-insensitive substring).

    Returns loadable items with URIs for load_browser_item; plugin matches carry
    `format` ('vst3'/'vst2'/'au') and rank VST3 before VST2/AU. Completed roots
    are cached in memory for ~2 minutes; pass `refresh=true` after installing new
    presets/plugins. Check `partial`/`limit_reasons` before assuming no match."""
    return get_ableton_connection().send_command(
        "search_browser",
        params(
            query=query,
            max_results=max_results,
            category=category,
            refresh=True if refresh else None,
        ),
    )


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False))
def preview_browser(item_uri: str | None = None) -> dict:
    """Audition a browser item (`item_uri` from search_browser/browse_library) without
    loading it onto a track. Omit `item_uri` to stop the active preview."""
    conn = get_ableton_connection()
    if item_uri is None:
        return conn.send_command("stop_browser_preview")
    return conn.send_command("preview_browser_item", {"item_uri": item_uri})


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False, idempotentHint=False))
def load_drum_kit(
    track_index: TrackIndex,
    rack_uri: BrowserItemUri,
    kit_path: BrowserPath,
) -> str:
    """Resolve the first loadable kit at `kit_path`, then load a rack and that kit.

    A missing kit fails before edits. Prefer load_browser_item when one known URI
    is sufficient."""
    ableton = get_ableton_connection()
    result = _browser_result(ableton, "get_browser_items_at_path", {"path": kit_path})
    kit = next(
        (
            item
            for item in result.get("items", [])
            if item.get("is_loadable")
            and isinstance(item.get("uri"), str)
            and item["uri"]
            and item["uri"] != rack_uri
        ),
        None,
    )
    if kit is None:
        reason = (
            "Browser listing is incomplete" if result.get("partial") else "No loadable kit found"
        )
        raise AbletonCommandError(
            f"{reason} at '{kit_path}'; no rack was loaded",
            {"phase": "preflight", "may_have_applied": False, "completed_count": 0},
        )
    completed = []
    try:
        for uri in (rack_uri, kit["uri"]):
            loaded = ableton.send_command(
                "load_browser_item", {"track_index": track_index, "item_uri": uri}
            )
            completed.append({"uri": uri, "result": loaded})
    except Exception as exc:
        raise AbletonCommandError(
            f"Drum-kit loading failed after {len(completed)} completed loads: {exc}. "
            "Completed edits were not rolled back.",
            {
                **getattr(exc, "details", {}),
                "completed_count": len(completed),
                "completed_results": completed,
                "may_have_applied": bool(completed)
                or getattr(exc, "details", {}).get("may_have_applied", True),
            },
        ) from exc
    return f"Loaded drum rack and kit '{kit.get('name', kit['uri'])}' on track {track_index}"
