# Changelog

## Unreleased

### Fixed

- **Devices inside a rack on the Master or a return are now reachable.**
  `set_device_parameter` (with `chain_index` + `chain_device_index`) and `get_rack_info`
  accept `track_type='master'` / `'return'`; the Remote Script's `set_chain_device_parameter`
  and `get_rack_chains` take a `track_type`. Before, a mastering rack on the Master could be
  read (`get_device_parameters`) but its inner devices could not be listed, enabled or
  changed. New handshake capability `unified_chain_targets`; an older bridge gets a clear
  "capability missing" error instead of a silent miss. Regular-track behaviour is unchanged.

## 2.0.1 — 2026-11-30

### Fixed

- **Live 11.0 MIDI editing & reading (`remote_script/__init__.py`)**: `_edit_notes`
  and `_read_all_notes` now fall back to `Clip.get_notes_extended(...)` when
  `Clip.get_all_notes_extended()` (added in Live 11.1) is absent, instead of applying
  the edit and failing during readback.
- **Bridge dispatch deadline & Live 11 fallback cleanup**: `_process_command` checks
  the reply deadline before running queued callbacks and respects remaining budget on
  `response_queue.get(...)`; the `schedule_message` fallback drains pending
  `on_disconnect` callbacks during `disconnect()`; `start_server()` skips
  `SO_REUSEADDR` on Windows.
- **Older-Live compatibility & preflight honesty**:
  - Fixed stale V1 tool name (`load_instrument_or_effect` → `load_browser_item`) in
    `_insert_device`'s Live 12.3+ fallback message.
  - Gated the `device_assembly` handshake capability on runtime `insert_device`
    availability and added a Live 12.2+ preflight check on `_create_take_lane`.
  - Marked preflight errors in `_write_midi_clip`, `_create_audio_clip`,
    `_make_note_spec`, `_replace_all_notes`, `_create_take_lane`, `_insert_device`,
    `_move_device`, `_insert_rack_chain`, `_set_plugin_state`, pre-send/not-connected
    errors in `connection.py`, and `ServerClosing` in `execution.py` with
    `may_have_applied: false`.
- **Installer, `doctor`, and cross-OS line endings**:
  - Added `.gitattributes` (`eol=lf`) and LF-normalized Remote Script comparisons and
    hashes across `cli.py` and `remote_script/__init__.py` so Windows wheels and
    portable/macOS installs stay byte-compatible.
  - Added `2.0.0` to `_KNOWN_PREVIOUS_SCRIPT_HASHES` so `2.0.0` users auto-upgrade to
    `2.0.1` without `--replace`.
  - `doctor --json` now includes `installed_script_version` and `hint` (preserving
    `--user-library`), guards against non-integer `bridge_protocol`, and
    `--user-library` rejects passing a `Remote Scripts` subfolder directly.
- **Offline `.als` parsing & tool polish**:
  - `_als_parse.py` now decodes Live's encoded `MainTrack`/`MasterTrack` mixer
    `TimeSignature/Manual` integer (e.g. `7/8`) and marks `IsEnabled="false"` MIDI
    notes with `mute: true` so offline `detect_key` ignores muted notes.
  - `generate_chords(mode="genre")` now forwards `humanize`; `batch_commands`
    validates `track_index`/`clip_index` on `write_clip_notation` steps with a
    `ValueError`; `ABLETON_TOOLSETS` matching is case-insensitive; `set_device_parameter`
    documents that `chain_index`/`chain_device_index` require `track_type='track'`.
- **Packaging & docs**: included `tests/conftest.py` and `CODE_OF_CONDUCT.md` in
  `MANIFEST.in` (fixing `pytest` on extracted PyPI sdists); fixed relative PyPI README
  links and the changelog anchor; corrected the `2.0.0` consolidation count (`156 → 73`
  tools) and added explicit 1.x/2.0 upgrade notes (including `claude mcp remove` before
  re-adding in Claude Code).

## 2.0.0 — 2026-11-30

Live validation targets macOS with Ableton Live 12.4.16; Windows and Live 11
compatibility code is retained but remains unverified.

### Upgrading from 1.x

