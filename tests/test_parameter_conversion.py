"""Regression coverage adapted from PRs #6 (Tom Glass) and #7 (kovtun-oleksii).

The bridge runs without Live here. Its real Windows/Live display strings still
need acceptance checks; these fixtures exercise read-only conversion and writes.
"""

import math
from types import SimpleNamespace

import pytest


class Parameter:
    name = "Value"
    is_enabled = True

    def __init__(self, low, high, display, quantized=False):
        self.min, self.max = low, high
        self.is_quantized = quantized
        self._display = display
        self._value = low
        self.writes = []
        self.display_reads = []

    @property
    def value(self):
        return self._value

    @value.setter
    def value(self, value):
        self.writes.append(value)
        self._value = value

    def str_for_value(self, value):
        self.display_reads.append(value)
        return self._display(value)


def gain(unicode=False, descending=False):
    def display(value):
        directed = -value if descending else value
        if directed <= -1:
            return "\u2212\u221e dB" if unicode else "-inf dB"
        return f"{35 * directed:.2f} dB"

    return Parameter(-1, 1, display)


def enum(labels):
    return Parameter(0, len(labels) - 1, lambda value: labels[int(value)], quantized=True)


@pytest.mark.parametrize("requested", [-0.5, "-0.5", " -.5 ", "\u2212.5", "-5e-1"])
def test_numeric_text_keeps_native_meaning_without_reading_or_writing(bridge_module, requested):
    param = gain()
    assert bridge_module._parameter_value(param, requested) == (-0.5, None)
    assert param.writes == param.display_reads == []


@pytest.mark.parametrize("requested", [2, "2", "2e0"])
def test_native_numbers_and_strings_clamp_with_structured_warning(bridge_module, requested):
    param = gain()
    assert bridge_module._parameter_value(param, requested) == (
        1.0,
        "clamped or quantized to native range",
    )
    assert param.writes == []


def test_numeric_labels_win_but_real_numbers_remain_native(bridge_module):
    param = enum(["0.5", "1", "2", "3", "4", "5", "6", "8", "12", "16"])
    native, warning = bridge_module._parameter_value(param, "8")
    assert native == 7
    assert "label '8' (native 7)" in warning
    assert bridge_module._parameter_value(param, 8) == (8, None)
    assert bridge_module._parameter_value(param, "3") == (3, None)
    assert bridge_module._parameter_value(param, "7") == (7, None)
    assert param.writes == []


def test_enum_numeric_fallback_rounds_and_clamps_with_a_warning(bridge_module):
    param = enum(["Left", "Stereo", "Right", "Swap"])
    assert bridge_module._parameter_value(param, " stereo ") == (1, None)
    assert bridge_module._parameter_value(param, "2") == (2, None)
    assert bridge_module._parameter_value(param, "2.6") == (
        3,
        "clamped or quantized to native range",
    )
    assert bridge_module._parameter_value(param, "99") == (
        3,
        "clamped or quantized to native range",
    )


@pytest.mark.parametrize("labels, requested", [(["8", "8"], "8"), (["Auto", "AUTO"], "auto")])
def test_duplicate_labels_do_not_silently_choose_a_native_index(bridge_module, labels, requested):
    param = enum(labels)
    with pytest.raises(ValueError, match="ambiguous"):
        bridge_module._parameter_value(param, requested)
    assert param.writes == []


def test_large_enums_require_a_real_native_number_without_scanning_labels(bridge_module):
    param = Parameter(0, 100000, lambda value: str(value), quantized=True)
    for requested in ("2", "Auto"):
        with pytest.raises(ValueError, match="Enum range too large"):
            bridge_module._parameter_value(param, requested)
    assert bridge_module._parameter_value(param, 2) == (2, None)
    assert param.writes == param.display_reads == []


