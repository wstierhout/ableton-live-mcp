"""Local audio decoder worker, kept separate from MCP startup and time-limited by its caller."""

import base64
import json
import math
import re
import sys
from pathlib import Path

# Direct workers run with -I, which excludes cwd, PYTHONPATH and the script
# directory. Add only this installed package's trusted parent, never media paths.
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ableton_live_mcp._audio_visual import (  # noqa: E402
    MAX_VISUAL_FRAMES,
    MAX_VISUAL_SECONDS,
    render_spectrogram_png,
)
from ableton_live_mcp.audio_stats import (  # noqa: E402
    FORMATS,
    AudioAnalyzer,
    channel_metrics,
    float_stats,
)

MAX_SAMPLES = 32_000_000
MAX_START_SECONDS = 3600.0


def _open_audio_stream(source):
    import av

    if not source.is_file() or source.suffix.lower() not in FORMATS:
        raise ValueError("Provide an existing supported local audio file")
    if source.stat().st_size > 512 * 1024 * 1024:
        raise ValueError("File exceeds the 512 MiB safety limit")
    handle = source.open("rb")
    try:
        # Explicit demuxers exclude playlists; file objects plus disabled protocols prevent
        # the decoder from opening remote URLs or external media references in the file.
        container = av.open(
            handle,
            format=FORMATS[source.suffix.lower()],
            options={"protocol_whitelist": "", "enable_drefs": "0", "err_detect": "explode"},
        )
    except Exception:
        handle.close()
        raise
    return handle, container


def _iter_window_planes(container, stream, rate, layout, skip_frames, limit):
    """Yield (raw_planes, take) in [skip_frames, skip_frames + limit) and return hit_limit."""
    import av

    converter = av.AudioResampler(format="dblp", layout=layout, rate=rate)
    pos = 0
    count = 0
    hit_limit = False
    for frame in container.decode(stream):
        if frame.sample_rate != rate or frame.layout != layout:
            raise ValueError("Audio format changes within the file")
        if frame.is_corrupt:
            raise ValueError("Corrupt audio frame")
        if count >= limit and frame.samples:
            hit_limit = True
            break
        if pos + frame.samples <= skip_frames:
            pos += frame.samples
            continue
        for decoded in converter.resample(frame):
            if count >= limit:
                hit_limit = True
                break
            if pos + decoded.samples <= skip_frames:
                pos += decoded.samples
                continue
            drop = max(0, skip_frames - pos)
            avail = decoded.samples - drop
            pos += decoded.samples
            if avail <= 0:
                continue
            take = min(avail, limit - count)
            raw_planes = [bytes(plane)[drop * 8 : (drop + take) * 8] for plane in decoded.planes]
            yield raw_planes, take
            count += take
            if take < avail:
                hit_limit = True
                break
        if hit_limit:
            break
    return count, hit_limit


def _validated_stream(container):
    if not container.streams.audio:
        raise ValueError("File contains no audio stream")
    stream = container.streams.audio[0]
    stream.codec_context.thread_count = 1
    rate = stream.codec_context.sample_rate
    layout = stream.codec_context.layout
    channels = len(layout.channels)
    if not 1 <= channels <= 8 or not 1 <= rate <= 384000:
        raise ValueError("Supported: 1–8 channels and sample rates up to 384 kHz")
    return stream, rate, layout, channels