- **Consolidated 2.0 tool surface (156 → 73 tools):** legacy single-property and
  target-split tools were collapsed into cohesive, typed tools (cutting schema token
  overhead ~30% and reducing round-trips via multi-field patches), while keeping all
  Remote Script wire commands intact for `batch_commands`:
  - `session`: `transport(action=...)`, `set_session_settings(...)`, `manage_scene`,
    `delete_scene`, `history(action='undo'|'redo')`, plus `include_locators` /
    `include_scale` / `include_grooves` on `get_session_info`.
  - `tracks`: `get_track_info` (track/return/master + optional routing/meters/group),
    `create_track(kind=...)`, `set_track_settings(...)` multi-field patch, unified
    `delete_track` and `delete_device`.
  - `devices`: unified `track_type` + `chain_index`/`chain_device_index` on
    `get_device_parameters` and `set_device_parameter` (plus batch `values={...}`
    multi-parameter patches in one round-trip), unified `set_device_enabled` and
    `load_browser_item` (with optional `device_index` placement on Live 12.3+),
    `get_rack_info`, and `describe_device(device_name=None)`.
  - `clips`: `create_clip` (MIDI or `audio_path`), `edit_notes(replace=...)`,
    `set_clip_settings(...)`, `clip_playback`, and `clip_operation` (incl. quantize &
    `duplicate_to`).
  - `browser` / `analysis` / `offline` / `generators`: `browse_library`,
    `preview_browser`, `detect_key(scope=...)`, `inspect_als(view=...)`,
    `inspect_adg(view=...)`, `generate_drums`, `generate_chords`, `generate_bass`,
    `transform_clip(op='humanize'|...)`, and `generate_process`.
- **Upgrade server and Remote Script together:** bump your client config to `@2.0.0`
  (Codex `codex mcp add` overwrites in place; Claude Code needs `claude mcp remove AbletonMCP -s user`
  first), run `uvx mcp-server-ableton-live@2.0.0 install` (automatically backs up and
  upgrades unmodified official 1.x scripts without `--replace`), restart Ableton Live,
  and confirm `uvx mcp-server-ableton-live@2.0.0 doctor --json` reports `"ok": true`
  and `"bridge_protocol": 2`. Protocol-2 writes fail closed on older bridges while
  offline and read-only tools remain available.
- **Direct Python callers & structured results:** MCP tool replies keep text output
  and consistently expose JSON under `structuredContent.data` (or
  `structuredContent.error` with `isError=true`). Direct Python callers of JSON tools
  (e.g. `get_session_info`) now receive `dict` instead of JSON strings.
- **Automation & Undo semantics:** `write_automation` points without `duration` now
  hold until the next point or clip end instead of writing zero-length spikes.
  Beat-zero writes are standalone only and gated to verified Live 12.4.16.
  `batch_commands` discloses Live's native multi-step Undo; `require_single_undo=true`
  allows only one supported `set_track_name`, unautomated `set_track_pan`, or native
  Utility (`StereoGain`) `Gain`/`Output` edit with inactive automation.
- **Rolling back:** stop the MCP server, reinstall the previous package and its
  Remote Script, and restart Live.

### Highlights & community contributions

