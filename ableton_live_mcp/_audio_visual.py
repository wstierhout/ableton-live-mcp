"""Zero-dependency log-frequency spectrogram + waveform PNG renderer.

Uses the package's existing C/Python `spectrum_fft` and `float_stats` kernels
and stdlib `zlib` so any vision-capable MCP client can visually inspect rhythm,
phrasing, pitch contours, harmonic density, clipping, and reverb tails.
"""

import math
import struct
import zlib

from .audio_stats import float_stats, spectrum_fft

MAX_VISUAL_SECONDS = 60.0
MAX_VISUAL_FRAMES = 3_000_000

# Minimal 5x7 bitmap font for crisp frequency and time axis labels.
_FONT = {
    "0": (0x0E, 0x11, 0x13, 0x15, 0x19, 0x11, 0x0E),
    "1": (0x04, 0x0C, 0x04, 0x04, 0x04, 0x04, 0x0E),
    "2": (0x0E, 0x11, 0x01, 0x06, 0x08, 0x10, 0x1F),
    "3": (0x0E, 0x11, 0x01, 0x06, 0x01, 0x11, 0x0E),
    "4": (0x02, 0x06, 0x0A, 0x12, 0x1F, 0x02, 0x02),
    "5": (0x1F, 0x10, 0x1E, 0x01, 0x01, 0x11, 0x0E),
    "6": (0x06, 0x08, 0x10, 0x1E, 0x11, 0x11, 0x0E),
    "7": (0x1F, 0x01, 0x02, 0x04, 0x08, 0x08, 0x08),
    "8": (0x0E, 0x11, 0x11, 0x0E, 0x11, 0x11, 0x0E),
    "9": (0x0E, 0x11, 0x11, 0x0F, 0x01, 0x02, 0x0C),
    ".": (0x00, 0x00, 0x00, 0x00, 0x00, 0x0C, 0x0C),
    "k": (0x10, 0x10, 0x12, 0x14, 0x18, 0x14, 0x12),
    "s": (0x00, 0x00, 0x0F, 0x10, 0x0E, 0x01, 0x1E),
}

# 256-entry inferno/magma-style perceptual palette (-85 dBFS -> -10 dBFS).
_STOPS = (
    (0.00, (8, 6, 18)),
    (0.20, (44, 17, 95)),
    (0.42, (124, 34, 129)),
    (0.64, (206, 65, 92)),
    (0.84, (249, 148, 42)),
    (1.00, (252, 250, 180)),
)


def _build_cmap():
    lut = []
    for i in range(256):
        t = i / 255.0
        for (t0, c0), (t1, c1) in zip(_STOPS, _STOPS[1:]):
            if t <= t1:
                f = (t - t0) / (t1 - t0)
                lut.append(bytes(int(round(c0[k] + f * (c1[k] - c0[k]))) for k in range(3)))
                break
    return tuple(lut)


_CMAP = _build_cmap()


def _encode_png(width, height, rgb):
    raw = bytearray()
    stride = width * 3
    for y in range(height):
        raw.append(0)
        raw.extend(rgb[y * stride : (y + 1) * stride])

    def chunk(tag, data):
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
        + chunk(b"IEND", b"")
    )


def _draw_text(rgb, w, h, x, y, text, color=b"\xd7\xdc\xe6"):
    for ch in text:
        glyph = _FONT.get(ch)
        if glyph:
            for row, bits in enumerate(glyph):
                py = y + row
                if 0 <= py < h:
                    for col in range(5):
                        if bits & (1 << (4 - col)):
                            px = x + col
                            if 0 <= px < w:
                                idx = (py * w + px) * 3
                                rgb[idx : idx + 3] = color
        x += 6


