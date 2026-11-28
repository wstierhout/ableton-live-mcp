"""Numeric parity of the optional C extension and its Python reference."""

import array
import math
import random

import pytest

from ableton_live_mcp import audio_stats


@pytest.mark.parametrize("width", [1, 2, 3, 4])
@pytest.mark.parametrize("channels", [1, 2, 8])
def test_integer_pcm_accumulation_exact(width, channels):
    native = pytest.importorskip("ableton_live_mcp._audio_native")
    rng = random.Random(572)
    scale = 2 ** (width * 8 - 1)
    samples = [-scale, scale - 1, 0, -1, 1] + [rng.randrange(-scale, scale) for _ in range(1027)]
    samples = (samples * channels)[: (len(samples) * channels)]
    pcm = b"".join(
        (bytes([v + 128]) if width == 1 else v.to_bytes(width, "little", signed=True))
        for v in samples
    )
    expected = actual = tuple([0.0] * channels for _ in range(4))
    frame_bytes = width * channels
    for start in range(0, len(pcm), frame_bytes * 53):
        block = pcm[start : start + frame_bytes * 53]
        expected = audio_stats.python_pcm_accumulate(block, width, channels, *expected)
        actual = native.pcm_accumulate(block, width, channels, *actual)
    assert actual == expected


@pytest.mark.parametrize(
    "values",
    [
        [0.0] * 100,
        [-1.0, 1.0, 1.5, -1.5, 0.0],
        [1e16, 1.0, -1e16, 1.0] * 1024,
        [random.Random(seed).uniform(-2, 2) for seed in range(4096)],
    ],
)
def test_decoded_compensated_sums_match_fsum(values):
    native = pytest.importorskip("ableton_live_mcp._audio_native")
    data = array.array("d", values).tobytes()
    expected = audio_stats.python_float_stats(data, len(values))
    result = native.float_stats(data, len(values))
    assert result[0] == expected[0]
    assert result[3] == expected[3]
    assert result[1:3] == pytest.approx(expected[1:3], rel=1e-14, abs=1e-14)


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf, 1e308])
def test_decoded_invalid_samples_fail(value):
    data = array.array("d", [value]).tobytes()
    with pytest.raises((ValueError, OverflowError)):
        audio_stats.python_float_stats(data, 1)
    native = pytest.importorskip("ableton_live_mcp._audio_native")
    with pytest.raises(ValueError):
        native.float_stats(data, 1)


def test_native_checks_buffer_bounds():
    native = pytest.importorskip("ableton_live_mcp._audio_native")
    with pytest.raises(ValueError):
        native.float_stats(b"short", 2)
    with pytest.raises(ValueError):
        native.pcm_accumulate(b"x", 4, 2, *([0, 0] for _ in range(4)))
    with pytest.raises(ValueError):
        native.pcm_accumulate(b"", 1, 9, *([0] * 9 for _ in range(4)))


def test_dsp_kernels_match_python_reference():
    native = pytest.importorskip("ableton_live_mcp._audio_native")
    sr = 48000
    n = 4096
    left = array.array("d", (0.5 * math.sin(2 * math.pi * 440 * i / sr) for i in range(n)))
    right = array.array("d", (0.4 * math.sin(2 * math.pi * 880 * i / sr) for i in range(n)))
    lb, rb = left.tobytes(), right.tobytes()

    coeffs = audio_stats.k_weighting_coeffs(sr)
    state = (0.0,) * 15
    py_dsp = audio_stats.python_analyze_channel_dsp(lb, n, coeffs, state, 1)
    c_dsp = native.analyze_channel_dsp(lb, n, coeffs, state, 1)
    assert c_dsp[0] == pytest.approx(py_dsp[0], rel=1e-12, abs=1e-12)
    assert c_dsp[1] == pytest.approx(py_dsp[1], rel=1e-12, abs=1e-12)
    assert c_dsp[2] == pytest.approx(py_dsp[2], rel=1e-12, abs=1e-12)

    assert native.stereo_stats(lb, rb, n) == pytest.approx(
        audio_stats.python_stereo_stats(lb, rb, n), rel=1e-12, abs=1e-12
    )
    assert native.spectrum_fft(lb, n, 2048, 1024) == pytest.approx(
        audio_stats.python_spectrum_fft(lb, n, 2048, 1024), rel=1e-12, abs=1e-12
    )


