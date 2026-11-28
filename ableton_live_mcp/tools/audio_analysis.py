"""Bounded local audio measurements and visual spectrograms; no perceptual/mastering claims."""

import base64
import json
import math
import subprocess
import sys
import wave
from pathlib import Path

from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations

from .._audio_visual import MAX_VISUAL_FRAMES, MAX_VISUAL_SECONDS, render_spectrogram_png
from ..app import mcp
from ..audio_stats import (
    FORMATS,
    AudioAnalyzer,
    channel_metrics,
    compare_reports,
    pcm_accumulate,
    pcm_to_planes,
)
from ..cancellation import check_cancelled

MAX_START_SECONDS = 3600.0


def _validate_audio_source(path):
    source = Path(path).expanduser().resolve()
    if not source.is_file() or source.suffix.lower() not in FORMATS:
        raise ValueError("Provide a local WAV, AIFF/AIFF-C, FLAC, Ogg, MP3, AAC or M4A/MP4 file")
    if source.stat().st_size > 512 * 1024 * 1024:
        raise ValueError("File exceeds the 512 MiB safety limit")
    return source


def _is_pcm_wav(source):
    if source.suffix.lower() != ".wav":
        return False
    try:
        # Determine format only: malformed PCM must not silently fall back to another parser.
        with wave.open(str(source), "rb"):
            return True
    except wave.Error:
        return False


def _run_decoder_worker(args):
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                str(Path(__file__).resolve().parents[1] / "_audio_decode.py"),
                *args,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Audio analysis exceeded the 60-second processing limit") from exc
    try:
        payload = json.loads(result.stdout)
    except (ValueError, TypeError) as exc:
        raise ValueError("Audio decoder failed; the file could not be analyzed") from exc
    if result.returncode or "error" in payload:
        raise ValueError(payload.get("error", "Audio decoder failed"))
    return payload


def _validate_window(start_seconds, duration, max_duration, label):
    if not math.isfinite(start_seconds) or not 0 <= start_seconds <= MAX_START_SECONDS:
        raise ValueError("start_seconds must be finite and in [0, 3600]")
    if not math.isfinite(duration) or not 0 < duration <= max_duration:
        raise ValueError(f"{label} must be finite and in (0, {int(max_duration)}]")


def measure_audio(path, max_seconds=30.0, start_seconds=0.0):
    """Decode a local file in a time-limited process; retain exact integer WAV handling."""
    _validate_window(start_seconds, max_seconds, 120.0, "max_seconds")
    source = _validate_audio_source(path)
    if _is_pcm_wav(source):
        return measure_wav(source, max_seconds, start_seconds)
    return _run_decoder_worker([str(source), str(max_seconds), str(start_seconds)])


