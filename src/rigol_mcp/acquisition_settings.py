"""Trigger options, acquisition settings, and single-shot waveform capture."""

import math
import re
import time

from rigol_mcp.lan import TRIGGER_STATUSES
from rigol_mcp.models import ANALOG_CHANNELS
from rigol_mcp.scope import (
    check_scpi_error, checked_lan_operation, get_driver, get_scope_state, get_trigger_settings, get_waveform,
    require_channel_enabled, run,
    set_trigger, validate_analog_channel, write_acquisition_command,
)
from rigol_mcp.scpi import INVALID_SENTINEL
from rigol_mcp.waveform_analysis import describe_waveform
from rigol_mcp.waveform_timing import crossing_offset

_SWEEP = {"AUTO": "AUTO", "NORM": "NORM", "NORMAL": "NORM"}
_COUPLING = {"AC": "AC", "DC": "DC", "LFR": "LFR", "LFREJECT": "LFR", "HFR": "HFR", "HFREJECT": "HFR"}
_TYPE = {
    "NORM": "NORM", "NORMAL": "NORM", "PEAK": "PEAK", "AVER": "AVER", "AVERAGE": "AVER",
    "AVERAGES": "AVER", "HRES": "HRES", "HRESOLUTION": "HRES", "HIGH_RESOLUTION": "HRES",
}
_DEPTH_SUFFIX = {"K": 1_000, "M": 1_000_000}

_READBACK_TIMEOUT = 1.5
_READBACK_INTERVAL = 0.05
_STATUS_SETTLE = 0.4
_MAX_WAIT_S = 120.0
_WAIT_QUERY_TIMEOUT_MS = 1000  # Bound cancellation latency between instrument queries.


def _driver(scope, capability: str, feature: str):
    driver = get_driver(scope)
    if not getattr(driver, capability, False):
        raise NotImplementedError(f"{feature} is not implemented for {driver.name}")
    return driver


def _choice(name: str, value: str, table: dict[str, str]) -> str:
    token = table.get(str(value).strip().upper())
    if token is None:
        raise ValueError(f"{name} must be one of {sorted(set(table.values()))}, not {value!r}")
    return token


def _depth_points(value) -> int | None:
    """Points for a memory depth given as a number or as 10k / 1M; None for AUTO."""
    if isinstance(value, bool):
        raise ValueError("memory_depth must be AUTO, a number of points, or a value such as 10k or 1M")
    if isinstance(value, str):
        text = value.strip().upper()
        if text == "AUTO":
            return None
        factor = _DEPTH_SUFFIX.get(text[-1:], 1)
        number = text[:-1] if factor != 1 else text
        try:
            points = float(number) * factor
        except ValueError:
            raise ValueError(f"memory_depth must be AUTO, a number of points, or a value such as 10k or 1M, "
                             f"not {value!r}") from None
    else:
        points = float(value)
    if not math.isfinite(points) or points < 1 or points != int(points):
        raise ValueError(f"memory_depth must be a whole number of points, not {value!r}")
    return int(points)


def _await(scope, query: str, matches) -> str:
    """Read a setting until it matches or the readback time is over; return the last reading."""
    deadline = time.monotonic() + _READBACK_TIMEOUT
    while True:
        observed = scope.query(query).strip()
        if matches(observed) or time.monotonic() >= deadline:
            return observed
        time.sleep(_READBACK_INTERVAL)


def _as_float(text: str) -> float:
    try:
        return float(text)
    except ValueError:
        return math.nan


def _read_depth(text: str) -> float | None:
    if text.upper() == "AUTO":
        return None
    value = _as_float(text)
    if not math.isfinite(value) or value < 1:
        raise RuntimeError(f"Invalid memory depth readback: {text!r}")
    return value


def _read_number(scope, query: str, name: str) -> float:
    text = scope.query(query).strip()
    value = _as_float(text)
    if not math.isfinite(value):
        raise RuntimeError(f"Invalid {name} readback: {text!r}")
    return value


def _trigger_availability(scope, driver) -> tuple[bool, bool]:
    """Return whether holdoff and coupling apply to the current trigger."""
    mode = scope.query(":TRIGger:MODE?").strip().upper()
    holdoff_available = mode not in driver.holdoff_unavailable_modes
    coupling_available = False
    if mode in ("EDGE", "EDGMODE"):
        source = scope.query(":TRIGger:EDGE:SOURce?").strip().upper()
        coupling_available = re.fullmatch(r"CHAN(?:NEL)?[1-8]", source) is not None
    return holdoff_available, coupling_available


