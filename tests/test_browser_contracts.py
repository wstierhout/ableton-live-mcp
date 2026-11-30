"""Browser behavior through the real bridge dispatcher and MCP result boundary."""

import asyncio
from types import SimpleNamespace as S

import pytest

from ableton_live_mcp.app import mcp
from ableton_live_mcp.tools import browser, devices


def item(name, children=(), uri=None):
    return S(
        name=name,
        children=children,
        uri=uri,
        is_folder=bool(children),
        is_loadable=bool(uri),
        is_device=False,
    )


@pytest.fixture
def library(bridge, bridge_connection, monkeypatch):
    kit = item("Kit", uri="kit:one")
    roots = S(
        drums=item("Drums", [kit]), user_library=item("User Library"), load_item=lambda _: None
    )
    bridge.application = lambda: S(browser=roots)
    bridge._song.tracks = [S(name="Drums")]
    bridge._song.view = S(selected_track=None)
    monkeypatch.setattr(browser, "get_ableton_connection", lambda: bridge_connection)
    return roots


def call(name, arguments):
    return asyncio.run(mcp.call_tool(name, arguments))


def test_browser_listing_reports_real_roots_and_children(library):
    result = call("browse_library", {}).structuredContent["data"]
    assert result["category_count"] == 2
    assert set(result["available_categories"]) == {"drums", "user_library"}
    assert {entry["path"] for entry in result["categories"]} == {"drums", "user_library"}
    children = call("browse_library", {"path": "drums"}).structuredContent["data"]
    assert children["item_count"] == 1 and not children["partial"]
    assert children["items"][0]["uri"] == "kit:one"
    assert call("browse_library", {"path": "drums/Kit"}).structuredContent["data"]["items"] == []


def test_browser_category_accepts_display_capitalization(library, bridge):
    result = bridge.dispatch(
        {"type": "search_browser", "params": {"query": "Kit", "category": "Drums"}}
    )
    assert result["status"] == "success", result
    assert result["result"]["matches"][0]["uri"] == "kit:one"
    all_roots = call("browse_library", {"category_type": "All"})
    assert not all_roots.isError and all_roots.structuredContent["data"]["category_count"] == 2
    library.plugins = item("Plug-Ins", [item("Plugin", uri="plugin:one")])
    plugins = bridge.dispatch(
        {"type": "search_browser", "params": {"query": "Plugin", "category": "Plug-Ins"}}
    )
    assert plugins["status"] == "success" and plugins["result"]["match_count"] == 1
    for display_root in ("Plug-Ins", "User Library"):
        listed = call("browse_library", {"path": display_root})
        assert not listed.isError, listed
    assert call("browse_library", {"path": "all"}).isError


@pytest.mark.parametrize(
    "track_type,expected_cmd,expected_params",
    [
        ("track", "load_browser_item", {"track_index": 2, "item_uri": "device:one"}),
        ("return", "load_device_to_return", {"return_index": 2, "item_uri": "device:one"}),
        ("master", "load_device_to_master", {"item_uri": "device:one"}),
    ],
)
def test_unified_load_browser_item_routes_by_track_type(
    monkeypatch, track_type, expected_cmd, expected_params
):
    calls = []
    monkeypatch.setattr(
        devices,
        "get_ableton_connection",
        lambda: S(
            send_command=lambda name, params: calls.append((name, params)) or {"loaded": True}
        ),
    )
    result = call(
        "load_browser_item", {"uri": "device:one", "track_index": 2, "track_type": track_type}
    )
    assert not result.isError
    assert calls[-1] == (expected_cmd, expected_params)
    bad = call("load_browser_item", {"uri": "   ", "track_index": 2, "track_type": track_type})
    assert bad.isError and len(calls) == 1


def test_missing_browser_path_stops_batch_before_later_edit(library, bridge):
    result = bridge.dispatch(
        {
            "type": "batch",
            "params": {
                "commands": [
                    {"type": "get_browser_items_at_path", "params": {"path": "drums/Missing"}},
                    {"type": "set_tempo", "params": {"tempo": 150}},
                ]
            },
        }
    )
    assert result["status"] == "error" and result["details"]["completed_count"] == 0
    assert bridge._song.tempo == 120


@pytest.mark.parametrize("path", ["drums/Missing", "user_library"])
def test_kit_preflight_leaves_devices_untouched(library, bridge, path):
    loaded = []
    bridge._load_browser_item = lambda track, uri: loaded.append(uri)
    result = call("load_drum_kit", {"track_index": 0, "rack_uri": "rack:one", "kit_path": path})
    assert result.isError and result.structuredContent["error"]
    assert loaded == []