@pytest.mark.parametrize("unicode", [False, True])
@pytest.mark.parametrize("descending", [False, True])
@pytest.mark.parametrize("requested", ["-12 dB", "\u221212 dB", "-34 dB"])
def test_finite_db_conversion_handles_infinite_sampled_endpoints(
    bridge_module, unicode, descending, requested
):
    param = gain(unicode=unicode, descending=descending)
    native, warning = bridge_module._parameter_value(param, requested)
    wanted = -34 if "34" in requested else -12
    assert native * 35 * (-1 if descending else 1) == pytest.approx(wanted, abs=0.18)
    assert "approximate" in warning
    assert len(param.display_reads) <= 41
    assert param.writes == []


@pytest.mark.parametrize("requested_value", ["-inf dB", "\u2212\u221e dB", "-INF db"])
@pytest.mark.parametrize("descending", [False, True])
def test_explicit_minus_infinity_selects_only_the_matching_endpoint(
    bridge_module, requested_value, descending
):
    param = gain(unicode=True, descending=descending)
    assert bridge_module._parameter_value(param, requested_value) == (1 if descending else -1, None)
    assert param.writes == []


@pytest.mark.parametrize("descending", [False, True])
def test_plus_infinity_endpoint_also_resolves_for_finite_and_explicit_requests(
    bridge_module, descending
):
    def display(value):
        directed = 1 - value if descending else value
        return "+\u221e dB" if directed == 1 else f"{directed * 24:.2f} dB"

    param = Parameter(0, 1, display)
    assert bridge_module._parameter_value(param, "+inf dB") == (0 if descending else 1, None)
    native, warning = bridge_module._parameter_value(param, "12 dB")
    assert native == pytest.approx(0.5, abs=0.001)
    assert warning


def test_finite_endpoint_request_is_available_without_speculative_writes(bridge_module):
    param = gain()
    native, warning = bridge_module._parameter_value(param, "35 dB")
    assert native == pytest.approx(1, abs=0.001)
    assert param.str_for_value(native) == "35.00 dB"
    assert "approximate" in warning
    assert param.writes == []


@pytest.mark.parametrize("value", [math.inf, -math.inf, math.nan, "1e999", "-1e999"])
def test_nonfinite_native_values_are_rejected_without_writing(bridge_module, value):
    param = gain()
    with pytest.raises(ValueError, match="finite"):
        bridge_module._parameter_value(param, value)
    assert param.writes == []


@pytest.mark.parametrize("requested_value", ["inf dB", "-inf Hz", "NaN dB", "-inf", "-12 Hz"])
def test_invalid_or_unmatched_display_requests_fail_without_writing(bridge_module, requested_value):
    param = gain()
    with pytest.raises(ValueError):
        bridge_module._parameter_value(param, requested_value)
    assert param.writes == []


def test_display_numeric_overflow_cannot_impersonate_an_infinite_endpoint(bridge_module):
    param = gain()
    with pytest.raises(ValueError, match="finite"):
        bridge_module._parameter_value(param, "-" + "9" * 400 + " dB")
    assert param.writes == []


@pytest.mark.parametrize(
    "display", [lambda value: f"{math.sin(value * 6.28)} Hz", lambda _: "1 Hz"]
)
def test_nonmonotonic_or_constant_displays_still_fail_without_writing(bridge_module, display):
    param = Parameter(0, 1, display)
    with pytest.raises(ValueError, match="not monotonic"):
        bridge_module._parameter_value(param, "0.2 Hz")
    assert param.writes == []


def configure_bridge(bridge, param):
    device = SimpleNamespace(name="Fixture", parameters=[param])
    rack = SimpleNamespace(
        name="Rack", can_have_chains=True, chains=[SimpleNamespace(devices=[device])]
    )
    bridge._song.tracks = [SimpleNamespace(devices=[device, rack])]
    bridge._song.return_tracks = [SimpleNamespace(devices=[device])]
    bridge._song.master_track = SimpleNamespace(devices=[device])


