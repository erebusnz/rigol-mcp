"""Trigger options, acquisition settings, and waiting for a running trigger."""

import math
import re
import time

from rigol_mcp.scope import check_scpi_error, checked_lan_operation, get_driver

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


@checked_lan_operation
def wait_for_trigger(scope, timeout_s: float = 5.0, *, cancel_event=None) -> dict:
    """Poll a running scope's trigger status until TD, STOP, timeout, or cancellation."""
    if isinstance(timeout_s, bool) or not math.isfinite(timeout_s) or not 0 < timeout_s <= _MAX_WAIT_S:
        raise ValueError(f"timeout_s must be above 0 and at most {_MAX_WAIT_S:g} seconds, not {timeout_s!r}")
    started = time.monotonic()
    deadline = started + timeout_s
    status = None
    previous_timeout = scope.timeout
    cancelled = False
    try:
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
        else:
            query_timeout = min(_WAIT_QUERY_TIMEOUT_MS, max(1, math.ceil(timeout_s * 1000)))
            scope.timeout = min(previous_timeout, query_timeout) if previous_timeout is not None else query_timeout
            _driver(scope, "supports_trigger_wait", "Waiting for a trigger")
            remaining = deadline - time.monotonic()
            if remaining > 0:
                cancelled = _pause(min(_STATUS_SETTLE, remaining), cancel_event)
        while not cancelled:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            query_timeout = min(_WAIT_QUERY_TIMEOUT_MS, max(1, math.ceil(remaining * 1000)))
            scope.timeout = min(previous_timeout, query_timeout) if previous_timeout is not None else query_timeout
            observed = scope.query(":TRIGger:STATus?").strip().upper()
            if time.monotonic() >= deadline:
                break
            if observed not in ("TD", "STOP", "WAIT", "RUN", "AUTO"):
                raise RuntimeError(f"Unexpected trigger status: {observed!r}")
            status = observed
            if status in ("TD", "STOP"):
                break
            remaining = deadline - time.monotonic()
            if remaining > 0:
                cancelled = _pause(min(_READBACK_INTERVAL, remaining), cancel_event)
    finally:
        scope.timeout = previous_timeout

    cancelled = cancelled or (cancel_event is not None and cancel_event.is_set())
    triggered = None if status == "STOP" else status == "TD" and not cancelled
    result = {"triggered": triggered, "status": status,
              "waited_s": round(time.monotonic() - started, 2)}
    if cancelled:
        result["cancelled"] = True
    elif status is None:
        result["note"] = "No trigger status was observed before the timeout."
    elif status == "STOP":
        result["note"] = "The scope is stopped; this does not identify whether a single capture completed."
    return result
