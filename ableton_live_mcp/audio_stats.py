"""Audio formats, channel metrics, ITU-R BS.1770-4 loudness, 7-band spectrum, and stereo image."""

import array
import cmath
import math

FORMATS = {
    ".wav": "wav",
    ".wave": "wav",
    ".aif": "aiff",
    ".aiff": "aiff",
    ".aifc": "aiff",
    ".flac": "flac",
    ".ogg": "ogg",
    ".oga": "ogg",
    ".mp3": "mp3",
    ".aac": "aac",
    ".m4a": "mov",
    ".mp4": "mov",
}

SPECTRAL_BANDS = (
    ("sub", 20.0, 60.0),
    ("bass", 60.0, 250.0),
    ("low_mid", 250.0, 500.0),
    ("mid", 500.0, 2000.0),
    ("upper_mid", 2000.0, 6000.0),
    ("highs", 6000.0, 12000.0),
    ("air", 12000.0, 20000.0),
)

# 3-phase 12-tap Kaiser-sinc 4x oversampling FIR (phases 0.25, 0.50, 0.75; phase 0 is sample tap 5).
_TP_FIR = (
    (
        -0.0048795552,
        0.0147195553,
        -0.0343008319,
        0.0724019567,
        -0.1634470955,
        0.8977754542,
        0.2900836869,
        -0.1060842763,
        0.0500492785,
        -0.0229328136,
        0.0088858059,
        -0.0022711647,
    ),
    (
        -0.0048438699,
        0.0163294870,
        -0.0398362734,
        0.0851504696,
        -0.1844453255,
        0.6276455123,
        0.6276455123,
        -0.1844453255,
        0.0851504696,
        -0.0398362734,
        0.0163294870,
        -0.0048438699,
    ),
    (
        -0.0022711647,
        0.0088858059,
        -0.0229328136,
        0.0500492785,
        -0.1060842763,
        0.2900836869,
        0.8977754542,
        -0.1634470955,
        0.0724019567,
        -0.0343008319,
        0.0147195553,
        -0.0048795552,
    ),
)

try:
    from ._audio_native import (
        analyze_channel_dsp,
        float_stats,
        pcm_accumulate,
        pcm_to_planes,
        spectrum_fft,
        stereo_stats,
    )

    NATIVE_AUDIO = True
except ImportError:
    NATIVE_AUDIO = False


def _db(value):
    return round(20.0 * math.log10(value), 4) if value > 0 else None


def _power_db(power):
    return round(10.0 * math.log10(power), 4) if power > 0 else None


def channel_metrics(count, peak, square, sums, full_scale):
    metrics = []
    for channel in range(len(peak)):
        rms = math.sqrt(square[channel] / count)
        metrics.append(
            {
                "channel": channel,
                "sample_peak_dbfs": _db(peak[channel]),
                "rms_dbfs": _db(rms),
                "dc_offset": sums[channel] / count,
                "full_scale_samples": int(full_scale[channel]),
                "crest_factor_db": _db(peak[channel] / rms) if rms else None,
            }
        )
    return metrics


