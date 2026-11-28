"""Motif transformation + minimalist-process tools.

Two layers, like the rest of ``tools/``:

* **Pure functions** on lists of note dicts (``transpose`` / ``invert`` /
  ``retrograde`` / ``augment`` / ``phase_pattern`` / ``additive``). These do all
  the musical work in plain Python, take no Live connection, never mutate their
  inputs, and always return freshly-built, MIDI-clamped notes -- so they are
  deterministic and unit-testable with no running Live.
* Thin ``@mcp.tool`` wrappers that read notes from a Session clip over the
  ``get_clip_notes`` wire command, run a pure function, and write the result back
  through the shared ``_write_clip`` helper (``create_clip`` + ``add_notes_to_clip``).

The classical motif operators (transpose / inversion / retrograde / augmentation)
are the four canonical serial transformations. ``phase_pattern`` is Steve Reich's
phasing (a canon whose copies drift apart) and ``additive`` is Philip Glass's
additive process (a phrase that grows one note at a time).

Notes use the project's standard dict shape, identical to ``generators.py``:
``{"pitch": int 0-127, "start_time": float beats, "duration": float beats,
"velocity": int 1-127, "mute": bool}``. Pitches are clamped to 0-127, velocities
to 1-127, and start times kept non-negative.
"""

import math
from typing import Literal

from mcp.types import ToolAnnotations

from ..app import mcp
from ..connection import get_ableton_connection
from .generators import _note, _write_clip
from .generators_advanced import humanize


def _transformed_note(note, **changes):
    start = max(0.0, float(changes.get("start_time", note["start_time"])))
    duration = max(0.0, float(changes.get("duration", note["duration"])))
    result = _note(
        changes.get("pitch", note["pitch"]),
        start,
        duration,
        note["velocity"],
        bool(note.get("mute", False)),
    )
    # Do not quantize an existing note's timing/velocity during a pitch change.
    result.update(start_time=start, duration=duration)
    if 0 <= note["velocity"] <= 127:
        result["velocity"] = note["velocity"]
    for field in ("probability", "velocity_deviation", "release_velocity"):
        if field in note:
            result[field] = note[field]
    return result


def _span(notes):
    """End time (in beats) of the last-ending note; 0.0 for an empty list."""
    return max((n["start_time"] + n["duration"] for n in notes), default=0.0)


# ── pure motif transformations ───────────────────────────────────────


def transpose(notes, semitones):
    """Shift every note's pitch by ``semitones`` (can be negative).

    Timing is untouched. Results outside 0-127 are clamped. Returns a new list;
    the input is not mutated.
    """
    s = int(semitones)
    return [_transformed_note(n, pitch=n["pitch"] + s) for n in notes]


def invert(notes, axis_pitch=None):
    """Mirror every pitch about ``axis_pitch`` (melodic inversion).

    Each pitch ``p`` maps to ``2*axis - p`` (an up-third becomes a down-third,
    etc.). ``axis_pitch`` defaults to the earliest note's pitch (lowest pitch on a tie), leaving that
    note fixed. Timing is untouched; results are clamped to 0-127. Returns a new
    list; the input is not mutated.
    """
    if not notes:
        return []
    axis = (
        min(notes, key=lambda n: (n["start_time"], n["pitch"]))["pitch"]
        if axis_pitch is None
        else int(axis_pitch)
    )
    return [_transformed_note(n, pitch=2 * axis - n["pitch"]) for n in notes]


def retrograde(notes, total=None):
    """Reverse the motif in time so the onset order flips (play it backwards).

    A note occupying ``[start, start+duration]`` is mapped to
    ``[total - (start+duration), total - start]`` -- i.e. each note is mirrored
    about ``total/2``, so the last-ending note now starts first while every
    duration is preserved. ``total`` is the length in beats to mirror around;
    when ``None`` it defaults to the motif's own end (the last note's end).
    Pitches and velocities are untouched. Returns a new list; the input is not
    mutated.
    """
    if not notes:
        return []
    t = _span(notes) if total is None else float(total)
    return [_transformed_note(n, start_time=t - (n["start_time"] + n["duration"])) for n in notes]


def augment(notes, factor):
    """Scale each note's ``start_time`` and ``duration`` by ``factor``.

    ``factor > 1`` stretches the motif (augmentation -- slower, longer);
    ``factor < 1`` compresses it (diminution -- faster, shorter). Pitches and
    velocities are untouched. Returns a new list; the input is not mutated.
    """
    f = float(factor)
    return [
        _transformed_note(n, start_time=n["start_time"] * f, duration=n["duration"] * f)
        for n in notes
    ]


