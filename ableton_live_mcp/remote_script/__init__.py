"""AbletonMCP Remote Script: the Live-side half of the server.

This module runs inside Ableton Live (imported by Live's Remote Script host, not
by the MCP server). `ableton-live-mcp install` copies this file into the User
Library as Remote Scripts/AbletonMCP/__init__.py. It opens a loopback socket on
port 9877 and dispatches JSON commands to the Live API on the main thread.
"""

import codecs
import json
import math
import os
import queue
import re
import socket
import threading
import time
import traceback
import uuid
import weakref
from collections import OrderedDict, deque
from contextlib import nullcontext

try:
    from difflib import get_close_matches as _close_matches
except ImportError:
    _close_matches = None

try:
    from hashlib import sha256 as _sha256
except ImportError:
    _sha256 = None


from _Framework.ControlSurface import ControlSurface

# Socket the script listens on. Bind loopback only by default - this port drives
# Live with no auth, so it must not be exposed to the network. If 9877 is taken,
# set ABLETON_MCP_PORT (and the client's ABLETON_PORT to match). ABLETON_MCP_HOST
# overrides the bind address for advanced setups (e.g. containers) at your own risk.
DEFAULT_PORT = int(os.environ.get("ABLETON_MCP_PORT", "9877"))
HOST = os.environ.get("ABLETON_MCP_HOST", "127.0.0.1")
MAX_REQUEST_BYTES = 10 * 1024 * 1024  # backstop against a poisoned request buffer
BRIDGE_VERSION = "2.0.1"
BRIDGE_PROTOCOL = 2


def _loaded_script_hash():
    try:
        path = __file__
        if path.endswith((".pyc", ".pyo")):
            path = (os.path.join(os.path.dirname(os.path.dirname(path)), "__init__.py")
                    if os.path.basename(os.path.dirname(path)) == "__pycache__" else path[:-1])
        with open(path, "rb") as source:
            return _sha256(source.read().replace(b"\r\n", b"\n")).hexdigest() if _sha256 else None
    except Exception:
        return None


# Captured once when Live imports this module, not from a later disk install.
LOADED_SCRIPT_SHA256 = _loaded_script_hash()


class CommandFailure(Exception):
    """An application failure with a machine-readable account of completed work."""
    def __init__(self, message, details):
        Exception.__init__(self, message)
        self.details = details


def _preflight_error(message):
    return CommandFailure(message, {"may_have_applied": False})


class _Deferred:
    """A continuation started on Live's main thread; never wait on that thread."""
    def __init__(self, start):
        self.start = start


class _BatchProbe:
    """Evaluate dispatch argument binding without touching any Live objects."""
    def _req(self, params, key):
        if key not in params:
            raise ValueError("Missing required parameter: " + key)
        return params[key]

    def __getattr__(self, name):
        if not name.startswith("_") and name not in ("get_browser_tree", "get_browser_items_at_path"):
            raise AttributeError(name)
        return lambda *args, **kwargs: None


class _ProbeParams(dict):
    def __init__(self, values):
        dict.__init__(self, values)
        self.consumed = set()

    def get(self, key, default=None):
        self.consumed.add(key)
        return dict.get(self, key, default)

    def __getitem__(self, key):
        self.consumed.add(key)
        return dict.__getitem__(self, key)


def _request_fingerprint(command_type, params):
    encoded = json.dumps([command_type, params], sort_keys=True).encode("utf-8")
    if _sha256 is not None:
        try:
            return _sha256(encoded).digest()
        except (ValueError, RuntimeError):
            pass
    # Some embedded runtimes omit crypto modules. Small requests can still be
    # compared exactly; large opaque requests must never be replayed blindly.
    return encoded if len(encoded) <= 32768 else None


def _fits_receipt(value, byte_limit=65536, node_limit=1024):
    """Conservative JSON-size bound, with strictly bounded main-thread work.

    Actual JSON serialization happens once, on the socket thread. Twelve bytes
    per character bounds ensure_ascii's worst case (surrogate-pair escaping).
    """
    remaining = [byte_limit, node_limit]
    def visit(item, depth):
        remaining[1] -= 1
        if remaining[1] < 0 or depth > 24:
            return False
        if isinstance(item, str):
            cost = 12 * len(item) + 2
        elif item is None or isinstance(item, (bool, float)):
            cost = 32
        elif isinstance(item, int):
            cost = max(32, item.bit_length() + 2)
        elif isinstance(item, (dict, list, tuple)):
            if len(item) > remaining[1]:
                return False
            remaining[0] -= 2 + len(item) * (4 if isinstance(item, dict) else 2)
            if isinstance(item, dict):
                for key, val in item.items():
                    if not visit(key, depth + 1) or not visit(val, depth + 1):
                        return False
            else:
                for val in item:
                    if not visit(val, depth + 1):
                        return False
            return remaining[0] >= 0
        else:
            return False
        remaining[0] -= cost
        return remaining[0] >= 0
    return visit(value, 0)


_INFINITY_UNITS = ("db", "dbfs", "dbu", ":1")
_PAN_CENTER_LABELS = ("c", "center", "centre")
_PLUGIN_FORMAT_RANK = {"vst3": 0, "vst2": 1, "au": 2}
_DEVICE_PLUGIN_FORMAT = {
    "AuPluginDevice": "au",
    "Vst3PluginDevice": "vst3",
    "VstPluginDevice": "vst2",
    "PluginDevice": "vst",
}
_URI_PLUGIN_FORMATS = (
    ("vst3", ("#vst3:", "#vst%203:", "#vst%203/", "vst3/"), ("vst3:",)),
    ("vst2", ("#vst2:", "#vst:", "#vst%202:", "#vst%20plug"), ("vst2:", "vst:")),
    ("au", ("#auv2:", "#auv3:", "#au:", "#audiounits:", "#audio%20units:"), ("au:",)),
)
_PLAIN_NUM_RE = re.compile(r"\s*[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?\s*")
_PAN_ZERO_RE = re.compile(r"[+-]?(?:0+(?:\.0*)?|\.0+)\s*%?")


def _plugin_format_from_uri(uri):
    """Infer third-party plugin format from a Live browser URI, or None."""
    if not isinstance(uri, str) or not uri:
        return None
    low = uri.lower()
    for fmt, substrings, prefixes in _URI_PLUGIN_FORMATS:
        if any(s in low for s in substrings) or low.startswith(prefixes):
            return fmt
    return None


def _plugin_folder_rank(item):
    fmt = _plugin_format_from_uri(getattr(item, "uri", None))
    if fmt is None:
        name = str(getattr(item, "name", "") or "").strip().lower()
        if "vst3" in name or "vst 3" in name:
            fmt = "vst3"
        elif name.startswith("vst"):
            fmt = "vst2"
        elif name.startswith(("au", "audio unit")):
            fmt = "au"
    return _PLUGIN_FORMAT_RANK.get(fmt, 3)


def _plugin_format_from_device(device):
    """Infer plugin format label from a Live Device's class_name, or None."""
    return _DEVICE_PLUGIN_FORMAT.get(getattr(device, "class_name", None))


def _display_number(text, pan_unit=None):
    # Live and third-party plug-ins use Unicode minus, infinity, and multiply signs.
    norm = str(text).strip().replace("\u2212", "-").replace("\u00d7", "x")
    if pan_unit is not None and (
        norm.casefold() in _PAN_CENTER_LABELS or _PAN_ZERO_RE.fullmatch(norm)
    ):
        return 0.0, pan_unit
    pan_match = re.fullmatch(r"([+-]?)\s*(\d+(?:\.\d*)?|\.\d+)\s*(%?)\s*([LR])", norm, re.I)
    if pan_match:
        sign, value, pct, side = (
            pan_match.group(1),
            float(pan_match.group(2)),
            pan_match.group(3),
            pan_match.group(4).upper(),
        )
        if (sign == "+" and side == "L") or (sign == "-" and side == "R"):
            raise ValueError("Use a native number, exact enum label, or display text with units")
        if not math.isfinite(value):
            raise ValueError("Display value must be finite")
        return (-value if side == "L" else value), ("pan%" if pct else "pan")
    match = re.fullmatch(
        r"([+-]?(?:\d+(?:\.\d*)?|\.\d+|\u221e|(?:inf|oo)(?=\s|:)))\s*([a-zA-Z%°µμ:][a-zA-Z0-9%°µμ/:\s.-]*?)",
        norm,
        re.I,
    )
    if not match:
        raise ValueError("Use a native number, exact enum label, or display text with units")
    token, raw_unit = match.group(1), match.group(2)
    unit = re.sub(r"\s*([:/])\s*", r"\1", re.sub(r"\s+", " ", raw_unit).lower())
    low_token = token.lower().replace("\u221e", "inf")
    explicit_infinity = low_token.lstrip("+-") in ("inf", "oo")
    value = float(low_token.replace("oo", "inf")) if explicit_infinity else float(token)
    if unit == "khz":
        value, unit = value * 1000.0, "hz"
    elif unit == "s":
        value, unit = value * 1000.0, "ms"
    elif unit in ("us", "\u00b5s", "\u03bcs"):
        value, unit = value / 1000.0, "ms"
    if not math.isfinite(value) and not (explicit_infinity and unit in _INFINITY_UNITS):
        raise ValueError("Display value must be finite, except explicit +/-inf dB or ratio endpoints")
    return value, unit


def _resolve_continuous_label(param, low, high, requested):
    """Check unique endpoint/midpoint label matches or pan center on a continuous param."""
    needle = requested.strip().casefold()
    probes = (low, low / 2.0 + high / 2.0, high) if high > low else (low,)
    matched = []
    end_units = []
    text_ends = 0
    for idx, pos in enumerate(probes):
        try:
            text = str(param.str_for_value(pos)).strip()
        except Exception:
            continue
        if text.casefold() == needle:
            matched.append(pos)
        if idx in (0, len(probes) - 1) and text:
            try:
                end_units.append(_display_number(text)[1])
            except (ValueError, TypeError):
                if not _PLAIN_NUM_RE.fullmatch(text.replace("\u2212", "-")):
                    text_ends += 1
    if len(matched) == 1:
        return matched[0], None
    if len(matched) > 1:
        raise ValueError("Display label is missing or ambiguous; use a native value")
    # Bipolar pan center ('C' / 'Center') on asymmetric pan ranges where midpoint != C.
    if (
        needle in _PAN_CENTER_LABELS
        and len(end_units) == 2
        and end_units[0] == end_units[1]
        and end_units[0] in ("pan", "pan%")
    ):
        return None, end_units[0]
    if text_ends and not end_units:
        raise ValueError(
            "Plugin reports this parameter as continuous, so intermediate labels cannot "
            "be enumerated; send a native number in [min, max] and check returned display"
        )
    return None, None


def _parameter_value(param, requested):
    """Resolve display text without speculative writes; reject ambiguous mappings."""
    low, high = float(param.min), float(param.max)
    if not math.isfinite(low) or not math.isfinite(high) or low > high:
        raise ValueError("Invalid parameter range")
    numeric = False
    native_text = None
    if isinstance(requested, str):
        native_text = requested.replace("\u2212", "-")
        numeric = _PLAIN_NUM_RE.fullmatch(native_text) is not None
        if param.is_quantized:
            if high - low > 512:
                # Numeric strings could also be labels; require a real number
                # rather than silently choosing an uninspected interpretation.
                raise ValueError("Enum range too large; use a native numeric value")
            matches = [v for v in range(math.ceil(low), math.floor(high) + 1)
                       if param.str_for_value(v).strip().casefold() == requested.strip().casefold()]
            if len(matches) > 1:
                raise ValueError("Display label is missing or ambiguous; use a native value")
            if matches:
                warning = None
                if numeric and float(native_text) != matches[0]:
                    warning = ("matched the label " + repr(requested.strip()) + " (native "
                               + str(matches[0]) + "); send a native index to choose by position")
                return matches[0], warning
            if not numeric:
                raise ValueError("Display label is missing or ambiguous; use a native value")
        if numeric:
            requested = float(native_text)
    if not isinstance(requested, str):
        raw = float(requested)
        if not math.isfinite(raw):
            raise ValueError("Parameter value must be finite")
        clamped = max(low, min(high, raw))
        if param.is_quantized:
            clamped = max(low, min(high, math.floor(clamped + 0.5)))
        return clamped, "clamped or quantized to native range" if clamped != raw else None
    try:
        target, unit = _display_number(requested)
    except ValueError as parse_exc:
        exact, pan_unit = _resolve_continuous_label(param, low, high, requested)
        if exact is not None:
            return exact, None
        if pan_unit is not None:
            target, unit = 0.0, pan_unit
        else:
            raise parse_exc
    pan_unit = unit if unit in ("pan", "pan%") else None

    def try_displayed(raw):
        try:
            return _display_number(param.str_for_value(raw), pan_unit=pan_unit)
        except (ValueError, TypeError):
            return None

    probe_raws = [low * (1 - i / 8.0) + high * (i / 8.0) for i in range(9)]
    probe_vals = [try_displayed(r) for r in probe_raws]
    valid_indices = [i for i, item in enumerate(probe_vals) if item is not None]
    if not valid_indices:
        raise ValueError("This parameter's display has no supported unit; use a native numeric value. No change made")
    for idx in valid_indices:
        if probe_vals[idx][1] != unit:
            raise ValueError("Requested unit does not match this parameter")
    first_idx, last_idx = valid_indices[0], valid_indices[-1]
    if valid_indices != list(range(first_idx, last_idx + 1)) or len(valid_indices) < 2:
        raise ValueError("Display mapping is not monotonic; use a native numeric value")
    samples = [probe_vals[i][0] for i in valid_indices]
    sample_raws = [probe_raws[i] for i in valid_indices]

    # If an outer boundary is a non-numeric sentinel (e.g. 'Off' at 0.0 or 'Hold' at 1.0),
    # narrow inward up to 8 probes so values close to the numeric edge remain reachable.
    def _narrow_edge(bad_pos, good_pos, good_val):
        for _ in range(8):
            mid = bad_pos / 2.0 + good_pos / 2.0
            parsed = try_displayed(mid)
            if parsed is not None and parsed[1] == unit:
                good_pos, good_val = mid, parsed[0]
            else:
                bad_pos = mid
        return good_pos, good_val

    if first_idx > 0:
        sample_raws[0], samples[0] = _narrow_edge(probe_raws[first_idx - 1], sample_raws[0], samples[0])
    if last_idx < 8:
        sample_raws[-1], samples[-1] = _narrow_edge(probe_raws[last_idx + 1], sample_raws[-1], samples[-1])

    ascending = samples[-1] > samples[0]
    if len(set(samples)) == 1:
        raise ValueError(
            f"Display mapping is not monotonic (plugin returns constant "
            f"{param.str_for_value(sample_raws[0])!r} across probe points); "
            f"use a native numeric value in [{low}..{high}]"
        )
    if samples[-1] == samples[0] or any(
        (b < a if ascending else b > a) for a, b in zip(samples, samples[1:])
    ):
        raise ValueError("Display mapping is not monotonic; use a native numeric value")
    if math.isinf(target):
        if target == samples[0]:
            return sample_raws[0], None
        if target == samples[-1]:
            return sample_raws[-1], None
        raise ValueError("Neither end of this parameter's range displays that value")
    if not min(samples) <= target <= max(samples):
        raise ValueError("Display value is outside the parameter range; no change made")
    approx_warn = "display conversion is approximate; check returned display"
    if first_idx == 0 and target == samples[0]:
        return sample_raws[0], approx_warn
    if last_idx == 8 and target == samples[-1]:
        return sample_raws[-1], approx_warn
    exact_hits = [raw for val, raw in zip(samples, sample_raws) if val == target]
    if exact_hits:
        return (exact_hits[0] + exact_hits[-1]) / 2.0, approx_warn
    extra_probe = 0
    try:
        cur_raw = float(param.value)
    except (TypeError, ValueError, AttributeError):
        cur_raw = None
    if cur_raw is not None and sample_raws[0] <= cur_raw <= sample_raws[-1] and cur_raw not in sample_raws:
        extra_probe = 1
        cur_parsed = try_displayed(cur_raw)
        if cur_parsed is not None and cur_parsed == (target, unit):
            return cur_raw, approx_warn
    candidates = [
        (abs(val - target), raw)
        for val, raw in zip(samples, sample_raws)
        if math.isfinite(val)
    ]
    lo, hi = sample_raws[0], sample_raws[-1]
    lower_display, upper_display = samples[0], samples[-1]
    for _ in range(32 - extra_probe):
        raw = lo / 2.0 + hi / 2.0
        parsed = try_displayed(raw)
        if parsed is None:
            raise ValueError("Display mapping is not monotonic; use a native numeric value")
        display, found_unit = parsed
        if found_unit != unit:
            raise ValueError("Display unit changes across the range; use a native value")
        if not min(lower_display, upper_display) <= display <= max(lower_display, upper_display):
            raise ValueError("Display mapping is not monotonic; use a native numeric value")
        if math.isfinite(display):
            candidates.append((abs(display - target), raw))
        if (display < target) == ascending:
            lo, lower_display = raw, display
        else:
            hi, upper_display = raw, display
    zeros = [r for err, r in candidates if err == 0.0]
    if zeros:
        error, raw = 0.0, (min(zeros) + max(zeros)) / 2.0
    else:
        error, raw = min(candidates) if candidates else (math.inf, lo)
    if error > max(abs(target) * 0.005, 0.01):
        raise ValueError("Cannot resolve requested display value reliably; use a native value")
    return raw, approx_warn

AUTOMATION_RAMP_STEP = 0.0625
MAX_AUTOMATION_STEPS = 4096
MAX_AUTOMATION_SAMPLES = 1024


def _automation_number(value, label):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(label + " must be a finite number")
    return float(value)


def _automation_steps(points, mode="points", step_length=AUTOMATION_RAMP_STEP,
                      hold_until=None, value_range=None):
    """Validate before editing. v2 points hold to the next point or clip end."""
    if mode not in ("points", "ramp"):
        raise ValueError("mode must be points or ramp")
    if not isinstance(points, list) or not 1 <= len(points) <= MAX_AUTOMATION_STEPS:
        raise ValueError("points must contain 1 to 4096 objects")
    spacing = _automation_number(step_length, "step_length")
    if not 0 < spacing <= 4:
        raise ValueError("step_length must be greater than 0 and at most 4 beats")
    end = None if hold_until is None else _automation_number(hold_until, "clip end")
    if end is not None and end <= 0:
        raise ValueError("clip end must be positive")
    if value_range is not None:
        low = _automation_number(value_range[0], "parameter minimum")
        high = _automation_number(value_range[1], "parameter maximum")
        if low > high:
            raise ValueError("Invalid parameter range")
        value_range = (low, high)
    parsed = []
    for i, point in enumerate(points):
        if not isinstance(point, dict) or set(point) - {"time", "value", "duration"}:
            raise ValueError("Each point must contain time, value and optional duration")
        t = _automation_number(point.get("time"), "point time")
        value = _automation_number(point.get("value"), "point value")
        duration = point.get("duration")
        if "duration" in point:
            duration = _automation_number(duration, "duration")
            if duration <= 0:
                raise ValueError("duration must be positive")
        if t < 0 or end is not None and t > end:
            raise ValueError("point time must be within the clip")
        if value_range is not None and not value_range[0] <= value <= value_range[1]:
            raise ValueError("Automation value is outside the parameter range")
        if parsed and (t < parsed[-1][0] or mode == "points" and t == parsed[-1][0]):
            raise ValueError("points must be in time order; points mode needs unique times")
        parsed.append((t, value, duration))
    if mode == "ramp" and len(parsed) < 2:
        raise ValueError("ramp mode needs at least two points")
    for i, (t, _, duration) in enumerate(parsed):
        bound = parsed[i + 1][0] if i + 1 < len(parsed) else end
        if duration is not None:
            if mode == "ramp" and i + 1 < len(parsed):
                raise ValueError("Only the last ramp point may have a duration")
            if not math.isfinite(t + duration) or t + duration <= t or bound is not None and t + duration > bound:
                raise ValueError("duration overlaps the next point or extends beyond the clip")
    if mode == "points":
        steps = []
        for i, (t, value, duration) in enumerate(parsed):
            bound = parsed[i + 1][0] if i + 1 < len(parsed) else end
            if duration is None:
                duration = max(0.0, bound - t) if bound is not None else 0.0
            if duration > 0:
                steps.append((t, duration, value))
        return steps
    segments = []
    total = 0
    for (t0, v0, _), (t1, v1, _) in zip(parsed, parsed[1:]):
        span = t1 - t0
        if span <= 0:
            continue
        ratio = span / spacing
        if not math.isfinite(ratio) or ratio > MAX_AUTOMATION_STEPS:
            raise ValueError("Ramp exceeds 4096 steps; use a larger step_length")
        count = max(1, int(math.ceil(ratio - 1e-9)))
        segments.append([t0, v0, t1, v1, count])
        total += count
    if segments:
        total += max(0, 2 - segments[-1][4])
        segments[-1][4] = max(2, segments[-1][4])
    last_time, last_value, last_duration = parsed[-1]
    if last_duration is None:
        last_duration = max(0.0, end - last_time) if end is not None else 0.0
    if end is not None and last_duration == 0 and len(parsed) > 1 and parsed[-2][0] == last_time:
        raise ValueError("A jump at clip end cannot have a positive hold; move it inside the clip")
    total += int(last_duration > 0)
    if total > MAX_AUTOMATION_STEPS:
        raise ValueError("Ramp exceeds 4096 steps; use a larger step_length")
    steps = []
    for i, (t0, v0, t1, v1, count) in enumerate(segments):
        divisor = count - 1 if i == len(segments) - 1 else count
        for k in range(count):
            t = t0 + (t1 - t0) * k / count
            stop = t1 if k + 1 == count else t0 + (t1 - t0) * (k + 1) / count
            fraction = k / divisor
            value = v1 if k == divisor else v0 * (1 - fraction) + v1 * fraction
            if stop <= t or not math.isfinite(value):
                raise ValueError("Ramp resolution cannot be represented at these times/values")
            steps.append((t, stop - t, value))
    if last_duration > 0:
        steps.append((last_time, last_duration, last_value))
    return steps


