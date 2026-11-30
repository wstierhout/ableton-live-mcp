"""Server-side musical generators: patterns computed here, written via wire commands.

These tools do music-theory work locally and send plain note data to Live, so
they use the same primitive tools and replace notes in the target clips.
"""

import json
import math
import random
from typing import Annotated, Literal

from mcp.types import ToolAnnotations
from pydantic import Field

from ..app import mcp
from ..connection import get_ableton_connection
from ._notation import DRUM_MAP, NOTE_NAMES
from ._util import ClipIndex, TrackIndex, params, write_midi_clip

ChordProgression = Annotated[
    str,
    Field(
        min_length=1,
        description='Dash-, comma-, or space-separated chord symbols, e.g. "Dm7-G7-Cmaj7".',
    ),
]
BeatsPerChord = Annotated[
    float,
    Field(gt=0, description="Positive number of beats allocated to each chord."),
]
MidiCenterPitch = Annotated[
    int,
    Field(ge=0, le=127, description="MIDI pitch around which chord voicings are centered."),
]
MidiVelocity = Annotated[
    int,
    Field(ge=1, le=127, description="Base MIDI note velocity (1-127)."),
]
StrumAmount = Annotated[
    float,
    Field(ge=0, description="Beat offset between chord tones; 0 produces block chords."),
]
ChordRhythm = Annotated[
    Literal["held", "stabs", "quarters"],
    Field(description="Chord rhythm: held, two stabs per slot, or quarter-note hits."),
]

# ── music theory tables ──────────────────────────────────────────────

CHORD_QUALITIES = {  # intervals from root
    "": [0, 4, 7],
    "m": [0, 3, 7],
    "dim": [0, 3, 6],
    "aug": [0, 4, 8],
    "sus2": [0, 2, 7],
    "sus4": [0, 5, 7],
    "6": [0, 4, 7, 9],
    "m6": [0, 3, 7, 9],
    "7": [0, 4, 7, 10],
    "maj7": [0, 4, 7, 11],
    "m7": [0, 3, 7, 10],
    "m7b5": [0, 3, 6, 10],
    "dim7": [0, 3, 6, 9],
    "9": [0, 4, 7, 10, 14],
    "maj9": [0, 4, 7, 11, 14],
    "m9": [0, 3, 7, 10, 14],
    "11": [0, 4, 7, 10, 14, 17],
    "m11": [0, 3, 7, 10, 14, 17],
    "13": [0, 4, 7, 10, 14, 21],
    "maj13": [0, 4, 7, 11, 14, 21],
    "7#5": [0, 4, 8, 10],
    "7b5": [0, 4, 6, 10],
    "7#9": [0, 4, 7, 10, 15],
    "7b9": [0, 4, 7, 10, 13],
    "add9": [0, 4, 7, 14],
    "madd9": [0, 3, 7, 14],
}

# style -> {instrument: [(step16, velocity), ...]} per bar (16 steps)
DRUM_STYLES = {
    "lofi": {
        "kick": [(0, 100), (7, 82), (10, 90)],
        "snare": [(4, 92), (12, 94)],
        "chat": [(0, 46), (2, 34), (4, 44), (6, 32), (8, 46), (10, 34), (12, 44), (14, 36)],
    },
    "boom_bap": {
        "kick": [(0, 105), (10, 92)],
        "snare": [(4, 100), (12, 102)],
        "chat": [(i, 70 if i % 4 == 0 else 45) for i in range(0, 16, 2)],
    },
    "house": {
        "kick": [(i, 105) for i in (0, 4, 8, 12)],
        "clap": [(4, 92), (12, 92)],
        "ohat": [(2, 70), (6, 70), (10, 70), (14, 70)],
        "chat": [(i, 40) for i in range(1, 16, 2)],
    },
    "techno": {
        "kick": [(i, 110) for i in (0, 4, 8, 12)],
        "chat": [(i, 55) for i in range(2, 16, 4)],
        "rim": [(7, 60), (15, 55)],
        "clap": [(4, 85), (12, 85)],
    },
    "trap": {
        "kick": [(0, 108), (6, 95), (10, 100)],
        "snare": [(8, 104)],
        "chat": [(i, 58 if i % 2 == 0 else 40) for i in range(16)],
    },
    "dnb": {
        "kick": [(0, 108), (10, 100)],
        "snare": [(4, 105), (12, 105)],
        "chat": [(i, 50) for i in range(0, 16, 2)],
        "ride": [(8, 60)],
    },
    "ambient": {"kick": [(0, 85)], "shaker": [(4, 40), (8, 44), (12, 40)]},
}


