"""Trigger sweep, holdoff and coupling; acquisition type, averages and memory depth;
and waiting for a trigger.

Every setter validates its arguments before the first write and reads each setting back.
The readback is the confirmation: on a DHO804 (firmware 00.01.01) a memory depth above what
the scope can give is replaced by the deepest one available, and a holdoff beyond its range
by the limit, both without an entry in the error queue; an invalid average count is
replaced by 2.
"""

import math
import time

from rigol_mcp.scope import check_scpi_error, get_driver

_SWEEP = {"AUTO": "AUTO", "NORM": "NORM", "NORMAL": "NORM"}
_COUPLING = {"AC": "AC", "DC": "DC", "LFR": "LFR", "LFREJECT": "LFR", "HFR": "HFR", "HFREJECT": "HFR"}
_TYPE = {"NORM": "NORM", "NORMAL": "NORM", "PEAK": "PEAK", "AVER": "AVER", "AVERAGE": "AVER", "AVERAGES": "AVER"}
_DEPTH_SUFFIX = {"K": 1_000, "M": 1_000_000}

_READBACK_TIMEOUT = 1.5    # a new memory depth reads back after about 0.4 s
_READBACK_INTERVAL = 0.05
_STATUS_SETTLE = 0.4       # the trigger status follows a change after about 0.3 s
_MAX_WAIT_S = 120.0


def _driver(scope):
    driver = get_driver(scope)
    if not driver.supports_acquisition_settings:
        raise NotImplementedError(f"Trigger and acquisition settings are not implemented for {driver.name}")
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


def _depth_token(points: int) -> str:
    """The scope takes 10k and 1M, not 10000 and 1000000."""
    for suffix, factor in (("M", 1_000_000), ("k", 1_000)):
        if points % factor == 0:
            return f"{points // factor}{suffix}"
    return str(points)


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


def get_trigger_options(scope) -> dict:
    return {
        "sweep": scope.query(":TRIGger:SWEep?").strip(),
        "holdoff_s": _as_float(scope.query(":TRIGger:HOLDoff?")),
        "coupling": scope.query(":TRIGger:COUPling?").strip(),
        "status": scope.query(":TRIGger:STATus?").strip(),
    }


def set_trigger_options(scope, sweep: str | None = None, holdoff_s: float | None = None,
                        coupling: str | None = None) -> dict:
    """Set the trigger sweep (AUTO or NORM), holdoff and coupling; return what the scope reads back.

    A single sweep is armed with ``single``, not here. Setting the sweep does not start a
    stopped scope.
    """
    driver = _driver(scope)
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
    return get_trigger_options(scope)


def set_acquisition(scope, acquisition_type: str | None = None, averages: int | None = None,
                    memory_depth=None) -> dict:
    """Set the acquisition type, the average count and the memory depth; return the readbacks.

    ``memory_depth`` is AUTO, a number of points, or a value such as 10k or 1M. Which depths
    exist depends on the model, the channels in use, the acquisition type and the timebase;
    a depth the scope does not take is reported as an error, with the depth it is at.
    """
    driver = _driver(scope)
    if acquisition_type is None and averages is None and memory_depth is None:
        raise ValueError("Give at least one of acquisition_type, averages and memory_depth")
    if acquisition_type is not None:
        acquisition_type = _choice("acquisition_type", acquisition_type, _TYPE)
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
        scope.write(f":ACQuire:MDEPth {'AUTO' if points is None else _depth_token(points)}")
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
            return math.isclose(_as_float(text), points, rel_tol=1e-3)
        observed = _await(scope, ":ACQuire:MDEPth?", same)
        if not same(observed):
            raise RuntimeError(f"Memory depth readback mismatch: requested {_depth_token(points)}, the scope "
                               f"is now at {observed} points. The requested depth is not available with "
                               f"the present channels, acquisition type and timebase, or not on this model.")
    elif memory_depth is not None:
        time.sleep(_STATUS_SETTLE)   # AUTO has no value to wait for
    return {
        "acquisition_type": scope.query(":ACQuire:TYPE?").strip(),
        "averages": scope.query(":ACQuire:AVERages?").strip(),
        "memory_depth_points": _as_float(scope.query(":ACQuire:MDEPth?")),
        "memory_depth_requested": None if memory_depth is None else ("AUTO" if points is None else points),
        "sample_rate_hz": _as_float(scope.query(":ACQuire:SRATe?")),
    }


def wait_for_trigger(scope, timeout_s: float = 5.0) -> dict:
    """Wait until a running scope reports a trigger (status TD), for at most ``timeout_s``.

    Not triggered is a result, not an error: WAIT (normal sweep) or AUTO (auto sweep) means
    the scope runs without a trigger. A stopped scope is reported at once. The status
    follows a settings change after about 0.3 s, so the first reading is taken after a
    short pause.
    """
    _driver(scope)
    if isinstance(timeout_s, bool) or not math.isfinite(timeout_s) or not 0 < timeout_s <= _MAX_WAIT_S:
        raise ValueError(f"timeout_s must be above 0 and at most {_MAX_WAIT_S:g} seconds, not {timeout_s!r}")
    started = time.monotonic()
    deadline = started + timeout_s
    time.sleep(min(_STATUS_SETTLE, timeout_s))
    while True:
        status = scope.query(":TRIGger:STATus?").strip().upper()
        if status in ("TD", "STOP") or time.monotonic() >= deadline:
            break
        time.sleep(_READBACK_INTERVAL)
    result = {"triggered": status == "TD", "status": status, "waited_s": round(time.monotonic() - started, 2)}
    if status == "STOP":
        result["note"] = "The scope is stopped: start it with run, or arm one capture with single."
    return result