def phase_pattern(notes, repeats, shift):
    """Steve-Reich phasing: stack ``repeats`` copies of the motif, each copy
    ``shift`` beats later than the previous one.

    Copy ``k`` (0-indexed) is the whole motif with every start time offset by
    ``k * shift`` beats. With ``shift`` smaller than the motif's length the copies
    overlap and drift against one another (the shimmering phasing texture); with
    ``shift`` equal to the motif length it degenerates to a plain loop; larger
    leaves gaps. Pitches, durations and velocities are preserved. Returns a new
    list of ``repeats * len(notes)`` notes; the input is not mutated.
    """
    reps = max(0, int(repeats))
    if not notes:
        return []
    if len(notes) * reps > 32000:
        raise ValueError("Phasing would exceed the 32000-note output limit")
    if not math.isfinite(float(shift)):
        raise ValueError("shift must be finite")
    out = []
    for k in range(reps):
        offset = k * float(shift)
        for n in notes:
            out.append(_transformed_note(n, start_time=n["start_time"] + offset))
    return out


def additive(notes, steps):
    """Philip-Glass additive process: play the first 1 note, then the first 2,
    then the first 3 ... concatenated end to end.

    Stage ``i`` (for ``i`` in 1..``steps``) is the sub-motif of the first ``i``
    notes, re-anchored to begin where the previous stage ended, so the phrase
    audibly grows one note per stage. ``steps`` is capped at ``len(notes)``.
    Pitches, durations and velocities are preserved. Returns a new list; the
    input is not mutated.
    """
    if not notes:
        return []
    # Clip notes arrive in whatever order Live returns them; "first i notes"
    # only makes musical sense in time order.
    m = min(len(notes), max(1, int(steps)))
    if m * (m + 1) // 2 > 32000:
        raise ValueError("Additive generation would exceed the 32000-note output limit")
    notes = sorted(notes, key=lambda n: n["start_time"])
    base = notes[0]["start_time"]
    out = []
    cursor = 0.0
    for i in range(1, m + 1):
        sub = notes[:i]
        for n in sub:
            out.append(_transformed_note(n, start_time=cursor + (n["start_time"] - base)))
        cursor += _span(sub) - base
    return out


# ── wire helpers ─────────────────────────────────────────────────────

_TRANSFORMS = ("transpose", "invert", "retrograde", "augment", "humanize")


def _read_clip_source(track_index, clip_index):
    conn = get_ableton_connection()
    raw = conn.send_command(
        "get_clip_notes", {"track_index": track_index, "clip_index": clip_index}
    )
    notes = [_transformed_note(n) for n in raw.get("notes", [])]
    return notes, raw


def _clip_length(notes, floor=1.0):
    return max(floor, round(_span(notes), 6))


def _parse_pitches(pitch_str):
    """Parse a space-/comma-separated list of MIDI pitch numbers, e.g.
    '60 62 64 67'. Non-numeric tokens raise ValueError."""
    tokens = pitch_str.replace(",", " ").split()
    if not tokens:
        raise ValueError("no pitches given; pass e.g. '60 62 64 67 69'")
    try:
        return [int(t) for t in tokens]
    except ValueError as e:
        raise ValueError(f"pitches must be MIDI numbers, got '{pitch_str}'") from e


def _motif_from_pitches(pitches, note_length, velocity):
    """Build a back-to-back one-voice motif: pitch i starts at i*note_length."""
    return [_note(p, i * note_length, note_length, velocity) for i, p in enumerate(pitches)]


