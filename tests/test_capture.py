import struct
import wave
from pathlib import Path

import pytest

from ableton_live_mcp._capture import extract_recording, sample_bounds


@pytest.mark.parametrize("extended", [False, True])
@pytest.mark.parametrize("trailing_list", [False, True])
def test_mono_24bit_odd_frames_extensible_and_metadata_chunks(tmp_path, extended, trailing_list):
    path = tmp_path / "mono.wav"
    samples = b"\x01\0\0\x02\0\0\x03\0\0"
    fmt = struct.pack("<HHIIHH", 0xFFFE if extended else 1, 1, 8000, 24000, 3, 24)
    if extended:
        guid = bytes.fromhex("0100000000001000800000aa00389b71")
        fmt += struct.pack("<HHI", 22, 24, 0) + guid
    payload = b"WAVE" + struct.pack("<4sI", b"fmt ", len(fmt)) + fmt
    payload += struct.pack("<4sI", b"data", len(samples)) + samples
    if trailing_list:
        payload += b"\0" + struct.pack("<4sI", b"LIST", 4) + b"INFO"
    original = struct.pack("<4sI", b"RIFF", len(payload)) + payload
    path.write_bytes(original)
    bounds = {
        "file_path": str(path),
        "start_time": 0,
        "start_marker": 0,
        "sample_rate": 8000,
        "sample_length": 3,
        "warp_markers": [{"beat_time": 0, "sample_time": 0}, {"beat_time": 1, "sample_time": 0.5}],
    }
    result = extract_recording(bounds, 0, 6 / 8000)
    data = Path(result["file_path"]).read_bytes()
    assert data[data.index(b"data") + 8 :][:9] == samples
    assert result["sample_length"] == 3 and path.read_bytes() == original


def test_negative_marker_offset_and_piecewise_mapping(tmp_path):
    m = mapping(tmp_path / "raw.wav")
    m.update(
        start_marker=-1,
        sample_length=40000,
        warp_markers=[
            {"beat_time": -2, "sample_time": 0},
            {"beat_time": 0, "sample_time": 1},
            {"beat_time": 2, "sample_time": 3},
        ],
    )
    assert sample_bounds(m, 8, 10) == (4000, 16000)


def mapping(path):
    return {
        "file_path": str(path),
        "start_time": 8,
        "start_marker": 0,
        "sample_rate": 8000,
        "sample_length": 32000,
        "warp_markers": [{"beat_time": 0, "sample_time": 1}, {"beat_time": 1, "sample_time": 1.5}],
    }


def test_mapping_uses_preroll_and_extrapolates_last_tempo_segment(tmp_path):
    assert sample_bounds(mapping(tmp_path / "raw.wav"), 8, 12) == (8000, 24000)


@pytest.mark.parametrize("floating", [False, True])
def test_extraction_preserves_exact_pcm_frames_and_raw_file(tmp_path, floating):
    path = tmp_path / "raw.wav"
    code, width = (3, 4) if floating else (1, 2)
    samples = b"".join(
        struct.pack("<f" if floating else "<h", i / 32000 if floating else i) for i in range(32000)
    )
    fmt = struct.pack("<HHIIHH", code, 1, 8000, 8000 * width, width, width * 8)
    original = struct.pack("<4sI4s4sI", b"RIFF", 36 + len(samples), b"WAVE", b"fmt ", 16)
    original += fmt + struct.pack("<4sI", b"data", len(samples)) + samples
    path.write_bytes(original)
    result = extract_recording(mapping(path), 8, 12)
    assert path.read_bytes() == original
    assert result["sample_length"] == 16000
    data = Path(result["file_path"]).read_bytes()
    offset = data.index(b"data") + 8
    assert data[offset:] == samples[8000 * width : 24000 * width]
    again = extract_recording(mapping(path), 8, 12)
    assert again["file_path"] != result["file_path"]


def test_bad_mapping_is_rejected_before_any_output(tmp_path):
    m = mapping(tmp_path / "raw.wav")
    m["warp_markers"][1]["sample_time"] = 0
    with pytest.raises(ValueError, match="monotonically"):
        extract_recording(m, 8, 12)
    assert not list(tmp_path.iterdir())


def test_disagreement_retains_source_and_creates_no_output(tmp_path):
    path = tmp_path / "raw.wav"
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\0" * 100)
    with pytest.raises(ValueError, match="disagree"):
        extract_recording(mapping(path), 8, 12)
    assert list(tmp_path.iterdir()) == [path]


def test_cancellation_removes_only_incomplete_output(tmp_path, monkeypatch):
    from ableton_live_mcp import _capture
    from ableton_live_mcp.cancellation import ToolCancelled

    path = tmp_path / "raw.wav"
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\0" * 64000)
    count = 0

    def cancel():
        nonlocal count
        count += 1
        if count == 2:
            raise ToolCancelled("cancelled")

    monkeypatch.setattr(_capture, "check_cancelled", cancel)
    with pytest.raises(ToolCancelled):
        extract_recording(mapping(path), 8, 12)
    assert list(tmp_path.iterdir()) == [path]
