"""Compact bar|beat MIDI notation parser and formatter (Live C3 = MIDI 60 convention)."""

import math
import re
from collections import defaultdict

NOTE_NAMES = {
    "C": 0,
    "C#": 1,
    "DB": 1,
    "D": 2,
    "D#": 3,
    "EB": 3,
    "E": 4,
    "F": 5,
    "F#": 6,
    "GB": 6,
    "G": 7,
    "G#": 8,
    "AB": 8,
    "A": 9,
    "A#": 10,
    "BB": 10,
    "B": 11,
}

# General MIDI-ish Live drum-rack map (single source of truth shared with generators).
DRUM_MAP = {
    "kick": 36,
    "rim": 37,
    "snare": 38,
    "clap": 39,
    "chat": 42,
    "phat": 44,
    "ohat": 46,
    "ltom": 41,
    "mtom": 45,
    "htom": 48,
    "crash": 49,
    "ride": 51,
    "perc": 47,
    "shaker": 70,
}

_PITCH_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
_NOTE_RE = re.compile(r"^([A-Ga-g][#bB]?)(-?\d+)$")
_COMMENT_RE = re.compile(r"(?:^|\s)(?:#|//).*$")
_POS_RE = re.compile(r"^(\d+)(?:-(\d+))?\|(.+)$")
_BEAT_ITEM_RE = re.compile(r"^(\d+(?:\.\d+)?)(?:\+(\d+)/(\d+))?$")
_DUR_BEAT_RE = re.compile(r"^d(\d+(?:\.\d+)?)(?:/(\d+(?:\.\d+)?))?$")
_DUR_NOTE_RE = re.compile(r"^n/(\d+)(\.|t)?$")
_VEL_RE = re.compile(r"^v(\d+)$")
_PROB_RE = re.compile(r"^p(\d+(?:\.\d+)?)$")
_VDEV_RE = re.compile(r"^vd([+-]?\d+(?:\.\d+)?)$")
_RVEL_RE = re.compile(r"^rv(\d+(?:\.\d+)?)$")

MAX_NOTATION_CHARS = 1_048_576
MAX_NOTATION_NOTES = 32_000
MAX_BAR_NUMBER = 4096


