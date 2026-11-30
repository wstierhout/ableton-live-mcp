"""Single source of truth for the toolset groups (ABLETON_TOOLSETS).

A group is a *domain*, which may span several tool modules (e.g. the `generators`
domain covers the basic, advanced, and motif generators). Both the module loader
(`tools/__init__.py`) and `describe_capabilities` (`analysis.py`) read from here,
so adding a module means editing one place and the two stay in sync.
"""

import os

# group -> the tool modules that implement it.
GROUP_MODULES = {
    "session": ["session"],
    "tracks": ["tracks"],
    "clips": ["clips"],
    "devices": ["devices", "device_kb"],
    "browser": ["browser"],
    "arrangement": ["arrangement"],
    "generators": ["generators", "generators_advanced", "motif"],
    "audio": ["audio"],
    "analysis": ["analysis", "keys", "audio_analysis"],
    "offline": ["offline", "offline_racks"],
    "recipes": ["recipes"],
    "prompts": ["prompts"],
}

_requested = os.environ.get("ABLETON_TOOLSETS", "").strip()
ENABLED_GROUPS = (
    list(dict.fromkeys(g.strip().lower() for g in _requested.split(",") if g.strip()))
    if _requested and _requested.lower() != "all"
    else list(GROUP_MODULES)
)
_unknown = [g for g in ENABLED_GROUPS if g not in GROUP_MODULES]
if _unknown:
    raise ValueError(
        f"Unknown ABLETON_TOOLSETS: {_unknown}. Valid groups: "
        f"{[g for g in GROUP_MODULES if g != 'prompts']}"
    )
if "prompts" not in ENABLED_GROUPS:
    ENABLED_GROUPS.append("prompts")
ENABLED_MODULES = tuple(
    dict.fromkeys(module for group in ENABLED_GROUPS for module in GROUP_MODULES[group])
)

# group -> one-line summary for agent orientation (describe_capabilities).
GROUP_DESCRIPTIONS = {
    "session": "transport (confirmed play/stop/seek/jump/views), set_session_settings (tempo, meter, confirmed loop, scale, metronome, groove/swing, record, Link, crossfader), scenes (manage_scene/delete_scene), locators, history (undo/redo), batch_commands, save_set, one-call snapshot",
    "tracks": "get_track_info (track/return/master + routing/meters/group), create_track (midi/audio/return/take_lane), duplicate_track, set_track_settings (multi-field mixer/sends/routing/fold/color patch), delete_track (track/return), delete_device (track/return/master)",
    "clips": "create_clip (MIDI or audio_path), compact bar|beat MIDI notation (write_clip_notation/read_clip_notation), edit_notes (add/remove/replace), set_clip_settings (name/color/loop/warp/pitch/meter/groove patch), clip_playback (fire/stop), clip_operation (quantize/duplicate/crop), delete_clip",
    "devices": "insert_device (native Live 12.3+ by name), move_device, insert_rack_chain, load_browser_item (track/return/master + optional device_index), unified get_device_parameters & set_device_parameter (track/return/master + nested rack chains, query= filter, batch values={...} patch, display units), set_device_enabled, get_rack_info (chains & drum pads), set_drum_pad, rack_variation, Simpler mode/sample, sidechain routing, VST/AU plugins (get_plugin_info/set_plugin_state), describe_device KB",
    "browser": "cached search_browser (with refresh), browse_library (tree or folder path), preview_browser (start/stop), load_drum_kit",
    "arrangement": "get_arrangement_clips, duplicate_to_arrangement, delete_arrangement_clip, write_automation, read_automation, clear_automation",
    "generators": "generate_drums (pattern/groove/euclidean/grid), generate_chords (voiced/basic/genre), generate_bass (pattern/walking), generate_melody, transform_clip (transpose/invert/retrograde/augment/humanize), generate_process (phase/additive), setup_session",
    "audio": "record_section to WAV via Resampling without the Export dialog (auto-pauses/restores wrapping loops)",
    "analysis": "AI Ears local audio analysis: analyze_audio_file (BS.1770-4 LUFS, 4x true peak, 7-band spectrum, stereo image, start_seconds slicing), compare_audio_files (section-aligned A/B deltas), visualize_audio_file (inline spectrogram + waveform PNG), detect_key (session/track/clip/als), analyze_mix, session_diff, describe_capabilities",
    "offline": "inspect_als (summary/tracks/details/midi/unfinished), als_diff, and inspect_adg (summary/analyze/edition), all with Live closed",
    "recipes": "list_recipes and apply_recipe to scaffold a genre starter in one call",
}
