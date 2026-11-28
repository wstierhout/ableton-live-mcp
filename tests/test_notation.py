"""Unit tests for compact bar|beat MIDI notation parsing and formatting."""

import pytest

from ableton_live_mcp.tools._notation import format_notation, midi_to_note_name, parse_notation


def test_note_name_live_c3_convention():
    assert midi_to_note_name(60) == "C3"
    assert midi_to_note_name(0) == "C-2"
    assert midi_to_note_name(127) == "G8"


def test_parse_chords_drums_ranges_fractions_and_modifiers():
    text = """
    # 2-bar sketch
    1|1 C3 E3 G3 B3 d4 v72
    1-2|1,3 kick n/16 v105
    1|2+1/16 F#4 n/8. v88 p0.75
    2|4 snare n/8t mute
    """
    notes, length = parse_notation(text, beats_per_bar=4.0)
    assert length == 8.0
    assert len(notes) == 4 + 4 + 1 + 1
    chords = [n for n in notes if n["start_time"] == 0.0 and n["velocity"] == 72]
    assert sorted(n["pitch"] for n in chords) == [60, 64, 67, 71]
    assert all(n["duration"] == 4.0 for n in chords)
    kicks = [n for n in notes if n["pitch"] == 36]
    assert [n["start_time"] for n in kicks] == [0.0, 2.0, 4.0, 6.0]
    assert all(n["duration"] == 0.25 and n["velocity"] == 105 for n in kicks)
    mel = next(n for n in notes if n["pitch"] == 78)
    assert mel["start_time"] == 1.25 and mel["duration"] == 0.75 and mel["probability"] == 0.75
    snare = next(n for n in notes if n["pitch"] == 38)
    assert snare["mute"] is True and snare["duration"] == pytest.approx(1.0 / 3.0, abs=1e-4)


def test_notation_round_trips_chords_and_odd_meters():
    src = "1|1 C3 E3 G3 d3 v80\n2|1 D3 F3 A3 d1.5 v90 p0.6\n2|2.5 G3 d0.5"
    notes, length = parse_notation(src, beats_per_bar=3.0)
    assert length == 6.0
    formatted = format_notation(notes, beats_per_bar=3.0)
    assert formatted == src
    reparsed, reparsed_len = parse_notation(formatted, beats_per_bar=3.0)
    assert reparsed == notes and reparsed_len == length


def test_mixed_probability_and_expression_round_trip():
    notes, _ = parse_notation("1|1 C3; 1|1 E3 p0.5")
    formatted = format_notation(notes)
    reparsed, _ = parse_notation(formatted)
    assert sorted((n["pitch"], n.get("probability", 1.0)) for n in reparsed) == [
        (60, 1.0),
        (64, 0.5),
    ]

    expr_notes = [
        {
            "pitch": 60,
            "start_time": 0.0,
            "duration": 1.0,
            "velocity": 90,
            "mute": False,
            "probability": 0.8,
            "velocity_deviation": 40.0,
            "release_velocity": 1.0,
        }
    ]
    expr_text = format_notation(expr_notes)
    assert "vd40" in expr_text and "rv1" in expr_text
    expr_back, _ = parse_notation(expr_text)
    assert expr_back[0]["velocity_deviation"] == 40.0
    assert expr_back[0]["release_velocity"] == 1.0


def test_budget_enforced_before_expansion_and_tiny_duration_rejected(monkeypatch):
    from ableton_live_mcp.tools import _notation

    monkeypatch.setattr(_notation, "MAX_NOTATION_NOTES", 3)
    with pytest.raises(ValueError, match="exceeds"):
        parse_notation("1-10|1,2 C3")
    with pytest.raises(ValueError, match="0.0001"):
        parse_notation("1|1 C3 d0.00001")


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "not_a_position C3",
        "1|1",
        "1|1 Z9",
        "1|1 C3 v0",
        "1|1 C3 v128",
        "1|1 C3 d0",
        "1|1 C3 p1.5",
        "0|1 C3",
    ],
)
def test_invalid_notation_rejected(bad):
    with pytest.raises(ValueError):
        parse_notation(bad)