def midi_to_note_name(pitch: int) -> str:
    """Format MIDI 0..127 using Ableton Live's convention (C3 = 60, C-2 = 0)."""
    pitch = int(pitch)
    octave = (pitch // 12) - 2
    return f"{_PITCH_NAMES[pitch % 12]}{octave}"


def parse_pitch(token: str) -> int | None:
    """Parse Live note name (C3=60, F#4, Bb2), drum name (kick/snare), or raw MIDI 0..127."""
    low = token.lower()
    if low in DRUM_MAP:
        return DRUM_MAP[low]
    if token.isdigit():
        val = int(token)
        if 0 <= val <= 127:
            return val
        raise ValueError(f"MIDI pitch {val} out of range 0..127")
    m = _NOTE_RE.match(token)
    if not m:
        return None
    name, oct_s = m.group(1).upper(), int(m.group(2))
    pc = NOTE_NAMES.get(name)
    if pc is None:
        return None
    midi = (oct_s + 2) * 12 + pc
    if not 0 <= midi <= 127:
        raise ValueError(f"Note '{token}' (MIDI {midi}) out of range 0..127")
    return midi


def _parse_position_spec(token: str) -> tuple[int, int, list[float]]:
    """Parse bar range and beat offsets without expanding the cartesian product."""
    m = _POS_RE.match(token)
    if not m:
        raise ValueError(
            f"Expected bar|beat position (e.g. '1|1', '2|3.5', '1-4|1,3'), got {token!r}"
        )
    bar_start = int(m.group(1))
    bar_end = int(m.group(2)) if m.group(2) is not None else bar_start
    if bar_start < 1 or bar_end < bar_start or bar_end > MAX_BAR_NUMBER:
        raise ValueError(f"Invalid bar range in {token!r} (bars must be 1..{MAX_BAR_NUMBER})")
    beat_offsets = []
    for part in m.group(3).split(","):
        bm = _BEAT_ITEM_RE.match(part.strip())
        if not bm:
            raise ValueError(f"Invalid beat spec {part!r} in {token!r}")
        beat = float(bm.group(1))
        if beat < 1.0 or not math.isfinite(beat):
            raise ValueError(f"Beat must be >= 1 in {token!r}")
        offset = beat - 1.0
        if bm.group(2) is not None:
            num, den = int(bm.group(2)), int(bm.group(3))
            if den <= 0:
                raise ValueError(f"Zero denominator in {token!r}")
            # Musical fraction offset in quarter-note beats (1/16 = 0.25, 1/8 = 0.5).
            offset += 4.0 * num / den
        beat_offsets.append(offset)
    return bar_start, bar_end, beat_offsets


def parse_notation(
    notation: str,
    beats_per_bar: float = 4.0,
    default_duration: float = 0.5,
    default_velocity: int = 100,
) -> tuple[list[dict], float]:
    """Parse compact bar|beat notation into MIDI note dicts and an inferred bar-aligned clip length.

    Syntax per event (one per line, or ';'-separated):
      <bar[-bar_end]>|<beat[+num/den][,beat...]> <pitch...> [d<beats>|n/<val>[.|t]]
      [v<1-127>] [p<0-1>] [vd<-127..127>] [rv<0-127>] [mute]
    """
    if not isinstance(notation, str) or not notation.strip():
        raise ValueError("Notation must be a non-empty string")
    if len(notation) > MAX_NOTATION_CHARS:
        raise ValueError(f"Notation exceeds {MAX_NOTATION_CHARS} characters")
    if not math.isfinite(beats_per_bar) or beats_per_bar <= 0:
        raise ValueError("beats_per_bar must be finite and positive")
    if not math.isfinite(default_duration) or default_duration <= 0:
        raise ValueError("default_duration must be finite and positive")

    notes = []
    max_end = 0.0
    for raw_line in notation.splitlines():
        line = _COMMENT_RE.sub("", raw_line).strip()
        if not line:
            continue
        for segment in line.split(";"):
            tokens = segment.strip().split()
            if not tokens:
                continue
            bar_start, bar_end, beat_offsets = _parse_position_spec(tokens[0])
            pitches = []
            duration = float(default_duration)
            velocity = int(default_velocity)
            probability = None
            vel_dev = None
            rel_vel = None
            muted = False
            for tok in tokens[1:]:
                low = tok.lower()
                if low in ("mute", "muted"):
                    muted = True
                    continue
                # Match lowercase 'd' strictly so uppercase pitch 'D3' is never parsed as duration.
                md = _DUR_BEAT_RE.match(tok)
                if md:
                    num = float(md.group(1))
                    den = float(md.group(2)) if md.group(2) is not None else 1.0
                    if den <= 0 or num <= 0 or not math.isfinite(num / den):
                        raise ValueError(f"Invalid duration token {tok!r}")
                    duration = num / den
                    continue
                mn = _DUR_NOTE_RE.match(low)
                if mn:
                    val = int(mn.group(1))
                    if val <= 0:
                        raise ValueError(f"Invalid note duration {tok!r}")
                    duration = 4.0 / val
                    suffix = mn.group(2)
                    if suffix == ".":
                        duration *= 1.5
                    elif suffix == "t":
                        duration *= 2.0 / 3.0
                    continue
                mv = _VEL_RE.match(low)
                if mv:
                    velocity = int(mv.group(1))
                    if not 1 <= velocity <= 127:
                        raise ValueError(f"Velocity must be 1..127, got {tok!r}")
                    continue
                mp = _PROB_RE.match(low)
                if mp:
                    probability = float(mp.group(1))
                    if not 0.0 <= probability <= 1.0:
                        raise ValueError(f"Probability must be 0.0..1.0, got {tok!r}")
                    continue
                mvd = _VDEV_RE.match(low)
                if mvd:
                    vel_dev = float(mvd.group(1))
                    if not -127.0 <= vel_dev <= 127.0:
                        raise ValueError(f"Velocity deviation must be -127..127, got {tok!r}")
                    continue
                mrv = _RVEL_RE.match(low)
                if mrv:
                    rel_vel = float(mrv.group(1))
                    if not 0.0 <= rel_vel <= 127.0:
                        raise ValueError(f"Release velocity must be 0..127, got {tok!r}")
                    continue
                pitch = parse_pitch(tok)
                if pitch is not None:
                    pitches.append(pitch)
                    continue
                raise ValueError(f"Unrecognized notation token {tok!r} in {segment!r}")
            if not pitches:
                raise ValueError(f"No pitches given for event {segment!r}")
            dur_rounded = round(float(duration), 4)
            if dur_rounded <= 0:
                raise ValueError("Duration must be at least 0.0001 beats")
            # Check total budget BEFORE expanding bars * beats * pitches.
            event_count = (bar_end - bar_start + 1) * len(beat_offsets) * len(pitches)
            if len(notes) + event_count > MAX_NOTATION_NOTES:
                raise ValueError(f"Notation exceeds the {MAX_NOTATION_NOTES}-note limit")
            for bar in range(bar_start, bar_end + 1):
                base = (bar - 1) * beats_per_bar
                for off in beat_offsets:
                    t = round(max(0.0, base + off), 4)
                    for p in pitches:
                        entry = {
                            "pitch": max(0, min(127, int(p))),
                            "start_time": t,
                            "duration": dur_rounded,
                            "velocity": max(1, min(127, int(velocity))),
                            "mute": bool(muted),
                        }
                        if probability is not None:
                            entry["probability"] = round(probability, 4)
                        if vel_dev is not None:
                            entry["velocity_deviation"] = round(vel_dev, 4)
                        if rel_vel is not None:
                            entry["release_velocity"] = round(rel_vel, 4)
                        notes.append(entry)
                    end = t + dur_rounded
                    if end > max_end:
                        max_end = end
    if not notes:
        raise ValueError("Notation contained no notes")
    bars = max(1, math.ceil((max_end - 1e-6) / beats_per_bar))
    return notes, float(bars * beats_per_bar)


def _fmt_num(value: float) -> str:
    s = f"{round(float(value), 4):.4f}".rstrip("0").rstrip(".")
    return s or "0"


def format_notation(notes: list[dict], beats_per_bar: float = 4.0) -> str:
    """Format MIDI notes into compact bar|beat notation (grouping simultaneous chord tones).

    Preserves probability (`p`), velocity_deviation (`vd`), and release_velocity (`rv`)
    whenever non-default, and omits defaults (`v100`, `p1`, `vd0`, `rv64`).
    """
    if not notes:
        return ""
    groups: dict[tuple, list[int]] = defaultdict(list)
    for n in notes:
        t = round(float(n.get("start_time", 0.0)), 4)
        d = round(float(n.get("duration", 0.5)), 4)
        v = max(1, min(127, int(round(float(n.get("velocity", 100))))))
        prob = n.get("probability")
        p = round(float(prob), 4) if prob is not None else 1.0
        vdev = n.get("velocity_deviation")
        vd = round(float(vdev), 4) if vdev is not None else 0.0
        rvel = n.get("release_velocity")
        rv = round(float(rvel), 4) if rvel is not None else 64.0
        m = bool(n.get("mute", False))
        groups[(t, d, v, p, vd, rv, m)].append(int(n["pitch"]))

    lines = []
    for (t, d, v, p, vd, rv, m), pitches in sorted(groups.items()):
        bar = int(t // beats_per_bar) + 1
        beat = (t - (bar - 1) * beats_per_bar) + 1.0
        pitch_str = " ".join(midi_to_note_name(pitch) for pitch in sorted(pitches))
        parts = [f"{bar}|{_fmt_num(beat)}", pitch_str, f"d{_fmt_num(d)}"]
        if v != 100:
            parts.append(f"v{v}")
        if p < 0.9999:
            parts.append(f"p{_fmt_num(p)}")
        if abs(vd) > 1e-4:
            parts.append(f"vd{_fmt_num(vd)}")
        if abs(rv - 64.0) > 1e-4:
            parts.append(f"rv{_fmt_num(rv)}")
        if m:
            parts.append("mute")
        lines.append(" ".join(parts))
    return "\n".join(lines)