def _automation_sample_times(times=None, start=None, end=None, step=None, clip_end=None):
    """Bound allocations and validate all requested times before reading Live."""
    if times is not None:
        if any(v is not None for v in (start, end, step)):
            raise ValueError("Use explicit times or a start/end/step grid, not both")
        if not isinstance(times, list) or not 1 <= len(times) <= MAX_AUTOMATION_SAMPLES:
            raise ValueError("times must contain 1 to 1024 samples")
        samples = [_automation_number(t, "sample time") for t in times]
    else:
        first = 0.0 if start is None else _automation_number(start, "start")
        last = clip_end if end is None else _automation_number(end, "end")
        spacing = 1.0 if step is None else _automation_number(step, "step")
        if spacing <= 0 or first < 0 or last is not None and last < first:
            raise ValueError("Need step > 0 and end >= start >= 0")
        if clip_end is not None and (first > clip_end or last is not None and last > clip_end):
            raise ValueError("sample grid must be within the clip")
        if last is None:
            return []  # static batch preflight; the clip supplies its end at execution
        ratio = (last - first) / spacing
        if not math.isfinite(ratio) or ratio >= MAX_AUTOMATION_SAMPLES:
            raise ValueError("At most 1024 samples; use a larger step or shorter range")
        count = int(math.floor(ratio + 1e-9)) + 1
        if count > MAX_AUTOMATION_SAMPLES:
            raise ValueError("At most 1024 samples")
        samples = [first + i * spacing for i in range(count)]
        # Snap only an aligned final grid sample, never preceding samples or
        # explicit user times. This avoids 0.1*3 exceeding an end of 0.3.
        if abs(ratio - (count - 1)) <= 1e-9:
            samples[-1] = last
    if any(not math.isfinite(t) or t < 0 or clip_end is not None and t > clip_end for t in samples):
        raise ValueError("sample times must be within the clip")
    return samples


def create_instance(c_instance):
    """Create and return the AbletonMCP script instance"""
    return AbletonMCP(c_instance)