@checked_lan_operation
def get_trigger_options(scope, availability: tuple[bool, bool]) -> dict:
    holdoff_available, coupling_available = availability
    return {
        "sweep": scope.query(":TRIGger:SWEep?").strip(),
        "holdoff_s": _read_number(scope, ":TRIGger:HOLDoff?", "holdoff") if holdoff_available else None,
        "coupling": scope.query(":TRIGger:COUPling?").strip() if coupling_available else None,
        "status": scope.query(":TRIGger:STATus?").strip(),
    }


@checked_lan_operation
def set_trigger_options(scope, sweep: str | None = None, holdoff_s: float | None = None,
                        coupling: str | None = None) -> dict:
    """Set the trigger sweep (AUTO or NORM), holdoff and coupling; return what the scope reads back.

    A single sweep is armed with ``single``, not here.
    """
    driver = _driver(scope, "supports_trigger_options", "Trigger options")
    if sweep is None and holdoff_s is None and coupling is None:
        raise ValueError("Give at least one of sweep, holdoff_s and coupling")
    if sweep is not None:
        sweep = _choice("sweep", sweep, _SWEEP)
    if coupling is not None:
        coupling = _choice("coupling", coupling, _COUPLING)
    if holdoff_s is not None:
        low, high = driver.holdoff_range_s
        if isinstance(holdoff_s, bool) or not math.isfinite(holdoff_s) or not low <= holdoff_s <= high:
            raise ValueError(f"holdoff_s must be between {low:g} and {high:g} seconds, not {holdoff_s!r}")

    availability = _trigger_availability(scope, driver)
    if holdoff_s is not None and not availability[0]:
        raise ValueError("Trigger holdoff is not available for the current trigger type")
    if coupling is not None and not availability[1]:
        raise ValueError("Trigger coupling requires an edge trigger with an analog channel source")

    if sweep is not None:
        scope.write(f":TRIGger:SWEep {sweep}")
    if holdoff_s is not None:
        scope.write(f":TRIGger:HOLDoff {holdoff_s:g}")
    if coupling is not None:
        scope.write(f":TRIGger:COUPling {coupling}")
    if err := check_scpi_error(scope):
        raise RuntimeError(f"SCPI error in set_trigger_options: {err}")

    if sweep is not None:
        observed = _await(scope, ":TRIGger:SWEep?", lambda v: v.upper() == sweep)
        if observed.upper() != sweep:
            raise RuntimeError(f"Sweep readback mismatch: requested {sweep}, the scope reads {observed}")
    if holdoff_s is not None:
        def close(text):
            return math.isclose(_as_float(text), holdoff_s, rel_tol=1e-3, abs_tol=1e-12)
        observed = _await(scope, ":TRIGger:HOLDoff?", close)
        if not close(observed):
            raise RuntimeError(f"Holdoff readback mismatch: requested {holdoff_s:g} s, the scope reads {observed} s")
    if coupling is not None:
        observed = _await(scope, ":TRIGger:COUPling?", lambda v: v.upper() == coupling)
        if observed.upper() != coupling:
            raise RuntimeError(f"Trigger coupling readback mismatch: requested {coupling}, the scope reads {observed}")
    return get_trigger_options(scope, availability)