def python_pcm_accumulate(chunk, width, channels, peak, square, sums, clipped):
    peak, square, sums, clipped = (list(values) for values in (peak, square, sums, clipped))
    scale = 2 ** (width * 8 - 1)
    for offset in range(0, len(chunk), width):
        channel = (offset // width) % channels
        integer = (
            chunk[offset] - 128
            if width == 1
            else int.from_bytes(chunk[offset : offset + width], "little", signed=True)
        )
        value = integer / scale
        peak[channel] = max(peak[channel], abs(value))
        square[channel] += value * value
        sums[channel] += value
        clipped[channel] += integer <= -scale or integer >= scale - 1
    return peak, square, sums, clipped


def python_float_stats(data, count):
    values = array.array("d")
    values.frombytes(data[: count * 8])
    if any(not math.isfinite(value) for value in values):
        raise ValueError("Audio contains NaN or infinite samples")
    square = math.fsum(value * value for value in values)
    if not math.isfinite(square):
        raise ValueError("Audio energy overflow")
    return (
        max(map(abs, values), default=0),
        square,
        math.fsum(values),
        sum(abs(value) >= 1.0 for value in values),
    )


def python_pcm_to_planes(chunk, width, channels):
    frame_bytes = width * channels
    if len(chunk) % frame_bytes:
        raise ValueError("Incomplete PCM frame")
    frames = len(chunk) // frame_bytes
    planes = [array.array("d", [0.0]) * frames for _ in range(channels)]
    scale = 2 ** (width * 8 - 1)
    inv = 1.0 / scale
    off = 0
    for f in range(frames):
        for c in range(channels):
            integer = (
                chunk[off] - 128
                if width == 1
                else int.from_bytes(chunk[off : off + width], "little", signed=True)
            )
            planes[c][f] = integer * inv
            off += width
    return tuple(p.tobytes() for p in planes)


def k_weighting_coeffs(sample_rate):
    """Exact ITU-R BS.1770-4 K-weighting stage-1 + stage-2 biquad coefficients."""
    if sample_rate <= 4000:
        return None
    if sample_rate == 48000:
        return (
            1.53512485958697,
            -2.69169618940638,
            1.19839281085285,
            -1.69065929318241,
            0.73248077421585,
            1.0,
            -2.0,
            1.0,
            -1.99004745483398,
            0.99007225036621,
        )
    db = 3.999843853973347
    f0 = 1681.974450955533
    q = 0.7071752369554196
    k = math.tan(math.pi * f0 / sample_rate)
    vh = 10.0 ** (db / 20.0)
    vb = vh**0.4996667741545416
    a0 = 1.0 + k / q + k * k
    b10 = (vh + vb * k / q + k * k) / a0
    b11 = 2.0 * (k * k - vh) / a0
    b12 = (vh - vb * k / q + k * k) / a0
    a11 = 2.0 * (k * k - 1.0) / a0
    a12 = (1.0 - k / q + k * k) / a0
    f0_hp = 38.13547087602444
    q_hp = 0.5003270373238773
    k_hp = math.tan(math.pi * f0_hp / sample_rate)
    a0_hp = 1.0 + k_hp / q_hp + k_hp * k_hp
    a21 = 2.0 * (k_hp * k_hp - 1.0) / a0_hp
    a22 = (1.0 - k_hp / q_hp + k_hp * k_hp) / a0_hp
    return (b10, b11, b12, a11, a12, 1.0, -2.0, 1.0, a21, a22)


def python_analyze_channel_dsp(data, count, coeffs, state, apply_k):
    values = array.array("d")
    values.frombytes(data[: count * 8])
    b10, b11, b12, a11, a12, b20, b21, b22, a21, a22 = coeffs
    z1_1, z1_2, z2_1, z2_2 = state[:4]
    win = list(state[4:15]) + [0.0]
    tpeak = 0.0
    k_sq = []
    for x in values:
        if not math.isfinite(x):
            raise ValueError("Audio contains NaN or infinite samples")
        win[11] = x
        ax = abs(x)
        if ax > tpeak:
            tpeak = ax
        a5 = abs(win[5])
        if a5 > tpeak:
            tpeak = a5
        if max(abs(w) for w in win) * 1.95 > tpeak:
            for ph in _TP_FIR:
                ap = abs(sum(c_k * w_k for c_k, w_k in zip(ph, win)))
                if ap > tpeak:
                    tpeak = ap
        win[:11] = win[1:]
        if apply_k:
            u = b10 * x + z1_1
            z1_1 = b11 * x - a11 * u + z1_2
            z1_2 = b12 * x - a12 * u
            v = b20 * u + z2_1
            z2_1 = b21 * u - a21 * v + z2_2
            z2_2 = b22 * u - a22 * v
            v2 = v * v
            if not math.isfinite(v2):
                raise ValueError("Audio energy overflow")
            k_sq.append(v2)
    k_total = math.fsum(k_sq) if apply_k else 0.0
    if not math.isfinite(k_total) or not math.isfinite(tpeak):
        raise ValueError("Audio energy overflow")
    return k_total, tpeak, (z1_1, z1_2, z2_1, z2_2, *win[:11])


def python_stereo_stats(left_bytes, right_bytes, count):
    left = array.array("d")
    left.frombytes(left_bytes[: count * 8])
    right = array.array("d")
    right.frombytes(right_bytes[: count * 8])
    if any(not math.isfinite(a) or not math.isfinite(b) for a, b in zip(left, right)):
        raise ValueError("Audio contains NaN or infinite samples")
    lr = math.fsum(a * b for a, b in zip(left, right))
    m2 = math.fsum((0.5 * (a + b)) ** 2 for a, b in zip(left, right))
    s2 = math.fsum((0.5 * (a - b)) ** 2 for a, b in zip(left, right))
    if not all(math.isfinite(v) for v in (lr, m2, s2)):
        raise ValueError("Audio energy overflow")
    return lr, m2, s2


def python_spectrum_fft(mono_bytes, total_samples, nfft, hop):
    src = array.array("d")
    src.frombytes(mono_bytes[: total_samples * 8])
    if any(not math.isfinite(v) for v in src):
        raise ValueError("Audio contains NaN or infinite samples")
    bins = nfft // 2 + 1
    win = [0.5 * (1.0 - math.cos(2.0 * math.pi * i / nfft)) for i in range(nfft)]
    win_power = math.fsum(w * w for w in win)
    norm = 1.0 / (nfft * win_power)
    acc = [0.0] * bins
    frames = 0
    start = 0
    while True:
        buf = [
            complex((src[start + i] if start + i < total_samples else 0.0) * win[i], 0.0)
            for i in range(nfft)
        ]
        j = 0
        for i in range(1, nfft):
            bit = nfft >> 1
            while j & bit:
                j ^= bit
                bit >>= 1
            j ^= bit
            if i < j:
                buf[i], buf[j] = buf[j], buf[i]
        length = 2
        while length <= nfft:
            wlen = cmath.exp(-2j * math.pi / length)
            half = length >> 1
            for i in range(0, nfft, length):
                w = 1.0 + 0j
                for k in range(half):
                    u = buf[i + k]
                    v = buf[i + k + half] * w
                    buf[i + k] = u + v
                    buf[i + k + half] = u - v
                    w *= wlen
            length <<= 1
        acc[0] += (buf[0].real ** 2 + buf[0].imag ** 2) * norm
        for k in range(1, bins - 1):
            acc[k] += 2.0 * (buf[k].real ** 2 + buf[k].imag ** 2) * norm
        acc[bins - 1] += (buf[bins - 1].real ** 2 + buf[bins - 1].imag ** 2) * norm
        frames += 1
        if total_samples < nfft or start > total_samples - nfft - hop:
            break
        start += hop
    if frames > 1:
        acc = [v / frames for v in acc]
    if any(not math.isfinite(v) for v in acc):
        raise ValueError("Audio spectrum overflow")
    return acc


if not NATIVE_AUDIO:
    pcm_accumulate = python_pcm_accumulate
    float_stats = python_float_stats
    pcm_to_planes = python_pcm_to_planes
    analyze_channel_dsp = python_analyze_channel_dsp
    stereo_stats = python_stereo_stats
    spectrum_fft = python_spectrum_fft


def _channel_weights(channels, channel_names=None):
    """BS.1770-4 channel gain weights using actual layout names when known."""
    if channel_names and len(channel_names) == channels:
        out = []
        for name in channel_names:
            upper = str(name).upper()
            if "LFE" in upper:
                out.append(0.0)
            elif upper in ("SL", "SR", "BL", "BR", "LS", "RS", "SDL", "SDR"):
                out.append(1.41)
            else:
                out.append(1.0)
        return tuple(out)
    if channels == 6:
        # 5.1 standard WAV order: FL, FR, FC, LFE, BL, BR
        return (1.0, 1.0, 1.0, 0.0, 1.41, 1.41)
    if channels == 8:
        # 7.1 standard WAV order: FL, FR, FC, LFE, BL, BR, SL, SR
        return (1.0, 1.0, 1.0, 0.0, 1.41, 1.41, 1.41, 1.41)
    return tuple(1.0 for _ in range(channels))


class AudioAnalyzer:
    """Streaming BS.1770-4 loudness, 4x FIR true peak, 7-band spectrum, and stereo analyzer."""

    NFFT = 2048
    # Bounded, deterministic stride-halving FFT frame reservoir (identical on C and Python).
    MAX_FFT_FRAMES = 128

    def __init__(self, sample_rate, channels, channel_names=None):
        self.sample_rate = int(sample_rate)
        self.channels = int(channels)
        self.channel_names = list(channel_names) if channel_names else None
        self.coeffs = k_weighting_coeffs(self.sample_rate)
        self.apply_k = self.coeffs is not None
        self._dummy_coeffs = self.coeffs or (1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0)
        self.dsp_state = [(0.0,) * 15 for _ in range(self.channels)]
        self.true_peak = [0.0] * self.channels
        self._tail_flushed = False
        # 100 ms hops for BS.1770-4 400 ms momentary and 3 s short-term windows
        self.hop_frames = max(1, round(self.sample_rate * 0.1))
        self._cur_hop_energy = [0.0] * self.channels
        self._cur_hop_frames = 0
        self.hops = []
        # Stereo accumulators (channels 0 & 1)
        self.lr_sum = 0.0
        self.mid_sq = 0.0
        self.side_sq = 0.0
        self.left_sq = 0.0
        self.right_sq = 0.0
        self.total_frames = 0
        # Per-channel distributed FFT frame reservoir (up to 2 channels for stereo, or all active).
        self._fft_ch = min(self.channels, 2)
        self._fft_tail = [bytearray() for _ in range(self._fft_ch)]
        self._fft_frames = [[] for _ in range(self._fft_ch)]
        self._fft_block_index = 0
        self._fft_stride = 1

    def feed_planes(self, planes, count, channel_squares=None):
        """Feed `count` frames of per-channel native float64 byte planes."""
        if count <= 0:
            return
        self.total_frames += count
        # Process in sub-slices aligned with 100 ms BS.1770 hop boundaries
        pos = 0
        while pos < count:
            room = self.hop_frames - self._cur_hop_frames
            take = min(room, count - pos)
            byte_start = pos * 8
            byte_end = (pos + take) * 8
            for ch in range(self.channels):
                seg = planes[ch][byte_start:byte_end]
                k_e, tp, new_state = analyze_channel_dsp(
                    seg, take, self._dummy_coeffs, self.dsp_state[ch], int(self.apply_k)
                )
                self.dsp_state[ch] = new_state
                if tp > self.true_peak[ch]:
                    self.true_peak[ch] = tp
                if self.apply_k:
                    self._cur_hop_energy[ch] += k_e
            self._cur_hop_frames += take
            if self._cur_hop_frames >= self.hop_frames:
                self.hops.append((self._cur_hop_frames, tuple(self._cur_hop_energy)))
                self._cur_hop_energy = [0.0] * self.channels
                self._cur_hop_frames = 0
            pos += take

        if self.channels >= 2:
            lr, m2, s2 = stereo_stats(planes[0], planes[1], count)
            self.lr_sum += lr
            self.mid_sq += m2
            self.side_sq += s2
            if channel_squares is not None:
                self.left_sq += channel_squares[0]
                self.right_sq += channel_squares[1]
            else:
                _, l2, _, _ = float_stats(planes[0], count)
                _, r2, _, _ = float_stats(planes[1], count)
                self.left_sq += l2
                self.right_sq += r2

        # Collect NFFT-sample frames uniformly across the entire analyzed duration.
        frame_bytes = self.NFFT * 8
        for ch in range(self._fft_ch):
            self._fft_tail[ch].extend(planes[ch][: count * 8])
        while len(self._fft_tail[0]) >= frame_bytes:
            keep = self._fft_block_index % self._fft_stride == 0
            for ch in range(self._fft_ch):
                block = bytes(self._fft_tail[ch][:frame_bytes])
                del self._fft_tail[ch][:frame_bytes]
                if keep:
                    self._fft_frames[ch].append(block)
            self._fft_block_index += 1
            if keep and len(self._fft_frames[0]) >= self.MAX_FFT_FRAMES:
                # Deterministic stride-halving keeps uniform coverage across any duration.
                for ch in range(self._fft_ch):
                    self._fft_frames[ch] = self._fft_frames[ch][::2]
                self._fft_stride *= 2

    def feed_pcm(self, chunk, width):
        """Convert interleaved integer PCM chunk to float64 planes and analyze."""
        planes = pcm_to_planes(chunk, width, self.channels)
        frames = len(chunk) // (width * self.channels)
        self.feed_planes(planes, frames)

    def _flush_true_peak_tail(self):
        if self._tail_flushed or self.total_frames <= 0:
            return
        self._tail_flushed = True
        zeros = b"\x00" * (11 * 8)
        for ch in range(self.channels):
            _, tp, new_state = analyze_channel_dsp(
                zeros, 11, self._dummy_coeffs, self.dsp_state[ch], 0
            )
            self.dsp_state[ch] = new_state
            if tp > self.true_peak[ch]:
                self.true_peak[ch] = tp

    def _loudness_report(self):
        self._flush_true_peak_tail()
        overall_tp = max(self.true_peak, default=0.0)
        report = {
            "integrated_lufs": None,
            "short_term_max_lufs": None,
            "momentary_max_lufs": None,
            "true_peak_dbtp": _db(overall_tp),
            "true_peak_per_channel_dbtp": [_db(v) for v in self.true_peak],
        }
        if not self.apply_k or len(self.hops) < 4:
            return report
        weights = _channel_weights(self.channels, self.channel_names)
        block_powers = []
        block_lufs = []
        for i in range(len(self.hops) - 3):
            window = self.hops[i : i + 4]
            n = sum(h[0] for h in window)
            if n <= 0:
                continue
            power = sum(
                weights[ch] * (sum(h[1][ch] for h in window) / n) for ch in range(self.channels)
            )
            block_powers.append(power)
            block_lufs.append(-0.691 + 10.0 * math.log10(power) if power > 0 else float("-inf"))
        if block_lufs:
            mmax = max(block_lufs)
            if math.isfinite(mmax):
                report["momentary_max_lufs"] = round(mmax, 2)
        abs_gated = [(p, lu) for p, lu in zip(block_powers, block_lufs) if lu > -70.0]
        if abs_gated:
            mean_abs = math.fsum(p for p, _ in abs_gated) / len(abs_gated)
            rel_thresh = -0.691 + 10.0 * math.log10(mean_abs) - 10.0
            # BS.1770-4 §2.2: relative gate applies only to blocks that passed the absolute gate.
            rel_gated = [p for p, lu in abs_gated if lu > rel_thresh]
            if rel_gated:
                mean_rel = math.fsum(rel_gated) / len(rel_gated)
                report["integrated_lufs"] = round(-0.691 + 10.0 * math.log10(mean_rel), 2)
        if len(self.hops) >= 30:
            st_max = float("-inf")
            for i in range(len(self.hops) - 29):
                window = self.hops[i : i + 30]
                n = sum(h[0] for h in window)
                if n <= 0:
                    continue
                power = sum(
                    weights[ch] * (sum(h[1][ch] for h in window) / n) for ch in range(self.channels)
                )
                if power > 0:
                    lu = -0.691 + 10.0 * math.log10(power)
                    if lu > st_max:
                        st_max = lu
            if math.isfinite(st_max):
                report["short_term_max_lufs"] = round(st_max, 2)
        return report

    def _stereo_report(self):
        if self.channels < 2 or self.total_frames <= 0:
            return None
        denom = math.sqrt(self.left_sq * self.right_sq)
        correlation = round(max(-1.0, min(1.0, self.lr_sum / denom)), 4) if denom > 0 else None
        mid_rms = math.sqrt(self.mid_sq / self.total_frames)
        side_rms = math.sqrt(self.side_sq / self.total_frames)
        left_rms = math.sqrt(self.left_sq / self.total_frames)
        right_rms = math.sqrt(self.right_sq / self.total_frames)
        width = round(side_rms / mid_rms, 4) if mid_rms > 0 else None
        balance_db = (
            round(20.0 * math.log10(left_rms / right_rms), 2)
            if left_rms > 0 and right_rms > 0
            else None
        )
        return {
            "phase_correlation": correlation,
            "mid_rms_dbfs": _db(mid_rms),
            "side_rms_dbfs": _db(side_rms),
            "stereo_width": width,
            "lr_balance_db": balance_db,
        }

    def _spectrum_report(self):
        if self.total_frames == 0:
            return None
        nfft = self.NFFT
        bins = nfft // 2 + 1
        psd = [0.0] * bins
        for ch in range(self._fft_ch):
            if self._fft_frames[ch]:
                buf = b"".join(self._fft_frames[ch])
                total_samples = len(self._fft_frames[ch]) * nfft
            else:
                buf = bytes(self._fft_tail[ch])
                total_samples = len(buf) // 8
            ch_psd = spectrum_fft(buf, total_samples, nfft, nfft)
            for k in range(bins):
                psd[k] += ch_psd[k] / self._fft_ch

        bin_hz = self.sample_rate / nfft
        nyquist = self.sample_rate / 2.0
        total_band_power = 0.0
        raw_bands = []
        for name, lo, hi in SPECTRAL_BANDS:
            if lo >= nyquist:
                raw_bands.append((name, lo, hi, 0.0))
                continue
            hi_eff = min(hi, nyquist)
            k0 = max(1, int(math.ceil(lo / bin_hz)))
            k1 = min(len(psd) - 1, int(math.floor(hi_eff / bin_hz)))
            power = math.fsum(psd[k0 : k1 + 1]) if k1 >= k0 else 0.0
            total_band_power += power
            raw_bands.append((name, lo, hi, power))

        bands = {}
        dominant_band = None
        dominant_power = 0.0
        tilt_points = []
        for name, lo, hi, power in raw_bands:
            db = _power_db(power)
            pct = round(100.0 * power / total_band_power, 2) if total_band_power > 0 else 0.0
            bands[name] = {"hz": [int(lo), int(hi)], "dbfs": db, "energy_pct": pct}
            if power > dominant_power:
                dominant_power = power
                dominant_band = name
            if db is not None and hi <= nyquist:
                center = math.sqrt(lo * hi)
                tilt_points.append((math.log2(center), db))

        k_min = max(1, int(math.ceil(20.0 / bin_hz)))
        num = math.fsum((k * bin_hz) * psd[k] for k in range(k_min, len(psd)))
        den = math.fsum(psd[k] for k in range(k_min, len(psd)))
        centroid = round(num / den, 1) if den > 0 else None
        peak_bin = max(range(k_min, len(psd)), key=lambda k: psd[k], default=None)
        peak_freq = round(peak_bin * bin_hz, 1) if peak_bin and psd[peak_bin] > 0 else None

        tilt = None
        if len(tilt_points) >= 2:
            mx = sum(x for x, _ in tilt_points) / len(tilt_points)
            my = sum(y for _, y in tilt_points) / len(tilt_points)
            vx = sum((x - mx) ** 2 for x, _ in tilt_points)
            if vx > 0:
                tilt = round(sum((x - mx) * (y - my) for x, y in tilt_points) / vx, 2)

        return {
            "bands": bands,
            "dominant_band": dominant_band,
            "spectral_centroid_hz": centroid,
            "spectral_tilt_db_per_octave": tilt,
            "peak_frequency_hz": peak_freq,
        }

    def finalize(self):
        return {
            "loudness": self._loudness_report(),
            "spectrum": self._spectrum_report(),
            "stereo": self._stereo_report(),
        }


def _diff(a, b, digits=2):
    return round(b - a, digits) if a is not None and b is not None else None


def compare_reports(report_a, report_b):
    """Compare two analyze_audio_file reports (B relative to A) including loudness-matched bands."""
    la, lb = report_a.get("loudness") or {}, report_b.get("loudness") or {}
    sa, sb = report_a.get("spectrum") or {}, report_b.get("spectrum") or {}
    sta, stb = report_a.get("stereo") or {}, report_b.get("stereo") or {}

    lufs_a, lufs_b = la.get("integrated_lufs"), lb.get("integrated_lufs")
    lufs_delta = _diff(lufs_a, lufs_b)
    tp_delta = _diff(la.get("true_peak_dbtp"), lb.get("true_peak_dbtp"))
    rms_a = [c["rms_dbfs"] for c in report_a.get("channels", []) if c.get("rms_dbfs") is not None]
    rms_b = [c["rms_dbfs"] for c in report_b.get("channels", []) if c.get("rms_dbfs") is not None]
    avg_rms_a = sum(rms_a) / len(rms_a) if rms_a else None
    avg_rms_b = sum(rms_b) / len(rms_b) if rms_b else None
    rms_delta = _diff(avg_rms_a, avg_rms_b)
    level_offset = lufs_delta if lufs_delta is not None else (rms_delta or 0.0)

    band_deltas = {}
    notable = []
    bands_a, bands_b = sa.get("bands") or {}, sb.get("bands") or {}
    for name, _, _ in SPECTRAL_BANDS:
        da = (bands_a.get(name) or {}).get("dbfs")
        db_val = (bands_b.get(name) or {}).get("dbfs")
        raw_d = _diff(da, db_val)
        matched_d = round(raw_d - level_offset, 2) if raw_d is not None else None
        band_deltas[name] = {
            "raw_delta_db": raw_d,
            "loudness_matched_delta_db": matched_d,
        }
        if matched_d is not None and abs(matched_d) >= 2.0:
            notable.append((abs(matched_d), f"{name} {matched_d:+.1f} dB"))

    notable.sort(reverse=True)
    summary_parts = []
    silent_a = lufs_a is None and avg_rms_a is None
    silent_b = lufs_b is None and avg_rms_b is None
    if silent_a and not silent_b:
        lvl = f"{lufs_b:.1f} LUFS" if lufs_b is not None else f"{avg_rms_b:.1f} dBFS RMS"
        summary_parts.append(f"A is silent; B has signal ({lvl})")
    elif silent_b and not silent_a:
        lvl = f"{lufs_a:.1f} LUFS" if lufs_a is not None else f"{avg_rms_a:.1f} dBFS RMS"
        summary_parts.append(f"B is silent (A was {lvl})")
    elif lufs_delta is not None:
        summary_parts.append(f"loudness {lufs_delta:+.1f} LU")
    elif rms_delta is not None:
        summary_parts.append(f"RMS {rms_delta:+.1f} dB")
    if notable:
        summary_parts.append("tonal (level-matched): " + ", ".join(s for _, s in notable[:3]))
    width_delta = _diff(sta.get("stereo_width"), stb.get("stereo_width"), digits=3)
    if width_delta is not None and abs(width_delta) >= 0.05:
        summary_parts.append(f"stereo width {width_delta:+.2f}")

    return {
        "lufs_delta_lu": lufs_delta,
        "true_peak_delta_db": tp_delta,
        "rms_delta_db": rms_delta,
        "centroid_delta_hz": _diff(
            sa.get("spectral_centroid_hz"), sb.get("spectral_centroid_hz"), digits=1
        ),
        "stereo_width_delta": width_delta,
        "phase_correlation_delta": _diff(
            sta.get("phase_correlation"), stb.get("phase_correlation"), digits=3
        ),
        "band_deltas": band_deltas,
        "summary": "; ".join(summary_parts) if summary_parts else "Minimal measurable difference",
    }