def test_kit_load_failure_discloses_completed_rack(library, bridge):
    loaded = []

    def load(track, uri):
        if uri == "kit:one":
            raise RuntimeError("Kit became unavailable")
        loaded.append(uri)
        return {"loaded": True, "uri": uri}

    bridge._load_browser_item = load
    result = call("load_drum_kit", {"track_index": 0, "rack_uri": "rack:one", "kit_path": "drums"})
    error = result.structuredContent["error"]
    assert result.isError and loaded == ["rack:one"]
    assert error["completed_count"] == 1 and error["may_have_applied"]
    assert error["completed_results"][0]["uri"] == "rack:one"


def test_legacy_lookup_error_remains_an_mcp_failure(monkeypatch):
    sent = []
    connection = S(send_command=lambda name, params: sent.append(name) or {"error": "Missing"})
    monkeypatch.setattr(browser, "get_ableton_connection", lambda: connection)
    result = call("load_drum_kit", {"track_index": 0, "rack_uri": "rack:one", "kit_path": "drums"})
    assert result.isError and sent == ["get_browser_items_at_path"]


def test_search_handles_avoid_cold_scan_and_stale_handles_are_discarded(library, bridge):
    loaded = []
    library.load_item = loaded.append
    bridge._BROWSER_LOOKUP_NODES = 1
    failed = bridge.dispatch(
        {"type": "load_browser_item", "params": {"track_index": 0, "item_uri": "kit:one"}}
    )
    assert failed["status"] == "error" and failed["details"]["partial"]
    assert failed["details"]["limit_reasons"] == ["scan_budget"] and loaded == []
    found = bridge.dispatch({"type": "search_browser", "params": {"query": "Kit"}})
    assert found["result"]["matches"][0]["uri"] == "kit:one"
    bridge.dispatch(
        {"type": "load_browser_item", "params": {"track_index": 0, "item_uri": "kit:one"}}
    )
    assert loaded == [library.drums.children[0]]
    loaded[0].uri = "invalidated"
    library.drums.children = [item("Replacement", uri="kit:one")]
    bridge._BROWSER_LOOKUP_NODES = 10
    bridge.dispatch(
        {"type": "load_browser_item", "params": {"track_index": 0, "item_uri": "kit:one"}}
    )
    assert loaded[-1].name == "Replacement"


def test_bounded_listing_does_not_claim_complete(library, bridge):
    bridge._BROWSER_LIST_LIMIT = 1
    library.drums.children.append(item("Second kit", uri="kit:two"))
    result = call("browse_library", {"path": "drums"}).structuredContent["data"]
    assert result["partial"] and result["item_count"] == 1
    assert result["limit_reasons"] == ["listing_budget"]


def test_inaccessible_root_is_partial_and_methods_are_not_categories(
    bridge, monkeypatch, bridge_connection
):
    class UnreadableBrowser:
        user_library = item("User Library")

        @property
        def drums(self):
            raise RuntimeError("Library is rebuilding")

    bridge.application = lambda: S(browser=UnreadableBrowser())
    monkeypatch.setattr(browser, "get_ableton_connection", lambda: bridge_connection)
    result = call("browse_library", {}).structuredContent["data"]
    assert result["partial"] and result["errors"]["drums"] == "Library is rebuilding"
    assert result["category_count"] == 1
    assert call("browse_library", {"path": "load_item"}).isError


def test_search_browser_caches_completed_roots_and_supports_refresh(library, bridge):
    first = bridge.dispatch({"type": "search_browser", "params": {"query": "Kit"}})["result"]
    assert first["cached"] is False and first["match_count"] == 1
    # Second search hits the in-memory index without re-walking Live's tree.
    second = bridge.dispatch({"type": "search_browser", "params": {"query": "kit"}})["result"]
    assert second["cached"] is True and second["matches"][0]["uri"] == "kit:one"
    # refresh=True forces a fresh walk and picks up newly added presets.
    library.drums.children.append(item("Snare Kit", uri="kit:two"))
    refreshed = bridge.dispatch(
        {"type": "search_browser", "params": {"query": "kit", "refresh": True}}
    )["result"]
    assert refreshed["cached"] is False and refreshed["match_count"] == 2
    # Stale cached handle self-heals by re-walking that root.
    library.drums.children[0].uri = "changed:uri"
    healed = bridge.dispatch({"type": "search_browser", "params": {"query": "kit"}})["result"]
    assert healed["cached"] is False
    assert {m["uri"] for m in healed["matches"]} == {"changed:uri", "kit:two"}