- **Clip automation** (adapting [#4](https://github.com/wstierhout/ableton-live-mcp/pull/4)
  and [#5](https://github.com/wstierhout/ableton-live-mcp/pull/5)): `write_automation`
  now writes positive hold durations, supports optional explicit durations and
  bounded linear ramps (up to 4,096 steps), and validates complete payloads before
  clearing envelopes (reporting `may_have_applied: false` on preflight rejection).
  Added `read_automation` for bounded sample readback. On verified Live 12.4.16,
  beat-zero writes use a negative left boundary in one Live callback without mutating
  the manual parameter value.
- **Closed-loop audio analysis ("AI Ears")**: `analyze_audio_file` now computes
  ITU-R BS.1770-4 integrated/short-term/momentary LUFS, 4x oversampled true peak
  (dBTP), 7-band spectral balance (sub/bass/low_mid/mid/upper_mid/highs/air +
  centroid & tilt), and stereo phase correlation / mid-side width / L-R balance
  via the native C extension (with pure-Python fallback), with `start_seconds` section
  slicing. Added `compare_audio_files` for section-aligned loudness-matched A/B and
  reference-track comparisons, and `visualize_audio_file` returning inline
  log-frequency spectrogram + waveform PNGs via MCP `ImageContent`.
- **Live 12.3/12.4 device & rack assembly + plugin control**: added `insert_device`
  (native devices on tracks, returns, Master, or inside rack chains without browser
  search), `move_device`, `insert_rack_chain` (with Drum Rack `in_note`/`out_note`/
  `choke_group`), and `get_plugin_info` / `set_plugin_state` (VST/AU preset
  switching and editor window toggle).
- **Compact `bar|beat` MIDI notation**: added `write_clip_notation` and
  `read_clip_notation` (1-indexed `bar|beat` syntax with chords, bar ranges,
  sub-beat fractions, dotted/triplet note lengths, drum names, velocity, and
  probability) for 3–5× smaller MIDI payloads and round-trip clip editing;
  `batch_commands` also auto-compiles `write_clip_notation` steps.
- **Parameter conversion, third-party plugin ergonomics & lookup hints** (combining
  [#6](https://github.com/wstierhout/ableton-live-mcp/pull/6) and
  [#7](https://github.com/wstierhout/ableton-live-mcp/pull/7)): native numeric
  strings, `-inf dB` display endpoints, generic display-unit resolution across
  native and third-party VST/AU plugins (`dB`, `Hz`/`kHz`, `µs`/`ms`/`s`, `%`,
  `x`/`×`, `:1`/`∞:1`, `st`, `dB/oct`, `°`, bipolar pan `25L`/`C`/`25R`/`%L`, and
  outer sentinels like `Off`), `display_min`/`display_max` bounds (capped at
  `<= 128` parameters), `plugin_format` (`vst3`/`vst2`/`au`) metadata with
  VST3-first browser ranking, honest AU/VST limitation hints (Configure-mode
  unmapped parameters, 0–1 host presets, unitless AU floats), quantized label
  matching with warnings, close-match `"Did you mean: ..."` suggestions, and
  shared conversion/readback across top-level, Return, Master, and rack-chain
  setters (`may_have_applied: false` on pre-mutation lookup failures).
- **Return-track settings & Live 12.4 `.als` plug-ins**: added return-track
  naming and mixer settings (`create_track(kind='return', name=...)`,
  `set_track_settings(track_type='return', ...)`), plus Live 12.4 VST3/VST2/AU/
  Max for Live device name extraction in `inspect_als`.
- **Exact recording capture, timeout-proof long-polling & recovery**:
  `record_section` extracts exact PCM sample frames using Live's warp markers while
  preserving `raw_file_path` (no `clip.crop()` Undo pollution), auto-pauses and
  restores wrapping Arrangement loops by default (`disable_loop=true`), switches
  long captures (> `wait_seconds`, default 45 s) to a managed background `job_id`
  poll/cancel flow so multi-minute captures never hit 60–120 s client timeouts,
  disarms owned tracks on completion, cancellation, or server shutdown, detects
  stalled playheads early (`8 s` stall timeout) and cleans up empty `Bounce`
  tracks, retains completed/partial takes on stop-window or timeout failures, and
  preserves intervening user seeks.

### Reliability, safety & performance

- **Bridge protocol 2 & receipts**: fails closed before writes on older bridges
  without blocking offline/read-only tools. Tracks the latest 256 mutation
  receipts (surviving read polling), detects running bridge source hashes in
  `doctor`, closes poisoned connections on non-JSON/HTTP framing prefixes, rejects
  malformed/non-finite bridge replies, and enforces monotonic socket deadlines.
- **Bounded workers & cancellation**: serialized edit workflows keep MCP reads
  responsive, started edits finish cleanly through cancellation, shutdown drains
  workers and startup warm-up before disconnecting, and decoder subprocesses run
  with isolated imports (`-I`) without loading the MCP stack.
- **Batch & Undo truthfulness**: normalizes public tool names and wire arguments
  (`uri`/`item_uri`, clip-region args), preflights full payloads before editing,
  exposes partial-result failures, and makes Live's native multi-step Undo
  explicit (`require_single_undo=true` guards single verified actions and reports
  `undo_step_expected`).
- **Motif & generator safety**: preserves extended note expression (`probability`,
  `velocity_deviation`, `release_velocity`), active phrases, and rests; chooses
  inversion axes by musical time; refuses shifted in-place rebasing, out-of-phrase
  notes, occupied audio clip overwrites, and non-integer transpose amounts before
  editing; enforces 32,000-note pre-allocation budgets.
- **Native audio, fast bridge dispatch & compact reads**: optional C extension
  for WAV PCM, BS.1770-4 loudness, FFT spectrum, and stereo metrics with
  compiler-free pure-Python fallback wheel; `Live.Base.Timer` main-thread
  dispatch (falling back to non-zero `schedule_message(1, ...)`), `TCP_NODELAY`,
  per-root TTL browser search cache with `refresh=true`, single-call
  `write_clip_notation` / `write_midi_clip` & batched recipes, optional `query` filter on
  `get_device_parameters`, and populated-only `get_track_info` clip slots by
  default (`include_empty_slots=true` for all); fair multi-tick browser and
  Session-note scans with partial-coverage reporting; stat-validated,
  size-bounded `.als` parse cache; summary tools skip note-dictionary
  materialization; `delete_track` adds `expected_track_id` and refuses deleting
  the last regular track before mutation.
- **Packaging & release integrity**: pinned build/CI workflows with platform
  wheels + universal fallback wheel, `importlib`-mode test suite, and package
  version advertisement during MCP initialize.

## 1.8.1 — 2026-09-16

- Live 11: the Remote Script no longer logs `Server accept error: timed out` every
  second while idle. Live 11 embeds Python 3.7, where `socket.timeout` is not yet an
  alias of `TimeoutError`, so the listener's one-second accept timeout fell through
  to the error handler and its backoff sleep. Reported and fixed by
  [@felores](https://github.com/felores) in
  [#3](https://github.com/wstierhout/ableton-live-mcp/pull/3). Rerun `install` and
  restart Live to pick up the updated Remote Script. Live 12 was not affected.

## 1.8.0 — 2026-09-05

- Dedicated Codex setup guide with a version-pinned local MCP connection.
- Installer creates missing Remote Scripts under an existing User Library, supports
  explicit custom libraries, refuses different scripts unless `--replace` is given,
  and preserves uniquely named backups. Uninstall retains a recovery copy.
- `doctor --json` checks installed bytes, successful JSON responses, and the version
  of the running bridge. Session info reports bridge and full Live versions.
- Device setters accept native numbers, exact enum labels, and supported display
  values (Hz/kHz/ms/s/dB/%). Conversion is bounded and read-only before a single
  write; unsupported mappings fail. Readback includes clamping/conversion warnings.
- `analyze_audio_file`: bounded local WAV (integer/float), AIFF/AIFF-C, FLAC, Ogg,
  MP3, AAC and M4A/MP4 analysis using the packaged PyAV decoder dependency. Preserves
  original files and float headroom; measures decoded audio without upload, LUFS or
  true-peak claims. `analyze_mix` explicitly
  labels its results as heuristics.
- `replace_simpler_sample`: Live 12.4+ runtime capability gate; unavailable APIs
  fail before changing a device.
- `session_diff`: bridge-scoped track identities distinguish renames and reordering
  from additions/deletions, including tracks with duplicate names. Restart Live after
  installing the matching Remote Script.
- Deterministic tool catalogue export for website documentation. 156 tools total.
- Refreshed dependency lock and added security floors for the MCP/CLI dependencies
  flagged by the release audit. Upgraded to MCP SDK 1.29.1 within the v1 API family.

## 1.7.3

- Made [abletonmcp.com](https://abletonmcp.com) the project homepage and
  documentation destination in PyPI and official MCP Registry metadata.
- Added the website to the README and clarified that the bundled Remote Script
  installer should be rerun after package upgrades.
- Added `ableton-mcp` as a compatibility command alias for directory build
  systems that infer the executable from the repository name.

## 1.7.2

Audit pass across the whole server. 154 tools.

- Discovery metadata: added `glama.json`, a Glama quality badge, richer PyPI
  keywords/project links, and a direct-answer FAQ. Reworked all 29 tools Glama
  rated B/C with documented input schemas, constraints, side effects, sibling-tool
  guidance, and accurate idempotent/destructive annotations.
- Official MCP Registry publishing fixed: `server.json` now keeps its description
  within the schema's 100-character limit and includes `websiteUrl`. The oversized
  description had caused every Registry publish after 1.1.1 to fail even though
  the corresponding PyPI releases succeeded.
- New tool `delete_return_track` (the handler already existed; the tool was missing).
- Offline `.als`: track `muted` is read from the track activator (was always
  false), `soloed` from the track-level solo field (was reading a sampler zone),
  colors from Live 11/12's `Color` tag (was always null); frozen tracks no longer
  report phantom freeze clips; rack contents are flattened into device lists so
  `als_find_unfinished` sees dynamics inside a master rack; non-Ableton and
  oversized files are rejected with clear errors.
- `.adg`/`.adv` edition detection corrected against Ableton's edition chart
  (Drift/Simpler/Impulse/Drum Rack/Compressor/EQ Three/Reverb ship with Intro;
  Max for Live devices need Suite); `.amxd` files no longer count as samples.
- Connection layer: typed errors (`AbletonTimeoutError`, `AbletonCommandError`,
  ...); an application-level error from Live no longer tears down a healthy
  connection; timeouts surface the modal-dialog hint again; sockets are closed
  (not leaked) on every error path; the health check and singleton creation are
  lock-safe; UTF-8 responses split mid-character reassemble correctly.
- Remote Script: invalid JSON, non-object JSON, or an unserializable result no
  longer wedge or kill the connection; client sockets close on reload; a timed-out
  command is cancelled instead of applying late; batches inherit the longest
  sub-command timeout; `save_set` is batchable; unknown quantize grids error
  instead of silently misquantizing; required index/name params no longer default
  silently.
- Generators: `generate_bassline` validates `octave`; pitches and start times are
  clamped everywhere; rewriting an existing clip resizes its loop to the new
  pattern length; sus chords no longer gain a major third and dim7 voicings use
  the true bb7; the two chord parsers are unified; muted notes no longer skew key
  detection; the additive process sorts notes by time.
- `record_section` turns monitoring off before arming (no more feedback into the
  bounce) and caps real-time recording at 5 minutes.
- Packaging: build floor raised to `setuptools>=77` (the PEP 639 license string
  made builds fail on older setuptools); CI runs on 3.10-3.14; new tests cover the
  offline parser, connection error paths, and the timeout-map sync.

## 1.7.1

- Shared the tolerant `.als`/`.adg` XML value-readers in `_als_xml.py` (they were
  duplicated across `offline.py` and `offline_racks.py`).
- Rooted the offline mixer/automation lookups so they no longer scan whole tracks;
  `adg_summary`/`adg_edition` skip the drum-pad/macro-mapping walks that only
  `adg_analyze` needs.
- Toolset groups are now domains that can span modules (e.g. `generators` covers the
  basic, advanced, and motif generators; `offline` covers `.als` and `.adg`), from a
  single source, so `ABLETON_TOOLSETS` has 11 groups instead of one per module.
  BREAKING: old per-module group names (`motif`, `keys`, `device_kb`,
  `generators_advanced`, `offline_racks`) are no longer valid values.
- Deduped note/diff/clip-pool helpers across the new modules.

## 1.7.0

- Browser sample preview: `preview_browser_item` / `stop_browser_preview` audition a
  sample or preset without loading it onto a track.
- `als_details`: read locators and per-track fader volume, pan, and automation-lane
  count from a saved `.als`; `als_diff` now reports volume/pan/automation changes
  between versions.
- `get_scale_info`: read the song scale, root, intervals, and tuning system.
- Three more guided prompts: `start_a_track`, `sound_design`, `analyze_and_improve`.
- 153 tools.

## 1.6.0

- Key/scale detection (Krumhansl-Kessler): `detect_clip_key`, `detect_track_key`,
  `detect_session_key`, and offline `als_detect_key` return tonic, mode, and
  confidence, so a detected key can feed the generators.
- `record_section`: bounce a section of the arrangement to a WAV without the Export
  dialog (arms a resampling/routed audio track and records in real time), so an
  agent can analyze an internal signal.
- Sidechain routing: `get_device_routing` / `set_device_routing` set a compressor's
  sidechain source over the Live API.
- Motif transforms (`transform_clip`: invert, retrograde, augment, transpose) and
  minimalist generators (`generate_phase`, `generate_additive`).
- Offline `.adg`/`.adv` rack and preset parser with Suite/Standard edition detection
  (`adg_summary`, `adg_analyze`, `adg_edition`).
- `session_diff` (what changed since the last call), `describe_device` /
  `list_known_devices` (device knowledge base with linear-vs-curve unit taxonomy),
  `get_group_info` / `set_fold_state` (group tracks), and `save_set` (which confirms
  the Live API cannot save on 12.4, so Save stays GUI-only).
- 18 more genre progressions.
- 149 tools. New tools verified against Ableton Live 12.4.

## 1.5.0

- `analyze_mix`: scan the live set for likely mix problems (several tracks with no
  headroom, muted or empty tracks, a MIDI track with no instrument, nothing
  playing).
- `apply_recipe` / `list_recipes`: scaffold a genre starter (lofi beat, house
  groove) in one call: set the tempo, add Drums/Bass/Chords tracks, try to load
  fitting instruments, and write generated parts.
- `describe_capabilities`: a high-level map of the tool groups and conventions for
  agent orientation.
- Removed `set_clip_warp` as redundant: `set_clip_audio` already sets `warping`
  and `warp_mode`.
- 130 tools.

## 1.4.0

- `get_session_snapshot`: the whole set (tempo, time signature, play state, and
  every track's name, type, mute/solo/arm, volume, clip count, and devices) in one
  call, instead of many per-track requests.
- `set_clip_warp`: toggle warping and choose the warp algorithm on audio clips.
- `set_simpler_playback_mode`: switch a Simpler between Classic, One-Shot, and
  Slicing (sample chopping).
- 127 tools. New tools verified against Ableton Live 12.4.

## 1.3.0

- Deeper generators (all seedable, pure music theory): `generate_euclidean_drums`
  (Bjorklund), `generate_voiced_progression` (rootless, quartal, shell, block jazz
  voicings with voice-leading), `generate_melody` (nearest-pitch voice-leading,
  chromatic approach notes, phrase arc), `generate_walking_bass`, `generate_groove`
  (pocket micro-timing, ghost notes), `generate_genre_progression` (39-genre chord
  table), and `humanize_clip`. Progressions accept space-, comma-, or dash-separated
  chords.
- New Live-side tools: `tap_tempo`, `set_groove_amount`, `set_swing_amount`,
  `jump_by`, `jump_to_cue`, `set_ableton_link`, `delete_device`, `create_take_lane`.
- 124 tools total. All new tools verified against Ableton Live 12.

## 1.2.0

- New `offline` toolset: analyze saved `.als` project files with Live closed.
  `als_summary`, `als_list_tracks`, `als_extract_midi`, `als_diff` (compare two
  versions), and `als_find_unfinished` (lint for missing instruments, empty or
  muted tracks, no master limiter). Pure standard library, no Live connection.
- 109 tools total.

## 1.1.1

- `install`, `uninstall`, `doctor`, and `--version` no longer load the full tool
  surface, so they run faster and still work if the server dependencies are not
  importable.
- The Remote Script port is now configurable with `ABLETON_MCP_PORT` (set the
  client's `ABLETON_PORT` to match) for hosts where 9877 is taken.

## 1.1.0

- The Remote Script now ships inside the package, so `ableton-live-mcp install`
  copies it from the local install with no network access and always matches the
  server version.
- Cleaner internal layout: the Python package is `ableton_live_mcp` and the
  Live-side script lives at `ableton_live_mcp/remote_script/`.
- Published to the official MCP Registry as `io.github.wstierhout/ableton-live-mcp`.

## 1.0.1

Packaging for PyPI. Published to PyPI as `mcp-server-ableton-live`. The run command is
`ableton-live-mcp`.

## 1.0.0

First public release as a standalone project.

- 104 tools covering session and transport, tracks and mixer, clips and MIDI
  notes, devices and rack chains, the browser, the arrangement, and a set of
  server-side generators (drum patterns, chord progressions, basslines, ASCII
  drum grids, one-call session setup).
- Full mixer control: volume, pan, mute, solo, arm, sends, master volume, and
  crossfader.
- Device and rack-chain parameter control, including devices on the Master and
  Return tracks, so an agent can set up mastering and shared effects in the box.
- Clip automation envelopes, Groove Pool swing, quantize with strength, and note
  probability.
- Routing and monitoring, track and master meters, scene lifecycle, locators,
  record modes, and fixed-length session capture.
- `batch_commands` runs several edits in one round trip and one undo step.
- Server instructions and two workflow prompts (`make_a_beat`, `mix_and_master`)
  so the model learns the conventions before its first call.
- The server makes no network calls of its own.
- Tests and CI (lint, Remote Script byte-compile, pytest on 3.10 and 3.12).
- Verified against Ableton Live 12.4 with a full command sweep.