def _split_progression(progression):
    # Accept space-, comma-, or dash-separated symbols (chord symbols contain
    # none of those), e.g. "Am9-Dm7", "Am9, Dm7", or "Am9 Dm7".
    symbols = progression.replace(",", " ").replace("-", " ").split()
    if not symbols:
        raise ValueError("Empty progression")
    return symbols


def parse_chord_symbol(symbol):
    """'Am9' -> (9, 'm9', [0, 3, 7, 10, 14]); 'F#maj7' -> (6, 'maj7', ...).

    Returns (root_pitch_class, quality_suffix, intervals). The single chord
    parser for the whole package; flats accept 'b' or 'B' ('Bb7' == 'BB7').
    """
    s = symbol.strip()
    if not s:
        raise ValueError("Empty chord symbol")
    root = s[0].upper()
    rest = s[1:]
    if rest[:1] in ("#", "b", "B"):
        root += "#" if rest[0] == "#" else "B"
        rest = rest[1:]
    if root not in NOTE_NAMES:
        raise ValueError(f"Unknown chord root in '{symbol}'")
    if rest not in CHORD_QUALITIES:
        raise ValueError(
            f"Unknown chord quality '{rest}' in '{symbol}'. Known: {sorted(CHORD_QUALITIES)}"
        )
    return NOTE_NAMES[root], rest, CHORD_QUALITIES[rest]


def _parse_chord(symbol):
    """'Am9' -> (9, [0,3,7,10,14]); 'F#maj7' -> (6, ...)."""
    root_pc, _quality, intervals = parse_chord_symbol(symbol)
    return root_pc, intervals


def _voice(root_pc, intervals, center=60):
    """Voice a chord compactly around `center` (rootless-friendly)."""
    pitches = []
    for iv in intervals:
        p = root_pc + iv
        while p < center - 8:
            p += 12
        while p > center + 10:
            p -= 12
        while p < 0:
            p += 12
        while p > 127:
            p -= 12
        pitches.append(p)
    return sorted(set(pitches))


def _clamp_pitch(p):
    return max(0, min(127, int(round(p))))


def _clamp_vel(v):
    return max(1, min(127, int(round(v))))


def _note(pitch, start, dur, vel, mute=False):
    """Build a note in the project's standard dict shape, clamped to valid MIDI.

    The single note constructor for the whole package (generators_advanced and
    motif import it): pitch -> 0-127, velocity -> 1-127, start_time and
    duration kept non-negative, rounded to 4 dp.
    """
    return {
        "pitch": _clamp_pitch(pitch),
        "start_time": round(max(0.0, float(start)), 4),
        "duration": round(max(0.0, float(dur)), 4),
        "velocity": _clamp_vel(vel),
        "mute": bool(mute),
    }


def _write_clip(track_index, clip_index, length, notes, expected_track_id=None):
    """Create the clip if the slot is empty (resize it if not), then REPLACE its notes."""
    if not math.isfinite(length) or length <= 0 or len(notes) > 32000:
        raise ValueError("Use a finite positive clip length and at most 32000 notes")
    for note in notes:
        if (
            not 0 <= note["pitch"] <= 127
            or not 0 <= note["velocity"] <= 127
            or not math.isfinite(note["start_time"])
            or note["start_time"] < 0
            or not math.isfinite(note["duration"])
            or note["duration"] <= 0
        ):
            raise ValueError("Generated notes contain invalid pitches, velocity or timing")
    payload = json.dumps(notes, allow_nan=False).encode("utf-8")
    if len(payload) > 8 * 1024 * 1024:
        raise ValueError("Generated notes exceed the 8 MiB output limit")
    written = write_midi_clip(
        get_ableton_connection(),
        track_index,
        clip_index,
        length,
        notes,
        expected_track_id=expected_track_id,
    )
    if written.get("note_count_confirmed"):
        count = written["note_count"]
        return count if count == len(notes) else f"{count} stored from {len(notes)} submitted"
    return f"{len(notes)} submitted, stored count unconfirmed"