def test_refresh_evicts_stale_index_and_fresh_budget_isolated(library, bridge):
    # Warm cache with 1 item, add a second item, refresh with max_results=1 (partial walk).
    first = bridge.dispatch({"type": "search_browser", "params": {"query": "kit"}})["result"]
    assert first["match_count"] == 1
    library.drums.children.append(item("Second Kit", uri="kit:two"))
    partial = bridge.dispatch(
        {"type": "search_browser", "params": {"query": "kit", "refresh": True, "max_results": 1}}
    )["result"]
    assert partial["partial"] is True
    # Subsequent ordinary search must NOT resurrect the stale 1-item index.
    after = bridge.dispatch({"type": "search_browser", "params": {"query": "Second"}})["result"]
    assert after["cached"] is False and after["match_count"] == 1
    assert after["matches"][0]["uri"] == "kit:two"

    # Cached root's visited count must not consume another uncached root's scan budget.
    library.instruments = item(
        "Instruments", [item("Pad", uri="inst:pad"), item("Lead", uri="inst:lead")]
    )
    bridge._BROWSER_NODE_LIMIT = 2
    found = bridge.dispatch({"type": "search_browser", "params": {"query": "Lead"}})["result"]
    assert found["match_count"] == 1 and found["matches"][0]["uri"] == "inst:lead"


def test_search_browser_tags_plugin_formats_and_ranks_vst3_before_au(library, bridge):
    # Live lists AUv2 alphabetically before VST2 and VST3 under Plug-Ins.
    library.plugins = item(
        "Plug-Ins",
        [
            item(
                "AUv2",
                [item("TapeComp 3", uri="query:Plugins#AUv2:VendorA:TapeComp")],
            ),
            item(
                "VST2",
                [item("TapeComp 3", uri="query:Plugins#VST:VendorA:TapeComp")],
            ),
            item(
                "VST3",
                [item("TapeComp 3", uri="query:Plugins#VST3:VendorA:TapeComp")],
            ),
        ],
    )
    # Cold search with max_results=1 still visits VST3 before AUv2!
    cold_one = bridge.dispatch(
        {
            "type": "search_browser",
            "params": {"query": "TapeComp", "category": "plugins", "max_results": 1},
        }
    )["result"]
    assert cold_one["cached"] is False and cold_one["matches"][0]["format"] == "vst3"

    # Full cold search ranks VST3 -> VST2 -> AU and handles '#VST%203:' URIs.
    library.plugins.children[2].children.append(
        item("TapeComp Space", uri="query:Plugins#VST%203:VendorA:TapeCompSpace")
    )
    cold = bridge.dispatch(
        {
            "type": "search_browser",
            "params": {"query": "TapeComp", "category": "plugins", "refresh": True},
        }
    )["result"]
    assert [m["format"] for m in cold["matches"]] == ["vst3", "vst3", "vst2", "au"]
    # Cached search preserves VST3-first even when max_results=1.
    cached_one = bridge.dispatch(
        {
            "type": "search_browser",
            "params": {"query": "TapeComp", "category": "plugins", "max_results": 1},
        }
    )["result"]
    assert cached_one["cached"] is True
    assert cached_one["matches"][0]["format"] == "vst3"

    # Mixed search across native roots + plugins keeps native positions intact and
    # never tags non-plugin paths containing 'VST3/' as plugins.
    library.drums = item("Drums", [item("TapeComp Drum Kit", uri="file:///Samples/VST3/Kit.wav")])
    mixed = bridge.dispatch(
        {"type": "search_browser", "params": {"query": "TapeComp", "refresh": True}}
    )["result"]
    assert mixed["matches"][0]["uri"] == "file:///Samples/VST3/Kit.wav"
    assert "format" not in mixed["matches"][0]
    assert [m["format"] for m in mixed["matches"][1:]] == ["vst3", "vst3", "vst2", "au"]