SETTERS = [
    ("set_device_parameter", {"track_index": 0, "device_index": 0}),
    ("set_return_device_parameter", {"return_index": 0, "device_index": 0}),
    ("set_master_device_parameter", {"device_index": 0}),
    (
        "set_chain_device_parameter",
        {"track_index": 0, "device_index": 1, "chain_index": 0, "chain_device_index": 0},
    ),
]


@pytest.mark.parametrize("command, indices", SETTERS)
@pytest.mark.parametrize("requested", ["8", 8])
def test_all_device_locations_preserve_numeric_enum_semantics_and_requested_value(
    bridge, command, indices, requested
):
    param = enum(["0.5", "1", "2", "3", "4", "5", "6", "8", "12", "16"])
    configure_bridge(bridge, param)
    response = bridge.dispatch(
        {"type": command, "params": dict(indices, parameter="Value", value=requested)}
    )
    assert response["status"] == "success"
    result = response["result"]
    expected = 7 if isinstance(requested, str) else 8
    assert param.writes == [expected]
    assert result["native"] == result["value"] == expected
    assert result["requested"] == requested
    assert result["display"] == ("8" if isinstance(requested, str) else "12")
    assert bool(result["warning"]) is isinstance(requested, str)


@pytest.mark.parametrize("command, indices", SETTERS)
@pytest.mark.parametrize("requested", ["-0.5", "-12 dB", "\u2212\u221e dB"])
def test_all_device_locations_share_gain_conversion(bridge, command, indices, requested):
    param = gain(unicode=True)
    configure_bridge(bridge, param)
    response = bridge.dispatch(
        {"type": command, "params": dict(indices, parameter=0, value=requested)}
    )
    assert response["status"] == "success"
    result = response["result"]
    expected = {"-0.5": -0.5, "-12 dB": -12 / 35, "\u2212\u221e dB": -1}[requested]
    assert len(param.writes) == 1
    assert result["native"] == pytest.approx(expected, abs=0.003)
    assert result["requested"] == requested
    assert "display" in result and "warning" in result


@pytest.mark.parametrize("command, indices", SETTERS)
def test_ambiguous_label_is_rejected_at_every_location_before_any_write(bridge, command, indices):
    param = enum(["8", "8"])
    configure_bridge(bridge, param)
    response = bridge.dispatch({"type": command, "params": dict(indices, parameter=0, value="8")})
    assert response["status"] == "error"
    assert "ambiguous" in response["message"]
    assert param.writes == []