def measure_wav(path, max_seconds=30.0, start_seconds=0.0):
    _validate_window(start_seconds, max_seconds, 120.0, "max_seconds")
    source = Path(path).expanduser()
    if not source.is_file() or source.suffix.lower() != ".wav":
        raise ValueError("Provide an existing PCM .wav file")
    if source.stat().st_size > 512 * 1024 * 1024:
        raise ValueError("File exceeds the 512 MiB safety limit")
    try:
        with wave.open(str(source), "rb") as audio:
            channels, width, rate = audio.getnchannels(), audio.getsampwidth(), audio.getframerate()
            if width not in (1, 2, 3, 4) or not 1 <= channels <= 8 or not 1 <= rate <= 384000:
                raise ValueError("Supported: 8/16/24/32-bit integer PCM, 1–8 channels, <=384 kHz")
            total = audio.getnframes()
            start_frame = int(rate * start_seconds)
            if start_frame >= total:
                raise ValueError(
                    f"start_seconds ({start_seconds}) is at or past the end of the file "
                    f"({total / rate:.2f}s)"
                )
            limit = min(total - start_frame, int(rate * max_seconds), 32_000_000 // channels)
            if limit == 0:
                raise ValueError("No audio frames to measure")
            if start_frame:
                audio.setpos(start_frame)
            peak, square, sums, clipped = ([0.0] * channels for _ in range(4))
            analyzer = AudioAnalyzer(rate, channels)
            frames = 0
            while frames < limit:
                chunk = audio.readframes(min(4096, limit - frames))
                if not chunk or len(chunk) % (width * channels):
                    raise ValueError("Truncated or malformed PCM audio data")
                check_cancelled()
                peak, square, sums, clipped = pcm_accumulate(
                    chunk, width, channels, peak, square, sums, clipped
                )
                analyzer.feed_pcm(chunk, width)
                frames += len(chunk) // (width * channels)
    except (wave.Error, EOFError) as exc:
        raise ValueError(
            "Unsupported or invalid WAV. Export integer PCM (not float/compressed)."
        ) from exc
    return {
        "evidence": "measured_pcm",
        "sample_rate": rate,
        "bit_depth": width * 8,
        "start_seconds": start_frame / rate,
        "duration_seconds": total / rate,
        "analyzed_seconds": frames / rate,
        "partial": start_frame > 0 or (start_frame + frames) < total,
        "channels": channel_metrics(frames, peak, square, sums, clipped),
        **analyzer.finalize(),
        "limitations": "Windowed slice when partial. LUFS uses ITU-R BS.1770-4 K-weighting "
        "(>=0.4 s for integrated, >=3 s for short-term); true peak uses 4x Kaiser-sinc FIR "
        "oversampling. Full-scale samples suggest possible clipping, not proof. Null dB means "
        "silence. No artistic/quality judgment.",
    }


def _visualize_pcm_wav(source, duration_seconds, start_seconds):
    try:
        with wave.open(str(source), "rb") as audio:
            channels, width, rate = audio.getnchannels(), audio.getsampwidth(), audio.getframerate()
            if width not in (1, 2, 3, 4) or not 1 <= channels <= 8 or not 1 <= rate <= 384000:
                raise ValueError("Supported: 8/16/24/32-bit integer PCM, 1–8 channels, <=384 kHz")
            total = audio.getnframes()
            start_frame = int(rate * start_seconds)
            if start_frame >= total:
                raise ValueError(
                    f"start_seconds ({start_seconds}) is at or past the end of the file "
                    f"({total / rate:.2f}s)"
                )
            limit = min(total - start_frame, int(rate * duration_seconds), MAX_VISUAL_FRAMES)
            if limit < 1:
                raise ValueError("No audio frames to visualize")
            if start_frame:
                audio.setpos(start_frame)
            use_ch = min(channels, 2)
            bufs = [bytearray() for _ in range(use_ch)]
            frames = 0
            while frames < limit:
                chunk = audio.readframes(min(16384, limit - frames))
                if not chunk or len(chunk) % (width * channels):
                    raise ValueError("Truncated or malformed PCM audio data")
                check_cancelled()
                planes = pcm_to_planes(chunk, width, channels)
                for c in range(use_ch):
                    bufs[c].extend(planes[c])
                frames += len(chunk) // (width * channels)
    except (wave.Error, EOFError) as exc:
        raise ValueError("Unsupported or invalid WAV.") from exc
    png, vis_meta = render_spectrogram_png(
        bufs,
        rate,
        frames,
        start_seconds=start_frame / rate,
    )
    meta = {
        "file": str(source),
        "sample_rate": rate,
        "channels": channels,
        "start_seconds": start_frame / rate,
        "analyzed_seconds": frames / rate,
        "duration_seconds": total / rate,
        "partial": start_frame > 0 or (start_frame + frames) < total,
        **vis_meta,
    }
    return meta, base64.b64encode(png).decode("ascii")


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
def analyze_audio_file(path: str, max_seconds: float = 30.0, start_seconds: float = 0.0) -> dict:
    """Measure local WAV (integer/float), AIFF/AIFF-C, FLAC, Ogg Vorbis, MP3,
    AAC or M4A/MP4 (AAC/ALAC) without Live: per-channel sample peak/RMS dBFS,
    DC offset, crest factor, full-scale samples, ITU-R BS.1770-4 integrated/short-term/
    momentary LUFS, 4x oversampled true peak (dBTP), 7-band spectral balance
    (sub/bass/low_mid/mid/upper_mid/highs/air + centroid & tilt), and stereo
    phase correlation / mid-side width / L-R balance. Use start_seconds (default 0)
    and max_seconds (default 30, maximum 120) to inspect a specific section (e.g.
    a drop or chorus in a reference track). Pairs directly with record_section
    for closed-loop mixing. Files are read locally without modification or upload.
    """
    return measure_audio(path, max_seconds, start_seconds)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
def compare_audio_files(
    path_a: str,
    path_b: str,
    max_seconds: float = 30.0,
    start_seconds_a: float = 0.0,
    start_seconds_b: float = 0.0,
) -> dict:
    """Compare two local audio files (B relative to A): before/after record_section
    bounces or your mix vs a reference track. Use start_seconds_a / start_seconds_b
    and max_seconds to compare matching sections (e.g. seconds 60-80 of a full
    reference song against seconds 0-20 of your Live bounce). Returns LUFS/true-peak/RMS
    deltas, stereo width & phase correlation deltas, raw AND loudness-matched 7-band
    tonal deltas, plus both individual reports and a concise summary. Read-only; no upload.
    """
    report_a = measure_audio(path_a, max_seconds, start_seconds_a)
    report_b = measure_audio(path_b, max_seconds, start_seconds_b)
    return {
        "file_a": str(Path(path_a).expanduser().resolve()),
        "file_b": str(Path(path_b).expanduser().resolve()),
        "delta": compare_reports(report_a, report_b),
        "a": report_a,
        "b": report_b,
    }


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
def visualize_audio_file(
    path: str,
    start_seconds: float = 0.0,
    duration_seconds: float = 20.0,
) -> CallToolResult:
    """Render an inline log-frequency spectrogram (25 Hz-20 kHz with 7-band
    gridlines) + peak/RMS/clip waveform PNG of a local audio file or section
    (WAV integer/float, AIFF, FLAC, Ogg, MP3, AAC, M4A/MP4). Lets vision-capable
    agents directly see rhythm, transients, phrasing/rests, pitch contours,
    distortion/clipping, filter sweeps, and reverb smear. Window: start_seconds
    (default 0) + duration_seconds (default 20, max 60). Read-only; no upload.
    """
    _validate_window(start_seconds, duration_seconds, MAX_VISUAL_SECONDS, "duration_seconds")
    source = _validate_audio_source(path)
    if _is_pcm_wav(source):
        meta, png_b64 = _visualize_pcm_wav(source, duration_seconds, start_seconds)
    else:
        payload = _run_decoder_worker(
            ["--visual", str(source), str(duration_seconds), str(start_seconds)]
        )
        meta, png_b64 = payload["meta"], payload["png_base64"]
    return CallToolResult(
        content=[
            TextContent(type="text", text=json.dumps(meta, allow_nan=False)),
            ImageContent(type="image", data=png_b64, mimeType="image/png"),
        ],
        structuredContent={"data": meta, "error": None},
    )