def test_load_browser_item_positions_loaded_device_and_preflights(library, bridge):
    class FakeDev:
        def __init__(self, name):
            self.name = name

    eq, lim = FakeDev("EQ Eight"), FakeDev("Limiter")
    ret_rev = FakeDev("Reverb")
    master_lim = FakeDev("MasterLim")
    track = S(name="Keys", devices=[eq, lim])
    ret = S(name="A-Verb", devices=[ret_rev])
    master = S(name="Master", devices=[master_lim])
    bridge._song.tracks = [track]
    bridge._song.return_tracks = [ret]
    bridge._song.master_track = master

    loaded_calls = []

    def load_item(browser_item):
        loaded_calls.append(browser_item.uri)
        if browser_item.uri == "clip:none":
            return
        bridge._song.view.selected_track.devices.append(FakeDev(browser_item.name))

    def move_device(device, dst_track, target_idx):
        src_track = next(t for t in (track, ret, master) if device in t.devices)
        old_idx = src_track.devices.index(device)
        src_track.devices.remove(device)
        insert_at = (
            target_idx - 1 if (src_track is dst_track and target_idx > old_idx) else target_idx
        )
        dst_track.devices.insert(insert_at, device)

    library.load_item = load_item
    library.plugins = item(
        "Plug-Ins",
        [
            item("EPiano", uri="plugin:epiano"),
            item("DelayFX", uri="plugin:delay"),
            item("NoDeviceClip", uri="clip:none"),
        ],
    )

    # Preflight fails BEFORE calling load_item when Live < 12.3 lacks move_device
    no_api = bridge.dispatch(
        {
            "type": "load_browser_item",
            "params": {"track_index": 0, "item_uri": "plugin:epiano", "device_index": 0},
        }
    )
    assert no_api["status"] == "error"
    assert no_api["details"]["may_have_applied"] is False
    assert loaded_calls == []

    # Enable Live 12.3+ move_device
    bridge._song.move_device = move_device

    # Out-of-range device_index fails BEFORE load_item
    oob = bridge.dispatch(
        {
            "type": "load_browser_item",
            "params": {"track_index": 0, "item_uri": "plugin:epiano", "device_index": 5},
        }
    )
    assert oob["status"] == "error" and oob["details"]["may_have_applied"] is False
    assert loaded_calls == []

    # Load onto regular track at device_index=0 moves newly loaded device ahead of EQ & Limiter
    placed = bridge.dispatch(
        {
            "type": "load_browser_item",
            "params": {"track_index": 0, "item_uri": "plugin:epiano", "device_index": 0},
        }
    )
    assert placed["status"] == "success", placed
    assert placed["result"]["device_index"] == 0
    assert [d.name for d in track.devices] == ["EPiano", "EQ Eight", "Limiter"]

    # Load without device_index reports the observed device_index
    appended = bridge.dispatch(
        {"type": "load_browser_item", "params": {"track_index": 0, "item_uri": "plugin:delay"}}
    )
    assert appended["status"] == "success" and appended["result"]["device_index"] == 3

    # Return and Master tracks support positioned loading too
    ret_res = bridge.dispatch(
        {
            "type": "load_device_to_return",
            "params": {"return_index": 0, "item_uri": "plugin:delay", "device_index": 0},
        }
    )
    assert ret_res["status"] == "success" and ret_res["result"]["device_index"] == 0
    assert [d.name for d in ret.devices] == ["DelayFX", "Reverb"]

    master_res = bridge.dispatch(
        {
            "type": "load_device_to_master",
            "params": {"item_uri": "plugin:delay", "device_index": 0},
        }
    )
    assert master_res["status"] == "success" and master_res["result"]["device_index"] == 0
    assert [d.name for d in master.devices] == ["DelayFX", "MasterLim"]

    # Batch preflight accepts device_index on load_browser_item
    batched = bridge.dispatch(
        {
            "type": "batch",
            "params": {
                "commands": [
                    {
                        "type": "load_browser_item",
                        "params": {"track_index": 0, "uri": "plugin:delay", "device_index": 1},
                    }
                ]
            },
        }
    )
    assert batched["status"] == "success", batched
    assert batched["result"]["results"][0]["result"]["device_index"] == 1

    # Item that adds no device reports honest post-load error with may_have_applied=True
    no_dev = bridge.dispatch(
        {
            "type": "load_browser_item",
            "params": {"track_index": 0, "item_uri": "clip:none", "device_index": 0},
        }
    )
    assert no_dev["status"] == "error" and no_dev["details"]["may_have_applied"] is True

    # Post-load move failure reports actual loaded device_index honestly
    def failing_move(*_args):
        raise RuntimeError("Cannot place instrument after audio effect")

    bridge._song.move_device = failing_move
    move_err = bridge.dispatch(
        {
            "type": "load_browser_item",
            "params": {"track_index": 0, "item_uri": "plugin:epiano", "device_index": 1},
        }
    )
    assert move_err["status"] == "error"
    assert move_err["details"]["may_have_applied"] is True
    assert move_err["details"]["loaded"] is True
    assert move_err["details"]["device_index"] == len(track.devices) - 1