class AbletonMCP(ControlSurface):
    """AbletonMCP Remote Script for Ableton Live"""

    def __init__(self, c_instance):
        """Initialize the control surface"""
        ControlSurface.__init__(self, c_instance)
        self.log_message("AbletonMCP Remote Script initializing...")

        # Socket server for communication
        self.server = None
        self.client_threads = []
        self.client_sockets = []
        self._client_sockets_lock = threading.Lock()
        self.server_thread = None
        self.running = False
        # __init__ runs on Live's main thread; used to detect direct dispatch.
        self._main_thread = threading.current_thread()
        self._main_queue = deque()
        self._main_queue_lock = threading.Lock()
        self._dispatch_timer = None
        self._disconnected = False
        self._browser_index = {}
        self._receipts = OrderedDict()
        self._receipt_lock = threading.Lock()

        # Cache the song reference for easier access
        self._song = self.song()

        # Start a fast main-thread dispatch timer (Live.Base.Timer) so commands
        # don't wait on ControlSurface.update_display's 100 ms heartbeat.
        self._start_dispatch_timer()

        # Start the socket server
        self.start_server()

        self.log_message("AbletonMCP initialized")

        # Show a message in Ableton (only if the server actually started -
        # start_server shows its own error otherwise).
        if self.running:
            self.show_message("AbletonMCP: Listening for commands on port " + str(DEFAULT_PORT))

    def _start_dispatch_timer(self):
        """Drain socket-queued callbacks via Live.Base.Timer on Live's main thread.

        Avoids _Framework.ControlSurface.update_display's 100 ms heartbeat and
        schedule_message(0)'s off-by-one 400 ms stall. Falls back cleanly to
        schedule_message(1, ...) when Live.Base.Timer is unavailable.
        """
        try:
            import Live
            self_ref = weakref.ref(self)

            def on_tick():
                inst = self_ref()
                if inst is not None:
                    inst._drain_main_queue()

            timer = Live.Base.Timer(callback=on_tick, interval=1, repeat=True)
            timer.start()
            self._dispatch_timer = timer
        except Exception as e:
            self.log_message("Live.Base.Timer unavailable; using schedule_message fallback: " + str(e))
            self._dispatch_timer = None

    def _drain_main_queue(self):
        """Run callbacks queued before this tick; re-queued work runs next tick."""
        q = getattr(self, "_main_queue", None)
        if not q:
            return
        with getattr(self, "_main_queue_lock", None) or nullcontext():
            if not q or getattr(self, "_disconnected", False):
                return
            batch = list(q)
            q.clear()
        for entry in batch:
            callback = entry[0] if isinstance(entry, tuple) else entry
            try:
                callback()
            except Exception:
                self.log_message(traceback.format_exc())

    def _schedule_main(self, callback, on_disconnect=None):
        """Schedule a callback on Live's main thread (Live.Base.Timer or next display tick)."""
        lock = getattr(self, "_main_queue_lock", None)
        rejected = False
        use_fallback = False
        pending = None
        with lock or nullcontext():
            if getattr(self, "_disconnected", False):
                rejected = True
            elif getattr(self, "_dispatch_timer", None) is not None:
                self._main_queue.append((callback, on_disconnect))
            else:
                use_fallback = True
                if on_disconnect is not None:
                    pending = self.__dict__.setdefault("_fallback_disconnects", set())
                    pending.add(on_disconnect)
        if rejected:
            if on_disconnect is not None:
                on_disconnect()
            return
        if use_fallback:
            def run_fallback():
                with lock or nullcontext():
                    if pending is not None:
                        pending.discard(on_disconnect)
                    if getattr(self, "_disconnected", False):
                        return
                callback()
            # Always pass delay >= 1: ControlSurface.schedule_message(0) from a
            # background thread decrements to -1 (truthy!) and burns ~400 ms.
            try:
                self.schedule_message(1, run_fallback)
            except Exception:
                with lock or nullcontext():
                    if pending is not None:
                        pending.discard(on_disconnect)
                    if getattr(self, "_disconnected", False):
                        return
                raise

    def disconnect(self):
        """Called when Ableton closes or the control surface is removed"""
        self.log_message("AbletonMCP disconnecting...")
        self.running = False

        dropped = []
        with getattr(self, "_main_queue_lock", None) or nullcontext():
            self._disconnected = True
            timer = getattr(self, "_dispatch_timer", None)
            self._dispatch_timer = None
            q = getattr(self, "_main_queue", None)
            if q is not None:
                dropped.extend(e[1] for e in q if isinstance(e, tuple) and e[1] is not None)
                q.clear()
            pending_fb = getattr(self, "_fallback_disconnects", None)
            if pending_fb:
                dropped.extend(pending_fb)
                pending_fb.clear()
        if timer is not None:
            try:
                timer.stop()
            except Exception:
                pass
        for on_disconnect in dropped:
            try:
                on_disconnect()
            except Exception:
                pass

        # Stop the server
        if self.server:
            try:
                self.server.close()
            except:
                pass

        # Close client sockets so threads blocked in recv() wake up and exit;
        # otherwise a reloaded script leaves the old thread serving a stale song.
        with getattr(self, "_client_sockets_lock", None) or nullcontext():
            sockets, self.client_sockets = self.client_sockets[:], []
        for client_sock in sockets:
            try:
                client_sock.close()
            except Exception:
                pass

        # Wait for the server thread to exit
        if self.server_thread and self.server_thread.is_alive():
            self.server_thread.join(1.0)

        # Clean up any client threads
        for client_thread in self.client_threads[:]:
            if client_thread.is_alive():
                # We don't join them as they might be stuck
                self.log_message("Client thread still alive during disconnect")

        ControlSurface.disconnect(self)
        self.log_message("AbletonMCP disconnected")

    def start_server(self):
        """Start the socket server in a separate thread"""
        try:
            self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if os.name != "nt":
                self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.server.bind((HOST, DEFAULT_PORT))
            self.server.listen(5)  # Allow up to 5 pending connections

            self.running = True
            self.server_thread = threading.Thread(target=self._server_thread)
            self.server_thread.daemon = True
            self.server_thread.start()

            self.log_message("Server started on port " + str(DEFAULT_PORT))
        except Exception as e:
            self.log_message("Error starting server: " + str(e))
            self.show_message("AbletonMCP: Error starting server - " + str(e))

    def _server_thread(self):
        """Server thread implementation - handles client connections"""
        try:
            self.log_message("Server thread started")
            # Set a timeout to allow regular checking of running flag
            self.server.settimeout(1.0)

            while self.running:
                try:
                    # Accept connections with timeout
                    client, address = self.server.accept()
                    try:
                        client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    except Exception:
                        pass
                    with getattr(self, "_client_sockets_lock", None) or nullcontext():
                        if not self.running:
                            try:
                                client.close()
                            except Exception:
                                pass
                            break
                        self.client_sockets.append(client)
                    self.log_message("Connection accepted from " + str(address))
                    self.show_message("AbletonMCP: Client connected")

                    # Handle client in a separate thread
                    client_thread = threading.Thread(
                        target=self._handle_client,
                        args=(client,)
                    )
                    client_thread.daemon = True
                    client_thread.start()

                    # Keep track of client threads
                    self.client_threads.append(client_thread)

                    # Clean up finished client threads
                    self.client_threads = [t for t in self.client_threads if t.is_alive()]

                except socket.timeout:  # noqa: UP041 - Live 11 embeds Python 3.7, where socket.timeout is not yet a TimeoutError alias
                    # No connection yet, just continue
                    continue
                except Exception as e:
                    if self.running:  # Only log if still running
                        self.log_message("Server accept error: " + str(e))
                    time.sleep(0.5)

            self.log_message("Server thread stopped")
        except Exception as e:
            self.log_message("Server thread error: " + str(e))

    def _send_response(self, client, response):
        """Serialize and send one response, surviving unserializable results."""
        try:
            payload = json.dumps(response, allow_nan=False)
        except (TypeError, ValueError) as e:
            self.log_message("Unserializable handler result: " + str(e))
            payload = json.dumps({"status": "error",
                                  "message": "Handler returned an unserializable result: " + str(e)})
        client.sendall(payload.encode("utf-8"))

    def _handle_client(self, client):
        """Handle communication with a connected client"""
        self.log_message("Client handler started")
        client.settimeout(None)  # No timeout for client socket
        decoder = json.JSONDecoder()
        # An 8192-byte read can split a multibyte UTF-8 character; the
        # incremental decoder holds the partial bytes until the rest arrives,
        # at linear cost (no whole-buffer re-decode per chunk).
        utf8 = codecs.getincrementaldecoder("utf-8")()
        buffer = ""

        try:
            while self.running:
                try:
                    # Receive data
                    data = client.recv(8192)

                    if not data:
                        # Client disconnected
                        self.log_message("Client disconnected")
                        break

                    try:
                        buffer += utf8.decode(data)
                    except UnicodeDecodeError:
                        self._send_response(client, {"status": "error",
                                                     "message": "Request is not valid UTF-8; connection closed"})
                        return
                    if len(buffer) > MAX_REQUEST_BYTES:
                        self._send_response(client, {"status": "error",
                                                     "message": "Request too large; connection closed"})
                        return

                    # Parse as many complete JSON objects as the buffer holds,
                    # keeping any trailing partial text. raw_decode tolerates
                    # coalesced messages and needs no delimiter, so it stays
                    # compatible with single-object clients.
                    buffer = buffer.lstrip()
                    while buffer:
                        try:
                            command, end = decoder.raw_decode(buffer)
                        except ValueError:
                            # Incomplete object: wait for more bytes. A buffer
                            # that cannot even start a JSON object will never
                            # parse. Close the connection: dropping only this
                            # chunk could accept an HTTP body as a new command
                            # when its headers arrived in an earlier recv().
                            if not buffer.startswith(("{", "[")):
                                self._send_response(client, {"status": "error",
                                                             "message": "Invalid JSON request; connection closed"})
                                return
                            break
                        buffer = buffer[end:].lstrip()
                        if not isinstance(command, dict):
                            self._send_response(client, {"status": "error",
                                                         "message": "Request must be a JSON object; connection closed"})
                            return
                        self.log_message("Received command: " + str(command.get("type", "unknown")))
                        response = self._process_command(command)
                        self._send_response(client, response)

                except Exception as e:
                    self.log_message("Error handling client data: " + str(e))
                    self.log_message(traceback.format_exc())

                    # Send error response if possible
                    error_response = {
                        "status": "error",
                        "message": str(e)
                    }
                    try:
                        client.sendall(json.dumps(error_response).encode("utf-8"))
                    except:
                        # If we can't send the error, the connection is probably dead
                        break

                    # For serious errors, break the loop
                    if not isinstance(e, ValueError):
                        break
        except Exception as e:
            self.log_message("Error in client handler: " + str(e))
        finally:
            try:
                client.close()
            except:
                pass
            with getattr(self, "_client_sockets_lock", None) or nullcontext():
                if client in self.client_sockets:
                    self.client_sockets.remove(client)
            self.log_message("Client handler stopped")

    @staticmethod
    def _req(p, key):
        """Fetch a required command parameter; fail fast instead of defaulting."""
        if key not in p:
            raise Exception(f"Missing required parameter: {key}")
        return p[key]

    # ── Declarative command dispatch ─────────────────────────────────
    # ALL commands (mutating and read-only) are marshalled onto Live's main
    # thread by _process_command; the two dicts only document intent.
    _MUTATING_COMMANDS = {
        "create_midi_track": lambda s, p: s._create_midi_track(p.get("index", -1)),
        "create_audio_track": lambda s, p: s._create_audio_track(p.get("index", -1)),
        "create_return_track": lambda s, p: s._create_return_track(),
        "delete_track": lambda s, p: s._delete_track(s._req(p, "track_index")),
        "duplicate_track": lambda s, p: s._duplicate_track(s._req(p, "track_index")),
        "set_track_name": lambda s, p: s._set_track_name(s._req(p, "track_index"), s._req(p, "name"), p.get("track_type", "track")),
        "set_track_color": lambda s, p: s._set_track_color(s._req(p, "track_index"), p.get("color_index", 0), p.get("track_type", "track")),
        "set_track_volume": lambda s, p: s._set_track_volume(s._req(p, "track_index"), s._req(p, "volume"), p.get("track_type", "track")),
        "set_track_pan": lambda s, p: s._set_track_pan(s._req(p, "track_index"), s._req(p, "pan"), p.get("track_type", "track")),
        "set_track_mute": lambda s, p: s._set_track_mute(s._req(p, "track_index"), p.get("mute", False), p.get("track_type", "track")),
        "set_track_solo": lambda s, p: s._set_track_solo(s._req(p, "track_index"), p.get("solo", False), p.get("track_type", "track")),
        "set_master_volume": lambda s, p: s._set_master_volume(s._req(p, "volume")),
        "set_send": lambda s, p: s._set_send(s._req(p, "track_index"), s._req(p, "send_index"), s._req(p, "value")),
        "create_clip": lambda s, p: s._create_clip(s._req(p, "track_index"), s._req(p, "clip_index"), p.get("length", 4.0)),
        "write_midi_clip": lambda s, p: s._write_midi_clip(s._req(p, "track_index"), s._req(p, "clip_index"), p.get("length", 4.0), s._req(p, "notes")),
        "create_audio_clip": lambda s, p: s._create_audio_clip(s._req(p, "track_index"), s._req(p, "clip_index"), s._req(p, "path")),
        "delete_clip": lambda s, p: s._delete_clip(s._req(p, "track_index"), s._req(p, "clip_index")),
        "add_notes_to_clip": lambda s, p: s._add_notes_to_clip(s._req(p, "track_index"), s._req(p, "clip_index"), s._req(p, "notes")),
        "edit_notes": lambda s, p: s._edit_notes(s._req(p, "track_index"), s._req(p, "clip_index"), p.get("add", []), p.get("remove", [])),
        "set_clip_name": lambda s, p: s._set_clip_name(s._req(p, "track_index"), s._req(p, "clip_index"), s._req(p, "name")),
        "set_clip_color": lambda s, p: s._set_clip_color(s._req(p, "track_index"), s._req(p, "clip_index"), p.get("color_index", 0)),
        "set_clip_groove": lambda s, p: s._set_clip_groove(s._req(p, "track_index"), s._req(p, "clip_index"), p.get("groove_index")),
        "set_clip_loop": lambda s, p: s._set_clip_loop(s._req(p, "track_index"), s._req(p, "clip_index"), p),
        "set_clip_audio": lambda s, p: s._set_clip_audio(s._req(p, "track_index"), s._req(p, "clip_index"), p),
        "quantize_clip": lambda s, p: s._quantize_clip(s._req(p, "track_index"), s._req(p, "clip_index"), p.get("grid", "sixteenth"), p.get("amount", 1.0)),
        "fire_clip": lambda s, p: s._fire_clip(s._req(p, "track_index"), s._req(p, "clip_index")),
        "stop_clip": lambda s, p: s._stop_clip(s._req(p, "track_index"), s._req(p, "clip_index")),
        "fire_scene": lambda s, p: s._fire_scene(s._req(p, "scene_index")),
        "set_scene_name": lambda s, p: s._set_scene_name(s._req(p, "scene_index"), s._req(p, "name")),
        "create_scene": lambda s, p: s._create_scene(p.get("index", -1)),
        "set_tempo": lambda s, p: s._set_tempo(s._req(p, "tempo")),
        "set_time_signature": lambda s, p: s._set_time_signature(p.get("numerator", 4), p.get("denominator", 4)),
        "set_loop": lambda s, p: s._set_loop(p.get("start", 0.0), p.get("length", 16.0), p.get("enabled", True)),
        "start_playback": lambda s, p: s._start_playback(),
        "stop_playback": lambda s, p: s._stop_playback(),
        "undo": lambda s, p: s._undo(),
        "redo": lambda s, p: s._redo(),
        "create_locator": lambda s, p: s._create_locator(p.get("name"), p.get("time")),
        "load_browser_item": lambda s, p: s._load_browser_item(s._req(p, "track_index"), s._req(p, "item_uri"), **({"device_index": p["device_index"]} if p.get("device_index") is not None else {})),
        "load_device_to_return": lambda s, p: s._load_device_to_return(s._req(p, "return_index"), s._req(p, "item_uri"), p.get("device_index")),
        "load_device_to_master": lambda s, p: s._load_device_to_master(s._req(p, "item_uri"), p.get("device_index")),
        "set_device_parameter": lambda s, p: s._set_device_parameter(s._req(p, "track_index"), s._req(p, "device_index"), s._req(p, "parameter"), s._req(p, "value"), track_type=p.get("track_type", "track")),
        "set_return_device_parameter": lambda s, p: s._set_device_parameter(s._req(p, "return_index"), s._req(p, "device_index"), s._req(p, "parameter"), s._req(p, "value"), track_type="return"),
        "set_master_device_parameter": lambda s, p: s._set_device_parameter(0, s._req(p, "device_index"), s._req(p, "parameter"), s._req(p, "value"), track_type="master"),
        "set_device_enabled": lambda s, p: s._set_device_enabled(s._req(p, "track_index"), s._req(p, "device_index"), p.get("enabled", True), track_type=p.get("track_type", "track")),
        "write_automation": lambda s, p: s._write_automation(s._req(p, "track_index"), s._req(p, "clip_index"), p.get("device_index"), p.get("parameter"), s._req(p, "points"), p.get("mode", "points"), p.get("step_length", AUTOMATION_RAMP_STEP), send_index=p.get("send_index")),
        "clear_automation": lambda s, p: s._clear_automation(s._req(p, "track_index"), s._req(p, "clip_index"), p.get("device_index"), p.get("parameter"), send_index=p.get("send_index")),
        "switch_to_arrangement_view": lambda s, p: s._switch_to_arrangement_view(),
        "set_current_song_time": lambda s, p: s._set_current_song_time(p.get("time", 0.0)),
        "duplicate_session_clip_to_arrangement": lambda s, p: s._duplicate_session_clip_to_arrangement(s._req(p, "track_index"), s._req(p, "clip_index"), s._req(p, "destination_time")),
        "delete_arrangement_clip": lambda s, p: s._delete_arrangement_clip(s._req(p, "track_index"), s._req(p, "arrangement_clip_index")),
        "batch": lambda s, p: s._batch(p.get("commands", []), p.get("require_single_undo", False)),
        "set_track_arm": lambda s, p: s._set_track_arm(s._req(p, "track_index"), p.get("arm", True)),
        "capture_midi": lambda s, p: s._capture_midi(),
        "set_song_scale": lambda s, p: s._set_song_scale(p.get("root_note"), p.get("scale_name")),
        "set_metronome": lambda s, p: s._set_metronome(p.get("enabled", True)),
        "stop_all_clips": lambda s, p: s._stop_all_clips(),
        "back_to_arranger": lambda s, p: s._back_to_arranger(),
        "set_record_mode": lambda s, p: s._set_record_mode(p.get("enabled", False)),
        "set_session_record": lambda s, p: s._set_session_record(p.get("enabled", False)),
        "continue_playing": lambda s, p: s._continue_playing(),
        "set_clip_trigger_quantization": lambda s, p: s._set_clip_trigger_quantization(s._req(p, "value")),
        "delete_scene": lambda s, p: s._delete_scene(s._req(p, "scene_index")),
        "duplicate_scene": lambda s, p: s._duplicate_scene(s._req(p, "scene_index")),
        "delete_return_track": lambda s, p: s._delete_return_track(s._req(p, "return_index")),
        "capture_and_insert_scene": lambda s, p: s._capture_and_insert_scene(),
        "jump_to_locator": lambda s, p: s._jump_to_locator(s._req(p, "locator_index")),
        "re_enable_automation": lambda s, p: s._re_enable_automation(),
        "set_arrangement_overdub": lambda s, p: s._set_arrangement_overdub(p.get("enabled", False)),
        "set_session_automation_record": lambda s, p: s._set_session_automation_record(p.get("enabled", False)),
        "trigger_session_record": lambda s, p: s._trigger_session_record(p.get("record_length")),
        "duplicate_clip_to": lambda s, p: s._duplicate_clip_to(s._req(p, "src_track"), s._req(p, "src_scene"), s._req(p, "dst_track"), s._req(p, "dst_scene")),
        "set_track_routing": lambda s, p: s._set_track_routing(s._req(p, "track_index"), s._req(p, "field"), s._req(p, "display_name")),
        "set_track_monitoring": lambda s, p: s._set_track_monitoring(s._req(p, "track_index"), s._req(p, "state")),
        "clip_op": lambda s, p: s._clip_op(s._req(p, "track_index"), s._req(p, "clip_index"), s._req(p, "op"), p.get("params")),
        "set_clip_signature": lambda s, p: s._set_clip_signature(s._req(p, "track_index"), s._req(p, "clip_index"), s._req(p, "numerator"), s._req(p, "denominator")),
        "set_chain_device_parameter": lambda s, p: s._set_chain_device_parameter(s._req(p, "track_index"), s._req(p, "device_index"), s._req(p, "chain_index"), s._req(p, "chain_device_index"), s._req(p, "parameter"), s._req(p, "value")),
        "set_drum_pad": lambda s, p: s._set_drum_pad(s._req(p, "track_index"), s._req(p, "device_index"), s._req(p, "note"), {k: p[k] for k in ("mute", "solo", "name") if k in p}),
        "rack_variation": lambda s, p: s._rack_variation(s._req(p, "track_index"), s._req(p, "device_index"), s._req(p, "action"), p.get("index")),
        "set_crossfader": lambda s, p: s._set_crossfader(s._req(p, "value")),
        "set_crossfade_assign": lambda s, p: s._set_crossfade_assign(s._req(p, "track_index"), s._req(p, "assign")),
        "tap_tempo": lambda s, p: s._tap_tempo(),
        "set_groove_amount": lambda s, p: s._set_groove_amount(s._req(p, "amount")),
        "set_swing_amount": lambda s, p: s._set_swing_amount(s._req(p, "amount")),
        "jump_by": lambda s, p: s._jump_by(s._req(p, "beats")),
        "jump_to_cue": lambda s, p: s._jump_to_cue(p.get("direction", 1)),
        "set_ableton_link": lambda s, p: s._set_ableton_link(p.get("enabled", True)),
        "delete_device": lambda s, p: s._delete_device(s._req(p, "track_index"), s._req(p, "device_index"), track_type=p.get("track_type", "track")),
        "insert_device": lambda s, p: s._insert_device(s._req(p, "track_index"), s._req(p, "device_name"), p.get("device_index", -1), p.get("track_type", "track"), p.get("rack_index"), p.get("chain_index")),
        "move_device": lambda s, p: s._move_device(s._req(p, "src_track_index"), s._req(p, "src_device_index"), s._req(p, "dst_track_index"), p.get("dst_device_index", -1), p.get("src_track_type", "track"), p.get("dst_track_type", "track")),
        "insert_rack_chain": lambda s, p: s._insert_rack_chain(s._req(p, "track_index"), s._req(p, "device_index"), p.get("chain_index", -1), p.get("name"), p.get("in_note"), p.get("out_note"), p.get("choke_group")),
        "set_plugin_state": lambda s, p: s._set_plugin_state(s._req(p, "track_index"), s._req(p, "device_index"), p.get("preset_index"), p.get("preset_name"), p.get("editor_open"), p.get("track_type", "track")),
        "create_take_lane": lambda s, p: s._create_take_lane(s._req(p, "track_index")),
        "set_simpler_playback_mode": lambda s, p: s._set_simpler_playback_mode(s._req(p, "track_index"), s._req(p, "device_index"), s._req(p, "mode"), p.get("chain_index"), p.get("chain_device_index")),
        "replace_simpler_sample": lambda s, p: s._replace_simpler_sample(s._req(p, "track_index"), s._req(p, "device_index"), s._req(p, "path"), p.get("chain_index"), p.get("chain_device_index")),
        "set_fold_state": lambda s, p: s._set_fold_state(s._req(p, "track_index"), p.get("folded", True)),
        "try_save_project": lambda s, p: s._try_save_project(),
        "set_device_routing": lambda s, p: s._set_device_routing(s._req(p, "track_index"), s._req(p, "device_index"), s._req(p, "field"), s._req(p, "display_name")),
        "preview_browser_item": lambda s, p: s._preview_browser_item(s._req(p, "item_uri")),
        "stop_browser_preview": lambda s, p: s._stop_browser_preview(),
    }

    _READONLY_COMMANDS = {
        "get_recording_bounds": lambda s, p: s._get_recording_bounds(s._req(p, "track_index"), s._req(p, "source_path"), s._req(p, "start"), s._req(p, "end"), s._req(p, "recording_track_id")),
        "get_session_notes": lambda s, p: s._get_session_notes(),
        "get_operation_status": lambda s, p: s._get_operation_status(s._req(p, "operation_id")),
        "get_session_info": lambda s, p: s._get_session_info(),
        "get_track_info": lambda s, p: s._get_track_info(s._req(p, "track_index"), p.get("include_empty_slots", False)),
        "get_return_tracks": lambda s, p: s._get_return_tracks(),
        "get_arrangement_clips": lambda s, p: s._get_arrangement_clips(s._req(p, "track_index")),
        "get_clip_notes": lambda s, p: s._get_clip_notes(s._req(p, "track_index"), s._req(p, "clip_index")),
        "get_grooves": lambda s, p: s._get_grooves(),
        "get_device_parameters": lambda s, p: s._get_device_parameters(
            s._req(p, "track_index"),
            s._req(p, "device_index"),
            track_type=p.get("track_type", "track"),
            query=p.get("query"),
            chain_index=p.get("chain_index"),
            chain_device_index=p.get("chain_device_index"),
        ),
        "get_return_device_parameters": lambda s, p: s._get_device_parameters(s._req(p, "return_index"), s._req(p, "device_index"), track_type="return", query=p.get("query")),
        "get_master_device_parameters": lambda s, p: s._get_device_parameters(0, s._req(p, "device_index"), track_type="master", query=p.get("query")),
        "get_browser_tree": lambda s, p: s.get_browser_tree(p.get("category_type", "all")),
        "get_browser_items_at_path": lambda s, p: s.get_browser_items_at_path(p.get("path", "")),
        "search_browser": lambda s, p: s._search_browser(p.get("query", ""), p.get("category"), p.get("max_results", 25), p.get("refresh", False)),
        "get_track_meters": lambda s, p: s._get_track_meters(s._req(p, "track_index")),
        "get_master_meters": lambda s, p: s._get_master_meters(),
        "get_locators": lambda s, p: s._get_locators(),
        "get_track_routing": lambda s, p: s._get_track_routing(s._req(p, "track_index")),
        "get_clip_info": lambda s, p: s._get_clip_info(s._req(p, "track_index"), s._req(p, "clip_index")),
        "get_rack_chains": lambda s, p: s._get_rack_chains(s._req(p, "track_index"), s._req(p, "device_index")),
        "get_drum_pads": lambda s, p: s._get_drum_pads(s._req(p, "track_index"), s._req(p, "device_index")),
        "get_session_snapshot": lambda s, p: s._get_session_snapshot(),
        "get_group_info": lambda s, p: s._get_group_info(s._req(p, "track_index")),
        "get_device_routing": lambda s, p: s._get_device_routing(s._req(p, "track_index"), s._req(p, "device_index")),
        "get_plugin_info": lambda s, p: s._get_plugin_info(s._req(p, "track_index"), s._req(p, "device_index"), p.get("track_type", "track")),
        "get_scale_info": lambda s, p: s._get_scale_info(),
        "read_automation": lambda s, p: s._read_automation(s._req(p, "track_index"), s._req(p, "clip_index"), p.get("device_index"), p.get("parameter"), p.get("times"), p.get("start"), p.get("end"), p.get("step"), send_index=p.get("send_index")),
    }

    # One merged lookup view; the two source dicts document intent.
    _ALL_COMMANDS = {**_MUTATING_COMMANDS, **_READONLY_COMMANDS}

    # Commands whose main-thread work can exceed the default 10 s budget.
    _COMMAND_TIMEOUTS = {"create_audio_clip": 60.0}

    def _process_command(self, command):
        """Socket-thread entry: queue work, record its outcome, never wait in Live."""
        if threading.current_thread() is self._main_thread:
            return {"status": "error", "message": "Socket dispatch cannot wait on Live's main thread"}
        if not isinstance(command, dict) or not isinstance(command.get("params", {}), dict):
            return {"status": "error", "message": "Command and params must be objects"}
        command_type = command.get("type", "")
        params = command.get("params", {})
        handler = self._ALL_COMMANDS.get(command_type) if isinstance(command_type, str) else None
        if handler is None:
            return {"status": "error", "message": "Unknown command: " + str(command_type)}
        operation_id = command.get("operation_id") or uuid.uuid4().hex
        if not isinstance(operation_id, str) or len(operation_id) > 128:
            return {"status": "error", "message": "Invalid operation_id"}
        mutating = command_type in self._MUTATING_COMMANDS
        fingerprint = _request_fingerprint(command_type, params) if mutating else None
        receipt = {"state": "queued", "fingerprint": fingerprint, "type": command_type}
        if mutating:
            with self._receipt_lock:
                previous = self._receipts.get(operation_id)
                if previous:
                    if fingerprint is None or previous["fingerprint"] != fingerprint:
                        return {"status": "error", "operation_id": operation_id,
                                "message": "operation_id already belongs to another command, or its arguments cannot be verified; inspect its receipt"}
                    if previous["state"] != "cancelled_before_start":
                        return previous.get("response") or {
                            "status": "error", "message": "Operation already submitted; inspect its receipt before retrying",
                            "operation_id": operation_id, "details": {"state": previous["state"]}}
                    # Allocate a NEW attempt. The old queued callback must keep
                    # its cancelled receipt and can never observe this as queued.
                    del self._receipts[operation_id]
                while len(self._receipts) >= 256:
                    old = next((key for key, value in self._receipts.items() if value["state"] not in ("queued", "running")), None)
                    if old is None:
                        return {"status": "error", "message": "Too many pending operations"}
                    del self._receipts[old]
                self._receipts[operation_id] = receipt
        response_queue = queue.Queue()
        timeout = self._COMMAND_TIMEOUTS.get(command_type, 10.0)
        if command_type == "batch" and isinstance(params.get("commands"), list):
            for cmd in params.get("commands") or []:
                sub = cmd.get("type", "") if isinstance(cmd, dict) else ""
                timeout = max(timeout, self._COMMAND_TIMEOUTS.get(self._BATCH_ALIASES.get(sub, sub), 0.0))
        reply_deadline = time.monotonic() + timeout

        def finish(result=None, error=None):
            response = {"operation_id": operation_id, "status": "success", "result": result}
            if error is not None:
                response = {"operation_id": operation_id, "status": "error", "message": str(error),
                            "details": dict({"may_have_applied": mutating}, **getattr(error, "details", {}))}
            state = "failed" if error is not None else "completed"
            retained = None
            if mutating:
                retained = response if _fits_receipt(response) else {
                    "operation_id": operation_id, "status": "error",
                    "message": f"Operation {state}; detailed result exceeds receipt retention limits. Inspect current state before another edit.",
                    "details": {"state": state, "result_retained": False}}
            with self._receipt_lock:
                receipt["state"] = state
                receipt["response"] = retained if mutating else response
            response_queue.put(response)

        def main_thread_task():
            with self._receipt_lock:
                if receipt["state"] == "cancelled_before_start":
                    return
                if time.monotonic() >= reply_deadline:
                    receipt["state"] = "cancelled_before_start"
                    return
                receipt["state"] = "running"
            try:
                guarded = self._guard_target(params)
                previous_deadline = getattr(self, "_command_deadline", None)
                self._command_deadline = reply_deadline
                try:
                    result = handler(self, guarded)
                finally:
                    self._command_deadline = previous_deadline
                if isinstance(result, _Deferred):
                    result.start(finish)
                else:
                    finish(result=result)
            except Exception as exc:
                self.log_message(traceback.format_exc())
                finish(error=exc)

        def on_disconnect():
            with self._receipt_lock:
                if receipt["state"] == "queued":
                    receipt["state"] = "cancelled_before_start"
            finish(error=CommandFailure(
                "AbletonMCP disconnected before command started",
                {"may_have_applied": False, "state": "disconnected"},
            ))

        self._schedule_main(main_thread_task, on_disconnect=on_disconnect)
        try:
            return response_queue.get(timeout=max(0.0, reply_deadline - time.monotonic()))
        except queue.Empty:
            with self._receipt_lock:
                if receipt.get("response"):
                    return receipt["response"]
                if receipt["state"] == "queued":
                    receipt["state"] = "cancelled_before_start"
                state = receipt["state"]
            not_started = state == "cancelled_before_start"
            return {"status": "error", "operation_id": operation_id,
                    "message": ("Timed out before starting; operation cancelled and will not apply late. A modal dialog may block Live."
                                if not_started else "Timed out after starting; outcome is uncertain. Inspect the operation receipt and Live state before retrying."),
                    "details": {"state": state, "may_have_applied": mutating and not not_started}}

    def _get_operation_status(self, operation_id):
        with self._receipt_lock:
            entry = self._receipts.get(operation_id)
            if not entry:
                return {"operation_id": operation_id, "state": "unknown_or_expired", "safe_to_retry": False}
            return {"operation_id": operation_id, "state": entry["state"], "response": entry.get("response")}

    def _guard_target(self, params):
        """Optional optimistic guards; check identity immediately before an edit."""
        params = dict(params)
        recording_owner = params.pop("expected_recording_track_id", None)
        if recording_owner is not None:
            tracks = list(self._song.tracks)
            identities = self._snapshot_track_ids(tracks)
            if recording_owner not in identities or any(
                    track.can_be_armed and track.arm and identity != recording_owner
                    for track, identity in zip(tracks, identities)):
                raise CommandFailure(
                    "Recording ownership changed; global transport was left untouched",
                    {"may_have_applied": False},
                )
        expected = params.pop("expected_track_id", None)
        if expected is not None:
            if params.get("track_type", "track") != "track":
                raise CommandFailure(
                    "expected_track_id is only supported for regular tracks",
                    {"may_have_applied": False},
                )
            identities = self._snapshot_track_ids(list(self._song.tracks))
            index = params.get("track_index")
            if type(index) is not int or not 0 <= index < len(identities) or identities[index] != expected:
                raise CommandFailure(
                    "Stale track target: refresh the session snapshot before editing",
                    {"may_have_applied": False},
                )
        return params

    def _later_readback(self, read, matches, requested, timeout=2.0):
        """Poll on subsequent Live ticks, bounded by monotonic elapsed time."""
        def start(finish):
            deadline = time.monotonic() + timeout
            def on_disconnect():
                finish(error=ConnectionError("AbletonMCP disconnected"))
            def poll():
                try:
                    observed = read()
                    confirmed = bool(matches(observed))
                    if confirmed or time.monotonic() >= deadline:
                        result = dict(observed)
                        result.update({"requested": requested, "observed": observed,
                                       "confirmed": confirmed,
                                       "status": "confirmed" if confirmed else "requested_unconfirmed"})
                        finish(result=result)
                    else:
                        self._schedule_main(poll, on_disconnect=on_disconnect)
                except Exception as exc:
                    finish(error=exc)
            self._schedule_main(poll, on_disconnect=on_disconnect)
        return _Deferred(start)

    # Command implementations

    def _safe_song_property(self, attr, cast, default):
        """Read self._song.<attr> with cast, returning default on common failures.
        Catches only narrow exceptions so genuine bugs still surface."""
        try:
            return cast(getattr(self._song, attr))
        except (AttributeError, TypeError, ValueError):
            return default

    def _live_version(self):
        if not hasattr(self, "_live_version_cache"):
            app = self.application()
            self._live_version_cache = f"{app.get_major_version()}.{app.get_minor_version()}.{app.get_bugfix_version()}"
        return self._live_version_cache

    def _get_session_info(self):
        """Get information about the current session"""
        result = {
            "tempo": self._song.tempo,
            "signature_numerator": self._song.signature_numerator,
            "signature_denominator": self._song.signature_denominator,
            "track_count": len(self._song.tracks),
            "return_track_count": len(self._song.return_tracks),
            "master_track": {
                "name": "Master",
                "volume": self._song.master_track.mixer_device.volume.value,
                "panning": self._song.master_track.mixer_device.panning.value,
                "devices": [
                    {"index": j, "name": d.name, "type": self._get_device_type(d)}
                    for j, d in enumerate(getattr(self._song.master_track, "devices", ()))
                ],
            },
            # Transport / playback state - lets clients render a live
            # playhead without polling separately. Each property is read
            # via _safe_song_property so an attribute missing on a given
            # Live version falls back to its default rather than breaking
            # the response shape.
            "is_playing":        self._safe_song_property("is_playing",        bool,  False),
            "current_song_time": self._safe_song_property("current_song_time", float, 0.0),
            "song_length":       self._safe_song_property("song_length",       float, 0.0),
            "loop":              self._safe_song_property("loop",              bool,  False),
            "loop_start":        self._safe_song_property("loop_start",        float, 0.0),
            "loop_length":       self._safe_song_property("loop_length",       float, 0.0),
            "scene_count": len(self._song.scenes),
            "scene_names": [sc.name for i, sc in enumerate(self._song.scenes) if i < 64],
            "root_note":         self._safe_song_property("root_note",         int,   0),
            "scale_name":        self._safe_song_property("scale_name",        str,   ""),
            "record_mode":       self._safe_song_property("record_mode",       bool,  False),
            "clip_trigger_quantization": self._safe_song_property("clip_trigger_quantization", int, 4),
            "live_version": self._live_version(),
            "set_name": self._safe_song_property("name", str, None),
            "file_path": self._current_file_path(),
            "native_save_available": callable(getattr(self._song, "save_project", None)),
            "can_undo": self._safe_song_property("can_undo", bool, None),
            "can_redo": self._safe_song_property("can_redo", bool, None),
            "bridge_version": BRIDGE_VERSION,
            "bridge_protocol": BRIDGE_PROTOCOL,
            "bridge_sha256": LOADED_SCRIPT_SHA256,
            "capabilities": ["batch_preflight", "confirmed_transport", "confirmed_locator",
                             "automation_v2", "automation_readback", "chain_display_values", "operation_receipts", "stable_track_guards", "bulk_session_notes",
                             "bounded_batch_undo", "recording_sample_bounds", "write_midi_clip",
                             "chain_device_parameters", "unified_device_targets", "send_automation"],
        }
        sample_track = self._song.tracks[0] if self._song.tracks else getattr(self._song, "master_track", None)
        if callable(getattr(sample_track, "insert_device", None)):
            result["capabilities"].append("device_assembly")
        if self._live_version() == "12.4.16":
            result["capabilities"].append("automation_zero_boundary")
        return result

    def _current_file_path(self):
        try:
            path = getattr(self._song, "file_path", None)
            return path if isinstance(path, str) and path else None
        except Exception:
            return None

    def _get_track_info(self, track_index, include_empty_slots=False):
        """Get information about a track"""
        track = self._get_track(track_index)

        # Get clip slots (populated only by default to keep payloads compact)
        all_slots = track.clip_slots
        clip_slots = []
        omitted = 0
        for slot_index, slot in enumerate(all_slots):
            if not slot.has_clip:
                if not include_empty_slots:
                    omitted += 1
                    continue
                clip_slots.append({
                    "index": slot_index,
                    "has_clip": False,
                    "clip": None
                })
                continue
            clip = slot.clip
            clip_slots.append({
                "index": slot_index,
                "has_clip": True,
                "clip": {
                    "name": clip.name,
                    "length": clip.length,
                    "is_playing": clip.is_playing,
                    "is_recording": clip.is_recording
                }
            })

        # Get devices
        devices = []
        for device_index, device in enumerate(track.devices):
            devices.append({
                "index": device_index,
                "name": device.name,
                "class_name": device.class_name,
                "type": self._get_device_type(device)
            })

        result = {
            "index": track_index,
            "name": track.name,
            "is_audio_track": track.has_audio_input,
            "is_midi_track": track.has_midi_input,
            "mute": track.mute,
            "solo": track.solo,
            "arm": track.arm if track.can_be_armed else None,
            "volume": track.mixer_device.volume.value,
            "panning": track.mixer_device.panning.value,
            "sends": [s.value for s in track.mixer_device.sends],
            "playing_slot_index": getattr(track, "playing_slot_index", -1),
            "fired_slot_index": getattr(track, "fired_slot_index", -1),
            "is_frozen": getattr(track, "is_frozen", False),
            "can_be_frozen": getattr(track, "can_be_frozen", False),
            "color_index": getattr(track, "color_index", None),
            "slot_count": len(all_slots),
            "empty_slots_omitted": bool(omitted),
            "clip_slots": clip_slots,
            "devices": devices
        }
        return result

    def _create_midi_track(self, index):
        """Create a new MIDI track at the specified index"""
        # Create the track
        self._song.create_midi_track(index)

        # Get the new track
        new_track_index = len(self._song.tracks) - 1 if index == -1 else index
        new_track = self._song.tracks[new_track_index]

        result = {
            "index": new_track_index,
            "name": new_track.name,
            "id": self._snapshot_track_ids(list(self._song.tracks))[new_track_index],
        }
        return result


    def _set_track_name(self, track_index, name, track_type="track"):
        """Set the name of a track or return track."""
        track = self._resolve_track(track_index, track_type)
        track.name = name

        result = {
            "name": track.name
        }
        return result

    def _create_clip(self, track_index, clip_index, length):
        """Create a new MIDI clip in the specified track and clip slot"""
        track = self._get_track(track_index)

        if clip_index < 0 or clip_index >= len(track.clip_slots):
            raise IndexError("Clip index out of range")

        clip_slot = track.clip_slots[clip_index]

        # Check if the clip slot already has a clip
        if clip_slot.has_clip:
            raise Exception("Clip slot already has a clip")

        # Create the clip
        clip_slot.create_clip(length)

        result = {
            "name": clip_slot.clip.name,
            "length": clip_slot.clip.length
        }
        return result

    def _write_midi_clip(self, track_index, clip_index, length, notes):
        """Create or resize a MIDI clip and replace its notes in a single round-trip."""
        length = float(length)
        if not math.isfinite(length) or length <= 0:
            raise _preflight_error("Clip length must be a finite positive number")
        prepared = self._prepare_events(notes, "notes")
        track = self._get_track(track_index)
        if clip_index < 0 or clip_index >= len(track.clip_slots):
            raise _preflight_error("Clip index out of range")
        clip_slot = track.clip_slots[clip_index]
        if clip_slot.has_clip:
            clip = clip_slot.clip
            if not getattr(clip, "is_midi_clip", False):
                raise _preflight_error("The occupied slot is not a confirmed MIDI clip; no clip was changed")
            has_extended = hasattr(clip, "remove_notes_extended") and hasattr(clip, "add_new_notes")
            if has_extended:
                tuple(self._make_note_spec(n) for n in prepared)
            elif self._has_extended_expression(prepared):
                raise _preflight_error("Legacy note API cannot preserve extended expression; no clip was changed")
            self._set_clip_loop(
                track_index,
                clip_index,
                {"start": 0.0, "end": length, "start_marker": 0.0, "end_marker": length},
            )
        else:
            clip_slot.create_clip(length)
            try:
                return self._add_notes_to_clip(track_index, clip_index, prepared)
            except CommandFailure as exc:
                raise CommandFailure(str(exc), dict(exc.details, may_have_applied=True))
        return self._add_notes_to_clip(track_index, clip_index, prepared)

    def _create_audio_clip(self, track_index, clip_index, path):
        """Create an audio clip in the specified audio track clip slot by importing a file.

        Requires Ableton Live 12.0.5 or newer (the underlying
        ClipSlot.create_audio_clip Live API was introduced in 12.0.5 - it is
        not available in earlier 12.0.x releases).
        """
        if not path:
            raise _preflight_error("Audio file path is required")

        if not os.path.isabs(path):
            raise _preflight_error(f"Audio file path must be absolute (got: {path})")

        track = self._get_track(track_index)

        # Must be an audio track. Audio tracks expose audio input; MIDI
        # tracks don't. Reject MIDI / return tracks up front so the caller
        # gets a clear error instead of a Live API exception.
        if getattr(track, "has_midi_input", False) or not getattr(track, "has_audio_input", True):
            raise _preflight_error(f"Track {track_index} is not an audio track")

        if clip_index < 0 or clip_index >= len(track.clip_slots):
            raise _preflight_error("Clip index out of range")

        clip_slot = track.clip_slots[clip_index]

        if clip_slot.has_clip:
            raise _preflight_error("Clip slot already has a clip")

        if not hasattr(clip_slot, "create_audio_clip"):
            raise _preflight_error(
                "ClipSlot.create_audio_clip is unavailable in this Ableton Live "
                "version. Requires Live 12.0.5 or newer."
            )

        clip_slot.create_audio_clip(path)

        result = {
            "name": clip_slot.clip.name,
            "length": clip_slot.clip.length,
            "is_audio_clip": clip_slot.clip.is_audio_clip
        }
        return result

    def _add_notes_to_clip(self, track_index, clip_index, notes):
        """Add MIDI notes to a clip"""
        clip = self._get_clip(track_index, clip_index)
        if not clip.is_midi_clip:
            raise Exception("Clip is not a MIDI clip")

        # REPLACE the clip's note content (see _replace_all_notes)
        self._replace_all_notes(clip, notes)

        result = {"submitted_note_count": len(notes), "note_count": None,
                  "note_count_confirmed": False}
        try:
            stored = self._read_all_notes(clip, max_notes=32001)
            if len(stored) > 32000:
                result["warning"] = "Notes were written, but stored count exceeds the readback limit; inspect the clip before retrying."
            else:
                result.update(note_count=len(stored), note_count_confirmed=True)
                if len(stored) != len(notes):
                    result["warning"] = "Live stored a different note count; coincident notes may merge. The write was not retried."
        except Exception as exc:
            result["warning"] = "Notes were written; count readback failed: " + str(exc)
        return result

    def _set_clip_name(self, track_index, clip_index, name):
        """Set the name of a clip"""
        clip = self._get_clip(track_index, clip_index)
        clip.name = name

        result = {
            "name": clip.name
        }
        return result

    def _set_tempo(self, tempo):
        """Set the tempo of the session"""
        self._song.tempo = tempo

        result = {
            "tempo": self._song.tempo
        }
        return result

    def _fire_clip(self, track_index, clip_index):
        """Fire a clip"""
        track = self._get_track(track_index)

        if clip_index < 0 or clip_index >= len(track.clip_slots):
            raise IndexError("Clip index out of range")

        clip_slot = track.clip_slots[clip_index]

        if not clip_slot.has_clip:
            raise Exception("No clip in slot")

        clip_slot.fire()

        result = {
            "fired": True
        }
        return result

    def _stop_clip(self, track_index, clip_index):
        """Stop a clip"""
        track = self._get_track(track_index)

        if clip_index < 0 or clip_index >= len(track.clip_slots):
            raise IndexError("Clip index out of range")

        clip_slot = track.clip_slots[clip_index]

        clip_slot.stop()

        result = {
            "stopped": True
        }
        return result


    def _start_playback(self):
        """Start playing the session"""
        self._song.start_playing()

        requested = {"playing": True}
        return self._later_readback(lambda: {"playing": bool(self._song.is_playing)},
                                    lambda state: state["playing"], requested)

    def _stop_playback(self):
        """Stop playing the session"""
        self._song.stop_playing()

        return self._later_readback(lambda: {"playing": bool(self._song.is_playing)},
                                    lambda state: not state["playing"], {"playing": False})

    # ── Arrangement view implementations ──────────────────────────────────────

    def _switch_to_arrangement_view(self):
        """Switch Ableton's main window to the Arrangement view"""
        self.application().view.show_view("Arranger")
        return {"view": "Arranger"}

    def _confirm_song_time(self, target):
        assigned = time.monotonic()
        def matches(state):
            if not self._song.is_playing:
                return abs(state["current_song_time"] - target) <= 0.001
            elapsed_beats = (time.monotonic() - assigned) * float(self._song.tempo) / 60
            return target - 0.001 <= state["current_song_time"] <= target + elapsed_beats + 0.1
        return self._later_readback(lambda: {"current_song_time": float(self._song.current_song_time)},
                                    matches, {"current_song_time": target})

    def _set_current_song_time(self, time_val):
        target = float(time_val)
        if not math.isfinite(target) or target < 0:
            raise CommandFailure("time must be finite and nonnegative", {"may_have_applied": False})
        self._song.current_song_time = target
        return self._confirm_song_time(target)

    def _get_arrangement_clips(self, track_index):
        """Return all clips placed in the Arrangement timeline for a track.

        Each clip dict contains:
          name, start_time, end_time, length, color,
          is_midi_clip, is_audio_clip, is_playing
        """
        track = self._get_track(track_index)
        clips = []

        # track.arrangement_clips is available in Live 11 / 12
        for clip in track.arrangement_clips:
            clips.append({
                "name": clip.name,
                "start_time": clip.start_time,
                "end_time": clip.end_time,
                "length": clip.length,
                "color": clip.color,
                "is_midi_clip": clip.is_midi_clip,
                "is_audio_clip": clip.is_audio_clip,
                "is_playing": clip.is_playing,
                "file_path": getattr(clip, "file_path", None) if clip.is_audio_clip else None
            })

        return {
            "track_index": track_index,
            "track_name": track.name,
            "clip_count": len(clips),
            "clips": clips
        }

    def _get_recording_bounds(self, track_index, source_path, start, end, recording_track_id):
        """Read sample boundaries only from the stopped, owned recording."""
        start, end = float(start), float(end)
        if not all(math.isfinite(x) for x in (start, end)) or not 0 <= start < end:
            raise ValueError("Use a finite positive recording range")
        if self._song.is_playing or self._song.record_mode:
            raise ValueError("Stop recording and playback before reading recording boundaries")
        track = self._get_track(track_index)
        identities = self._snapshot_track_ids(list(self._song.tracks))
        if identities[track_index] != recording_track_id:
            raise ValueError("Recorded track identity changed; no audio processed")
        clips = [clip for clip in track.arrangement_clips
                 if clip.is_audio_clip and str(clip.file_path) == source_path]
        if len(clips) != 1:
            raise ValueError("Recorded clip identity is missing or ambiguous; no audio processed")
        clip = clips[0]
        if getattr(clip, "is_recording", False):
            raise ValueError("The clip is still recording; no audio processed")
        if not getattr(clip, "warping", False):
            raise ValueError("This recording is unwarped; beat-to-sample mapping is unverified. Raw audio was retained.")
        if float(clip.start_time) > start + .001 or float(clip.end_time) < end - .001:
            raise ValueError("The recorded clip does not cover the requested range; raw audio was retained")
        # Read the original sample mapping; Live.crop() retains file padding
        # and can invalidate the Clip wrapper. No clip markers are modified.
        markers = list(clip.warp_markers)
        if not 2 <= len(markers) <= 10000:
            raise ValueError("Recording warp mapping is missing or too large")
        return {"confirmed": True, "file_path": source_path,
                "start_time": float(clip.start_time), "end_time": float(clip.end_time),
                "sample_rate": float(clip.sample_rate), "sample_length": int(clip.sample_length),
                "start_marker": float(clip.start_marker), "end_marker": float(clip.end_marker),
                "warp_markers": [{"beat_time": float(m.beat_time), "sample_time": float(m.sample_time)}
                                 for m in markers]}

    def _duplicate_session_clip_to_arrangement(self, track_index, clip_index, destination_time):
        """Copy a Session-view clip into the Arrangement timeline.

        Uses the real Live API:
          track.duplicate_clip_to_arrangement(clip, destination_time)

        Available in Live 11 / 12.  destination_time is in beats from the
        start of the arrangement.
        """
        track = self._get_track(track_index)

        if clip_index < 0 or clip_index >= len(track.clip_slots):
            raise IndexError("Clip slot index out of range")

        clip_slot = track.clip_slots[clip_index]

        if not clip_slot.has_clip:
            raise Exception(
                "No clip in slot " + str(clip_index) +
                " on track " + str(track_index)
            )

        clip = clip_slot.clip

        # Duplicate to arrangement at the requested beat position
        track.duplicate_clip_to_arrangement(clip, float(destination_time))

        return {
            "success": True,
            "track_index": track_index,
            "track_name": track.name,
            "clip_name": clip.name,
            "destination_time": destination_time
        }

    # ── Browser implementations ───────────────────────────────────────────────

    def _load_browser_item(self, track_index, item_uri, device_index=None):
        """Load a browser item onto a regular track by its URI, optionally moving it."""
        return self._load_uri_onto_track(track_index, item_uri, device_index=device_index, track_type="track")

    # Substring markers that point a URI at a likely root. If no marker
    # matches we fall back to the default order, so this is purely an
    # optimisation - never a correctness change.
    _URI_ROOT_HINTS = (
        ('plugins',       ('vst:', 'vst3:', 'au:', 'query:plugins', 'plugin#')),
        ('max_for_live',  ('max for live', 'maxforlive', 'm4l', 'query:max')),
        ('user_library',  ('user library', 'userlibrary', 'query:user library', 'query:user-library')),
        ('packs',         ('query:packs', '/packs/')),
        ('samples',       ('query:samples', 'sample:', '/samples/')),
        ('drums',         ('query:drums', '/drums/')),
        ('instruments',   ('query:instruments', '/instruments/')),
        ('sounds',        ('query:sounds', '/sounds/')),
        ('audio_effects', ('query:audio effects', 'audioeffects', '/audio_effects/')),
        ('midi_effects',  ('query:midi effects', 'midieffects', '/midi_effects/')),
    )

    def _order_roots_by_uri(self, roots, uri):
        """Reorder ``roots`` so the URI's likely root is walked first."""
        if not isinstance(uri, (bytes, str)) or not uri:
            return roots
        lowered = uri.lower()
        for attr, markers in self._URI_ROOT_HINTS:
            if any(m in lowered for m in markers):
                head = [(a, r) for (a, r) in roots if a == attr]
                tail = [(a, r) for (a, r) in roots if a != attr]
                return head + tail
        return roots

    def _find_browser_item_by_uri(self, browser_or_item, uri, max_depth=10):
        """Reuse a recent live handle or perform a bounded, synchronous lookup."""
        if not isinstance(uri, str) or not uri:
            raise ValueError("A nonempty browser item URI is required")
        cache = getattr(self, "_uri_cache", {})
        cached = cache.pop(uri, None)
        if cached:
            seen, item = cached
            try:
                if time.monotonic() - seen < self._BROWSER_CACHE_SECONDS and item.uri == uri:
                    cache[uri] = cached
                    return item
            except (AttributeError, RuntimeError):
                pass  # Live invalidates handles when browser contents change.
        return self._walk_browser_for_uri(browser_or_item, uri, max_depth)

    def _walk_browser_for_uri(self, browser_or_item, uri, max_depth):
        """Budgets bound our iteration; a single Live property access can still block."""
        reasons = set()
        if hasattr(browser_or_item, "children"):
            roots = [browser_or_item]
        else:
            available, errors = self._browser_roots(browser_or_item)
            if errors:
                reasons.add("unreadable_root")
            roots = [root for _, root in self._order_roots_by_uri(list(available.items()), uri)]
        stack = [(iter(roots), 0)]
        deadline, visited = time.monotonic() + self._BROWSER_LOOKUP_SECONDS, 0
        while stack:
            iterator, depth = stack[-1]
            try:
                item = next(iterator)
            except StopIteration:
                stack.pop()
                continue
            except Exception:
                reasons.add("unreadable_item")
                stack.pop()
                continue
            visited += 1
            if visited > self._BROWSER_LOOKUP_NODES or time.monotonic() >= deadline:
                reasons.add("scan_budget")
                break
            try:
                if getattr(item, "uri", None) == uri:
                    self._cache_browser_item(item)
                    return item
                children = getattr(item, "children", ())
                if children:
                    if depth >= max_depth:
                        reasons.add("depth_limit")
                    else:
                        stack.append((iter(children), depth + 1))
            except Exception:
                reasons.add("unreadable_item")
        if reasons:
            raise CommandFailure("Browser URI lookup incomplete; use search_browser to obtain a fresh URI", {
                "phase": "browser_lookup", "partial": True, "limit_reasons": sorted(reasons),
                "may_have_applied": False})
        return None

    # Helper methods

    # ── Scenes, deletes, mixer, and device parameters ─────────────────

    def _get_track(self, track_index):
        if track_index < 0 or track_index >= len(self._song.tracks):
            raise IndexError("Track index out of range")
        return self._song.tracks[track_index]

    def _get_scene(self, scene_index):
        if scene_index < 0 or scene_index >= len(self._song.scenes):
            raise IndexError("Scene index out of range")
        return self._song.scenes[scene_index]

    def _create_scene(self, index):
        self._song.create_scene(index)
        return {"scene_count": len(self._song.scenes)}

    def _delete_clip(self, track_index, clip_index):
        track = self._get_track(track_index)
        if clip_index < 0 or clip_index >= len(track.clip_slots):
            raise IndexError("Clip index out of range")
        slot = track.clip_slots[clip_index]
        if not slot.has_clip:
            raise Exception("No clip in slot")
        slot.delete_clip()
        return {"deleted": True}

    def _delete_arrangement_clip(self, track_index, arrangement_clip_index):
        track = self._get_track(track_index)
        clips = list(track.arrangement_clips)
        if arrangement_clip_index < 0 or arrangement_clip_index >= len(clips):
            raise IndexError("Arrangement clip index out of range")
        clip = clips[arrangement_clip_index]
        info = {"name": clip.name, "start_time": clip.start_time,
                "end_time": clip.end_time, "deleted": True}
        track.delete_clip(clip)
        return info

    def _delete_track(self, track_index):
        self._get_track(track_index)
        if len(self._song.tracks) <= 1:
            raise CommandFailure("Live requires at least one regular track; create a replacement before deleting this track. No change made", {"may_have_applied": False})
        self._song.delete_track(track_index)
        return {"deleted": True, "track_count": len(self._song.tracks)}

    def _set_track_volume(self, track_index, volume, track_type="track"):
        p = self._resolve_track(track_index, track_type).mixer_device.volume
        p.value = max(p.min, min(p.max, float(volume)))
        return {"volume": p.value}

    def _set_track_pan(self, track_index, pan, track_type="track"):
        p = self._resolve_track(track_index, track_type).mixer_device.panning
        p.value = max(p.min, min(p.max, float(pan)))
        return {"panning": p.value}

    def _set_track_mute(self, track_index, mute, track_type="track"):
        track = self._resolve_track(track_index, track_type)
        track.mute = bool(mute)
        return {"mute": track.mute}

    def _set_track_solo(self, track_index, solo, track_type="track"):
        track = self._resolve_track(track_index, track_type)
        track.solo = bool(solo)
        return {"solo": track.solo}

    def _set_master_volume(self, volume):
        p = self._song.master_track.mixer_device.volume
        p.value = max(p.min, min(p.max, float(volume)))
        return {"volume": p.value}

    def _set_send(self, track_index, send_index, value):
        sends = self._get_track(track_index).mixer_device.sends
        if send_index < 0 or send_index >= len(sends):
            raise IndexError("Send index out of range")
        p = sends[send_index]
        p.value = max(p.min, min(p.max, float(value)))
        return {"send": send_index, "value": p.value}

    def _resolve_track(self, track_index, track_type="track"):
        """Resolve a track by type: 'track' (regular), 'return', or 'master'."""
        if track_type == "master":
            return self._song.master_track
        if track_type == "return":
            returns = self._song.return_tracks
            if track_index < 0 or track_index >= len(returns):
                raise IndexError("Return track index out of range")
            return returns[track_index]
        if track_type == "track":
            return self._get_track(track_index)
        raise ValueError("track_type must be 'track', 'return', or 'master'")

    def _get_device(self, track_index, device_index, track_type="track"):
        track = self._resolve_track(track_index, track_type)
        if device_index < 0 or device_index >= len(track.devices):
            raise IndexError("Device index out of range")
        return track.devices[device_index]

    def _apply_device_parameter(self, device, parameter, value):
        try:
            param = self._resolve_parameter(device, parameter)
            if not param.is_enabled:
                raise ValueError("Parameter is disabled: " + param.name)
            native, warning = _parameter_value(param, value)
        except CommandFailure:
            raise
        except Exception as exc:
            raise CommandFailure(str(exc), {"may_have_applied": False})
        param.value = native
        result = {"device": device.name, "parameter": param.name, "value": param.value,
                  "native": param.value, "requested": value, "warning": warning}
        try:
            result["display"] = param.str_for_value(param.value)
        except Exception as exc:
            result["display"] = None
            result["warning"] = "; ".join(part for part in (warning, "Value applied; display readback unavailable: " + str(exc)) if part)
        return result

    def _set_device_parameter(self, track_index, device_index, parameter, value, track_type="track"):
        try:
            device = self._get_device(track_index, device_index, track_type)
        except Exception as exc:
            raise CommandFailure(str(exc), {"may_have_applied": False})
        return self._apply_device_parameter(device, parameter, value)

    _DISPLAY_BOUNDS_LIMIT = 128

    def _get_device_parameters(self, track_index, device_index, track_type="track", query=None,
                               chain_index=None, chain_device_index=None):
        if (chain_index is None) != (chain_device_index is None):
            raise ValueError("Pass both chain_index and chain_device_index to inspect a chain device")
        if chain_index is not None:
            device = self._get_chain_device(
                track_index, device_index, chain_index, chain_device_index, track_type
            )
        else:
            device = self._get_device(track_index, device_index, track_type)
        needle = query.strip().lower() if isinstance(query, str) and query.strip() else None
        all_params = list(device.parameters)
        matched = [
            (i, p) for i, p in enumerate(all_params)
            if not needle or needle in p.name.lower()
        ]
        include_bounds = len(matched) <= self._DISPLAY_BOUNDS_LIMIT
        params = []
        static_display_count = 0
        for i, p in matched:
            entry = {"index": i, "name": p.name, "value": p.value,
                     "min": p.min, "max": p.max,
                     "is_quantized": p.is_quantized, "is_enabled": p.is_enabled,
                     "automation_state": int(getattr(p, "automation_state", 0))}
            if p.is_quantized:
                try:
                    entry["value_items"] = [str(v) for v in p.value_items]
                except Exception:
                    pass
            display_probes = [("display", p.value)]
            if include_bounds and not p.is_quantized:
                display_probes.extend([("display_min", p.min), ("display_max", p.max)])
            for key, raw_val in display_probes:
                try:
                    entry[key] = p.str_for_value(raw_val)
                except Exception:
                    pass
            if (
                "display" in entry
                and "display_min" in entry
                and "display_max" in entry
                and p.min != p.max
                and entry["display_min"] == entry["display_max"] == entry["display"]
            ):
                del entry["display_min"]
                del entry["display_max"]
                static_display_count += 1
            params.append(entry)
        result = {"device": device.name, "parameter_count": len(params),
                  "total_parameter_count": len(all_params), "parameters": params}
        if not include_bounds:
            result["display_bounds_omitted"] = True
        class_name = getattr(device, "class_name", None)
        if class_name:
            result["class_name"] = class_name
        plugin_format = _plugin_format_from_device(device)
        if plugin_format:
            result["plugin_format"] = plugin_format
            if len(all_params) <= 1:
                result["hint"] = (
                    "Only Device On is exposed. Plugins with >64 parameters require Live's "
                    "Configure mode (click Configure on the plugin device header and touch "
                    "controls) to expose parameters to the Live API."
                )
            elif static_display_count > 0:
                result["hint"] = (
                    "This plugin returns a constant str_for_value() across probe points; "
                    "pass native numeric values (min..max) to set_device_parameter."
                )
            elif plugin_format == "au" and include_bounds and not needle:
                cont = [
                    p for p in params
                    if not p["is_quantized"]
                    and "display" in p
                    and "display_min" in p
                    and "display_max" in p
                ]
                if len(cont) >= 2 and all(
                    _PLAIN_NUM_RE.fullmatch(str(p[k]).replace("\u2212", "-"))
                    for p in cont for k in ("display", "display_min", "display_max")
                ):
                    result["hint"] = (
                        "Audio Unit reports unitless normalized values; VST3 (if installed) "
                        "typically exposes formatted units."
                    )
        if chain_index is not None:
            result["chain_index"] = chain_index
            result["chain_device_index"] = chain_device_index
        if needle:
            result["query"] = query
        return result

    def _get_clip_notes(self, track_index, clip_index):
        clip = self._get_clip(track_index, clip_index)
        if not clip.is_midi_clip:
            raise Exception("Not a MIDI clip")
        notes = self._read_all_notes(clip, 32001)
        if len(notes) > 32000:
            raise ValueError("Clip exceeds the 32000-note full-read limit; use bounded session analysis or a smaller clip")
        return {"clip_name": clip.name, "length": clip.length,
                "looping": bool(getattr(clip, "looping", True)),
                "loop_start": float(getattr(clip, "loop_start", 0.0)),
                "loop_end": float(getattr(clip, "loop_end", clip.length)),
                "start_marker": float(getattr(clip, "start_marker", 0.0)),
                "end_marker": float(getattr(clip, "end_marker", clip.length)),
                "note_count": len(notes), "notes": notes}

    # ── Grooves, audio clips, routing, automation, and clip ops ───────

    def _get_clip(self, track_index, clip_index):
        track = self._get_track(track_index)
        if clip_index < 0 or clip_index >= len(track.clip_slots):
            raise IndexError("Clip index out of range")
        slot = track.clip_slots[clip_index]
        if not slot.has_clip:
            raise Exception("No clip in slot")
        return slot.clip

    # -- grooves --
    def _get_grooves(self):
        pool = getattr(self._song, "groove_pool", None)
        grooves = list(pool.grooves) if pool else []
        return {"groove_amount": getattr(self._song, "groove_amount", None),
                "groove_count": len(grooves),
                "grooves": [{"index": i, "name": g.name} for i, g in enumerate(grooves)]}

    def _set_clip_groove(self, track_index, clip_index, groove_index):
        clip = self._get_clip(track_index, clip_index)
        if groove_index is None:
            try:
                clip.groove = None
                return {"groove": None}
            except Exception:
                # Some Live builds reject assigning None to clip.groove.
                return {"groove": clip.groove.name if clip.groove else None,
                        "note": "clearing not supported in this Live build; assign a groove index to change"}
        pool = self._song.groove_pool
        grooves = list(pool.grooves)
        if groove_index < 0 or groove_index >= len(grooves):
            raise IndexError(f"Groove index out of range (pool has {len(grooves)})")
        clip.groove = grooves[groove_index]
        return {"groove": grooves[groove_index].name}

    # -- quantize --
    # Grid -> member basenames (Live's enum names are misspelled: eight, sixtenth...).
    # clip.quantize() accepts only a subset of Quantization; finer grids come from
    # RecordingQuantization. We try both enums (and raw ints) and use whatever works.
    _Q_BASE = {
        "quarter": ["quarter"],
        "eighth": ["eight", "eighth"],
        "eighth_triplet": ["eight_triplet"],
        "sixteenth": ["sixtenth", "sixteenth"],
        "sixteenth_triplet": ["sixtenth_triplet"],
        "thirtysecond": ["thirtytwoth", "thirtysecond"],
    }

    def _quantize_clip(self, track_index, clip_index, grid, amount):
        clip = self._get_clip(track_index, clip_index)
        import Live
        amt = max(0.0, min(1.0, float(amount)))
        base = self._Q_BASE.get(grid)
        if base is None:
            raise Exception("Unknown grid '" + str(grid) + "'. Valid: " + ", ".join(sorted(self._Q_BASE)))
        candidates = []
        for enum_name, prefix in (("RecordingQuantization", "rec_q_"), ("Quantization", "q_")):
            enum = getattr(Live.Song, enum_name, None)
            if enum is None:
                continue
            for b in base:
                m = prefix + b
                if hasattr(enum, m):
                    candidates.append(getattr(enum, m))
        last = None
        for val in candidates:
            try:
                clip.quantize(val, amt)
                return {"quantized": True, "grid": grid, "amount": amt}
            except Exception as e:
                last = str(e)
        raise Exception(f"quantize failed for grid '{grid}' ({len(candidates)} candidates): {last}")

    # -- audio clip properties --
    def _set_clip_audio(self, track_index, clip_index, params):
        clip = self._get_clip(track_index, clip_index)
        if not clip.is_audio_clip:
            raise Exception("Not an audio clip")
        applied = {}
        if "gain" in params:
            clip.gain = max(0.0, min(1.0, float(params["gain"])))
            applied["gain"] = clip.gain
        if "pitch_coarse" in params:
            clip.pitch_coarse = int(params["pitch_coarse"])
            applied["pitch_coarse"] = clip.pitch_coarse
        if "pitch_fine" in params:
            clip.pitch_fine = float(params["pitch_fine"])
            applied["pitch_fine"] = clip.pitch_fine
        if "warping" in params:
            clip.warping = bool(params["warping"])
            applied["warping"] = clip.warping
        if "warp_mode" in params:
            clip.warp_mode = int(params["warp_mode"])
            applied["warp_mode"] = clip.warp_mode
        return applied

    # -- track creation --
    def _create_return_track(self):
        self._song.create_return_track()
        count = len(self._song.return_tracks)
        return {"index": count - 1, "return_track_count": count}

    def _create_audio_track(self, index):
        self._song.create_audio_track(index)
        new_index = len(self._song.tracks) - 1 if index == -1 else index
        return {"index": new_index, "track_count": len(self._song.tracks),
                "id": self._snapshot_track_ids(list(self._song.tracks))[new_index]}

    def _get_return_tracks(self):
        return {
            "return_tracks": [
                {
                    "index": i,
                    "name": t.name,
                    "volume": t.mixer_device.volume.value,
                    "panning": t.mixer_device.panning.value,
                    "mute": bool(t.mute),
                    "solo": bool(t.solo),
                    "devices": [
                        {"index": j, "name": d.name, "type": self._get_device_type(d)}
                        for j, d in enumerate(getattr(t, "devices", ()))
                    ],
                }
                for i, t in enumerate(self._song.return_tracks)
            ]
        }

    # -- automation (clip envelopes) --
    def _resolve_parameter(self, device, parameter):
        if isinstance(parameter, int) and not isinstance(parameter, bool):
            if parameter < 0 or parameter >= len(device.parameters):
                raise IndexError("Parameter index out of range")
            return device.parameters[parameter]
        for p in device.parameters:
            if p.name == parameter:
                return p
        if isinstance(parameter, str) and parameter and all("0" <= c <= "9" for c in parameter):
            idx = int(parameter)
            if idx >= len(device.parameters):
                raise IndexError("Parameter index out of range")
            return device.parameters[idx]
        needle = str(parameter).strip().lower()
        names = [p.name for p in device.parameters]
        matches = []
        if needle:
            for name in names:
                low = name.lower()
                if needle in low or (len(low) >= 3 and low in needle):
                    if name not in matches:
                        matches.append(name)
            if _close_matches is not None and len(matches) < 5:
                by_lower = {}
                for name in names:
                    by_lower.setdefault(name.lower(), name)
                for low in _close_matches(needle, list(by_lower), n=5, cutoff=0.55):
                    name = by_lower[low]
                    if name not in matches:
                        matches.append(name)
        hint = f". Did you mean: {', '.join(matches[:5])}?" if matches else ""
        raise ValueError(f"Parameter not found: {parameter}{hint}")

    @staticmethod
    def _check_automation_target(device_index, parameter, send_index):
        if send_index is None:
            if device_index is None or parameter is None:
                raise ValueError("Missing required parameter: device_index and parameter, or send_index")
        elif device_index is not None or parameter is not None:
            raise ValueError("Use either send_index or device_index and parameter, not both")

    def _automation_target(self, track_index, device_index, parameter, send_index):
        """Return (parameter object, result labels) for a device parameter or a send."""
        self._check_automation_target(device_index, parameter, send_index)
        if send_index is None:
            device = self._get_device(track_index, device_index)
            param = self._resolve_parameter(device, parameter)
            return param, {"parameter": param.name, "device": device.name}
        sends = self._get_track(track_index).mixer_device.sends
        if type(send_index) is not int or not 0 <= send_index < len(sends):
            raise IndexError("Send index out of range")
        param = sends[send_index]
        return param, {"parameter": param.name, "send_index": send_index}

    @staticmethod
    def _automation_clip_end(clip):
        # end_marker is the authoritative clip boundary. loop_end and length
        # are fallbacks for older proxies, not reasons to extend past it.
        for name in ("end_marker", "loop_end", "length"):
            value = getattr(clip, name, None)
            if value is not None:
                end = _automation_number(value, "clip end")
                if end <= 0:
                    raise ValueError("clip end must be positive")
                return end
        raise ValueError("Cannot determine the clip's finite end")

    def _write_automation(self, track_index, clip_index, device_index, parameter, points,
                          mode="points", step_length=AUTOMATION_RAMP_STEP, send_index=None):
        try:
            clip = self._get_clip(track_index, clip_index)
            param, target = self._automation_target(track_index, device_index, parameter, send_index)
            steps = _automation_steps(points, mode, step_length, self._automation_clip_end(clip),
                                      (float(param.min), float(param.max)))
            if not steps:
                raise ValueError("Automation must contain a positive-duration step inside the clip")
            if not getattr(param, "is_enabled", True):
                raise ValueError("Parameter is disabled; no automation changed")
            if not all(callable(getattr(clip, name, None)) for name in
                       ("automation_envelope", "clear_envelope", "create_automation_envelope")):
                raise ValueError("This Live build cannot create an automation envelope")
            previous = clip.automation_envelope(param)
            if previous is not None and not callable(getattr(previous, "insert_step", None)):
                raise ValueError("This Live envelope does not support insert_step; no automation changed")
            if getattr(param, "is_quantized", False):
                if mode == "ramp" or any(float(point["value"]) != int(point["value"]) for point in points):
                    raise ValueError("Quantized parameters require integer points mode values; no automation changed")
            start_value = steps[0][2] if steps[0][0] == 0 else None
            if start_value is not None and self._live_version() != "12.4.16":
                raise CommandFailure("Beat-zero automation is verified only on Live 12.4.16; no edit made",
                                     {"may_have_applied": False, "envelope_cleared": False})
            prior_value = float(param.value)
            prior_automation_state = int(getattr(param, "automation_state", 0))
            if start_value is not None and prior_automation_state != 0:
                raise ValueError("Beat-zero writes require inactive, non-overridden automation; stop playback and inspect automation_state before retrying. No automation changed")
            command_deadline = getattr(self, "_command_deadline", None)
            if command_deadline is not None and time.monotonic() >= command_deadline - 0.1:
                raise CommandFailure("Insufficient reply time for automation; no edit made",
                                     {"may_have_applied": False, "envelope_replaced": False})
        except CommandFailure:
            raise
        except Exception as exc:
            raise CommandFailure(str(exc), {"may_have_applied": False, "envelope_cleared": False})
        # insert_step returns the old value at its exact left boundary. Starting
        # the first step just before beat zero establishes the requested value at
        # zero without touching the stopped/manual parameter. Keep the original
        # right boundary and every other step unchanged. Native Live Undo closes
        # across callbacks, so creation and insertion must stay in this callback.
        boundary_lead = min(steps[0][1], 1e-6) if start_value is not None else 0.0
        own_undo = not getattr(self, "_batch_call", False)
        if own_undo:
            self._song.begin_undo_step()
        envelope_cleared = False
        try:
            try:
                self._song.view.detail_clip = clip
            except Exception:
                pass
            clip.clear_envelope(param)
            envelope_cleared = True
            env = clip.automation_envelope(param)
            if env is None:
                env = clip.create_automation_envelope(param)
            if env is None or not hasattr(env, "insert_step"):
                raise ValueError("Automation envelope unavailable after clearing; inspect Live and Undo")
            for index, (t, duration, value) in enumerate(steps):
                if index == 0 and boundary_lead:
                    t, duration = -boundary_lead, duration + boundary_lead
                env.insert_step(t, duration, value)
            settled = None
            readback_error = None
            if start_value is not None and callable(getattr(env, "value_at_time", None)):
                try:
                    tolerance = 1e-5 * max(1.0, abs(float(param.max)), abs(float(param.min)))
                    observed = _automation_number(env.value_at_time(0.0), "beat-zero readback")
                    settled = abs(observed - start_value) <= tolerance
                except Exception as exc:
                    readback_error = str(exc)
            result = {**target, "mode": mode,
                      "point_count": len(points), "step_count": len(steps),
                      "start_value_set": None, "start_value_requested": start_value,
                      "start_settled": settled, "boundary_lead_beats": boundary_lead,
                      "manual_value_changed": float(param.value) != prior_value,
                      "prior_value": prior_value, "prior_automation_state": prior_automation_state,
                      "automation_state": int(getattr(param, "automation_state", 0)),
                      "start": steps[0][0], "end": max(t + d for t, d, _ in steps)}
            if start_value is not None and settled is not True:
                result["warning"] = "Beat-zero readback is unconfirmed; inspect playback. The edit was not retried."
                if readback_error:
                    result["warning"] += " Readback unavailable: " + readback_error
            return result
        except Exception as exc:
            raise CommandFailure(str(exc), {"may_have_applied": True,
                "envelope_cleared": envelope_cleared,
                "recovery_hint": "Inspect the envelope and native Undo history before retrying; the previous envelope may have been cleared."})
        finally:
            if own_undo:
                self._song.end_undo_step()

    def _read_automation(self, track_index, clip_index, device_index, parameter,
                         times=None, start=None, end=None, step=None, send_index=None):
        clip = self._get_clip(track_index, clip_index)
        param, target = self._automation_target(track_index, device_index, parameter, send_index)
        requested = _automation_sample_times(times, start, end, step, self._automation_clip_end(clip))
        result = {**target,
                  "min": float(param.min), "max": float(param.max), "current_value": float(param.value)}
        env = clip.automation_envelope(param)
        if env is None:
            result.update(has_envelope=False, samples=[])
            return result
        if not hasattr(env, "value_at_time"):
            raise ValueError("AutomationEnvelope.value_at_time is not available in this Live version")
        samples = []
        for t in requested:
            value = _automation_number(env.value_at_time(t), "envelope value")
            sample = {"time": t, "value": value}
            try:
                sample["display"] = str(param.str_for_value(value))
            except Exception:
                pass
            samples.append(sample)
        result.update(has_envelope=True, samples=samples)
        return result


    def _clear_automation(self, track_index, clip_index, device_index, parameter, send_index=None):
        try:
            clip = self._get_clip(track_index, clip_index)
            param, _ = self._automation_target(track_index, device_index, parameter, send_index)
        except Exception as exc:
            raise CommandFailure(str(exc), {"may_have_applied": False})
        clip.clear_envelope(param)
        return {"cleared": True, "parameter": param.name}

    # -- locators --
    def _create_locator(self, name, target=None):
        # Cue creation reads the playhead. A moving playhead cannot be pinned to
        # an exact requested beat without changing playback, so fail before edits.
        if self._song.is_playing:
            raise CommandFailure(
                "Stop playback before placing an exact locator",
                {"may_have_applied": False},
            )
        target = float(self._song.current_song_time if target is None else target)
        seek = self._set_current_song_time(target)
        def start(finish):
            def after_seek(result=None, error=None):
                if error or not result["confirmed"]:
                    finish(error=error or ValueError("Seek not confirmed; no locator created"))
                    return
                try:
                    if self._song.is_playing or abs(float(self._song.current_song_time) - target) > 0.001:
                        raise ValueError("Playhead changed before locator creation")
                    existing = next((cue for cue in self._song.cue_points if abs(cue.time - target) < 0.001), None)
                    created = existing is None
                    if created:
                        self._song.set_or_delete_cue()
                    def read():
                        cue = next((cue for cue in self._song.cue_points if abs(cue.time - target) < 0.001), None)
                        if cue is not None and name:
                            cue.name = name
                        return {"time": target, "name": cue.name if cue else None,
                                "created": created if cue else None, "found": cue is not None}
                    self._later_readback(read, lambda state: state["found"], {"time": target, "name": name}).start(finish)
                except Exception as exc:
                    finish(error=exc)
            seek.start(after_seek)
        return _Deferred(start)

    # -- scenes --
    def _fire_scene(self, scene_index):
        self._get_scene(scene_index).fire()
        return {"fired": scene_index}

    def _set_scene_name(self, scene_index, name):
        scene = self._get_scene(scene_index)
        scene.name = name
        return {"name": scene.name}

    # -- transport / meter / loop --
    def _set_time_signature(self, numerator, denominator):
        self._song.signature_numerator = int(numerator)
        self._song.signature_denominator = int(denominator)
        return {"numerator": self._song.signature_numerator,
                "denominator": self._song.signature_denominator}

    def _set_loop(self, start, length, enabled):
        try:
            start, length, enabled = float(start), float(length), bool(enabled)
            if not math.isfinite(start) or start < 0 or not math.isfinite(length) or length <= 0:
                raise ValueError("start must be finite >= 0 and length must be finite > 0")
        except Exception as exc:
            raise CommandFailure(str(exc), {"may_have_applied": False})
        prev = {
            "loop_start": self._safe_song_property("loop_start", float, None),
            "loop_length": self._safe_song_property("loop_length", float, None),
        }
        # Shrink loop_length before moving loop_start forward so intermediate
        # loop_start + loop_length never exceeds song_length; conversely move
        # loop_start first when keeping or growing loop_length.
        if prev["loop_length"] is not None and length < prev["loop_length"]:
            steps = [("loop_length", length), ("loop_start", start), ("loop", enabled)]
        else:
            steps = [("loop_start", start), ("loop_length", length), ("loop", enabled)]
        applied = []
        try:
            for attr, val in steps:
                setattr(self._song, attr, val)
                applied.append(attr)
        except Exception as exc:
            restored = True
            for attr in reversed(applied):
                old_val = prev.get(attr)
                if old_val is None:
                    restored = False
                    continue
                try:
                    setattr(self._song, attr, old_val)
                except Exception:
                    restored = False
            raise CommandFailure(
                str(exc),
                {"may_have_applied": bool(applied) and not restored},
            )
        if getattr(self, "_batch_call", False):
            return {"loop_start": float(self._song.loop_start),
                    "loop_length": float(self._song.loop_length),
                    "loop": bool(self._song.loop)}
        requested = {"loop_start": start, "loop_length": length, "loop": enabled}

        def read():
            return {
                "loop_start": float(self._song.loop_start),
                "loop_length": float(self._song.loop_length),
                "loop": bool(self._song.loop),
            }

        def matches(state):
            return (
                state["loop"] == enabled
                and abs(state["loop_start"] - start) <= 1e-3
                and abs(state["loop_length"] - length) <= 1e-3
            )

        return self._later_readback(read, matches, requested)

    def _set_clip_loop(self, track_index, clip_index, params):
        clip = self._get_clip(track_index, clip_index)
        applied = {}
        if "looping" in params:
            clip.looping = bool(params["looping"])
            applied["looping"] = clip.looping
        for start_key, end_key, start_attr, end_attr in (
            ("start", "end", "loop_start", "loop_end"),
            ("start_marker", "end_marker", "start_marker", "end_marker"),
        ):
            has_start, has_end = start_key in params, end_key in params
            # Shifting a range forward past its old end requires extending end first.
            if has_start and has_end and float(params[end_key]) > float(getattr(clip, end_attr)):
                setattr(clip, end_attr, float(params[end_key]))
                setattr(clip, start_attr, float(params[start_key]))
            else:
                if has_start:
                    setattr(clip, start_attr, float(params[start_key]))
                if has_end:
                    setattr(clip, end_attr, float(params[end_key]))
            if has_start:
                applied[start_attr] = getattr(clip, start_attr)
            if has_end:
                applied[end_attr] = getattr(clip, end_attr)
        return applied

    # -- device enable / master+return device loading --
    def _set_device_enabled(self, track_index, device_index, enabled, track_type="track"):
        device = self._get_device(track_index, device_index, track_type)
        device.parameters[0].value = 1.0 if enabled else 0.0
        return {"device": device.name, "enabled": bool(enabled)}

    def _load_uri_onto_track(self, track_index, item_uri, device_index=None, track_type="track"):
        """Select a track, load a browser item by URI, and optionally position it."""
        track = self._resolve_track(track_index, track_type)
        app = self.application()
        item = self._find_browser_item_by_uri(app.browser, item_uri)
        if not item:
            raise CommandFailure(
                f"Browser item with URI '{item_uri}' not found", {"may_have_applied": False}
            )
        if not item.is_loadable:
            raise CommandFailure(
                "Browser item is not loadable: " + item_uri, {"may_have_applied": False}
            )
        before_devices = list(getattr(track, "devices", ()))
        if device_index is not None:
            if type(device_index) is not int or device_index < -1:
                raise CommandFailure(
                    "device_index must be -1 or a non-negative integer",
                    {"may_have_applied": False},
                )
            if not callable(getattr(self._song, "move_device", None)):
                raise CommandFailure(
                    "load_browser_item with device_index requires Ableton Live 12.3+ runtime API support",
                    {"may_have_applied": False},
                )
            if device_index != -1 and device_index > len(before_devices):
                raise CommandFailure(
                    f"device_index {device_index} out of range (-1 or 0..{len(before_devices)})",
                    {"may_have_applied": False},
                )
        self._song.view.selected_track = track
        try:
            app.browser.load_item(item)
        except Exception:
            getattr(self, "_uri_cache", {}).pop(item_uri, None)
            raise
        after_devices = list(getattr(track, "devices", ()))
        remaining = list(before_devices)
        added = []
        for i, dev in enumerate(after_devices):
            matched_pos = None
            for j, old in enumerate(remaining):
                try:
                    if dev == old:
                        matched_pos = j
                        break
                except (RuntimeError, ReferenceError):
                    continue
            if matched_pos is not None:
                remaining.pop(matched_pos)
            else:
                added.append(i)
        loaded_index = added[0] if len(added) == 1 else None
        if device_index is not None:
            if loaded_index is None:
                raise CommandFailure(
                    f"Loaded '{item.name}', but no single newly added device was found to move to index {device_index}",
                    {"may_have_applied": True, "loaded": True, "item_name": item.name},
                )
            dest = len(after_devices) - 1 if device_index == -1 else min(device_index, len(after_devices) - 1)
            if loaded_index != dest:
                try:
                    moved = self._move_device(
                        track_index, loaded_index, track_index, dest,
                        src_track_type=track_type, dst_track_type=track_type,
                    )
                    loaded_index = moved["new_index"]
                except Exception as exc:
                    raise CommandFailure(
                        f"Loaded '{item.name}' at index {loaded_index}, but moving to index {device_index} failed: {exc}",
                        {
                            "may_have_applied": True,
                            "loaded": True,
                            "item_name": item.name,
                            "device_index": loaded_index,
                        },
                    )
        if track_type == "return":
            result = {"loaded": True, "item_name": item.name, "return": track_index}
        elif track_type == "master":
            result = {"loaded": True, "item_name": item.name, "track": "master"}
        else:
            result = {"loaded": True, "item_name": item.name, "track_name": track.name, "uri": item_uri}
        if loaded_index is not None:
            result["device_index"] = loaded_index
        return result

    def _load_device_to_return(self, return_index, item_uri, device_index=None):
        return self._load_uri_onto_track(return_index, item_uri, device_index=device_index, track_type="return")

    def _load_device_to_master(self, item_uri, device_index=None):
        return self._load_uri_onto_track(0, item_uri, device_index=device_index, track_type="master")

    # -- note-level editing --
    def _edit_notes(self, track_index, clip_index, add, remove):
        add = self._prepare_events(add, "add")
        remove = self._prepare_events(remove, "remove")
        clip = self._get_clip(track_index, clip_index)
        if not clip.is_midi_clip:
            raise Exception("Not a MIDI clip")
        if (hasattr(clip, "remove_notes_extended")
                and hasattr(clip, "add_new_notes")
                and hasattr(clip, "get_notes_extended")):
            # Targeted O(adds+removes) edit - no full rewrite.
            specs = tuple(self._make_note_spec(n) for n in add)
            removed = 0
            for rm in remove:
                pitch, start = int(rm["pitch"]), float(rm["start_time"])
                before = len(clip.get_notes_extended(pitch, 1, start - 1e-3, 2e-3))
                clip.remove_notes_extended(pitch, 1, start - 1e-3, 2e-3)
                removed += before
            if add:
                clip.add_new_notes(specs)
            all_notes = (
                clip.get_all_notes_extended()
                if hasattr(clip, "get_all_notes_extended")
                else clip.get_notes_extended(0, 128, -(2 ** 14), 2 ** 15)
            )
            return {"note_count": len(all_notes), "added": len(add), "removed": removed}
        # legacy fallback: read-filter-rewrite
        existing = self._read_all_notes(clip)

        def matches(note, rm):
            return (abs(note["start_time"] - rm["start_time"]) < 1e-3
                    and note["pitch"] == rm["pitch"])

        kept = [n for n in existing if not any(matches(n, rm) for rm in remove)]
        removed = len(existing) - len(kept)
        kept.extend(add)
        self._replace_all_notes(clip, kept)
        return {"note_count": len(kept), "added": len(add), "removed": removed}

    # -- undo / redo --
    def _undo(self):
        before = self._safe_song_property("can_undo", bool, None)
        action = self._song.undo() if before is not False else None
        return {"undone": before, "action": str(action) if action is not None else None,
                "can_undo_before": before,
                "can_undo": self._safe_song_property("can_undo", bool, None),
                "can_redo": self._safe_song_property("can_redo", bool, None)}

    def _redo(self):
        before = self._safe_song_property("can_redo", bool, None)
        action = self._song.redo() if before is not False else None
        return {"redone": before, "action": str(action) if action is not None else None,
                "can_redo_before": before,
                "can_undo": self._safe_song_property("can_undo", bool, None),
                "can_redo": self._safe_song_property("can_redo", bool, None)}

    # -- colors --
    @staticmethod
    def _validate_color(color_index):
        ci = int(color_index)
        if not 0 <= ci <= 69:
            raise ValueError("color_index must be 0-69 (Live's 70-color palette)")
        return ci

    def _set_track_color(self, track_index, color_index, track_type="track"):
        ci = self._validate_color(color_index)
        self._resolve_track(track_index, track_type).color_index = ci
        return {"color_index": ci}

    def _set_clip_color(self, track_index, clip_index, color_index):
        ci = self._validate_color(color_index)
        self._get_clip(track_index, clip_index).color_index = ci
        return {"color_index": ci}

    def _duplicate_track(self, track_index):
        self._get_track(track_index)
        before_ids = set(self._snapshot_track_ids(list(self._song.tracks)))
        self._song.duplicate_track(track_index)
        tracks = list(self._song.tracks)
        after_ids = self._snapshot_track_ids(tracks)
        result = {"track_count": len(tracks)}
        added = [i for i, tid in enumerate(after_ids) if tid not in before_ids]
        if added:
            new_idx = added[0]
            result["index"] = new_idx
            result["name"] = getattr(tracks[new_idx], "name", None)
            result["id"] = after_ids[new_idx]
        return result

    # MCP tool names that differ from wire command names - batch accepts both.
    _BATCH_ALIASES = {
        "clip_operation": "clip_op",
        "duplicate_to_arrangement": "duplicate_session_clip_to_arrangement",
        "set_arrangement_time": "set_current_song_time",
        "load_instrument_or_effect": "load_browser_item",
        "save_set": "try_save_project",
        "batch_commands": "batch",
    }

    # Operations that cannot truthfully fit a synchronous undo group.
    _BATCH_EXCLUDED = {"batch", "create_locator", "try_save_project", "get_recording_bounds", "undo", "redo",
                       "start_playback", "stop_playback", "set_current_song_time",
                       "continue_playing", "jump_by", "jump_to_cue", "jump_to_locator",
                       "search_browser", "get_session_notes"}

    @classmethod
    def _validate_batch_values(cls, params, ctype=None):
        """Static validation only: object existence is checked at execution time."""
        numeric = {"time", "start", "end", "length", "destination_time", "region_start",
                   "region_length", "tempo", "volume", "pan", "amount", "beats",
                   "loop_start", "loop_end", "start_marker", "end_marker", "gain",
                   "pitch_fine", "pitch_coarse", "record_length"}
        toggles = {"enabled", "arm", "mute", "solo", "folded", "looping", "warping", "editor_open"}
        strings = {"name", "item_uri", "path", "field", "display_name", "scale_name", "op", "grid",
                   "expected_track_id", "device_name", "preset_name", "track_type", "src_track_type", "dst_track_type"}
        nullable = {"groove_index", "root_note", "scale_name", "record_length",
                    "rack_index", "chain_index", "chain_device_index", "in_note", "out_note",
                    "choke_group", "preset_index", "preset_name", "editor_open"}
        if ctype == "rack_variation":
            nullable.add("index")
        if ctype == "insert_rack_chain":
            nullable.add("name")
        if ctype in ("load_browser_item", "load_device_to_return", "load_device_to_master"):
            nullable.add("device_index")
        for key, value in params.items():
            if value is None:
                if key in nullable:
                    continue
                raise ValueError(key + " cannot be null")
            if key.endswith("_index") or key in ("index", "src_track", "src_scene", "dst_track", "dst_scene"):
                allow_append = (
                    key == "index"
                    or (ctype in ("insert_device", "load_browser_item", "load_device_to_return", "load_device_to_master") and key == "device_index")
                    or (ctype == "move_device" and key == "dst_device_index")
                    or (ctype == "insert_rack_chain" and key == "chain_index")
                )
                minimum = -1 if allow_append else 0
                if type(value) is not int or value < minimum:
                    raise ValueError(key + " must be an integer >= " + str(minimum))
            if key in toggles and type(value) is not bool:
                raise ValueError(key + " must be a boolean")
            if key in strings and not isinstance(value, str):
                raise ValueError(key + " must be a string")
            if key in ("device_name", "preset_name") and not value.strip():
                raise ValueError(key + " must be a non-empty string")
            if key in ("track_type", "src_track_type", "dst_track_type") and value not in ("track", "return", "master"):
                raise ValueError(key + " must be 'track', 'return', or 'master'")
            if (
                key == "track_type"
                and value == "master"
                and ctype in (
                    "set_track_name",
                    "set_track_color",
                    "set_track_volume",
                    "set_track_pan",
                    "set_track_mute",
                    "set_track_solo",
                )
            ):
                raise ValueError(ctype + " does not support track_type='master'")
            if key == "parameter" and not (isinstance(value, str) or type(value) is int and value >= 0):
                raise ValueError("parameter must be a name or nonnegative integer")
            if key in numeric or (key == "value" and not isinstance(value, str)):
                if type(value) not in (int, float) or not math.isfinite(value):
                    raise ValueError(key + " must be a finite number")
            if key in ("length", "region_length", "record_length") and value <= 0:
                raise ValueError(key + " must be positive")
            if key in ("pitch", "transposition_amount", "warp_mode") and type(value) is not int:
                raise ValueError(key + " must be an integer")
            if key in ("time", "start", "destination_time", "region_start", "loop_start", "loop_end", "start_marker", "end_marker") and value < 0:
                raise ValueError(key + " cannot be negative")
            ranges = {"tempo": (20, 999), "volume": (0, 1), "pan": (-1, 1),
                      "amount": (0, 1), "color_index": (0, 69), "root_note": (0, 11),
                      "state": (0, 2), "assign": (0, 2), "note": (0, 127),
                      "in_note": (0, 127), "out_note": (0, 127), "choke_group": (0, 16),
                      "numerator": (1, 99), "denominator": (1, 16)}
            if key in ranges:
                low, high = ranges[key]
                if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
                    raise ValueError(key + " must be in " + str((low, high)))
            if key in ("state", "assign", "note", "in_note", "out_note", "choke_group", "numerator", "denominator", "color_index", "root_note") and type(value) is not int:
                raise ValueError(key + " must be an integer")
        if "denominator" in params and params["denominator"] not in (1, 2, 4, 8, 16):
            raise ValueError("denominator must be 1, 2, 4, 8 or 16")
        for start, end in (("start", "end"), ("start_marker", "end_marker")):
            if start in params and end in params and params[start] >= params[end]:
                raise ValueError(end + " must be after " + start)
        for key in ("notes", "add", "remove"):
            if key in params:
                cls._prepare_events(params[key], key)

    def _normalize_batch_command(self, command):
        if not isinstance(command, dict) or not isinstance(command.get("type"), str):
            raise ValueError("Each command must be an object with a string type")
        original = command["type"]
        ctype = self._BATCH_ALIASES.get(original, original)
        if ctype not in self._ALL_COMMANDS:
            raise ValueError("Unknown or composite batch command: " + original)
        if ctype in self._BATCH_EXCLUDED:
            raise ValueError(original + " is not supported in a batch; use the standalone tool")
        params = command.get("params", {})
        if not isinstance(params, dict):
            raise ValueError("Command params must be an object")
        params = dict(params)
        if ctype in ("load_browser_item", "load_device_to_return", "load_device_to_master") and "uri" in params:
            uri = params.pop("uri")
            if "item_uri" in params and params["item_uri"] != uri:
                raise ValueError("Conflicting uri and item_uri")
            params["item_uri"] = uri
        if ctype == "clip_op":
            nested = params.pop("params", {})
            if not isinstance(nested, dict):
                raise ValueError("clip_op.params must be an object")
            nested = dict(nested)
            for key in ("region_start", "region_length", "destination_time", "pitch", "transposition_amount"):
                if key in params:
                    value = params.pop(key)
                    if key in nested and nested[key] != value:
                        raise ValueError("Conflicting clip region argument: " + key)
                    nested[key] = value
            if params.get("op") not in ("duplicate_loop", "crop", "duplicate_region"):
                raise ValueError("Unsupported clip operation")
            allowed = {"region_start", "region_length", "destination_time", "pitch", "transposition_amount"} if params["op"] == "duplicate_region" else set()
            if set(nested) - allowed:
                raise ValueError("Unsupported clip region argument(s): " + ", ".join(sorted(set(nested) - allowed)))
            if params["op"] == "duplicate_region":
                for key in ("region_start", "region_length", "destination_time"):
                    if key not in nested:
                        raise ValueError("Missing region argument: " + key)
            self._validate_batch_values(nested)
            params["params"] = nested
        automation = ctype in ("write_automation", "read_automation")
        if automation:
            common = {k: v for k, v in params.items() if k not in ("points", "mode", "step_length", "times", "start", "end", "step")}
            self._validate_batch_values(common, ctype=ctype)
            if ctype == "write_automation":
                _automation_steps(params.get("points"), params.get("mode", "points"), params.get("step_length", AUTOMATION_RAMP_STEP))
                if params["points"][0]["time"] == 0:
                    raise ValueError("Beat-zero automation writes require the standalone tool, outside a batch")
            else:
                _automation_sample_times(params.get("times"), params.get("start"), params.get("end"), params.get("step"))
        else:
            self._validate_batch_values(params, ctype=ctype)
        if automation or ctype == "clear_automation":
            self._check_automation_target(params.get("device_index"), params.get("parameter"),
                                          params.get("send_index"))
        # Bind exactly the same dispatch lambda as execution, but to a probe
        # whose methods have no Live access. Required-argument checks cannot drift.
        probe = _ProbeParams(params)
        self._ALL_COMMANDS[ctype](_BatchProbe(), probe)
        extra = {"expected_track_id"}
        if ctype == "set_clip_loop":
            extra.update(("start", "end", "looping", "start_marker", "end_marker"))
        if ctype == "set_clip_audio":
            extra.update(("gain", "pitch_coarse", "pitch_fine", "warping", "warp_mode"))
        unknown = set(params) - probe.consumed - extra
        if unknown:
            raise ValueError("Unsupported parameter(s): " + ", ".join(sorted(unknown)))
        if "value" in params and "parameter" not in params and type(params["value"]) not in (int, float):
            raise ValueError("value must be numeric for this command")
        if ctype == "rack_variation" and params.get("action") not in ("store", "recall", "randomize"):
            raise ValueError("Unsupported rack variation action")
        if ctype == "quantize_clip" and params.get("grid", "sixteenth") not in self._Q_BASE:
            raise ValueError("Unsupported quantize grid")
        if ctype in ("set_track_routing", "set_device_routing") and params.get("field") not in self._ROUTING_FIELDS:
            raise ValueError("Unsupported routing field")
        if ctype == "set_device_routing" and params.get("field") not in ("input_routing_type", "input_routing_channel"):
            raise ValueError("Device routing supports input fields only")
        if "expected_track_id" in params and params.get("track_type", "track") != "track":
            raise ValueError("expected_track_id is only supported for regular tracks")
        if ctype == "set_simpler_playback_mode" and (
            type(params.get("mode")) is not int or params.get("mode") not in (0, 1, 2)
        ):
            raise ValueError("Simpler mode must be 0, 1 or 2")
        if ctype in ("get_device_parameters", "set_simpler_playback_mode", "replace_simpler_sample") and (
            (params.get("chain_index") is None) != (params.get("chain_device_index") is None)
        ):
            raise ValueError("Pass both chain_index and chain_device_index to target a chain device")
        if ctype == "insert_device" and (params.get("rack_index") is None) != (params.get("chain_index") is None):
            raise ValueError("Provide both rack_index and chain_index when inserting into a rack chain")
        if ctype == "set_plugin_state":
            if params.get("preset_index") is None and params.get("preset_name") is None and params.get("editor_open") is None:
                raise ValueError("Provide preset_index, preset_name, or editor_open")
            if params.get("preset_index") is not None and params.get("preset_name") is not None:
                raise ValueError("Provide either preset_index or preset_name, not both")
        return {"type": ctype, "original_type": original, "params": params}

    # Single native assignments with observed one-action Undo behavior. A batch
    # containing different native actions can split even within one callback;
    # begin_undo_step is not a transaction/merge API on Live 12.4.16.
    _SINGLE_UNDO_COMMANDS = frozenset((
        "set_track_name", "set_track_pan", "set_device_parameter",
    ))

    def _batch(self, commands, require_single_undo=False):
        """Preflight then sequence commands; native Undo grouping is not atomic."""
        if type(require_single_undo) is not bool:
            raise CommandFailure("require_single_undo must be a boolean", {"may_have_applied": False})
        if not isinstance(commands, list) or not 1 <= len(commands) <= 128:
            raise CommandFailure("Batch must contain 1 to 128 commands", {"may_have_applied": False})
        normalized = []
        for index, command in enumerate(commands):
            try:
                normalized.append(self._normalize_batch_command(command))
            except Exception as exc:
                raise CommandFailure(f"Batch preflight failed at step {index + 1}: {exc}",
                                     {"phase": "preflight", "failed_index": index,
                                      "failed_step": index + 1, "completed_count": 0,
                                      "completed_results": [], "command": command,
                                      "may_have_applied": False})
        mutations = [c for c in normalized if c["type"] in self._MUTATING_COMMANDS]
        if require_single_undo and (len(mutations) > 1 or any(
                c["type"] not in self._SINGLE_UNDO_COMMANDS for c in mutations)):
            raise CommandFailure(
                "This batch cannot guarantee a single native Undo. No edits were made. "
                "Use one supported mutation or explicitly accept native multi-step Undo.",
                {"phase": "preflight", "completed_count": 0, "completed_results": [],
                 "may_have_applied": False, "single_undo_supported": False,
                 "supported_mutations": sorted(self._SINGLE_UNDO_COMMANDS)})
        undo_probe = None
        undo_before = None
        if require_single_undo and mutations:
            mtype = mutations[0]["type"]
            target = mutations[0]["params"]
            try:
                if mtype == "set_track_name":
                    undo_track = self._resolve_track(target["track_index"], target.get("track_type", "track"))
                    def undo_probe():
                        return undo_track.name
                else:
                    if mtype == "set_track_pan":
                        parameter = self._resolve_track(target["track_index"], target.get("track_type", "track")).mixer_device.panning
                        if getattr(parameter, "automation_state", None) != 0:
                            raise ValueError("Strict Undo pan edits require inactive automation")
                    else:
                        device = self._get_device(
                            target["track_index"], target["device_index"], target.get("track_type", "track")
                        )
                        parameter = self._resolve_parameter(device, target["parameter"])
                        if (getattr(device, "class_name", None) != "StereoGain"
                                or parameter.name not in ("Gain", "Output")
                                or getattr(parameter, "automation_state", None) != 0
                                or not getattr(parameter, "is_enabled", False)
                                or getattr(parameter, "is_quantized", True)):
                            raise ValueError("Strict Undo parameter edits require native Utility Gain/Output with inactive automation")
                    def undo_probe():
                        return parameter.value
                undo_before = undo_probe()
            except Exception as exc:
                raise CommandFailure(str(exc) + "; no edit made", {
                    "phase": "preflight", "completed_count": 0, "completed_results": [],
                    "may_have_applied": False, "single_undo_supported": False})
        undo_info = {
            "policy": "single_action" if require_single_undo else "native",
            "max_steps": 1 if require_single_undo else None,
            "mutation_count": len(mutations),
            "undo_step_expected": False if not mutations else None,
            "note": ("When undo_step_expected is false, do not Undo: the value did not change. Native history can merge adjacent edits; inspect state before and after Undo."
                     if require_single_undo else
                     "Live may split this batch into multiple Undo steps. Undo once, inspect state, "
                     "then decide whether another Undo is appropriate; do not blindly replay Undo.")}
        results = []
        self._song.begin_undo_step()
        previous_batch_call = getattr(self, "_batch_call", False)
        self._batch_call = True
        failure = None
        try:
            for index, command in enumerate(normalized):
                try:
                    params = self._guard_target(command["params"])
                    result = self._ALL_COMMANDS[command["type"]](self, params)
                    results.append({"type": command["type"], "original_type": command["original_type"], "result": result})
                    if undo_probe is not None and command["type"] in self._MUTATING_COMMANDS:
                        undo_info["undo_step_expected"] = undo_probe() != undo_before
                except Exception as exc:
                    details = dict(getattr(exc, "details", {}))
                    details.update({"phase": "execution", "failed_index": index,
                                    "failed_step": index + 1, "command": command,
                                    "completed_count": len(results), "completed_results": results,
                                    "undo": undo_info,
                                    "may_have_applied": bool(results) or details.get("may_have_applied", True)})
                    if results:
                        suffix = "Completed edits were not rolled back."
                    elif details["may_have_applied"]:
                        suffix = "The failing step may have partially applied."
                    else:
                        suffix = "No edits were applied."
                    failure = CommandFailure(
                        f"Batch failed at step {index + 1} of {len(commands)}: {exc}. {suffix}", details)
                    raise failure
        finally:
            self._batch_call = previous_batch_call
            try:
                self._song.end_undo_step()
            except Exception:
                if failure is None:
                    raise
        return {"executed": len(results), "results": results, "undo": undo_info}

    # -- browser search by display name --
    _SCAN_TICK_SECONDS = 0.008
    _SCAN_TOTAL_SECONDS = 6.0
    _SCAN_STEPS_PER_TICK = 512
    _BROWSER_NODE_LIMIT = 50000
    _BROWSER_INDEX_TTL = 120.0

    def _search_browser(self, query, category, max_results, refresh=False):
        """Fair traversal across roots with per-root TTL index caching."""
        if type(max_results) is not int or max_results < 0:
            raise ValueError("max_results must be a nonnegative integer")
        if not isinstance(query, str):
            raise ValueError("query must be a string (empty lists loadable items)")
        requested_limit = max_results
        max_results = min(max_results, 1000)
        available, root_errors = self._browser_roots(category=category)
        query_lower = query.lower()
        index_cache = getattr(self, "_browser_index", None)
        if index_cache is None:
            index_cache = {}
            self._browser_index = index_cache
        now = time.monotonic()
        if refresh:
            for root_name in available:
                index_cache.pop(root_name, None)
        cached_roots = []
        uncached_roots = []
        for root_name, root in available.items():
            root_sig = (getattr(root, "uri", None), getattr(root, "name", None))
            entry = None if refresh else index_cache.get(root_name)
            if (
                entry is not None
                and now - entry["ts"] < self._BROWSER_INDEX_TTL
                and entry["root_sig"] == root_sig
            ):
                cached_roots.append((root_name, root, entry))
            else:
                uncached_roots.append((root_name, root))

        matches = []
        reasons = {"unreadable_root"} if root_errors else set()
        cached_visited = 0
        fresh_visited = [0]

        def _append_match(name, uri, is_device, rname):
            entry = {"name": name, "uri": uri, "is_device": is_device}
            if rname == "plugins":
                fmt = _plugin_format_from_uri(uri)
                if fmt is not None:
                    entry["format"] = fmt
            matches.append(entry)

        def _report(cached):
            ordered = list(matches)
            plugin_slots = [i for i, m in enumerate(ordered) if "format" in m]
            if len(plugin_slots) > 1:
                ranked = sorted(
                    (ordered[i] for i in plugin_slots),
                    key=lambda m: _PLUGIN_FORMAT_RANK[m["format"]],
                )
                for slot, item in zip(plugin_slots, ranked):
                    ordered[slot] = item
            return {"query": query, "match_count": len(ordered), "matches": ordered,
                    "visited": cached_visited + fresh_visited[0], "partial": bool(reasons),
                    "limit_reasons": sorted(reasons), "requested_max_results": requested_limit,
                    "max_results": max_results, "cached": cached}

        for root_name, root, entry in cached_roots:
            stale = False
            root_matches = []
            hit_limit = False
            for name_lower, name, uri, is_device, item in entry["items"]:
                if query_lower in name_lower:
                    if len(matches) + len(root_matches) >= max_results:
                        hit_limit = True
                        break
                    if item is not None:
                        try:
                            if getattr(item, "uri", None) != uri:
                                stale = True
                                break
                        except Exception:
                            stale = True
                            break
                    root_matches.append((name, uri, is_device, item))
            if stale:
                index_cache.pop(root_name, None)
                uncached_roots.append((root_name, root))
                continue
            cached_visited += entry["visited"]
            for name, uri, is_device, item in root_matches:
                if item is not None:
                    self._cache_browser_item(item)
                _append_match(name, uri, is_device, root_name)
            if hit_limit:
                reasons.add("result_limit")
                break

        if not uncached_roots or "result_limit" in reasons:
            return _report(True)

        # Each uncached root gets one traversal step at a time; a large Sounds
        # tree cannot consume every tick before Audio Effects gets a chance.
        active = deque((root_name, [(iter((root,)), -1)]) for root_name, root in uncached_roots)
        root_state = {
            root_name: {
                "root_sig": (getattr(root, "uri", None), getattr(root, "name", None)),
                "items": [],
                "visited": 0,
                "clean": True,
            }
            for root_name, root in uncached_roots
        }

        def start(finish):
            deadline = time.monotonic() + self._SCAN_TOTAL_SECONDS
            def on_disconnect():
                finish(error=ConnectionError("AbletonMCP disconnected"))

            def tick():
                tick_end = time.monotonic() + self._SCAN_TICK_SECONDS
                steps = 0
                try:
                    while active and steps < self._SCAN_STEPS_PER_TICK and time.monotonic() < tick_end:
                        if len(matches) >= max_results:
                            reasons.add("result_limit")
                            break
                        if fresh_visited[0] >= self._BROWSER_NODE_LIMIT or time.monotonic() >= deadline:
                            reasons.add("scan_budget")
                            break
                        root_name, stack = active.popleft()
                        iterator, depth = stack[-1]
                        st = root_state[root_name]
                        steps += 1
                        try:
                            child = next(iterator)
                        except StopIteration:
                            stack.pop()
                        except Exception:
                            stack.pop()
                            st["clean"] = False
                            reasons.add("unreadable_item")
                        else:
                            if depth >= 0:
                                fresh_visited[0] += 1
                                st["visited"] += 1
                            try:
                                if depth >= 0 and child.is_loadable:
                                    child_name = child.name
                                    child_lower = child_name.lower()
                                    child_uri = getattr(child, "uri", None)
                                    child_is_device = bool(child.is_device)
                                    st["items"].append(
                                        (child_lower, child_name, child_uri, child_is_device, child)
                                    )
                                    if query_lower in child_lower:
                                        _append_match(
                                            child_name,
                                            self._cache_browser_item(child),
                                            child_is_device,
                                            root_name,
                                        )
                                if depth < 0 or child.is_folder:
                                    if depth >= 8:
                                        st["clean"] = False
                                        reasons.add("depth_limit")
                                    else:
                                        children = child.children
                                        if root_name == "plugins" and depth < 0:
                                            children = sorted(children, key=_plugin_folder_rank)
                                        stack.append((iter(children), depth + 1))
                            except Exception:
                                st["clean"] = False
                                reasons.add("unreadable_item")
                        if stack:
                            active.append((root_name, stack))
                        elif st["clean"]:
                            cached_items = st["items"]
                            if root_name == "plugins":
                                cached_items = sorted(
                                    cached_items,
                                    key=lambda entry: _PLUGIN_FORMAT_RANK.get(
                                        _plugin_format_from_uri(entry[2]), 3
                                    ),
                                )
                            index_cache[root_name] = {
                                "ts": time.monotonic(),
                                "root_sig": st["root_sig"],
                                "items": cached_items,
                                "visited": st["visited"],
                            }
                    if active and time.monotonic() >= deadline:
                        reasons.add("scan_budget")
                    if not active or "scan_budget" in reasons or "result_limit" in reasons:
                        finish(result=_report(False))
                    else:
                        self._schedule_main(tick, on_disconnect=on_disconnect)
                except Exception as exc:
                    finish(error=exc)

            self._schedule_main(tick, on_disconnect=on_disconnect)
        return _Deferred(start)

    # -- recording --
    def _set_track_arm(self, track_index, arm):
        track = self._get_track(track_index)
        if not track.can_be_armed:
            raise Exception(f"Track {track_index} cannot be armed")
        track.arm = bool(arm)
        return {"arm": track.arm}

    def _capture_midi(self):
        self._song.capture_midi()
        return {"captured": True}

    def _set_song_scale(self, root_note, scale_name):
        applied = {}
        if root_note is not None:
            self._song.root_note = int(root_note)
            applied["root_note"] = self._song.root_note
        if scale_name is not None:
            self._song.scale_name = scale_name
            applied["scale_name"] = self._song.scale_name
        return applied

    # -- transport/global extras --
    def _set_metronome(self, enabled):
        self._song.metronome = bool(enabled)
        return {"metronome": self._song.metronome}

    def _stop_all_clips(self):
        self._song.stop_all_clips()
        return {"stopped": True}

    def _back_to_arranger(self):
        self._song.back_to_arranger = False
        return {"back_to_arranger": True}

    def _set_record_mode(self, enabled):
        self._song.record_mode = bool(enabled)
        return {"record_mode": self._song.record_mode}

    def _set_session_record(self, enabled):
        self._song.session_record = bool(enabled)
        return {"session_record": self._song.session_record}

    @staticmethod
    def _meter(track, attr):
        # Live RAISES (not AttributeError) on tracks with MIDI output, so a
        # getattr default won't catch it - return None for "no meter here".
        try:
            return float(getattr(track, attr))
        except Exception:
            return None

    def _get_track_meters(self, track_index):
        track = self._get_track(track_index)
        left = self._meter(track, "output_meter_left")
        if left is None:
            return {"track": track.name, "left": None, "right": None, "peak": None,
                    "note": "track has MIDI output - no audio meters"}
        return {"track": track.name, "left": left,
                "right": self._meter(track, "output_meter_right"),
                "peak": self._meter(track, "output_meter_level")}

    def _get_master_meters(self):
        m = self._song.master_track
        return {"left": self._meter(m, "output_meter_left"),
                "right": self._meter(m, "output_meter_right"),
                "peak": self._meter(m, "output_meter_level")}

    # ── note API helpers (Live 11+ extended API, legacy fallback) ────
    @staticmethod
    def _prepare_events(values, kind):
        """Validate the whole payload before touching Live; keep note defaults."""
        if not isinstance(values, list) or len(values) > 32000:
            raise ValueError(kind + " must be a list of at most 32000 items")
        prepared = []
        ranges = {"pitch": (0, 127), "velocity": (0, 127), "probability": (0, 1),
                  "velocity_deviation": (-127, 127), "release_velocity": (0, 127)}
        for item in values:
            if not isinstance(item, dict):
                raise ValueError(kind + " entries must be objects")
            if kind == "remove":
                event = {key: item.get(key) for key in ("pitch", "start_time")}
            else:
                event = dict(pitch=60, start_time=0.0, duration=0.25, velocity=100, mute=False)
                event.update({key: value for key, value in item.items()
                              if key in event or key in ranges})
            for key, value in event.items():
                if key == "mute":
                    if type(value) is not bool:
                        raise ValueError("mute must be a boolean")
                    continue
                if type(value) not in (int, float) or not math.isfinite(value):
                    raise ValueError(kind + "." + key + " must be a finite number")
                if key in ranges and not ranges[key][0] <= value <= ranges[key][1]:
                    raise ValueError(key + " must be in " + str(ranges[key]))
                if key == "pitch" and int(value) != value:
                    raise ValueError("pitch must be an integer")
                if key == "duration" and value <= 0:
                    raise ValueError("Invalid " + key)
            prepared.append(event)
        return prepared

    @staticmethod
    def _make_note_spec(n):
        import Live
        # _prepare_events supplies validated defaults and optional extended fields.
        kwargs = {key: float(value) for key, value in n.items() if key not in ("pitch", "mute")}
        kwargs.update(pitch=int(n["pitch"]), mute=n["mute"])
        try:
            return Live.Clip.MidiNoteSpecification(**kwargs)
        except TypeError:
            # Never silently discard non-default expression on older builds.
            for field, default in (("probability", 1.0), ("velocity_deviation", 0.0), ("release_velocity", 64.0)):
                if n.get(field, default) == default:
                    kwargs.pop(field, None)
            try:
                return Live.Clip.MidiNoteSpecification(**kwargs)
            except TypeError:
                raise _preflight_error("This Live build cannot preserve extended note expression; no notes replaced")

    @staticmethod
    def _has_extended_expression(note_dicts):
        return any(
            n.get(field, default) != default
            for n in note_dicts
            for field, default in (
                ("probability", 1.0),
                ("velocity_deviation", 0.0),
                ("release_velocity", 64.0),
            )
        )

    def _replace_all_notes(self, clip, note_dicts):
        """Prepare all notes before clearing; legacy set_notes only adds."""
        note_dicts = self._prepare_events(note_dicts, "notes")
        if hasattr(clip, "remove_notes_extended") and hasattr(clip, "add_new_notes"):
            specs = tuple(self._make_note_spec(n) for n in note_dicts)
            clip.remove_notes_extended(0, 128, -(2 ** 14), 2 ** 15)
            clip.add_new_notes(specs)
        else:
            if self._has_extended_expression(note_dicts):
                raise _preflight_error("Legacy note API cannot preserve extended expression; no notes replaced")
            notes = tuple((int(n["pitch"]), float(n["start_time"]), float(n["duration"]),
                           int(n["velocity"]), n["mute"]) for n in note_dicts)
            clip.remove_notes(-(2 ** 14), 0, 2 ** 15, 128)
            clip.set_notes(notes)

    def _read_all_notes(self, clip, max_notes=None):
        """Read notes via the extended API (incl. probability/deviation) when available."""
        if hasattr(clip, "get_all_notes_extended") or hasattr(clip, "get_notes_extended"):
            source = (
                clip.get_all_notes_extended()
                if hasattr(clip, "get_all_notes_extended")
                else clip.get_notes_extended(0, 128, -(2 ** 14), 2 ** 15)
            )
            out = []
            for n in source:
                if max_notes is not None and len(out) >= max_notes:
                    break
                out.append({"pitch": n.pitch, "start_time": n.start_time,
                            "duration": n.duration, "velocity": n.velocity,
                            "mute": n.mute,
                            "probability": getattr(n, "probability", 1.0),
                            "velocity_deviation": getattr(n, "velocity_deviation", 0.0),
                            "release_velocity": getattr(n, "release_velocity", 64.0)})
            return out
        raw = clip.get_notes(0.0, 0, clip.length, 128)
        if max_notes is not None:
            raw = raw[:max_notes]
        return [{"pitch": q[0], "start_time": q[1], "duration": q[2],
                 "velocity": q[3], "mute": q[4]} for q in raw]

    # ── additional commands ──
    def _continue_playing(self):
        self._song.continue_playing()
        return {"continued": True}

    def _set_clip_trigger_quantization(self, value):
        self._song.clip_trigger_quantization = int(value)
        return {"clip_trigger_quantization": int(self._song.clip_trigger_quantization)}

    def _delete_scene(self, scene_index):
        self._get_scene(scene_index)
        self._song.delete_scene(scene_index)
        return {"scene_count": len(self._song.scenes)}

    def _duplicate_scene(self, scene_index):
        self._get_scene(scene_index)
        self._song.duplicate_scene(scene_index)
        return {"scene_count": len(self._song.scenes)}

    def _delete_return_track(self, return_index):
        self._resolve_track(return_index, "return")
        self._song.delete_return_track(return_index)
        return {"return_track_count": len(self._song.return_tracks)}

    def _capture_and_insert_scene(self):
        self._song.capture_and_insert_scene()
        return {"scene_count": len(self._song.scenes)}

    def _get_locators(self):
        return {"locators": [{"index": i, "name": c.name, "time": c.time}
                             for i, c in enumerate(self._song.cue_points)]}

    def _jump_to_locator(self, locator_index):
        cues = self._song.cue_points
        if locator_index < 0 or locator_index >= len(cues):
            raise IndexError("Locator index out of range")
        cue = cues[locator_index]
        cue.jump()
        return {"jumped_to": cue.name, "time": cue.time}

    def _re_enable_automation(self):
        self._song.re_enable_automation()
        return {"re_enabled": True}

    def _tap_tempo(self):
        self._song.tap_tempo()
        return {"tempo": self._song.tempo}

    def _set_groove_amount(self, amount):
        self._song.groove_amount = max(0.0, min(float(amount), 1.0))
        return {"groove_amount": self._song.groove_amount}

    def _set_swing_amount(self, amount):
        self._song.swing_amount = max(0.0, min(float(amount), 1.0))
        return {"swing_amount": self._song.swing_amount}

    def _jump_by(self, beats):
        delta = float(beats)
        if not math.isfinite(delta):
            raise CommandFailure("beats must be a finite number", {"may_have_applied": False})
        target = max(0.0, float(self._song.current_song_time) + delta)
        self._song.jump_by(delta)
        return self._confirm_song_time(target)

    def _jump_to_cue(self, direction):
        before = float(self._song.current_song_time)
        cue_times = sorted(float(c.time) for c in getattr(self._song, "cue_points", ()))
        if int(direction) < 0:
            prev_cues = [t for t in cue_times if t < before - 1e-6]
            self._song.jump_to_prev_cue()
            target = prev_cues[-1] if prev_cues else None
        else:
            next_cues = [t for t in cue_times if t > before + 1e-6]
            self._song.jump_to_next_cue()
            target = next_cues[0] if next_cues else None
        if target is not None:
            return self._confirm_song_time(target)
        return {"current_song_time": float(self._song.current_song_time)}

    def _set_ableton_link(self, enabled):
        self._song.is_ableton_link_enabled = bool(enabled)
        return {"ableton_link_enabled": self._song.is_ableton_link_enabled}

    def _delete_device(self, track_index, device_index, track_type="track"):
        track = self._resolve_track(track_index, track_type)
        if device_index < 0 or device_index >= len(track.devices):
            raise IndexError("Device index out of range")
        track.delete_device(device_index)
        return {"track": track.name, "device_count": len(track.devices)}

    def _create_take_lane(self, track_index):
        track = self._get_track(track_index)
        creator = getattr(track, "create_take_lane", None)
        if not callable(creator):
            raise _preflight_error(
                "create_take_lane requires Ableton Live 12.2+ runtime API support"
            )
        creator()
        return {"track": track.name, "take_lane_count": len(track.take_lanes)}

    def _snapshot_track_ids(self, current_tracks):
        """Stable IDs with linear lookups for stable/hashable Live wrappers."""
        if not hasattr(self, "_snapshot_scope"):
            self._snapshot_scope = uuid.uuid4().hex
            self._snapshot_track_refs = []
            self._snapshot_next_id = 0
        previous = self._snapshot_track_refs
        by_identity = {id(track): (track, identity) for track, identity in previous}
        by_value, unhashable = {}, []
        for track, identity in previous:
            try:
                by_value[track] = identity
            except (TypeError, RuntimeError, ReferenceError):
                unhashable.append((track, identity))
        current = []
        for track in current_tracks:
            exact = by_identity.get(id(track))
            identity = exact[1] if exact is not None and exact[0] is track else None
            if identity is None:
                try:
                    identity = by_value.get(track)
                    candidates = unhashable
                except (TypeError, RuntimeError, ReferenceError):
                    candidates = previous
                if identity is None:
                    for old, old_identity in candidates:
                        try:
                            if track == old:
                                identity = old_identity
                                break
                        except (RuntimeError, ReferenceError):
                            continue
            if identity is None:
                self._snapshot_next_id += 1
                identity = self._snapshot_scope + ":" + str(self._snapshot_next_id)
            current.append((track, identity))
        self._snapshot_track_refs = current
        return [identity for _, identity in current]

    def _get_session_notes(self):
        """Bounded per-clip reads over multiple ticks, with explicit coverage."""
        original_tracks = tuple(self._song.tracks)
        track_ids = self._snapshot_track_ids(original_tracks)
        active = deque((index, track, iter(track.clip_slots)) for index, track in
                       enumerate(original_tracks[:128]) if track.has_midi_input)
        notes, skipped, used = [], [], set()
        counts = {"clips": 0, "slots": 0}
        reasons = set()
        if len(original_tracks) > 128:
            reasons.add("track_limit")
        def start(finish):
            deadline = time.monotonic() + self._SCAN_TOTAL_SECONDS
            def on_disconnect():
                finish(error=ConnectionError("AbletonMCP disconnected"))
            def report():
                return {"notes": notes, "tracks_analyzed": len(used), "clips_analyzed": counts["clips"],
                        "partial": bool(reasons or skipped), "skipped": skipped,
                        "limit_reasons": sorted(reasons),
                        "coverage": "Session MIDI clips; <=128 tracks/clips, 2048 slots and 32000 notes",
                        "consistency": "Per-clip reads across Live ticks; concurrent note edits may be observed"}
            def tick():
                tick_end = time.monotonic() + self._SCAN_TICK_SECONDS
                steps = 0
                try:
                    if self._snapshot_track_ids(tuple(self._song.tracks)) != track_ids:
                        reasons.add("session_changed")
                        finish(result=report())
                        return
                    while active and steps < self._SCAN_STEPS_PER_TICK and time.monotonic() < tick_end:
                        if time.monotonic() >= deadline:
                            reasons.add("scan_budget")
                            break
                        if counts["slots"] >= 2048 or counts["clips"] >= 128 or len(notes) >= 32000:
                            reasons.add("data_limit")
                            break
                        index, track, slots = active.popleft()
                        steps += 1
                        try:
                            slot = next(slots)
                        except StopIteration:
                            continue
                        active.append((index, track, slots))
                        counts["slots"] += 1
                        if not slot.has_clip or not slot.clip.is_midi_clip:
                            continue
                        try:
                            room = 32000 - len(notes)
                            chunk = self._read_all_notes(slot.clip, max_notes=room + 1)
                            notes.extend(chunk[:room])
                            if len(chunk) > room:
                                reasons.add("data_limit")
                            if chunk:
                                used.add(index)
                            counts["clips"] += 1
                        except Exception as exc:
                            skipped.append({"track_index": index, "error": str(exc)})
                    if active and time.monotonic() >= deadline:
                        reasons.add("scan_budget")
                    if not active or reasons.intersection(("scan_budget", "data_limit")):
                        finish(result=report())
                    else:
                        self._schedule_main(tick, on_disconnect=on_disconnect)
                except Exception as exc:
                    finish(error=exc)
            self._schedule_main(tick, on_disconnect=on_disconnect)
        return _Deferred(start)

    def _get_session_snapshot(self):
        song = self._song
        tracks = []
        current_tracks = list(song.tracks)
        identities = self._snapshot_track_ids(current_tracks)
        for i, t in enumerate(current_tracks):
            clips = sum(1 for s in t.clip_slots if s.has_clip)
            vol = None
            try:
                vol = round(t.mixer_device.volume.value, 3)
            except Exception:
                pass
            tracks.append(
                {
                    "index": i,
                    "id": identities[i],
                    "name": t.name,
                    "type": (
                        "midi"
                        if getattr(t, "has_midi_input", False)
                        else "audio"
                        if getattr(t, "has_audio_input", False)
                        else "group"
                    ),
                    "muted": bool(t.mute),
                    "soloed": bool(t.solo),
                    "armed": bool(t.arm) if t.can_be_armed else None,
                    "volume": vol,
                    "clips": clips,
                    "session_clip_count": clips,
                    "devices": [d.name for d in t.devices],
                }
            )
        return {
            "clip_count_scope": "session_slots_only; inspect get_arrangement_clips before deleting a track",
            "snapshot_scope": self._snapshot_scope,
            "tempo": song.tempo,
            "time_signature": f"{song.signature_numerator}/{song.signature_denominator}",
            "is_playing": bool(song.is_playing),
            "track_count": len(song.tracks),
            "scene_count": len(song.scenes),
            "return_tracks": [t.name for t in song.return_tracks],
            "tracks": tracks,
        }

    def _resolve_simpler_device(self, track_index, device_index, chain_index=None, chain_device_index=None):
        if (chain_index is None) != (chain_device_index is None):
            raise CommandFailure(
                "Pass both chain_index and chain_device_index to target a chain device",
                {"may_have_applied": False},
            )
        try:
            if chain_index is not None:
                return self._get_chain_device(track_index, device_index, chain_index, chain_device_index)
            return self._get_device(track_index, device_index)
        except Exception as exc:
            raise CommandFailure(str(exc), {"may_have_applied": False})

    def _set_simpler_playback_mode(self, track_index, device_index, mode,
                                   chain_index=None, chain_device_index=None):
        device = self._resolve_simpler_device(track_index, device_index, chain_index, chain_device_index)
        if not hasattr(device, "playback_mode"):
            raise CommandFailure(f"'{device.name}' is not a Simpler device", {"may_have_applied": False})
        device.playback_mode = int(mode)
        return {"device": device.name, "playback_mode": device.playback_mode}

    def _replace_simpler_sample(self, track_index, device_index, path,
                                chain_index=None, chain_device_index=None):
        device = self._resolve_simpler_device(track_index, device_index, chain_index, chain_device_index)
        has_replace = callable(getattr(device, "replace_sample", None))
        is_simpler = (
            has_replace
            or hasattr(device, "playback_mode")
            or getattr(device, "class_name", None) == "OriginalSimpler"
        )
        if not is_simpler:
            raise CommandFailure(
                f"'{device.name}' is not a Simpler device",
                {"may_have_applied": False},
            )
        version = tuple(int(part) for part in self._live_version().split(".")[:2])
        if version < (12, 4) or not has_replace:
            raise CommandFailure(
                "Sample replacement requires Live 12.4+ and a Simpler exposing replace_sample",
                {"may_have_applied": False},
            )
        if not isinstance(path, str) or not os.path.isabs(path) or not os.path.isfile(path):
            raise CommandFailure(
                "Provide an absolute path to an existing local audio file",
                {"may_have_applied": False},
            )
        device.replace_sample(path)
        sample = getattr(device, "sample", None)
        return {"device": device.name, "requested_path": path,
                "loaded_path": getattr(sample, "file_path", None),
                "note": "Readback may be unavailable; audition and verify in Live."}

    def _get_group_info(self, track_index):
        t = self._get_track(track_index)
        grouped = bool(getattr(t, "is_grouped", False))
        return {
            "name": t.name,
            "is_foldable": bool(t.is_foldable),
            "is_grouped": grouped,
            "fold_state": bool(t.fold_state) if t.is_foldable else None,
            "group_track": t.group_track.name if grouped and t.group_track else None,
        }

    def _set_fold_state(self, track_index, folded):
        t = self._get_track(track_index)
        if not t.is_foldable:
            raise Exception(f"Track '{t.name}' is not a group track")
        t.fold_state = bool(folded)
        return {"name": t.name, "fold_state": bool(t.fold_state)}

    def _try_save_project(self):
        song = self._song
        if not callable(getattr(song, "save_project", None)):
            return {"available": False, "saved": False,
                    "note": "Live's Python API has no save command; save manually in Live (Cmd+S / Ctrl+S)."}
        try:
            song.save_project()
            return {"available": True, "saved": True}
        except Exception as e:
            return {"available": True, "saved": False, "error": str(e)}

    def _get_device_routing(self, track_index, device_index):
        dev = self._get_device(track_index, device_index)
        if not hasattr(dev, "input_routing_type"):
            raise Exception(f"Device '{dev.name}' has no audio input routing (not sidechain-capable)")
        chan = getattr(dev, "input_routing_channel", None)
        return {
            "device": dev.name,
            "input_routing_type": dev.input_routing_type.display_name if dev.input_routing_type else None,
            "available_input_routing_types": [r.display_name for r in dev.available_input_routing_types],
            "input_routing_channel": chan.display_name if chan else None,
            "available_input_routing_channels": [
                c.display_name for c in getattr(dev, "available_input_routing_channels", [])
            ],
        }

    def _set_device_routing(self, track_index, device_index, field, display_name):
        dev = self._get_device(track_index, device_index)
        if field not in ("input_routing_type", "input_routing_channel"):
            raise Exception("field must be input_routing_type or input_routing_channel")
        options = list(getattr(dev, "available_" + field + "s"))
        match = next((o for o in options if o.display_name == display_name), None)
        if match is None:
            raise Exception(
                f"No {field} '{display_name}'. Options: {[o.display_name for o in options]}"
            )
        setattr(dev, field, match)
        return {"device": dev.name, field: getattr(dev, field).display_name}

    def _preview_browser_item(self, item_uri):
        app = self.application()
        browser = getattr(app, "browser", None)
        if browser is None or not hasattr(browser, "preview_item"):
            raise Exception("This Live version's browser does not support preview")
        item = self._find_browser_item_by_uri(browser, item_uri)
        if item is None:
            raise Exception(f"No browser item for uri: {item_uri}")
        try:
            browser.preview_item(item)
        except Exception:
            getattr(self, "_uri_cache", {}).pop(item_uri, None)
            raise
        return {"previewing": item.name}

    def _stop_browser_preview(self):
        browser = getattr(self.application(), "browser", None)
        if browser is not None and hasattr(browser, "stop_preview"):
            browser.stop_preview()
        return {"stopped": True}

    def _get_scale_info(self):
        song = self._song
        return {
            "scale_name": getattr(song, "scale_name", None),
            "root_note": getattr(song, "root_note", None),
            "scale_intervals": list(getattr(song, "scale_intervals", []) or []),
            "scale_mode": bool(getattr(song, "scale_mode", False)),
            "tuning_system": getattr(getattr(song, "tuning_system", None), "name", None),
        }

    def _set_arrangement_overdub(self, enabled):
        self._song.arrangement_overdub = bool(enabled)
        return {"arrangement_overdub": self._song.arrangement_overdub}

    def _set_session_automation_record(self, enabled):
        self._song.session_automation_record = bool(enabled)
        return {"session_automation_record": self._song.session_automation_record}

    def _trigger_session_record(self, record_length):
        if record_length:
            self._song.trigger_session_record(float(record_length))
        else:
            self._song.trigger_session_record()
        return {"triggered": True, "record_length": record_length}

    def _duplicate_clip_to(self, src_track, src_scene, dst_track, dst_scene):
        s = self._get_track(src_track)
        d = self._get_track(dst_track)
        if not (0 <= src_scene < len(s.clip_slots) and 0 <= dst_scene < len(d.clip_slots)):
            raise IndexError("Clip slot index out of range")
        if not s.clip_slots[src_scene].has_clip:
            raise Exception("Source slot has no clip")
        s.clip_slots[src_scene].duplicate_clip_to(d.clip_slots[dst_scene])
        return {"copied": True}

    # ── additional commands ──
    @staticmethod
    def _routing_to_dict(r):
        return {"display_name": r.display_name, "identifier": getattr(r, "identifier", None)}

    _ROUTING_FIELDS = {
        "input_routing_type": "available_input_routing_types",
        "output_routing_type": "available_output_routing_types",
        "input_routing_channel": "available_input_routing_channels",
        "output_routing_channel": "available_output_routing_channels",
    }

    def _get_track_routing(self, track_index):
        t = self._get_track(track_index)
        out = {"monitoring": int(t.current_monitoring_state) if t.can_be_armed else None}
        for field, avail in self._ROUTING_FIELDS.items():
            r = getattr(t, field, None)
            out[field] = self._routing_to_dict(r) if r is not None else None
            out[avail] = [self._routing_to_dict(x) for x in getattr(t, avail, [])]
        return out

    def _set_track_routing(self, track_index, field, display_name):
        t = self._get_track(track_index)
        if field not in self._ROUTING_FIELDS:
            raise ValueError(f"field must be one of {sorted(self._ROUTING_FIELDS)}")
        options = getattr(t, self._ROUTING_FIELDS[field])
        for cand in options:
            if cand.display_name == display_name:
                setattr(t, field, cand)
                return {field: cand.display_name}
        names = [c.display_name for c in options]
        raise ValueError(f"'{display_name}' not available for {field}. Options: {names}")

    def _set_track_monitoring(self, track_index, state):
        t = self._get_track(track_index)
        if not t.can_be_armed:
            raise Exception("Track has no monitoring (not armable)")
        t.current_monitoring_state = int(state)
        return {"monitoring": int(t.current_monitoring_state)}

    # ── additional commands ──
    def _get_clip_info(self, track_index, clip_index):
        clip = self._get_clip(track_index, clip_index)
        info = {"name": clip.name, "length": clip.length,
                "is_midi_clip": clip.is_midi_clip, "is_audio_clip": clip.is_audio_clip,
                "looping": clip.looping, "loop_start": clip.loop_start,
                "loop_end": clip.loop_end, "is_playing": clip.is_playing,
                "playing_position": getattr(clip, "playing_position", None),
                "start_marker": getattr(clip, "start_marker", None),
                "end_marker": getattr(clip, "end_marker", None),
                "color_index": getattr(clip, "color_index", None),
                "signature_numerator": getattr(clip, "signature_numerator", None),
                "signature_denominator": getattr(clip, "signature_denominator", None)}
        if clip.is_audio_clip:
            info.update({"file_path": getattr(clip, "file_path", None),
                         "gain": getattr(clip, "gain", None),
                         "gain_display": getattr(clip, "gain_display_string", None),
                         "pitch_coarse": getattr(clip, "pitch_coarse", None),
                         "pitch_fine": getattr(clip, "pitch_fine", None),
                         "warping": clip.warping,
                         "warp_mode": getattr(clip, "warp_mode", None),
                         "warp_markers": [{"beat_time": w.beat_time, "sample_time": w.sample_time}
                                          for w in getattr(clip, "warp_markers", [])]})
        return info

    def _clip_op(self, track_index, clip_index, op, params=None):
        clip = self._get_clip(track_index, clip_index)
        if op == "duplicate_loop":
            clip.duplicate_loop()
            return {"length": clip.length}
        if op == "crop":
            clip.crop()
            return {"length": clip.length}
        if op == "duplicate_region":
            p = params or {}
            clip.duplicate_region(float(p["region_start"]), float(p["region_length"]),
                                  float(p["destination_time"]), int(p.get("pitch", -1)),
                                  int(p.get("transposition_amount", 0)))
            return {"length": clip.length}
        raise ValueError("op must be duplicate_loop | crop | duplicate_region")

    def _set_clip_signature(self, track_index, clip_index, numerator, denominator):
        clip = self._get_clip(track_index, clip_index)
        clip.signature_numerator = int(numerator)
        clip.signature_denominator = int(denominator)
        return {"signature": f"{numerator}/{denominator}"}

    # ── additional commands ──
    def _get_rack_chains(self, track_index, device_index):
        device = self._get_device(track_index, device_index)
        if not getattr(device, "can_have_chains", False):
            raise Exception(f"'{device.name}' is not a rack")
        chains = []
        for ci, chain in enumerate(device.chains):
            chains.append({"index": ci, "name": chain.name,
                           "devices": [{"index": di, "name": d.name}
                                       for di, d in enumerate(chain.devices)]})
        return {"rack": device.name, "chains": chains}

    def _get_chain_device(self, track_index, device_index, chain_index, chain_device_index,
                          track_type="track"):
        if type(chain_index) is not int or type(chain_device_index) is not int:
            raise ValueError("chain_index and chain_device_index must be integers")
        rack = self._get_device(track_index, device_index, track_type)
        if not getattr(rack, "can_have_chains", False):
            raise ValueError(f"'{rack.name}' is not a rack")
        chains = rack.chains
        if not 0 <= chain_index < len(chains):
            raise IndexError("Chain index out of range")
        devices = chains[chain_index].devices
        if not 0 <= chain_device_index < len(devices):
            raise IndexError("Chain device index out of range")
        return devices[chain_device_index]

    def _set_chain_device_parameter(self, track_index, device_index, chain_index,
                                    chain_device_index, parameter, value):
        try:
            device = self._get_chain_device(
                track_index, device_index, chain_index, chain_device_index
            )
        except Exception as exc:
            raise CommandFailure(str(exc), {"may_have_applied": False})
        return self._apply_device_parameter(device, parameter, value)

    def _get_drum_pads(self, track_index, device_index):
        device = self._get_device(track_index, device_index)
        if not getattr(device, "can_have_drum_pads", False):
            raise Exception(f"'{device.name}' is not a drum rack")
        pads = []
        for pad in device.drum_pads:
            if pad.chains:
                pads.append({"note": pad.note, "name": pad.name,
                             "mute": pad.mute, "solo": pad.solo})
        return {"rack": device.name, "pads": pads}

    def _set_drum_pad(self, track_index, device_index, note, params):
        try:
            device = self._get_device(track_index, device_index)
        except Exception as exc:
            raise CommandFailure(str(exc), {"may_have_applied": False})
        if not getattr(device, "can_have_drum_pads", False):
            raise CommandFailure(f"'{device.name}' is not a drum rack", {"may_have_applied": False})
        for pad in device.drum_pads:
            if pad.note == int(note):
                if "name" in params and not getattr(pad, "chains", None):
                    raise CommandFailure(
                        f"Drum pad at note {note} has no chain to rename",
                        {"may_have_applied": False},
                    )
                applied = {}
                if "mute" in params:
                    pad.mute = bool(params["mute"])
                    applied["mute"] = pad.mute
                if "solo" in params:
                    pad.solo = bool(params["solo"])
                    applied["solo"] = pad.solo
                if "name" in params:
                    # Live's DrumPad.name is read-only and mirrors its first chain's name.
                    pad.chains[0].name = str(params["name"])
                    applied["name"] = pad.chains[0].name
                return applied
        raise CommandFailure(f"No drum pad at note {note}", {"may_have_applied": False})

    def _rack_variation(self, track_index, device_index, action, index=None):
        rack = self._get_device(track_index, device_index)
        if action == "store":
            rack.store_variation()
        elif action == "recall":
            if index is not None:
                rack.selected_variation_index = int(index)
            rack.recall_selected_variation()
        elif action == "randomize":
            rack.randomize_macros()
        else:
            raise ValueError("action must be store | recall | randomize")
        return {"action": action,
                "variation_count": getattr(rack, "variation_count", None)}

    def _insert_device(self, track_index, device_name, device_index=-1, track_type="track",
                       rack_index=None, chain_index=None):
        """Insert a native Live device by name on a track or inside a rack chain (Live 12.3+)."""
        if not isinstance(device_name, str) or not device_name.strip():
            raise _preflight_error("device_name must be a non-empty string")
        name = device_name.strip()
        if rack_index is not None or chain_index is not None:
            if rack_index is None or chain_index is None:
                raise _preflight_error("Provide both rack_index and chain_index when inserting into a rack chain")
            rack = self._get_device(track_index, int(rack_index), track_type)
            if not getattr(rack, "can_have_chains", False):
                raise _preflight_error(f"'{rack.name}' is not a rack")
            chains = rack.chains
            ci = int(chain_index)
            if not 0 <= ci < len(chains):
                raise _preflight_error("Chain index out of range")
            container = chains[ci]
        else:
            container = self._resolve_track(track_index, track_type)
        inserter = getattr(container, "insert_device", None)
        if not callable(inserter):
            raise _preflight_error(
                "insert_device requires Ableton Live 12.3+ runtime API support on this container; "
                "use search_browser + load_browser_item instead"
            )
        idx = int(device_index)
        existing_len = len(container.devices)
        if idx < -1 or idx > existing_len:
            raise _preflight_error(f"device_index {idx} out of range (-1 or 0..{existing_len})")
        try:
            if idx == -1:
                try:
                    inserted = inserter(name)
                except TypeError:
                    # Some Live bindings always require the 2-argument (name, index) form.
                    inserted = inserter(name, existing_len)
            else:
                inserted = inserter(name, idx)
        except Exception as exc:
            if len(container.devices) == existing_len:
                hint = (
                    " Use search_browser to find exact Live 12 device names "
                    "(some devices were renamed, e.g. 'Auto Pan-Tremolo')."
                    if "not found" in str(exc).lower()
                    else ""
                )
                raise CommandFailure(str(exc) + hint, {"may_have_applied": False})
            raise
        devices = list(container.devices)
        if inserted is not None and inserted in devices:
            final_index = devices.index(inserted)
        elif len(devices) > existing_len:
            final_index = existing_len if idx == -1 else min(idx, len(devices) - 1)
        else:
            raise RuntimeError(f"Device insertion for '{name}' did not add a device")
        dev = devices[final_index]
        return {
            "inserted": True,
            "index": final_index,
            "name": dev.name,
            "class_name": getattr(dev, "class_name", None),
            "type": self._get_device_type(dev),
            "device_count": len(devices),
        }

    def _move_device(self, src_track_index, src_device_index, dst_track_index, dst_device_index=-1,
                     src_track_type="track", dst_track_type="track"):
        """Move or reorder a device within or across tracks (Live 12.3+ Song.move_device)."""
        mover = getattr(self._song, "move_device", None)
        if not callable(mover):
            raise _preflight_error("move_device requires Ableton Live 12.3+ runtime API support")
        self._resolve_track(src_track_index, src_track_type)
        dst_track = self._resolve_track(dst_track_index, dst_track_type)
        device = self._get_device(src_track_index, src_device_index, src_track_type)
        same_track = (
            (src_track_type, 0 if src_track_type == "master" else src_track_index)
            == (dst_track_type, 0 if dst_track_type == "master" else dst_track_index)
        )
        dst_len = len(dst_track.devices)
        idx = int(dst_device_index)
        if idx == -1:
            target_idx = dst_len
        else:
            max_idx = dst_len - 1 if same_track else dst_len
            if idx < 0 or idx > max_idx:
                raise _preflight_error(f"dst_device_index {idx} out of range (-1 or 0..{max_idx})")
            # Live inserts before target_idx in the pre-move list, so moving
            # right within the same track requires +1 to land at final index idx.
            target_idx = idx + 1 if (same_track and idx > src_device_index) else idx
        mover(device, dst_track, target_idx)
        dst_devices = list(dst_track.devices)
        new_index = dst_devices.index(device) if device in dst_devices else None
        if new_index is None:
            raise RuntimeError(
                f"Move completed without observing '{device.name}' on destination track"
            )
        return {
            "moved": True,
            "device": device.name,
            "dst_track_index": dst_track_index,
            "new_index": new_index,
            "devices": [{"index": i, "name": d.name} for i, d in enumerate(dst_devices)],
        }

    def _insert_rack_chain(self, track_index, device_index, chain_index=-1,
                           name=None, in_note=None, out_note=None, choke_group=None):
        """Insert a new chain into an Instrument/Effect/Drum Rack (Live 12.3+)."""
        rack = self._get_device(track_index, device_index)
        if not getattr(rack, "can_have_chains", False):
            raise _preflight_error(f"'{rack.name}' is not a rack")
        inserter = getattr(rack, "insert_chain", None)
        if not callable(inserter):
            raise _preflight_error("insert_rack_chain requires Ableton Live 12.3+ runtime API support")
        existing_len = len(rack.chains)
        idx = int(chain_index)
        if idx < -1 or idx > existing_len:
            raise _preflight_error(f"chain_index {idx} out of range (-1 or 0..{existing_len})")
        for label, val, hi in (("in_note", in_note, 127), ("out_note", out_note, 127), ("choke_group", choke_group, 16)):
            if val is not None and (type(val) is not int or not 0 <= val <= hi):
                raise _preflight_error(f"{label} must be an integer in 0..{hi}")
        if any(v is not None for v in (in_note, out_note, choke_group)) and not getattr(rack, "can_have_drum_pads", False):
            raise _preflight_error(f"'{rack.name}' is not a Drum Rack; in_note/out_note/choke_group require a Drum Rack")
        if idx == -1:
            try:
                chain = inserter()
            except TypeError:
                chain = inserter(existing_len)
        else:
            chain = inserter(idx)
        chains = list(rack.chains)
        if chain is not None and chain in chains:
            final_index = chains.index(chain)
        elif len(chains) > existing_len:
            final_index = existing_len if idx == -1 else min(idx, len(chains) - 1)
        else:
            raise RuntimeError(f"Chain insertion on '{rack.name}' did not add a chain")
        chain = chains[final_index]
        if name is not None:
            chain.name = str(name)
        for attr, val in (("in_note", in_note), ("out_note", out_note), ("choke_group", choke_group)):
            if val is not None:
                if not hasattr(chain, attr):
                    raise ValueError(f"Chain on '{rack.name}' does not expose '{attr}' (Drum Rack chains only)")
                setattr(chain, attr, int(val))
        result = {
            "rack": rack.name,
            "chain_index": final_index,
            "name": chain.name,
            "chain_count": len(chains),
        }
        for attr in ("in_note", "out_note", "choke_group"):
            if hasattr(chain, attr):
                result[attr] = getattr(chain, attr)
        return result

    def _get_plugin_info(self, track_index, device_index, track_type="track"):
        """Read preset list, selected preset, and editor window state of a VST/AU PluginDevice."""
        device = self._get_device(track_index, device_index, track_type)
        has_presets = hasattr(device, "presets")
        has_editor = hasattr(device, "is_editor_open")
        if not has_presets and not has_editor:
            raise ValueError(f"'{device.name}' is not a third-party PluginDevice")
        raw_presets = list(getattr(device, "presets", ())) if has_presets else []
        limit = 500
        presets = [{"index": i, "name": str(n)} for i, n in enumerate(raw_presets[:limit])]
        selected = getattr(device, "selected_preset_index", None)
        selected_name = (
            str(raw_presets[selected])
            if isinstance(selected, int) and 0 <= selected < len(raw_presets)
            else None
        )
        result = {
            "device": device.name,
            "class_name": getattr(device, "class_name", None),
            "plugin_format": _plugin_format_from_device(device),
            "selected_preset_index": selected,
            "selected_preset_name": selected_name,
            "preset_count": len(presets),
            "total_preset_count": len(raw_presets),
            "truncated": len(raw_presets) > limit,
            "presets": presets,
            "editor_open": bool(device.is_editor_open) if has_editor else None,
        }
        if len(raw_presets) <= 1:
            result["hint"] = (
                "Live sees 0-1 host presets; many third-party plugins manage presets "
                "inside their own UI window."
            )
        return result

    def _set_plugin_state(self, track_index, device_index, preset_index=None,
                          preset_name=None, editor_open=None, track_type="track"):
        """Switch a VST/AU PluginDevice preset (by index or name) and/or toggle its editor window."""
        if preset_index is None and preset_name is None and editor_open is None:
            raise _preflight_error("Provide preset_index, preset_name, or editor_open")
        if preset_index is not None and preset_name is not None:
            raise _preflight_error("Provide either preset_index or preset_name, not both")
        device = self._get_device(track_index, device_index, track_type)
        target_index = None
        if preset_index is not None or preset_name is not None:
            if not hasattr(device, "presets") or not hasattr(device, "selected_preset_index"):
                raise _preflight_error(f"'{device.name}' does not expose plugin presets")
            presets = [str(n) for n in device.presets]
            if preset_name is not None:
                if not isinstance(preset_name, str) or not preset_name.strip():
                    raise _preflight_error("preset_name must be a non-empty string")
                needle = preset_name.strip().casefold()
                matches = [i for i, n in enumerate(presets) if n.strip().casefold() == needle]
                if not matches:
                    matches = [i for i, n in enumerate(presets) if needle in n.casefold()]
                if not matches:
                    raise _preflight_error(f"Plugin preset '{preset_name}' not found on '{device.name}'")
                target_index = matches[0]
            else:
                target_index = int(preset_index)
                if not 0 <= target_index < len(presets):
                    raise _preflight_error(f"preset_index {target_index} out of range (0..{len(presets) - 1})")
        if editor_open is not None and not hasattr(device, "is_editor_open"):
            raise _preflight_error(f"'{device.name}' does not expose is_editor_open")
        if target_index is not None:
            device.selected_preset_index = target_index
        if editor_open is not None:
            device.is_editor_open = bool(editor_open)
        selected = getattr(device, "selected_preset_index", None)
        presets_after = list(getattr(device, "presets", ())) if hasattr(device, "presets") else []
        return {
            "device": device.name,
            "selected_preset_index": selected,
            "selected_preset_name": (
                str(presets_after[selected])
                if isinstance(selected, int) and 0 <= selected < len(presets_after)
                else None
            ),
            "editor_open": bool(device.is_editor_open) if hasattr(device, "is_editor_open") else None,
        }

    def _set_crossfader(self, value):
        p = self._song.master_track.mixer_device.crossfader
        p.value = max(p.min, min(p.max, float(value)))
        return {"crossfader": p.value}

    def _set_crossfade_assign(self, track_index, assign):
        t = self._get_track(track_index)
        t.mixer_device.crossfade_assign = int(assign)
        return {"crossfade_assign": int(t.mixer_device.crossfade_assign)}

    def _get_device_type(self, device):
        """Use Live's enum while preserving the rack categories clients know."""
        if getattr(device, "can_have_drum_pads", False):
            return "drum_machine"
        if getattr(device, "can_have_chains", False):
            return "rack"
        raw_type = getattr(device, "type", None)
        try:
            import Live
            device_type = Live.Device.DeviceType
            return {device_type.instrument: "instrument",
                    device_type.audio_effect: "audio_effect",
                    device_type.midi_effect: "midi_effect"}.get(raw_type, "unknown")
        except ImportError:
            return {1: "instrument", 2: "audio_effect", 4: "midi_effect"}.get(raw_type, "unknown")

    _BROWSER_ROOTS = ("instruments", "sounds", "drums", "audio_effects", "midi_effects",
                      "plugins", "max_for_live", "user_library", "packs", "samples",
                      "clips", "grooves", "current_project")
    _BROWSER_LIST_LIMIT = 1000
    _BROWSER_LOOKUP_NODES = 5000
    _BROWSER_LOOKUP_SECONDS = 0.25
    _BROWSER_CACHE_LIMIT = 1024
    _BROWSER_CACHE_SECONDS = 60.0

    def _browser_roots(self, browser=None, category=None):
        if browser is None:
            browser = getattr(self.application(), "browser", None)
        if browser is None:
            raise RuntimeError("Browser is not available; wait until Live is fully loaded")
        if category:
            category = category.strip().lower().replace(" ", "_").replace("-", "_")
            category = {"plug_ins": "plugins", "all": None}.get(category, category)
        if category and category not in self._BROWSER_ROOTS:
            raise ValueError("Unknown browser category: " + str(category))
        roots, errors = {}, {}
        for name in (category,) if category else self._BROWSER_ROOTS:
            try:
                root = getattr(browser, name, None)
                if root is not None:
                    roots[name] = root
            except Exception as exc:
                errors[name] = str(exc)
        if category and category not in roots:
            raise ValueError("Unavailable browser category '{}': {}".format(
                category, errors.get(category, "not supported by this Live version")))
        return roots, errors

    def _cache_browser_item(self, item):
        uri = getattr(item, "uri", None)
        if uri:
            if not hasattr(self, "_uri_cache"):
                self._uri_cache = OrderedDict()
            self._uri_cache.pop(uri, None)
            self._uri_cache[uri] = (time.monotonic(), item)
            if len(self._uri_cache) > self._BROWSER_CACHE_LIMIT:
                self._uri_cache.popitem(last=False)
        return uri

    def _browser_item_info(self, item, path):
        return {"name": item.name, "path": path,
                "uri": self._cache_browser_item(item),
                "is_folder": bool(getattr(item, "is_folder", False)),
                "is_device": bool(getattr(item, "is_device", False)),
                "is_loadable": bool(getattr(item, "is_loadable", False))}

    def get_browser_tree(self, category_type="all"):
        """List supported roots only; child entries are read through their paths."""
        roots, errors = self._browser_roots(category=category_type)
        categories = []
        for name, root in roots.items():
            try:
                categories.append(self._browser_item_info(root, name))
            except Exception as exc:
                errors[name] = str(exc)
        return {"type": category_type, "categories": categories, "category_count": len(categories),
                "available_categories": list(roots), "partial": bool(errors), "errors": errors}

    def get_browser_items_at_path(self, path):
        """Resolve a folder and list at most 1,000 immediate entries, with explicit limits."""
        if not isinstance(path, str) or not path.strip("/"):
            raise ValueError("A browser category/folder path is required")
        parts = [part for part in path.split("/") if part]
        root_name = parts[0].strip().lower().replace(" ", "_").replace("-", "_")
        if root_name == "all":
            raise ValueError("Specify a browser category root, not 'all'")
        roots, _ = self._browser_roots(category=root_name)
        current = next(iter(roots.values()))
        deadline, visited = time.monotonic() + self._BROWSER_LOOKUP_SECONDS, 0
        for part in parts[1:]:
            for child in getattr(current, "children", ()):
                visited += 1
                if visited > self._BROWSER_LOOKUP_NODES or time.monotonic() >= deadline:
                    raise RuntimeError("Browser path lookup incomplete: scan budget reached; use search_browser")
                if child.name.lower() == part.lower():
                    current = child
                    break
            else:
                raise ValueError(f"Browser path part '{part}' not found in '{path}'")
        result = self._browser_item_info(current, path)
        items, reasons = [], []
        for child in getattr(current, "children", ()):
            if len(items) >= self._BROWSER_LIST_LIMIT or time.monotonic() >= deadline:
                reasons.append("listing_budget")
                break
            items.append(self._browser_item_info(child, path.rstrip("/") + "/" + child.name))
        result.update(items=items, item_count=len(items), partial=bool(reasons), limit_reasons=reasons)
        return result