@checked_lan_operation
def set_acquisition(scope, acquisition_type: str | None = None, averages: int | None = None,
                    memory_depth=None) -> dict:
    """Set the acquisition type, the average count and the memory depth; return the readbacks.

    ``memory_depth`` is AUTO, a number of points, or a value such as 10k or 1M. Which depths
    exist depends on the model, the channels in use, the acquisition type and the timebase;
    a depth the scope does not take is reported as an error, with the depth it is at.
    """
    driver = _driver(scope, "supports_acquisition_settings", "Acquisition settings")
    if acquisition_type is None and averages is None and memory_depth is None:
        raise ValueError("Give at least one of acquisition_type, averages and memory_depth")
    if acquisition_type is not None:
        acquisition_type = _choice("acquisition_type", acquisition_type, _TYPE)
        if acquisition_type not in driver.acquisition_types:
            raise ValueError(f"acquisition_type must be one of {sorted(driver.acquisition_types)} for {driver.name}")
    if averages is not None:
        count = averages
        if (isinstance(count, bool) or not isinstance(count, int) or count < 2
                or count > driver.max_averages or count & (count - 1)):
            raise ValueError(f"averages must be a power of two from 2 to {driver.max_averages}, not {averages!r}")
    points = None
    if memory_depth is not None:
        points = _depth_points(memory_depth)

    if acquisition_type is not None:
        scope.write(f":ACQuire:TYPE {acquisition_type}")
    if averages is not None:
        scope.write(f":ACQuire:AVERages {averages}")
    if memory_depth is not None:
        scope.write(f":ACQuire:MDEPth {'AUTO' if points is None else driver.memory_depth_token(points)}")
    if err := check_scpi_error(scope):
        raise RuntimeError(f"SCPI error in set_acquisition: {err}")

    if acquisition_type is not None:
        observed = _await(scope, ":ACQuire:TYPE?", lambda v: v.upper() == acquisition_type)
        if observed.upper() != acquisition_type:
            raise RuntimeError(f"Acquisition type readback mismatch: requested {acquisition_type}, "
                               f"the scope reads {observed}")
    if averages is not None:
        observed = _await(scope, ":ACQuire:AVERages?", lambda v: v == str(averages))
        if observed != str(averages):
            raise RuntimeError(f"Averages readback mismatch: requested {averages}, the scope reads {observed}")
    if points is not None:
        def same(text):
            return _as_float(text) == points
        observed = _await(scope, ":ACQuire:MDEPth?", same)
        if not same(observed):
            raise RuntimeError(f"Memory depth readback mismatch: requested {driver.memory_depth_token(points)}, the scope "
                               f"is now at {observed} points. The requested depth is not available with "
                               f"the present channels, acquisition type and timebase, or not on this model.")
    elif memory_depth is not None:
        time.sleep(_STATUS_SETTLE)
    depth_readback = scope.query(":ACQuire:MDEPth?").strip()
    if points is not None and not same(depth_readback):
        raise RuntimeError(f"Memory depth readback mismatch: requested {driver.memory_depth_token(points)}, "
                           f"the scope is now at {depth_readback} points")
    if memory_depth is None:
        depth_verification = None
    elif points is not None or depth_readback.upper() == "AUTO":
        depth_verification = "confirmed"
    else:
        # Some families return the selected point count even in AUTO mode.
        depth_verification = "unavailable"
    return {
        "acquisition_type": scope.query(":ACQuire:TYPE?").strip(),
        "averages": scope.query(":ACQuire:AVERages?").strip(),
        "memory_depth_points": _read_depth(depth_readback),
        "memory_depth_requested": None if memory_depth is None else ("AUTO" if points is None else points),
        "memory_depth_verification": depth_verification,
        "sample_rate_hz": _read_number(scope, ":ACQuire:SRATe?", "sample rate"),
    }


def _pause(seconds: float, cancel_event) -> bool:
    if cancel_event is not None:
        return cancel_event.wait(seconds)
    time.sleep(seconds)
    return False


def _validate_timeout(timeout_s):
    if (isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float))
            or not math.isfinite(timeout_s) or not 0 < timeout_s <= _MAX_WAIT_S):
        raise ValueError(f"timeout_s must be above 0 and at most {_MAX_WAIT_S:g} seconds, not {timeout_s!r}")