def test_generic_third_party_display_units_resolve_without_writes(bridge_module):
    # Log multiplier (e.g. '0.3 x' or '0.3×')
    mult = Parameter(0.0, 1.0, lambda v: f"{0.1 * (80.0**v):.2f} x")
    native, _ = bridge_module._parameter_value(mult, "0.3 x")
    assert 0.1 * (80.0**native) == pytest.approx(0.3, abs=0.01)
    native_mul, _ = bridge_module._parameter_value(mult, "2.0\u00d7")
    assert 0.1 * (80.0**native_mul) == pytest.approx(2.0, abs=0.02)

    # Compressor ratio including inf:1 / ∞:1 / oo:1 endpoints
    ratio = Parameter(0.0, 1.0, lambda v: "\u221e:1" if v >= 1.0 else f"{1.0 + 19.0 * v:.2f} : 1")
    r_val, _ = bridge_module._parameter_value(ratio, "4:1")
    assert 1.0 + 19.0 * r_val == pytest.approx(4.0, abs=0.05)
    assert bridge_module._parameter_value(ratio, "inf:1") == (1.0, None)
    assert bridge_module._parameter_value(ratio, "oo:1") == (1.0, None)

    # Multi-decade time knob crossing us -> ms -> s on one curve
    def time_disp(v):
        ms = 0.05 * (40000.0**v)  # 50 us -> 2000 ms (2.0 s)
        if ms < 1.0:
            return f"{ms * 1000:.1f} \u00b5s"
        if ms >= 1000.0:
            return f"{ms / 1000:.3f} s"
        return f"{ms:.2f} ms"

    attack = Parameter(0.0, 1.0, time_disp)
    for req, want_ms in [("250 us", 0.25), ("20 ms", 20.0), ("1.5 s", 1500.0)]:
        pos, _ = bridge_module._parameter_value(attack, req)
        assert 0.05 * (40000.0**pos) == pytest.approx(want_ms, rel=0.01)

    # Pitch, slope, phase angle, and -oo dB
    semi = Parameter(-1.0, 1.0, lambda v: f"{v * 24.0:+.1f} st")
    semi_pos = bridge_module._parameter_value(semi, "-12 st")[0]
    assert semi_pos * 24.0 == pytest.approx(-12.0, abs=0.06)
    assert semi.str_for_value(semi_pos) == "-12.0 st"
    angle = Parameter(0.0, 1.0, lambda v: f"{v * 360.0:.1f}\u00b0")
    assert bridge_module._parameter_value(angle, "180\u00b0")[0] == pytest.approx(0.5, abs=0.002)
    slope = Parameter(0.0, 1.0, lambda v: f"{6.0 + 42.0 * v:.1f} dB/oct")
    assert bridge_module._parameter_value(slope, "24 dB/oct")[0] == pytest.approx(
        18.0 / 42.0, abs=0.003
    )
    assert bridge_module._parameter_value(gain(unicode=True), "-oo dB") == (-1, None)
    assert bridge_module._parameter_value(gain(unicode=True), "-\u221edB") == (-1, None)

    # Words starting with inf/oo must not misparse as infinity; post-scale overflow fails cleanly.
    for word in ("Infinite", "Oops", "OodB"):
        with pytest.raises(ValueError, match="display text with units"):
            bridge_module._display_number(word)
    for huge in ("1" + "0" * 306 + " kHz", "1" + "0" * 306 + " s"):
        with pytest.raises(ValueError, match="finite"):
            bridge_module._display_number(huge)

    # Raw unitless AU float display rejects unit requests cleanly
    au_raw = Parameter(0.0, 1.0, lambda v: f"{v:.2f}")
    with pytest.raises(ValueError, match="no supported unit"):
        bridge_module._parameter_value(au_raw, "0.3 x")
    assert mult.writes == ratio.writes == attack.writes == au_raw.writes == []