# ── tools ────────────────────────────────────────────────────────────


def _validated_progression(progression: str, beats_per_chord: float) -> list[str]:
    if (
        len(progression) > 32000
        or not math.isfinite(beats_per_chord)
        or not 0 < beats_per_chord <= 1024
    ):
        raise ValueError("Progression too large or beats_per_chord outside (0, 1024]")
    symbols = _split_progression(progression)
    if len(symbols) * max(2, math.ceil(beats_per_chord)) * 8 > 32000:
        raise ValueError("Progression exceeds the 32000-note output budget")
    return symbols


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
def generate_drums(
    track_index: TrackIndex,
    clip_index: ClipIndex,
    mode: Literal["pattern", "groove", "euclidean", "grid"] = "pattern",
    style: str = "lofi",
    bars: int = 2,
    pocket: float = 0.02,
    swing: float | None = None,
    ghost: float = 0.3,
    humanize: int | None = None,
    instrument: str = "kick",
    pulses: int = 3,
    steps: int = 8,
    rotate: int = 0,
    velocity: int = 100,
    grid: str | None = None,
    seed: int | None = None,
) -> str:
    """Generate a drum MIDI clip (REPLACES existing notes).

    - mode='pattern' (default): genre beat (lofi/boom_bap/house/techno/trap/dnb/ambient);
      `swing` default 0.06 beats, `humanize` default 6.
    - mode='groove': pocketed groove with ghost snares (lofi/boom_bap/house/trap/jazz/funk);
      `pocket`, `swing` default 0.55, `ghost`, `humanize` default 8.
    - mode='euclidean': Bjorklund rhythm E(`pulses`,`steps`) for one `instrument` (name or MIDI #).
    - mode='grid': ASCII 16th-note grid (`grid`: 'kick: X..x....\\nsnare: ....x...'; X/x/o/./-)."""
    from . import generators_advanced as ga

    if mode == "grid":
        if not grid:
            raise ValueError("mode='grid' requires `grid`")
        grid_swing = 0.0 if swing is None else swing
        if len(grid) > 1_048_576 or not math.isfinite(grid_swing):
            raise ValueError("Use at most 1,048,576 grid characters and finite swing")
        vel_map = {"X": 105, "x": 85, "o": 55}
        notes = []
        max_steps = 0
        for line in grid.strip().splitlines():
            if not line.strip():
                continue
            if ":" not in line:
                raise ValueError("Each grid row must be 'instrument: pattern'")
            name, pattern = line.split(":", 1)
            name = name.strip().lower()
            pattern = "".join(pattern.split())
            if set(pattern) - set("Xxo.-"):
                raise ValueError("Grid patterns support only X, x, o, . and -")
            if len(notes) + sum(pattern.count(ch) for ch in vel_map) > 32000:
                raise ValueError("Grid exceeds the 32000-note limit")
            pitch = DRUM_MAP.get(name)
            if pitch is None:
                if not name.isdigit():
                    raise ValueError(
                        f"Unknown instrument '{name}'. Known: {sorted(DRUM_MAP)} or a MIDI number"
                    )
                pitch = int(name)
                if pitch > 127:
                    raise ValueError(f"MIDI number {pitch} out of range 0-127 in grid row '{name}'")
            max_steps = max(max_steps, len(pattern))
            for step, ch in enumerate(pattern):
                if ch in vel_map:
                    t = step * 0.25 + (grid_swing if grid_swing and (step % 4) == 2 else 0.0)
                    notes.append(_note(pitch, t, 0.22, vel_map[ch]))
        if not notes:
            raise ValueError("Grid contained no hits")
        n = _write_clip(track_index, clip_index, max(4.0, max_steps * 0.25), notes)
        return f"Wrote {n} hits over {max_steps} steps to track {track_index} slot {clip_index}"

    if mode == "groove":
        notes = ga.drum_groove(
            bars=bars,
            style=style,
            pocket=pocket,
            swing=0.55 if swing is None else swing,
            ghost=ghost,
            humanize=8 if humanize is None else humanize,
            seed=seed,
        )
        n = _write_clip(track_index, clip_index, max(1, bars) * 4.0, notes)
        return (
            f"Wrote {n}-note {style} groove ({bars} bars) to track {track_index} slot {clip_index}"
        )

    if mode == "euclidean":
        if max(1, bars) * steps > 32000:
            raise ValueError("Euclidean generation exceeds the 32000-step work limit")
        pattern = ga.euclidean(pulses, steps, rotate)
        pitch = DRUM_MAP.get(instrument.strip().lower())
        if pitch is None:
            if not instrument.strip().isdigit():
                raise ValueError(
                    f"unknown instrument '{instrument}'. Known: {sorted(DRUM_MAP)} or a MIDI number"
                )
            pitch = int(instrument.strip())
        hum = max(0, 6 if humanize is None else humanize)
        rng = random.Random(seed)
        step_beats = 4.0 / steps
        notes = []
        for bar in range(max(1, bars)):
            for i, hit in enumerate(pattern):
                if hit:
                    v = velocity + (rng.randint(-hum, hum) if hum else 0)
                    notes.append(_note(pitch, bar * 4.0 + i * step_beats, 0.22, v))
        n = _write_clip(track_index, clip_index, max(1, bars) * 4.0, notes)
        return (
            f"Wrote {n} euclidean hits E({pulses},{steps}) for '{instrument}' "
            f"over {bars} bars to track {track_index} slot {clip_index}"
        )

    # mode == "pattern"
    if style not in DRUM_STYLES:
        raise ValueError(f"Unknown style '{style}'. Known: {sorted(DRUM_STYLES)}")
    bars = max(1, int(bars))
    if bars * sum(len(hits) for hits in DRUM_STYLES[style].values()) > 32000:
        raise ValueError("Drum pattern exceeds the 32000-note output limit")
    pat_swing = 0.06 if swing is None else swing
    hum = max(0, int(6 if humanize is None else humanize))
    rng = random.Random(seed)
    notes = []
    for bar in range(bars):
        for inst, hits in DRUM_STYLES[style].items():
            for step, vel in hits:
                t = bar * 4 + step * 0.25 + (pat_swing if pat_swing and (step % 4) == 2 else 0.0)
                v = vel + (rng.randint(-hum, hum) if hum else 0)
                notes.append(_note(DRUM_MAP[inst], t, 0.22, v))
    n = _write_clip(track_index, clip_index, bars * 4, notes)
    return f"Wrote {n} notes ({style}, {bars} bars) to track {track_index} slot {clip_index}"


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True, idempotentHint=False))
def generate_chords(
    track_index: TrackIndex,
    clip_index: ClipIndex,
    mode: Literal["voiced", "basic", "genre"] = "voiced",
    progression: ChordProgression | None = None,
    genre: str | None = None,
    key: str = "C",
    scale: str = "minor",
    bars: int = 4,
    style: Literal["rootless", "quartal", "shell", "block"] = "rootless",
    beats_per_chord: BeatsPerChord = 4.0,
    center_pitch: MidiCenterPitch = 60,
    velocity: MidiVelocity | None = None,
    strum: StrumAmount = 0.02,
    rhythm: ChordRhythm = "held",
    voices: int = 4,
    humanize: int = 4,
    seed: int | None = None,
) -> str:
    """Generate chord progressions into a Session MIDI clip (REPLACES existing notes).

    - mode='voiced' (default): voice-led jazz/modern voicings (`progression`, `style`:
      rootless/quartal/shell/block, `voices`, `humanize`).
    - mode='basic': compact chords with `rhythm` (held/stabs/quarters) and `strum` (`progression`).
    - mode='genre': auto-builds a genre progression (`genre`, `key`, `scale`, `bars`) then voices it."""
    from . import generators_advanced as ga

    if mode == "genre":
        if not genre:
            raise ValueError("mode='genre' requires `genre`")
        chords = ga.progression_for_genre(genre, key=key, scale=scale, bars=bars)
        notes = ga.voice_progression(
            chords,
            style=style,
            beats_per_chord=beats_per_chord,
            center=center_pitch,
            velocity=64 if velocity is None else velocity,
            voices=voices,
            humanize=humanize,
            seed=seed,
        )
        count = _write_clip(track_index, clip_index, len(chords) * beats_per_chord, notes)
        return (
            f"Wrote {genre} progression [{' '.join(chords)}] ({count} notes) "
            f"to track {track_index} slot {clip_index}"
        )

    if not progression:
        raise ValueError(f"mode='{mode}' requires `progression` (e.g. 'Dm7-G7-Cmaj7')")
    if mode == "voiced":
        chords = _split_progression(progression)
        notes = ga.voice_progression(
            chords,
            style=style,
            beats_per_chord=beats_per_chord,
            center=center_pitch,
            velocity=64 if velocity is None else velocity,
            voices=voices,
            humanize=humanize,
            seed=seed,
        )
        n = _write_clip(track_index, clip_index, len(chords) * beats_per_chord, notes)
        return (
            f"Wrote {len(chords)} {style} voicings ({n} notes) "
            f"to track {track_index} slot {clip_index}"
        )

    # mode == "basic"
    vel_base = 62 if velocity is None else velocity
    symbols = _validated_progression(progression, beats_per_chord)
    notes = []
    for i, sym in enumerate(symbols):
        root_pc, intervals = _parse_chord(sym)
        pitches = _voice(root_pc, intervals, center_pitch)
        t0 = i * beats_per_chord
        if rhythm == "held":
            hits = [(t0, beats_per_chord * 0.95, vel_base)]
        elif rhythm == "stabs":
            hits = [
                (t0, beats_per_chord * 0.55, vel_base),
                (t0 + beats_per_chord * 0.625, beats_per_chord * 0.2, vel_base - 14),
            ]
        elif rhythm == "quarters":
            hits = [
                (t0 + q, 0.9, vel_base - (q % 2) * 12)
                for q in range(max(1, round(beats_per_chord)))
            ]
        else:
            raise ValueError("rhythm must be held | stabs | quarters")
        for start, dur, vel in hits:
            for j, p in enumerate(pitches):
                notes.append(_note(p, start + j * strum, dur, vel))
    n = _write_clip(track_index, clip_index, len(symbols) * beats_per_chord, notes)
    return f"Wrote {len(symbols)} chords ({n} notes) to track {track_index} slot {clip_index}"


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
def generate_bass(
    track_index: TrackIndex,
    clip_index: ClipIndex,
    progression: ChordProgression,
    mode: Literal["pattern", "walking"] = "pattern",
    style: Literal["roots", "root_fifth", "walking", "eighth_pump"] = "roots",
    key: str = "C",
    scale: str = "minor",
    octave: int = 2,
    beats_per_chord: float = 4.0,
    ghost: float = 0.15,
    velocity: int | None = None,
    seed: int | None = None,
) -> str:
    """Generate a bassline following `progression` into a Session clip (REPLACES notes).

    - mode='pattern' (default): `style` = roots | root_fifth | walking | eighth_pump.
    - mode='walking': quarter-note scale/chord walking bass with approach & ghost notes."""
    from . import generators_advanced as ga

    if not 0 <= octave <= 8:
        raise ValueError(f"octave must be 0-8 (2 = typical bass), got {octave}")
    if mode == "walking":
        chords = _split_progression(progression)
        low = 12 * (octave + 1)
        notes = ga.walking_bass(
            chords,
            key=key,
            scale=scale,
            beats_per_chord=beats_per_chord,
            low=low,
            high=low + 19,
            ghost=ghost,
            velocity=90 if velocity is None else velocity,
            seed=seed,
        )
        n = _write_clip(track_index, clip_index, len(chords) * beats_per_chord, notes)
        return (
            f"Wrote walking bass ({n} notes) over {len(chords)} chords "
            f"to track {track_index} slot {clip_index}"
        )

    vel = 88 if velocity is None else velocity
    symbols = _validated_progression(progression, beats_per_chord)
    base = 12 * (octave + 1)
    notes = []
    for i, sym in enumerate(symbols):
        root_pc, intervals = _parse_chord(sym)
        root = base + root_pc
        fifth = root + (intervals[2] if len(intervals) > 2 else 7)
        t0 = i * beats_per_chord
        nxt_pc, _ = _parse_chord(symbols[(i + 1) % len(symbols)])
        nxt = base + nxt_pc
        if style == "roots":
            notes.append(_note(root, t0, beats_per_chord * 0.9, vel))
        elif style == "root_fifth":
            notes += [
                _note(root, t0, 1.4, vel),
                _note(fifth, t0 + 2.0, 0.9, vel - 10),
                _note(root, t0 + 3.0, 0.9, vel - 6),
            ]
        elif style == "walking":
            approach = nxt + (1 if root < nxt else -1)
            notes += [
                _note(root, t0, 1.4, vel),
                _note(root, t0 + 2.5, 0.45, vel - 14),
                _note(fifth, t0 + 3.0, 0.45, vel - 10),
                _note(approach, t0 + 3.5, 0.45, vel - 8),
            ]
        elif style == "eighth_pump":
            notes += [
                _note(root, t0 + e * 0.5, 0.42, vel - (e % 2) * 12)
                for e in range(int(beats_per_chord * 2))
            ]
        else:
            raise ValueError("style must be roots | root_fifth | walking | eighth_pump")
    n = _write_clip(track_index, clip_index, len(symbols) * beats_per_chord, notes)
    return f"Wrote {style} bassline ({n} notes) to track {track_index} slot {clip_index}"