def _wait_for_status(scope, timeout_s, cancel_event, *, status_before_arm: str | None = None):
    """Observe the running trigger, or arm once and follow its status through STOP."""
    started = time.monotonic()
    deadline = started + timeout_s
    arm = status_before_arm is not None
    settled_at = started
    status = None
    saw_trigger = False
    outcome = "timeout"
    previous_timeout = scope.timeout
    cancelled = False
    try:
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
        else:
            query_timeout = min(_WAIT_QUERY_TIMEOUT_MS, max(1, math.ceil(timeout_s * 1000)))
            scope.timeout = min(previous_timeout, query_timeout) if previous_timeout is not None else query_timeout
            if arm:
                write_acquisition_command(scope, ":SINGle")
                settled_at = time.monotonic() + _STATUS_SETTLE
            else:
                _driver(scope, "supports_trigger_wait", "Waiting for a trigger")
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    cancelled = _pause(min(_STATUS_SETTLE, remaining), cancel_event)
        while not cancelled and (cancel_event is None or not cancel_event.is_set()):
            polled_at = time.monotonic()
            remaining = deadline - polled_at
            if remaining <= 0:
                break
            query_timeout = min(_WAIT_QUERY_TIMEOUT_MS, max(1, math.ceil(remaining * 1000)))
            scope.timeout = min(previous_timeout, query_timeout) if previous_timeout is not None else query_timeout
            observed = scope.query(":TRIGger:STATus?").strip().upper()
            if time.monotonic() >= deadline:
                break
            if observed not in TRIGGER_STATUSES:
                raise RuntimeError(f"Unexpected trigger status: {observed!r}")
            status = observed
            # A repeated TD can belong to the previous acquisition. A repeated STOP
            # is enough to read the display once the scope has had time to settle.
            if status != status_before_arm or (status == "STOP" and polled_at >= settled_at):
                status_before_arm = None
                saw_trigger = saw_trigger or status == "TD"
                if status == "STOP" or (saw_trigger and not arm):
                    outcome = "observed"
                    break
            remaining = deadline - time.monotonic()
            if remaining > 0:
                cancelled = _pause(min(_READBACK_INTERVAL, remaining), cancel_event)
    finally:
        scope.timeout = previous_timeout

    if cancelled or (cancel_event is not None and cancel_event.is_set()):
        outcome = "cancelled"
    return status, saw_trigger, outcome, round(time.monotonic() - started, 2)


@checked_lan_operation
def wait_for_trigger(scope, timeout_s: float = 5.0, *, cancel_event=None) -> dict:
    """Poll a running scope's trigger status until TD, STOP, timeout, or cancellation."""
    _validate_timeout(timeout_s)
    status, saw_trigger, outcome, waited_s = _wait_for_status(scope, timeout_s, cancel_event)
    triggered = None if status == "STOP" else saw_trigger and outcome != "cancelled"
    result = {"triggered": triggered, "status": status, "waited_s": waited_s}
    if outcome == "cancelled":
        result["cancelled"] = True
    elif status is None:
        result["note"] = "No trigger status was observed before the timeout."
    elif status == "STOP":
        result["note"] = "The scope is stopped; this does not identify whether a single capture completed."
    return result


def _set_capture_trigger(scope, trigger: dict) -> list[str]:
    if not isinstance(trigger, dict) or not trigger or trigger.keys() - {"source", "slope", "level"}:
        raise ValueError("trigger must specify one or more of source, slope, and level")
    if "source" in trigger and trigger["source"] not in (*ANALOG_CHANNELS, "EXT"):
        raise ValueError("trigger source must be an analog channel or EXT")
    if "slope" in trigger and trigger["slope"] not in ("POS", "NEG", "RFAL"):
        raise ValueError("trigger slope must be POS, NEG, or RFAL")
    if "level" in trigger:
        level = trigger["level"]
        if isinstance(level, bool) or not isinstance(level, (int, float)) or not math.isfinite(level):
            raise ValueError("trigger level must be a finite voltage")
    return set_trigger(scope, **trigger)


def _describe_trigger(settings: dict) -> str:
    text = f"Trigger setup: {settings['mode']}"
    if "source" in settings:
        slope = settings["slope"].upper()
        slope = {"POS": "rising", "NEG": "falling", "RFAL": "either edge"}.get(slope, slope)
        level = _as_float(settings["level_v"])
        level_text = f"{level:.9g} V" if math.isfinite(level) else "unavailable"
        text += f" on {settings['source']}, {slope}, level {level_text}"
    return text