def test_bipolar_pan_and_sentinel_endpoints_resolve_without_writes(bridge_module):
    # Standard Live / JUCE pan: 50L .. C .. 50R
    def pan_disp(v):
        amt = round(abs(v) * 50.0, 1)
        if amt < 0.05:
            return "C"
        return f"{amt:.1f}L" if v < 0 else f"{amt:.1f}R"

    pan = Parameter(-1.0, 1.0, pan_disp)
    assert bridge_module._parameter_value(pan, "25L")[0] == pytest.approx(-0.5, abs=0.005)
    assert bridge_module._parameter_value(pan, "-25L")[0] == pytest.approx(-0.5, abs=0.005)
    assert bridge_module._parameter_value(pan, "+25R")[0] == pytest.approx(0.5, abs=0.005)
    assert bridge_module._parameter_value(pan, "C") == (0.0, None)
    with pytest.raises(ValueError, match="unit does not match"):
        bridge_module._parameter_value(pan, "50%L")
    for bad_signed in ("+25L", "-25R"):
        with pytest.raises(ValueError, match="display text with units"):
            bridge_module._display_number(bad_signed)

    # Pan centers formatted as '0.00%' or '0.00' (VST3/JUCE) must remain monotonic.
    pct_pan = Parameter(
        -1.0,
        1.0,
        lambda v: (
            "0.00%" if abs(v) < 0.005 else (f"{-v * 50:.2f}%L" if v < 0 else f"{v * 50:.2f}%R")
        ),
    )
    assert bridge_module._parameter_value(pct_pan, "25%L")[0] == pytest.approx(-0.5, abs=0.005)
    assert bridge_module._parameter_value(pct_pan, "C")[0] == pytest.approx(0.0, abs=0.005)
    zero_pan = Parameter(
        -1.0,
        1.0,
        lambda v: "0.00" if abs(v) < 0.005 else (f"{-v * 50:.2f}L" if v < 0 else f"{v * 50:.2f}R"),
    )
    assert bridge_module._parameter_value(zero_pan, "25R")[0] == pytest.approx(0.5, abs=0.005)

    # Asymmetric pan where C is not at the midpoint
    asym = Parameter(
        0.0,
        1.0,
        lambda v: (
            "C"
            if abs(v - 0.3) < 0.005
            else (f"{(0.3 - v) * 100:.1f}%L" if v < 0.3 else f"{(v - 0.3) * 100:.1f}%R")
        ),
    )
    assert bridge_module._parameter_value(asym, "Center")[0] == pytest.approx(0.3, abs=0.01)

    # Non-numeric outer sentinel ('Off' at 0.0, numeric 10..2000 ms above 0.0)
    predelay = Parameter(0.0, 1.0, lambda v: "Off" if v <= 0.001 else f"{10.0 + 1990.0 * v:.1f} ms")
    assert bridge_module._parameter_value(predelay, "Off") == (0.0, None)
    assert bridge_module._parameter_value(predelay, "25 ms")[0] == pytest.approx(
        15.0 / 1990.0, abs=0.004
    )
    assert bridge_module._parameter_value(predelay, "500 ms")[0] == pytest.approx(
        490.0 / 1990.0, abs=0.004
    )
    # Invalid label on a sentinel+numeric knob raises parse error (not continuous-dropdown error).
    with pytest.raises(ValueError, match="display text with units"):
        bridge_module._parameter_value(predelay, "Bogus")

    # Continuous VST2-style dropdown reports a clear continuous hint for middle labels.
    dropdown = Parameter(
        0.0, 1.0, lambda v: ["Lowpass", "Bandpass", "Highpass", "Notch"][min(3, int(v * 4))]
    )
    assert bridge_module._parameter_value(dropdown, "Lowpass") == (0.0, None)
    with pytest.raises(ValueError, match="continuous"):
        bridge_module._parameter_value(dropdown, "Bandpass")

    # Tempo fraction '1/8' must not misparse as 1 with unit '/8'
    sync = Parameter(0.0, 1.0, lambda v: "1/8" if v <= 0.0 else "1/4")
    assert bridge_module._parameter_value(sync, "1/8") == (0.0, None)
    with pytest.raises(ValueError):
        bridge_module._parameter_value(sync, "1/16")

    # Mid-range non-numeric hole still fails safely
    hole = Parameter(0.0, 1.0, lambda v: "Off" if 0.4 < v < 0.6 else f"{v * 100:.1f} ms")
    with pytest.raises(ValueError, match="not monotonic"):
        bridge_module._parameter_value(hole, "20 ms")
    assert pan.writes == predelay.writes == sync.writes == hole.writes == []