# ── tools ────────────────────────────────────────────────────────────


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
def transform_clip(
    track_index: int,
    clip_index: int,
    op: Literal["transpose", "invert", "retrograde", "augment", "humanize"],
    amount: float = 0.0,
    timing: float = 0.02,
    velocity: int = 8,
    seed: int | None = None,
    dest_clip_index: int | None = None,
) -> str:
    """Read a Session MIDI clip, transform its notes, and write back (or to `dest_clip_index`).

    - transpose: shift pitches by `amount` semitones (int).
    - invert: mirror pitches about the earliest note.
    - retrograde: reverse note onset order across the clip's phrase length.
    - augment: scale start times and durations by `amount` (>0).
    - humanize: apply random `timing` (beats) and `velocity` jitter (`seed` for reproducibility)."""
    op_key = op.strip().lower()
    if op_key not in _TRANSFORMS:
        raise ValueError(f"unknown op '{op}'. Known: {list(_TRANSFORMS)}")
    if op_key == "transpose" and (not math.isfinite(amount) or amount != int(amount)):
        raise ValueError("Transpose amount must be a finite integer number of semitones")
    if op_key == "augment" and (not math.isfinite(amount) or amount <= 0):
        raise ValueError("augment needs amount > 0 (a time factor)")

    if op_key == "humanize" and dest_clip_index is None:
        conn = get_ableton_connection()
        raw = conn.send_command(
            "get_clip_notes", {"track_index": track_index, "clip_index": clip_index}
        )
        src = raw.get("notes", [])
        if not src:
            return f"No notes to humanize in track {track_index} slot {clip_index}"
        jittered = humanize(src, timing=timing, velocity=velocity, seed=seed)
        conn.send_command(
            "add_notes_to_clip",
            {"track_index": track_index, "clip_index": clip_index, "notes": jittered},
        )
        return (
            f"humanized (timing={timing}, velocity={velocity}): wrote {len(jittered)} notes "
            f"to track {track_index} slot {clip_index}"
        )

    src, source = _read_clip_source(track_index, clip_index)
    if not src:
        return f"No notes to transform in track {track_index} slot {clip_index}"
    if "loop_start" not in source or "looping" not in source:
        raise ValueError(
            "Bridge does not expose phrase boundaries; update the bridge before transforming"
        )
    start_key, end_key = (
        ("loop_start", "loop_end") if source["looping"] else ("start_marker", "end_marker")
    )
    start, end = float(source[start_key]), float(source[end_key])
    if not math.isfinite(start) or not math.isfinite(end) or not 0 <= start < end:
        raise ValueError("Source phrase has invalid boundaries; no edit made")
    dest = clip_index if dest_clip_index is None else int(dest_clip_index)
    if dest == clip_index and (start != 0 or float(source.get("start_marker", start)) != 0):
        raise ValueError(
            "Shifted phrases require a different dest_clip_index to preserve source automation and markers; no edit made"
        )
    if any(n["start_time"] < start or n["start_time"] + n["duration"] > end + 1e-6 for n in src):
        raise ValueError(
            "Source has notes outside or crossing its active phrase; preserve or trim them before transforming. No edit made."
        )
    src = [{**note, "start_time": note["start_time"] - start} for note in src]
    src_len = end - start

    if op_key == "transpose":
        result = transpose(src, amount)
        detail = f"transposed {amount:+.0f} semitones"
    elif op_key == "invert":
        result = invert(src)
        axis = min(src, key=lambda n: (n["start_time"], n["pitch"]))["pitch"]
        detail = f"inverted about pitch {axis}"
    elif op_key == "retrograde":
        result = retrograde(src, total=src_len)
        detail = "retrograded"
    elif op_key == "humanize":
        result = humanize(src, timing=timing, velocity=velocity, seed=seed)
        detail = f"humanized (timing={timing}, velocity={velocity})"
    else:  # augment
        result = augment(src, amount)
        detail = f"augmented x{amount:g}"

    length = src_len * amount if op_key == "augment" else src_len
    count = _write_clip(track_index, dest, length, result)
    return (
        f"{detail}: wrote {count} notes from track {track_index} slot {clip_index} to slot {dest}"
    )


def _motif_source(track_index, pitches, note_length, velocity, source_clip_index):
    """Read a motif from a source clip if given, else build one from a pitch list.
    Returns the note list (empty if the source clip has no notes)."""
    if source_clip_index is not None:
        return _read_clip_source(track_index, int(source_clip_index))[0]
    return _motif_from_pitches(_parse_pitches(pitches), note_length, velocity)


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
def generate_process(
    track_index: int,
    clip_index: int,
    mode: Literal["phase", "additive"] = "phase",
    pitches: str = "60 62 64 67 69",
    note_length: float = 0.5,
    repeats: int = 8,
    shift: float = 0.25,
    steps: int = 0,
    velocity: int = 90,
    source_clip_index: int | None = None,
) -> str:
    """Write a minimalist process pattern into a Session clip (REPLACES existing notes).

    - mode='phase': Steve-Reich phasing — stack `repeats` copies shifted by `shift` beats.
    - mode='additive': Philip-Glass additive build-up — 1st note, 1st 2 notes, ..., up to `steps` (0=all).
    Build the motif from space/comma-separated MIDI `pitches` or read `source_clip_index`."""
    motif = _motif_source(track_index, pitches, note_length, velocity, source_clip_index)
    if not motif:
        return f"No motif notes for {mode} process (source clip empty?) on track {track_index}"
    if mode == "additive":
        n_steps = len(motif) if steps <= 0 else steps
        notes = additive(motif, n_steps)
        n = _write_clip(track_index, clip_index, _clip_length(notes), notes)
        return (
            f"Wrote an additive build-up ({min(len(motif), n_steps)} stages, {n} notes) "
            f"to track {track_index} slot {clip_index}"
        )
    notes = phase_pattern(motif, repeats, shift)
    n = _write_clip(track_index, clip_index, _clip_length(notes), notes)
    return (
        f"Wrote a {repeats}x phase pattern (shift {shift} beats, {n} notes) "
        f"to track {track_index} slot {clip_index}"
    )