def decode_and_measure(path, max_seconds, start_seconds=0.0):
    source = Path(path)
    if not math.isfinite(start_seconds) or not 0 <= start_seconds <= MAX_START_SECONDS:
        raise ValueError("start_seconds must be finite and in [0, 3600]")
    if not math.isfinite(max_seconds) or not 0 < max_seconds <= 120:
        raise ValueError("max_seconds must be finite and in (0, 120]")
    handle, container = _open_audio_stream(source)
    try:
        with container:
            stream, rate, layout, channels = _validated_stream(container)
            skip_frames = int(rate * start_seconds)
            requested = int(rate * max_seconds)
            limit = min(requested, MAX_SAMPLES // channels)
            if limit < 1:
                raise ValueError("No audio frames to measure")
            codec = stream.codec_context.name
            pcm_bits = re.match(r"pcm_[suf](\d+)", codec)
            bit_depth = int(pcm_bits[1]) if pcm_bits else None
            estimate = (
                float(stream.duration * stream.time_base) if stream.duration is not None else None
            )
            if estimate is not None and (not math.isfinite(estimate) or estimate < 0):
                estimate = None
            analyzer = AudioAnalyzer(
                rate, channels, channel_names=[ch.name for ch in layout.channels]
            )
            peak, square, sums, full_scale = ([0.0] * channels for _ in range(4))
            gen = _iter_window_planes(container, stream, rate, layout, skip_frames, limit)
            count, hit_limit = 0, False
            try:
                while True:
                    raw_planes, take = next(gen)
                    block_squares = []
                    for channel, plane_bytes in enumerate(raw_planes):
                        block_peak, block_square, block_sum, block_full = float_stats(
                            plane_bytes, take
                        )
                        peak[channel] = max(peak[channel], block_peak)
                        sums[channel] += block_sum
                        square[channel] += block_square
                        full_scale[channel] += block_full
                        block_squares.append(block_square)
                    analyzer.feed_planes(raw_planes, take, channel_squares=block_squares)
                    count += take
            except StopIteration as done:
                count, hit_limit = done.value
            if not count:
                raise ValueError(
                    "start_seconds is at or past the end of the audio file"
                    if skip_frames > 0
                    else "No audio frames to measure"
                )
            partial = skip_frames > 0 or hit_limit
            return {
                "evidence": "measured_decoded_audio",
                "codec": codec,
                "container": container.format.name,
                "audio_stream_index": stream.index,
                "sample_rate": rate,
                "bit_depth": bit_depth,
                "start_seconds": skip_frames / rate,
                "duration_seconds": None if hit_limit else (skip_frames + count) / rate,
                "duration_estimate_seconds": estimate,
                "analyzed_seconds": count / rate,
                "partial": partial,
                "limit_reason": (
                    ("sample_budget" if limit < requested else "max_seconds")
                    if hit_limit
                    else ("start_seconds" if skip_frames > 0 else None)
                ),
                "channels": channel_metrics(count, peak, square, sums, full_scale),
                **analyzer.finalize(),
                "limitations": (
                    "Decoded samples at original rate and channel layout; no normalization. "
                    "First audio stream only. Lossy decoding cannot recover the original signal. "
                    "LUFS uses ITU-R BS.1770-4 K-weighting (>=0.4 s integrated, >=3 s short-term); "
                    "true peak uses 4x Kaiser-sinc FIR oversampling. Full-scale samples count "
                    "decoded magnitudes >= 1.0, not proof of clipping; floating point can exceed "
                    "0 dBFS. Null dB means silence; bit_depth is null for non-PCM codecs. "
                    "Full duration is unknown for partial analysis; container duration is an "
                    "estimate."
                ),
            }
    finally:
        handle.close()


def decode_and_visualize(path, duration_seconds=20.0, start_seconds=0.0):
    source = Path(path)
    if not math.isfinite(start_seconds) or not 0 <= start_seconds <= MAX_START_SECONDS:
        raise ValueError("start_seconds must be finite and in [0, 3600]")
    if not math.isfinite(duration_seconds) or not 0 < duration_seconds <= MAX_VISUAL_SECONDS:
        raise ValueError(f"duration_seconds must be finite and in (0, {int(MAX_VISUAL_SECONDS)}]")
    handle, container = _open_audio_stream(source)
    try:
        with container:
            stream, rate, layout, channels = _validated_stream(container)
            skip_frames = int(rate * start_seconds)
            limit = min(int(rate * duration_seconds), MAX_VISUAL_FRAMES)
            if limit < 1:
                raise ValueError("No audio frames to visualize")
            use_ch = min(channels, 2)
            bufs = [bytearray() for _ in range(use_ch)]
            gen = _iter_window_planes(container, stream, rate, layout, skip_frames, limit)
            count, hit_limit = 0, False
            try:
                while True:
                    raw_planes, take = next(gen)
                    for c in range(use_ch):
                        bufs[c].extend(raw_planes[c])
                    count += take
            except StopIteration as done:
                count, hit_limit = done.value
            if not count:
                raise ValueError(
                    "start_seconds is at or past the end of the audio file"
                    if skip_frames > 0
                    else "No audio frames to visualize"
                )
            png, vis_meta = render_spectrogram_png(
                bufs,
                rate,
                count,
                start_seconds=skip_frames / rate,
            )
            meta = {
                "file": str(source.resolve()),
                "sample_rate": rate,
                "channels": channels,
                "start_seconds": skip_frames / rate,
                "analyzed_seconds": count / rate,
                "duration_seconds": None if hit_limit else (skip_frames + count) / rate,
                "partial": skip_frames > 0 or hit_limit,
                **vis_meta,
            }
            return {"meta": meta, "png_base64": base64.b64encode(png).decode("ascii")}
    finally:
        handle.close()


if __name__ == "__main__":
    try:
        mode = sys.argv[1]
        if mode == "--visual":
            out = decode_and_visualize(sys.argv[2], float(sys.argv[3]), float(sys.argv[4]))
        else:
            start = float(sys.argv[3]) if len(sys.argv) > 3 else 0.0
            out = decode_and_measure(sys.argv[1], float(sys.argv[2]), start)
        print(json.dumps(out, allow_nan=False))
    except Exception as exc:
        print(json.dumps({"error": f"Unable to decode audio: {exc}"}))
        sys.exit(1)