@mcp.tool(annotations=ToolAnnotations(destructiveHint=False))
def setup_session(tempo: float, tracks: list[dict]) -> dict:
    """Bootstrap a session in one call: set tempo and create named MIDI tracks,
    optionally loading an instrument found by name for each.

    tracks: [{"name": "Drums", "instrument": "drum kit"}, {"name": "Bass",
    "instrument": "upright bass"}, ...]. "instrument" is a search_browser query
    (the first returned match is loaded); omit it to create an empty track.
    Returns a per-track report with the loaded item names.
    """
    if not math.isfinite(tempo) or not 20 <= tempo <= 999:
        raise ValueError("tempo must be finite and in 20..999 BPM")
    if len(tracks) > 127:
        raise ValueError("setup_session supports at most 127 new tracks")
    for spec in tracks:
        if not isinstance(spec, dict) or ("name" in spec and not isinstance(spec["name"], str)):
            raise ValueError("Each track must be an object with an optional string name")
        if spec.get("instrument") is not None and not isinstance(spec["instrument"], str):
            raise ValueError("instrument must be a browser search string")
    conn = get_ableton_connection()
    # One round-trip for tempo + creation; a second for renames. Native Undo
    # may split these edits across multiple history entries.
    created = conn.send_command(
        "batch",
        {
            "commands": [{"type": "set_tempo", "params": {"tempo": tempo}}]
            + [{"type": "create_midi_track", "params": {"index": -1}} for _ in tracks]
        },
    )
    created_tracks = [(r["result"]["index"], r["result"].get("id")) for r in created["results"][1:]]
    if created_tracks:
        conn.send_command(
            "batch",
            {
                "commands": [
                    {
                        "type": "set_track_name",
                        "params": params(
                            track_index=idx,
                            name=spec.get("name", f"Track {idx}"),
                            expected_track_id=tid,
                        ),
                    }
                    for (idx, tid), spec in zip(created_tracks, tracks)
                ]
            },
        )
    report = []
    for (idx, tid), spec in zip(created_tracks, tracks):
        entry = {"track_index": idx, "name": spec.get("name")}
        query = spec.get("instrument")
        if query:
            found = conn.send_command("search_browser", {"query": query, "max_results": 1})
            matches = found.get("matches", [])
            if matches:
                conn.send_command(
                    "load_browser_item",
                    params(track_index=idx, item_uri=matches[0]["uri"], expected_track_id=tid),
                )
                entry["loaded"] = matches[0]["name"]
            else:
                entry["loaded"] = None
                entry["note"] = (
                    f"browser search incomplete for '{query}'; narrow the category/query"
                    if found.get("partial")
                    else f"no browser match for '{query}'"
                )
            entry["search_partial"] = bool(found.get("partial"))
            entry["search_limit_reasons"] = found.get("limit_reasons", [])
        report.append(entry)
    return {"tempo": tempo, "tracks": report}