def test_device_parameters_include_bounds_format_and_configure_hint(bridge):
    # VST3-style plugin exposes display_min/display_max + plugin_format
    p_on = enum(["Off", "On"])
    p_on.name = "Device On"
    p_on.value_items = ["Off", "On"]
    p_gain = Parameter(0.0, 1.0, lambda v: f"{-24.0 + 36.0 * v:.1f} dB")
    p_gain.name = "Output Gain"
    p_gain._value = 2.0 / 3.0

    vst = SimpleNamespace(
        name="TapeComp",
        class_name="PluginDevice",
        parameters=[p_on, p_gain],
        presets=["Default"],
        selected_preset_index=0,
        is_editor_open=False,
    )
    vst_presets = SimpleNamespace(
        name="Synth",
        class_name="PluginDevice",
        parameters=[p_on],
        presets=["Init", "Warm Pad"],
        selected_preset_index=1,
        is_editor_open=False,
    )
    au_unconfigured = SimpleNamespace(
        name="PolySynth", class_name="AuPluginDevice", parameters=[p_on]
    )
    # AU returning only unitless normalized floats emits unitless hint
    au_raw_params = [p_on] + [Parameter(0.0, 1.0, lambda v: f"{v:.2f}") for _ in range(2)]
    au_raw_params[1].name, au_raw_params[2].name = "Input Gain", "Output Gain"
    au_raw = SimpleNamespace(
        name="TapeComp AU", class_name="AuPluginDevice", parameters=au_raw_params
    )
    # AU with formatted units plus 2 unitless Q knobs must NOT trigger unitless hint under query='Q'
    au_mixed_params = [p_on, p_gain] + [Parameter(0.0, 1.0, lambda v: f"{v:.2f}") for _ in range(2)]
    au_mixed_params[2].name, au_mixed_params[3].name = "Filter 1 Q", "Filter 2 Q"
    au_mixed = SimpleNamespace(
        name="EQ AU", class_name="AuPluginDevice", parameters=au_mixed_params
    )

    huge_params = [Parameter(0.0, 1.0, lambda v: f"{v * 100:.0f} %") for _ in range(140)]
    for idx, p in enumerate(huge_params):
        p.name = f"Macro {idx}"
    huge = SimpleNamespace(name="MegaSynth", class_name="PluginDevice", parameters=huge_params)

    bridge._song.tracks = [
        SimpleNamespace(devices=[vst, au_unconfigured, huge, au_raw, au_mixed, vst_presets])
    ]

    vst_res = bridge.dispatch(
        {"type": "get_device_parameters", "params": {"track_index": 0, "device_index": 0}}
    )["result"]
    assert vst_res["class_name"] == "PluginDevice" and vst_res["plugin_format"] == "vst"
    assert "display_min" not in vst_res["parameters"][0]  # quantized enum skips min/max
    assert vst_res["parameters"][1]["display_min"] == "-24.0 dB"
    assert vst_res["parameters"][1]["display_max"] == "12.0 dB"
    assert "hint" not in vst_res and "display_bounds_omitted" not in vst_res

    info = bridge.dispatch(
        {"type": "get_plugin_info", "params": {"track_index": 0, "device_index": 0}}
    )["result"]
    assert info["plugin_format"] == "vst" and "UI window" in info["hint"]
    info_multi = bridge.dispatch(
        {"type": "get_plugin_info", "params": {"track_index": 0, "device_index": 5}}
    )["result"]
    assert "hint" not in info_multi

    unconf = bridge.dispatch(
        {"type": "get_device_parameters", "params": {"track_index": 0, "device_index": 1}}
    )["result"]
    assert unconf["plugin_format"] == "au" and "Configure" in unconf["hint"]

    raw_au_res = bridge.dispatch(
        {"type": "get_device_parameters", "params": {"track_index": 0, "device_index": 3}}
    )["result"]
    assert "unitless" in raw_au_res["hint"]
    mixed_q_res = bridge.dispatch(
        {
            "type": "get_device_parameters",
            "params": {"track_index": 0, "device_index": 4, "query": "Q"},
        }
    )["result"]
    assert "hint" not in mixed_q_res

    # Unfiltered >128 params omits display_min/display_max and sets display_bounds_omitted;
    # filtered query (<=128) includes them.
    huge_all = bridge.dispatch(
        {"type": "get_device_parameters", "params": {"track_index": 0, "device_index": 2}}
    )["result"]
    assert huge_all["display_bounds_omitted"] is True
    assert "display_min" not in huge_all["parameters"][0]
    huge_q = bridge.dispatch(
        {
            "type": "get_device_parameters",
            "params": {"track_index": 0, "device_index": 2, "query": "Macro 10"},
        }
    )["result"]
    assert "display_bounds_omitted" not in huge_q
    assert huge_q["parameters"][0]["display_min"] == "0 %"
    assert huge_q["parameters"][0]["display_max"] == "100 %"