def render_spectrogram_png(
    planes,
    sample_rate,
    nframes,
    *,
    start_seconds=0.0,
    width=720,
    spec_h=240,
    wave_h=80,
):
    """Render a log-frequency spectrogram + peak/RMS/clip waveform PNG from float64 planes."""
    if nframes <= 0 or not planes:
        raise ValueError("No audio frames to visualize")
    use_ch = min(len(planes), 2)
    raw_planes = [p if isinstance(p, bytes) else bytes(p) for p in planes[:use_ch]]
    if any(len(v) < nframes * 8 for v in raw_planes):
        raise ValueError("Audio plane buffer is shorter than nframes")
    nfft = 2048
    bin_hz = sample_rate / nfft
    nyq = sample_rate / 2.0
    f_min = min(25.0, nyq * 0.25)
    f_max = min(20000.0, nyq)
    if f_max <= f_min:
        raise ValueError("Sample rate too low for spectrogram rendering")
    log_min, log_max = math.log(f_min), math.log(f_max)

    pad_l, pad_r, pad_t, pad_m, pad_b = 46, 12, 12, 16, 22
    w = pad_l + width + pad_r
    h = pad_t + spec_h + pad_m + wave_h + pad_b
    rgb = bytearray(b"\x0e\x0f\x16" * (w * h))

    # Map each vertical spectrogram row to its FFT bin slice (top = f_max, bottom = f_min).
    row_bins = []
    for r in range(spec_h):
        frac = 1.0 - r / max(1, spec_h - 1)
        f0 = math.exp(log_min + max(0.0, frac - 0.5 / spec_h) * (log_max - log_min))
        f1 = math.exp(log_min + min(1.0, frac + 0.5 / spec_h) * (log_max - log_min))
        k0 = max(1, int(math.floor(f0 / bin_hz)))
        k1 = min(nfft // 2, max(k0, int(math.ceil(f1 / bin_hz))))
        row_bins.append((k0, k1))

    # Pad clips shorter than one FFT window so short one-shots still render cleanly.
    fft_planes = raw_planes
    fft_len = nframes
    if nframes < nfft:
        pad = b"\x00" * ((nfft - nframes) * 8)
        fft_planes = [p[: nframes * 8] + pad for p in raw_planes]
        fft_len = nfft

    col_peaks = []
    col_rms = []
    clipped_cols = 0
    overall_peak = 0.0
    overall_sq = 0.0
    overall_samples = 0

    for col in range(width):
        c0 = int(col * nframes / width)
        c1 = min(nframes, max(c0 + 1, int((col + 1) * nframes / width)))
        cnt = c1 - c0
        pk = 0.0
        sq = 0.0
        for c in range(use_ch):
            ch_pk, ch_sq, _, _ = float_stats(raw_planes[c][c0 * 8 : c1 * 8], cnt)
            if ch_pk > pk:
                pk = ch_pk
            sq += ch_sq
        col_peaks.append(pk)
        col_rms.append(math.sqrt(sq / max(1, cnt * use_ch)))
        if pk >= 0.999:
            clipped_cols += 1
        if pk > overall_peak:
            overall_peak = pk
        overall_sq += sq
        overall_samples += cnt * use_ch

        center = (c0 + c1) // 2
        fstart = max(0, min(fft_len - nfft, center - nfft // 2))
        psd = [0.0] * (nfft // 2 + 1)
        for c in range(use_ch):
            ch_psd = spectrum_fft(fft_planes[c][fstart * 8 : (fstart + nfft) * 8], nfft, nfft, nfft)
            for k in range(len(psd)):
                psd[k] += ch_psd[k] / use_ch

        px = pad_l + col
        for r, (k0, k1) in enumerate(row_bins):
            power = max(psd[k0 : k1 + 1]) if k1 >= k0 else 0.0
            db = 10.0 * math.log10(power) if power > 1e-12 else -120.0
            norm = max(0.0, min(1.0, (db + 85.0) / 75.0))
            idx = ((pad_t + r) * w + px) * 3
            rgb[idx : idx + 3] = _CMAP[int(norm * 255)]

    # Band reference gridlines matching our 7 spectral bands.
    for freq, lbl in (
        (60, "60"),
        (250, "250"),
        (500, "500"),
        (2000, "2k"),
        (6000, "6k"),
        (12000, "12k"),
    ):
        if f_min < freq < f_max:
            frac = (math.log(freq) - log_min) / (log_max - log_min)
            ry = pad_t + int(round((1.0 - frac) * (spec_h - 1)))
            for px in range(pad_l, pad_l + width, 4):
                idx = (ry * w + px) * 3
                rgb[idx] = min(255, rgb[idx] + 55)
                rgb[idx + 1] = min(255, rgb[idx + 1] + 55)
                rgb[idx + 2] = min(255, rgb[idx + 2] + 65)
            _draw_text(rgb, w, h, pad_l - 6 * len(lbl) - 4, ry - 3, lbl)

    # Bottom panel: peak envelope (teal, red when >= 0.999) + RMS core (bright cyan).
    w_top = pad_t + spec_h + pad_m
    w_mid = w_top + wave_h // 2
    half = wave_h // 2 - 2
    for px in range(pad_l, pad_l + width):
        idx = (w_mid * w + px) * 3
        rgb[idx : idx + 3] = b"\x2d\x32\x42"
    for col in range(width):
        px = pad_l + col
        pk_h = int(min(1.0, col_peaks[col]) * half)
        rms_h = int(min(1.0, col_rms[col]) * half)
        clip = col_peaks[col] >= 0.999
        outer = b"\xf5\x46\x46" if clip else b"\x2d\x7d\xa0"
        for dy in range(-pk_h, pk_h + 1):
            idx = ((w_mid + dy) * w + px) * 3
            rgb[idx : idx + 3] = b"\x5f\xe1\xeb" if abs(dy) <= rms_h else outer

    # Time axis ticks.
    dur_actual = nframes / sample_rate
    step = (
        0.5
        if dur_actual <= 4
        else (1.0 if dur_actual <= 10 else (2.0 if dur_actual <= 24 else 5.0))
    )
    t_mark = 0.0
    while t_mark <= dur_actual + 1e-6:
        px = pad_l + min(width - 1, int(round(t_mark / max(1e-6, dur_actual) * (width - 1))))
        for py in range(w_top + wave_h, w_top + wave_h + 4):
            idx = (py * w + px) * 3
            rgb[idx : idx + 3] = b"\xb4\xb9\xc8"
        val = start_seconds + t_mark
        lbl = f"{val:.1f}s" if step < 1.0 else f"{int(round(val))}s"
        tx = max(pad_l, min(w - 6 * len(lbl) - 2, px - 3 * len(lbl)))
        _draw_text(rgb, w, h, tx, w_top + wave_h + 7, lbl)
        t_mark += step

    png = _encode_png(w, h, rgb)
    rms_val = math.sqrt(overall_sq / max(1, overall_samples))
    meta = {
        "image_width": w,
        "image_height": h,
        "png_bytes": len(png),
        "frequency_range_hz": [round(f_min, 1), round(f_max, 1)],
        "peak_dbfs": round(20.0 * math.log10(overall_peak), 2) if overall_peak > 0 else None,
        "rms_dbfs": round(20.0 * math.log10(rms_val), 2) if rms_val > 0 else None,
        "clipped_columns": clipped_cols,
        "legend": (
            "Top: log-frequency spectrogram (25 Hz-20 kHz, gridlines at 60/250/500/2k/6k/12k Hz; "
            "black=-85 dBFS -> purple -> orange -> yellow-white=-10 dBFS). "
            "Bottom: waveform peak (teal, red where >=0 dBFS) and RMS envelope (cyan) vs time."
        ),
    }
    return png, meta