def test_lufs_spectrum_stereo_and_compare_calibration(tmp_path):
    import wave

    from ableton_live_mcp.tools.audio_analysis import compare_audio_files, measure_wav

    sr = 48000
    dur = 1.0  # 1 s >= 0.4 s BS.1770 momentary gate
    n = int(sr * dur)

    def write_tone(path, freq, amp_l, amp_r, invert_r=False):
        samples = array.array("h")
        for i in range(n):
            v = math.sin(2.0 * math.pi * freq * i / sr)
            s_l = int(round(max(-1.0, min(1.0, amp_l * v)) * 32767))
            s_r = int(round(max(-1.0, min(1.0, (-amp_r if invert_r else amp_r) * v)) * 32767))
            samples.append(s_l)
            samples.append(s_r)
        with wave.open(str(path), "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(samples.tobytes())

    # Stereo 1 kHz sine at -20 dBFS RMS per channel -> ~ -17.0 LUFS (sum of 2 channels, +3 dB)
    a_path = tmp_path / "bass_mono.wav"
    b_path = tmp_path / "mid_wide.wav"
    write_tone(a_path, 120.0, 0.25, 0.25)
    write_tone(b_path, 1000.0, 0.5, 0.5, invert_r=False)

    ra = measure_wav(a_path)
    rb = measure_wav(b_path)
    assert ra["spectrum"]["dominant_band"] == "bass"
    assert rb["spectrum"]["dominant_band"] == "mid"
    assert ra["stereo"]["phase_correlation"] == pytest.approx(1.0, abs=1e-3)
    assert ra["stereo"]["stereo_width"] == pytest.approx(0.0, abs=1e-3)
    assert ra["loudness"]["integrated_lufs"] is not None
    assert rb["loudness"]["integrated_lufs"] > ra["loudness"]["integrated_lufs"] + 4.0

    # Out-of-phase 440 Hz stereo signal gives correlation -1.0, width=None, and preserves spectrum
    inv_path = tmp_path / "inverted.wav"
    write_tone(inv_path, 440.0, 0.25, 0.25, invert_r=True)
    rinv = measure_wav(inv_path)
    assert rinv["stereo"]["phase_correlation"] == pytest.approx(-1.0, abs=1e-3)
    assert rinv["stereo"]["stereo_width"] is None
    assert rinv["spectrum"]["dominant_band"] == "low_mid"

    cmp = compare_audio_files(str(a_path), str(b_path))
    assert cmp["delta"]["lufs_delta_lu"] > 4.0
    assert cmp["delta"]["band_deltas"]["mid"]["loudness_matched_delta_db"] > 10.0
    assert cmp["delta"]["band_deltas"]["bass"]["loudness_matched_delta_db"] < -10.0


def test_bs1770_relative_gate_true_peak_and_lfe_exclusion(monkeypatch):
    sr = 48000
    # Dual-amplitude 1 kHz sine: 5 s at 0.0005 (~ -69.0 LUFS) + 5 s at 0.00028 (~ -74.0 LUFS).
    # BS.1770-4 relative gate must filter only blocks that passed the -70 LUFS absolute gate.
    n5 = sr * 5
    loud_seg = array.array(
        "d", (0.0005 * math.sin(2.0 * math.pi * 1000.0 * i / sr) for i in range(n5))
    ).tobytes()
    quiet_seg = array.array(
        "d", (0.00028 * math.sin(2.0 * math.pi * 1000.0 * i / sr) for i in range(n5))
    ).tobytes()

    # Faded 12 kHz pi/4 sine: sample peak is cos(pi/4)=-3.01 dBFS, true peak is 0.0 dBTP.
    n_tp = sr // 2
    fade = sr // 20
    tp_vals = array.array("d")
    for i in range(n_tp):
        env = 1.0
        if i < fade:
            env = 0.5 * (1.0 - math.cos(math.pi * i / fade))
        elif i >= n_tp - fade:
            env = 0.5 * (1.0 - math.cos(math.pi * (n_tp - 1 - i) / fade))
        tp_vals.append(env * math.sin(2.0 * math.pi * 12000.0 * i / sr + math.pi / 4.0))
    tp_bytes = tp_vals.tobytes()

    for use_native in (True, False):
        if not use_native:
            monkeypatch.setattr(
                audio_stats, "analyze_channel_dsp", audio_stats.python_analyze_channel_dsp
            )
        an_lufs = audio_stats.AudioAnalyzer(sr, 1)
        an_lufs.feed_planes([loud_seg], n5)
        an_lufs.feed_planes([quiet_seg], n5)
        rep_lufs = an_lufs.finalize()
        assert rep_lufs["loudness"]["integrated_lufs"] == pytest.approx(-69.0, abs=0.25)

        an_tp = audio_stats.AudioAnalyzer(sr, 1)
        an_tp.feed_planes([tp_bytes], n_tp)
        rep_tp = an_tp.finalize()
        assert rep_tp["loudness"]["true_peak_dbtp"] == pytest.approx(0.0, abs=0.05)

    # 8-channel 7.1 layout: signal exclusively in LFE (channel 3) gets 0.0 BS.1770 weight.
    n_lfe = sr
    zeros = array.array("d", [0.0] * n_lfe).tobytes()
    lfe = array.array(
        "d", (0.5 * math.sin(2.0 * math.pi * 80.0 * i / sr) for i in range(n_lfe))
    ).tobytes()
    planes = [zeros, zeros, zeros, lfe, zeros, zeros, zeros, zeros]
    an_71 = audio_stats.AudioAnalyzer(sr, 8)
    an_71.feed_planes(planes, n_lfe)
    assert an_71.finalize()["loudness"]["integrated_lufs"] is None


def test_late_file_spectrum_and_silence_transition_compare():
    # 96 kHz, 24 s silence + 2 s 1 kHz tone (past 20.83 s): reservoir must still detect the tone.
    sr = 96000
    an_tone = audio_stats.AudioAnalyzer(sr, 1)
    silence_1s = array.array("d", [0.0] * sr).tobytes()
    for _ in range(24):
        an_tone.feed_planes([silence_1s], sr)
    tone_2s = array.array(
        "d", (0.5 * math.sin(2.0 * math.pi * 1000.0 * i / sr) for i in range(sr * 2))
    ).tobytes()
    an_tone.feed_planes([tone_2s], sr * 2)
    rep_tone = an_tone.finalize()
    assert rep_tone["spectrum"]["dominant_band"] == "mid"
    assert rep_tone["spectrum"]["bands"]["mid"]["dbfs"] > -30.0

    an_sil = audio_stats.AudioAnalyzer(48000, 1)
    an_sil.feed_planes([array.array("d", [0.0] * 48000).tobytes()], 48000)
    rep_sil = an_sil.finalize()
    cmp = audio_stats.compare_reports(rep_sil, rep_tone)
    assert "Minimal measurable difference" not in cmp["summary"]
    assert "silent" in cmp["summary"].lower()


def test_native_dsp_rejects_nonfinite():
    native = pytest.importorskip("ableton_live_mcp._audio_native")
    coeffs = audio_stats.k_weighting_coeffs(48000)
    bad = array.array("d", [0.0, math.nan, 0.0, 0.0]).tobytes()
    good = array.array("d", [0.0, 0.0, 0.0, 0.0]).tobytes()
    with pytest.raises(ValueError):
        native.analyze_channel_dsp(bad, 4, coeffs, (0.0,) * 15, 0)
    with pytest.raises(ValueError):
        native.stereo_stats(bad, good, 4)
    with pytest.raises(ValueError):
        native.spectrum_fft(bad, 4, 4, 2)
