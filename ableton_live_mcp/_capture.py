"""Copy an exact range of original WAV frames using Live's recording markers."""

import math
import os
import stat
import struct
import tempfile
import time
from pathlib import Path

from .cancellation import check_cancelled


def sample_bounds(mapping, start, end):
    """Interpolate Live warp markers, including its final tempo segment."""
    markers = mapping["warp_markers"]
    if not 2 <= len(markers) <= 10000:
        raise ValueError("Missing or excessive recording warp markers")
    points = [(float(p["beat_time"]), float(p["sample_time"])) for p in markers]
    if not all(math.isfinite(x) for p in points for x in p):
        raise ValueError("Non-finite recording mapping")
    if any(b[0] <= a[0] or b[1] <= a[1] for a, b in zip(points, points[1:])):
        raise ValueError("Recording mapping must increase monotonically")

    def seconds(beat):
        left, right = points[-2:]
        for a, b in zip(points, points[1:]):
            if beat <= b[0]:
                left, right = a, b
                break
        return left[1] + (beat - left[0]) * (right[1] - left[1]) / (right[0] - left[0])

    offset = float(mapping["start_marker"]) - float(mapping["start_time"])
    rate = float(mapping["sample_rate"])
    values = (start, end, offset, rate, float(mapping["sample_length"]))
    if not all(math.isfinite(x) for x in values) or rate <= 0 or not 0 <= start < end:
        raise ValueError("Invalid recording range or sample format")
    first, last = (round(seconds(beat + offset) * rate) for beat in (start, end))
    if not 0 <= first < last <= mapping["sample_length"]:
        raise ValueError("Recording does not contain the requested sample range")
    if (last - first) / rate > 300.01:
        raise ValueError("Mapped recording exceeds the five-minute capture limit")
    return first, last


def _wav_chunks(source, size):
    header = source.read(12)
    if len(header) != 12 or header[:4] != b"RIFF" or header[8:] != b"WAVE":
        raise ValueError("Capture requires a standard RIFF WAV file; raw audio retained")
    end = struct.unpack("<I", header[4:8])[0] + 8
    if end > size or end < 12:
        raise ValueError("Recording WAV is incomplete")
    fmt = data = None
    for _ in range(1024):
        position = source.tell()
        if position == end:
            break
        if position + 8 > end:
            raise ValueError("Invalid WAV chunk header")
        kind, length = struct.unpack("<4sI", source.read(8))
        offset = source.tell()
        next_offset = offset + length + (length & 1)
        # Some PCM writers omit the final data chunk's alignment byte. It is
        # not an audio sample; tolerate it only at the exact declared file end.
        if kind == b"data" and offset + length == end == size:
            next_offset = end
        if next_offset > end:
            raise ValueError("Incomplete WAV chunk")
        if kind == b"fmt ":
            if fmt is not None or not 16 <= length <= 4096:
                raise ValueError("Invalid or ambiguous WAV format")
            fmt = source.read(length)
        if kind == b"data":
            if data is not None:
                raise ValueError("Ambiguous WAV sample data")
            data = offset, length
        source.seek(next_offset)
    else:
        raise ValueError("WAV chunk limit exceeded")
    if fmt is None or data is None:
        raise ValueError("WAV format or sample data is missing")
    code, channels, rate, byte_rate, alignment, bits = struct.unpack("<HHIIHH", fmt[:16])
    effective_code = code
    if code == 0xFFFE:
        if len(fmt) < 40 or fmt[28:40] != bytes.fromhex("00001000800000aa00389b71"):
            raise ValueError("Unsupported extensible WAV format")
        effective_code = struct.unpack("<I", fmt[24:28])[0]
    if (
        effective_code not in (1, 3)
        or not 1 <= channels <= 32
        or not 8000 <= rate <= 384000
        or bits not in (8, 16, 24, 32, 64)
        or (effective_code == 3 and bits not in (32, 64))
        or alignment != channels * (bits // 8)
        or byte_rate != rate * alignment
        or data[1] % alignment
    ):
        raise ValueError("Unsupported or inconsistent WAV sample format")
    return fmt, data, rate, alignment, effective_code


def extract_recording(mapping, start, end):
    """Write a new, exclusive WAV; never alter or overwrite the raw capture.

    Integer and floating-point PCM frames are copied bit-for-bit. Chunk headers
    and offsets are validated, reads use bounded blocks, and cancellation removes
    only the new incomplete output. The source must be on this server's filesystem.
    """
    first, last = sample_bounds(mapping, start, end)
    path = Path(mapping["file_path"])
    if not path.is_absolute():
        raise ValueError("Live did not return an absolute recording path")
    output = None
    deadline = time.monotonic() + 30
    try:
        with path.open("rb") as source:
            before = os.fstat(source.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size > 2**32:
                raise ValueError("Recording is not a supported regular WAV file")
            fmt, data, rate, alignment, code = _wav_chunks(source, before.st_size)
            if rate != mapping["sample_rate"] or data[1] // alignment != mapping["sample_length"]:
                raise ValueError("WAV file and Live's recording metadata disagree")
            byte_count = (last - first) * alignment
            fact = struct.pack("<4sII", b"fact", 4, last - first) if code == 3 else b""
            riff_size = (
                4 + 8 + len(fmt) + (len(fmt) & 1) + len(fact) + 8 + byte_count + (byte_count & 1)
            )
            if riff_size >= 2**32:
                raise ValueError("Extracted WAV exceeds RIFF size limits")
            check_cancelled()
            with tempfile.NamedTemporaryFile(
                mode="wb",
                prefix=path.stem[:80] + "-section-",
                suffix=".wav",
                dir=path.parent,
                delete=False,
            ) as target:
                output = Path(target.name)
                target.write(
                    struct.pack("<4sI4s4sI", b"RIFF", riff_size, b"WAVE", b"fmt ", len(fmt))
                )
                target.write(fmt + (b"\0" if len(fmt) & 1 else b"") + fact)
                target.write(struct.pack("<4sI", b"data", byte_count))
                source.seek(data[0] + first * alignment)
                remaining = byte_count
                while remaining:
                    check_cancelled()
                    if time.monotonic() > deadline:
                        raise TimeoutError("Recording extraction exceeded its deadline")
                    chunk = source.read(min(1024 * 1024, remaining))
                    if not chunk:
                        raise ValueError("Recording ended before the requested sample boundary")
                    target.write(chunk)
                    remaining -= len(chunk)
                if byte_count & 1:
                    target.write(b"\0")
            after = os.fstat(source.fileno())
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise ValueError("Raw recording changed during extraction")
            check_cancelled()
        return {
            "file_path": str(output),
            "sample_rate": rate,
            "sample_length": last - first,
            "source_start_sample": first,
            "source_end_sample": last,
        }
    except BaseException:
        if output is not None:
            output.unlink(missing_ok=True)
        raise