def test_stringified_numeric_parameter_indices_respect_exact_name_first(bridge):
    mix = Parameter(0.0, 1.0, lambda v: f"{v * 100:.0f} %")
    mix.name = "Mix"
    literal_one = Parameter(0.0, 1.0, lambda v: f"{v * 100:.0f} %")
    literal_one.name = "1"
    gain_p = Parameter(-1.0, 1.0, lambda v: f"{v * 12:.1f} dB")
    gain_p.name = "Gain"
    device = SimpleNamespace(name="TestFX", parameters=[literal_one, mix, gain_p])
    bridge._song.tracks = [SimpleNamespace(name="Track", devices=[device])]

    # Exact name "1" (at index 0) beats numeric index 1 ("Mix"), while "2" resolves index 2 ("Gain")
    batch_res = bridge.dispatch(
        {
            "type": "batch",
            "params": {
                "commands": [
                    {
                        "type": "set_device_parameter",
                        "params": {
                            "track_index": 0,
                            "device_index": 0,
                            "parameter": "1",
                            "value": "40 %",
                        },
                    },
                    {
                        "type": "set_device_parameter",
                        "params": {
                            "track_index": 0,
                            "device_index": 0,
                            "parameter": "2",
                            "value": "-6 dB",
                        },
                    },
                ]
            },
        }
    )
    assert batch_res["status"] == "success", batch_res
    assert literal_one.value == pytest.approx(0.4, abs=0.01)
    assert gain_p.value == pytest.approx(-0.5, abs=0.01)

    # Out-of-range stringified index fails cleanly before writing
    oob = bridge.dispatch(
        {
            "type": "set_device_parameter",
            "params": {"track_index": 0, "device_index": 0, "parameter": "99", "value": 0.5},
        }
    )
    assert oob["status"] == "error"
    assert "out of range" in oob["message"]
    assert oob["details"]["may_have_applied"] is False


def test_static_str_for_value_plugin_and_exact_endpoints(bridge, bridge_module):
    # Static str_for_value plugin ignores probe arg and always returns current display.
    dev_on = enum(["Off", "On"])
    dev_on.name = "Device On"
    static_mix = Parameter(0.0, 1.0, lambda _v: "50.0%")
    static_mix.name = "Mix"
    static_mix.value = 0.5
    static_fx = SimpleNamespace(
        name="DelayFX", class_name="PluginDevice", parameters=[dev_on, static_mix]
    )
    bridge._song.tracks = [SimpleNamespace(name="FX", devices=[static_fx])]

    listed = bridge.dispatch(
        {"type": "get_device_parameters", "params": {"track_index": 0, "device_index": 0}}
    )["result"]
    assert "display_min" not in listed["parameters"][1]
    assert "display_max" not in listed["parameters"][1]
    assert "constant str_for_value" in listed["hint"]

    err = bridge.dispatch(
        {
            "type": "set_device_parameter",
            "params": {"track_index": 0, "device_index": 0, "parameter": "Mix", "value": "25 %"},
        }
    )
    assert err["status"] == "error"
    assert "returns constant" in err["message"]
    assert err["details"]["may_have_applied"] is False

    # Exact endpoints hit 1.0 / 0.0 without drift, and already-exact values stay untouched.
    pct = Parameter(0.0, 1.0, lambda v: f"{round(v * 100):.0f} %")
    pct.value = 0.5
    assert bridge_module._parameter_value(pct, "100 %")[0] == 1.0
    assert bridge_module._parameter_value(pct, "0 %")[0] == 0.0
    pct.value = 0.75
    assert bridge_module._parameter_value(pct, "75 %")[0] == 0.75
    # Interior plateau centers at midpoint rather than biased low edge.
    pct.value = 0.0
    resolved, _ = bridge_module._parameter_value(pct, "50 %")
    assert resolved == pytest.approx(0.5, abs=0.002)