@checked_lan_operation
def arm_and_get_waveforms(scope, channels: list[str], trigger: dict | None = None,
                          timeout_s: float = 5.0, *, cancel_event=None) -> str:
    """Arm once and describe the selected displayed waveforms from the stopped acquisition."""
    _validate_timeout(timeout_s)
    if (not isinstance(channels, list) or not channels or any(ch not in ANALOG_CHANNELS for ch in channels)
            or len(set(channels)) != len(channels)):
        raise ValueError("channels must be a nonempty list of distinct analog channels")
    _driver(scope, "supports_trigger_wait", "Single-shot waveform capture")
    for channel in channels:
        validate_analog_channel(scope, channel)
        require_channel_enabled(scope, channel)
    if cancel_event is not None and cancel_event.is_set():
        return "Cancelled before arming"
    warnings = _set_capture_trigger(scope, trigger) if trigger is not None else []
    context = _describe_trigger(get_trigger_settings(scope))
    status_before_arm = scope.query(":TRIGger:STATus?").strip().upper()
    if status_before_arm not in TRIGGER_STATUSES:
        raise RuntimeError(f"Unexpected trigger status: {status_before_arm!r}")
    status, saw_trigger, outcome, waited_s = _wait_for_status(
        scope, timeout_s, cancel_event, status_before_arm=status_before_arm)
    last_status = "WAIT (armed)" if status == "WAIT" else status or "unknown"
    if outcome == "cancelled":
        return "\n".join([f"Capture cancelled | last status {last_status}", context, *warnings])
    if outcome == "timeout":
        if status in ("STOP", "TD") and not saw_trigger:
            last_status += " (also reported before arming)"
        header = f"Timed out after {waited_s:g} s | last status {last_status}"
        if saw_trigger:
            header += " | trigger observed, STOP unconfirmed"
        return "\n".join([header, context, *warnings])

    evidence = "trigger observed (TD → STOP)" if saw_trigger else "TD status not observed"
    sections = ["\n".join([f"Acquisition stopped | {evidence}", context, *warnings])]
    for channel in channels:
        if cancel_event is not None and cancel_event.is_set():
            return "\n".join(["Capture cancelled | last status STOP", context, *warnings])
        data = get_waveform(scope, channel, require_enabled=True)
        if scope.query(":TRIGger:STATus?").strip().upper() != "STOP":
            raise RuntimeError("The scope resumed during waveform readout. The captured record may have changed.")
        sections.append(describe_waveform(data))
    return "\n\n".join(sections)


def _alignment_setup(scope, channel):
    state = get_scope_state(scope)
    trigger = {key: value for key, value in state["trigger"].items() if key != "status"}
    source = trigger.get("source", "").upper().replace("CHANNEL", "CHAN")
    level = _as_float(trigger.get("level_v", ""))
    if (source != channel or trigger.get("slope", "").upper() not in ("POS", "NEG", "POSITIVE", "NEGATIVE")
            or not math.isfinite(level) or abs(level) >= INVALID_SENTINEL
            or state["timebase"]["mode"].upper() != "MAIN"):
        return None
    return {
        "trigger": trigger, "channel": state["channels"][channel], "timebase": state["timebase"],
        "trigger_coupling": scope.query(":TRIGger:COUPling?").strip(),
        "holdoff_s": _read_number(scope, ":TRIGger:HOLDoff?", "trigger holdoff"),
    }


@checked_lan_operation
def suggest_timebase_offset(scope, channel: str, crossing_v: float, slope: str, timeout_s: float = 5.0,
                            *, cancel_event=None) -> dict:
    """Acquire two fresh shots and locate the requested crossing relative to their common trigger."""
    _validate_timeout(timeout_s)
    if isinstance(crossing_v, bool) or not isinstance(crossing_v, (int, float)) or not math.isfinite(crossing_v):
        raise ValueError("crossing_v must be a finite voltage")
    if slope not in ("POS", "NEG"):
        raise ValueError("slope must be POS or NEG")
    _driver(scope, "supports_trigger_wait", "Waveform alignment")
    channel = validate_analog_channel(scope, channel)
    require_channel_enabled(scope, channel)
    setup = _alignment_setup(scope, channel)
    if setup is None:
        return {"reason": "Alignment needs the main timebase and a single-slope edge trigger on the selected channel."}
    current_offset = _as_float(setup["timebase"]["offset_s"])
    if not math.isfinite(current_offset) or abs(current_offset) >= INVALID_SENTINEL:
        return {"reason": "The current timebase offset is unavailable."}

    shots = []
    for _ in range(2):
        if cancel_event is not None and cancel_event.is_set():
            return {"reason": "Alignment capture cancelled."}
        # Witness an active acquisition before each single. Two reads of an already stopped trace
        # cannot establish repeatable phase, even when their samples agree exactly.
        active = run(scope)
        status, _, outcome, _ = _wait_for_status(scope, timeout_s, cancel_event, status_before_arm=active)
        if outcome != "observed" or status != "STOP":
            return {"reason": f"Alignment capture {outcome} before a fresh stopped trace was confirmed."}
        shot = get_waveform(scope, channel, require_enabled=True)
        if scope.query(":TRIGger:STATus?").strip().upper() != "STOP" or _alignment_setup(scope, channel) != setup:
            return {"reason": "The acquisition resumed or the scope settings changed during the alignment check."}
        shots.append(shot)
    return crossing_offset(shots[1], shots[0], crossing_v, slope, current_offset)
