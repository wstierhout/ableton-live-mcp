"""MCP prompts: guided workflows that encode the server's conventions."""

from ..app import mcp


@mcp.prompt()
def make_a_beat(genre: str = "lofi hip hop", bpm: str = "80") -> str:
    """Guided workflow: compose a beat from scratch in the current Live set."""
    return f"""Compose a {genre} beat at {bpm} BPM in the connected Ableton Live set.

Follow this workflow:
1. get_session_snapshot to inspect the set; set_session_settings(tempo={bpm}).
2. Create tracks with create_track(kind="midi", name=...) (drums, bass, chords, ...).
3. Add native instruments with insert_device, or find presets with search_browser
   and load them with load_browser_item.
4. Write MIDI parts with write_clip_notation (compact bar|beat syntax with chords,
   drum names like kick/snare/chat/ohat, velocity, probability) or generate_drums /
   generate_chords / generate_bass. Use set_clip_settings for grooves/loops.
5. Use batch_commands for multi-step wire edits. Native Undo can split a batch;
   inspect after each history(action="undo") before undoing again.
6. Audition with clip_playback(action="fire") or record_section + analyze_audio_file
   / visualize_audio_file; iterate before arranging.
7. Arrange with duplicate_to_arrangement (overwrites destination range), then
   transport(action="play") to review."""


@mcp.prompt()
def mix_and_master() -> str:
    """Guided workflow: balance, bus processing, and in-Live mastering."""
    return """Mix and master the current Ableton Live set:

1. get_session_snapshot + get_track_info for tracks needing detail (include_routing/meters).
2. Balance with set_track_settings (volume 0.85 = 0 dB unity; pan -1..1; sends={0: 0.25}).
3. Shared space: create_track(kind="return") if needed, insert_device(track_index=0,
   track_type="return", device_name="Reverb"), then set sends via set_track_settings.
4. Character: insert_device (EQ Eight, Compressor, Saturator), then
   get_device_parameters(..., query=...) BEFORE set_device_parameter (supports
   batch `values={...}` patches and display units like "250 Hz" and "-3 dB").
5. Master: insert_device(track_index=0, track_type="master", device_name="Limiter"),
   get_device_parameters(track_index=0, device_index=..., track_type="master"), and
   set Ceiling to "-1 dB".
6. A/B with set_device_enabled; verify audio with record_section + analyze_audio_file.
   Use history(action="undo") to revert mistakes."""


@mcp.prompt()
def start_a_track(genre: str = "lofi") -> str:
    """Guided workflow: scaffold a genre starter fast, then build on it."""
    return f"""Start a {genre} track in the connected Ableton Live set.

1. list_recipes, then apply_recipe (e.g. "lofi_beat" or "house_groove") to lay down
   tempo, Drums/Bass/Chords tracks, and generated parts in one call.
2. detect_key(scope="session") to confirm the key, then generate more parts:
   generate_melody, generate_bass(mode="walking"), or generate_chords(mode="voiced"|"genre").
3. Add rhythmic variation with generate_drums(mode="euclidean") and
   transform_clip(op="humanize") for feel.
4. Audition with clip_playback(action="fire"); iterate with seeds before arranging."""


@mcp.prompt()
def sound_design(target: str = "warm lofi Rhodes") -> str:
    """Guided workflow: shape an instrument and its effect chain."""
    return f"""Design a "{target}" sound in the connected Ableton Live set.

1. Insert a native synth via insert_device or search_browser + load_browser_item
   onto a MIDI track; write a test clip with write_clip_notation.
2. Shape the tone with insert_device (EQ Eight, Saturator, Auto Filter, Reverb on
   a return with track_type="return").
3. Call describe_device for guidance (note `curve` units are perceptual), then
   get_device_parameters (supports query= and rack chains via chain_index +
   chain_device_index from get_rack_info), then set_device_parameter.
4. For sample-based sounds, load a sample into Simpler and use
   set_simpler_playback_mode (2 = Slicing) to chop it.
5. For rack sound-design, use rack_variation(action="randomize") to explore, then
   "store" the ones you like."""


@mcp.prompt()
def analyze_and_improve() -> str:
    """Guided workflow: use AI Ears and read-back tools to judge and improve the set."""
    return """Review and improve the current Ableton Live set using AI Ears & analysis tools:

1. get_session_snapshot for an overview; analyze_mix to flag structural issues
   (high faders, muted/empty tracks, silent MIDI tracks).
2. detect_key(scope="session") to check tonal consistency; fix out-of-key parts.
3. Bounce a 4-8 bar slice with record_section(start_beat, end_beat) and measure
   calibrated LUFS/true peak/7-band spectrum/stereo width with analyze_audio_file,
   A/B against a previous take or reference with compare_audio_files, and inspect
   the spectrogram + waveform PNG with visualize_audio_file.
4. Make fixes (set_track_settings, set_device_parameter, edit_notes), calling
   session_diff before and after to verify changes.
5. For ducking, use set_device_routing to sidechain a Compressor to the kick, then
   enable its "S/C On" parameter."""
