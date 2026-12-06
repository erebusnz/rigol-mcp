"""Timing evidence from uniformly spaced oscilloscope samples."""

from dataclasses import dataclass
from math import ceil, floor, isfinite, sqrt
from statistics import median

from rigol_mcp.scpi import INVALID_SENTINEL

SCREEN_V_DIVISIONS = 8
NOISE_FILL_FRACTION = 0.10
MIN_PERIOD_POINTS = 12
MIN_PLATEAU_POINTS = 3
MAX_PERIOD_DEVIATION = 0.10
MIN_REPEAT_CORRELATION = 0.80
MAX_DUTY_SPREAD = 0.05


@dataclass
class Timing:
    """A period or duty is populated only when the samples support that claim."""

    two_levels: bool = False
    edge_count: int = 0
    period_s: float | None = None
    duty_percent: float | None = None
    pulse_width_s: float | None = None
    single_interval: tuple[float, float] | None = None  # duration, percent high
    rate_range_hz: tuple[float, float] | None = None
    reason: str = ""


def _crossings(data: dict, level: float) -> tuple[list[float], bool]:
    """Interpolate at the requested voltage, confirming each edge outside a Schmitt band."""
    voltages, times = data["voltages_v"], data["times_s"]
    band = (data["vmax_v"] - data["vmin_v"]) * 0.125
    edges = []
    side = 0
    first_rising = False
    pending = None
    previous = voltages[0] - level
    for i, voltage in enumerate(voltages):
        value = voltage - level
        if i and previous * value <= 0 and value != previous:
            pending = times[i - 1] - (times[i] - times[i - 1]) * previous / (value - previous)
        previous = value
        if value > band:
            next_side = 1
        elif value < -band:
            next_side = -1
        else:
            continue
        if not side:
            first_rising = next_side < 0
        elif side != next_side and pending is not None:
            edges.append(pending)
            pending = None
        side = next_side
    return edges, first_rising


def _repeat_correlation(values, lag: float, centre: float) -> float:
    """Pearson correlation over the overlap, interpolated at a fractional period."""
    shift = floor(lag)
    fraction = lag - shift
    count = len(values) - ceil(lag)
    sum_x = sum_y = xx = yy = xy = 0.0
    for i in range(count):
        x = values[i] - centre
        j = i + shift
        y = values[j] - centre
        if fraction:
            y += fraction * (values[j + 1] - values[j])
        sum_x += x
        sum_y += y
        xx += x * x
        yy += y * y
        xy += x * y
    var_x = xx - sum_x * sum_x / count
    var_y = yy - sum_y * sum_y / count
    if min(var_x, var_y) <= 0:
        return 0.0
    return (xy - sum_x * sum_y / count) / sqrt(var_x * var_y)


def _period_trend(intervals: list[float], dt: float, period: float) -> float:
    """Signed change between early and late cycles above resolution and timing scatter."""
    if len(intervals) < 4:
        return 0.0
    block = max(1, len(intervals) // 3)
    change = median(intervals[-block:]) - median(intervals[:block])
    # One long first or last interval can mimic drift while the intervening periods reverse direction.
    variation = sum(abs(b - a) for a, b in zip(intervals, intervals[1:]))
    if abs(change) < 0.5 * variation:
        return 0.0
    slope = change / (len(intervals) - block)
    residuals = [duration - i * slope for i, duration in enumerate(intervals)]
    centre = median(residuals)
    mad = median(abs(value - centre) for value in residuals)
    return change if abs(change) > max(2 * dt, 0.01 * period, 6 * mad) else 0.0


def assess_timing(data: dict) -> Timing:
    values = data["voltages_v"]
    lo, hi = data["vmin_v"], data["vmax_v"]
    span = hi - lo
    dt = data["time_increment_s"]
    scale = data.get("y_scale_v_per_div")
    result = Timing()
    if (not isfinite(dt) or dt <= 0 or not isfinite(data["vmean_v"])
            or max(abs(lo), abs(hi)) >= INVALID_SENTINEL):
        result.reason = "Invalid samples or time increment."
        return result
    if span <= 0.001 or (scale and span < NOISE_FILL_FRACTION * SCREEN_V_DIVISIONS * scale):
        result.reason = "Insufficient signal amplitude."
        return result

    rail_band = 0.15 * span
    result.two_levels = sum(min(v - lo, hi - v) < rail_band for v in values) > 0.70 * len(values)
    level = (lo + hi) / 2 if result.two_levels else data["vmean_v"]
    edges, first_rising = _crossings(data, level)
    result.edge_count = len(edges)
    if len(edges) < 3:
        if result.two_levels and len(edges) == 2 and edges[1] - edges[0] >= MIN_PLATEAU_POINTS * dt:
            result.pulse_width_s = edges[1] - edges[0]
        result.reason = "No complete interval between like edges."
        return result

    periods = [edges[i + 2] - edges[i] for i in range(len(edges) - 2)]
    period = median(periods)
    points = period / dt
    if points < MIN_PERIOD_POINTS or min(periods) <= 0:
        result.reason = f"Only {points:.1f} samples per candidate period."
        return result
    # A sweep changes both rising-to-rising and falling-to-falling intervals in the same direction.
    if (_period_trend(periods[::2], dt, period) * _period_trend(periods[1::2], dt, period) > 0
            and min(periods) >= MIN_PERIOD_POINTS * dt):
        result.rate_range_hz = (1 / max(periods), 1 / min(periods))
        return result
    deviations = sorted(abs(duration - period) for duration in periods)
    if deviations[ceil(0.9 * len(deviations)) - 1] > MAX_PERIOD_DEVIATION * period:
        result.reason = "Like-edge intervals are irregular."
        return result

    widths = [b - a for a, b in zip(edges, edges[1:])]
    resolved_widths = result.two_levels and min(widths) >= MIN_PLATEAU_POINTS * dt
    first_high = 0 if first_rising else 1
    high_widths = widths[first_high::2]
    if len(periods) < 2 or len(values) - ceil(points) < floor(points) - 1:
        if resolved_widths and len(periods) <= 2:
            result.single_interval = (periods[0], 100 * high_widths[0] / periods[0])
        result.reason = "Too little overlap to compare two cycles."
        return result
    if _repeat_correlation(values, points, level) < MIN_REPEAT_CORRELATION:
        result.reason = "The waveform does not repeat at the candidate period."
        return result

    result.period_s = period
    if result.two_levels:
        low_widths = widths[1 - first_high::2]
        if not resolved_widths:
            result.reason = "Pulse widths are too short to resolve duty."
        elif max(max(w) - min(w) for w in (high_widths, low_widths)) > MAX_DUTY_SPREAD * period:
            result.reason = "Pulse widths vary across the record."
        else:
            # Discard partial cycles at either end. The record's high fraction can be biased.
            cycles = (len(edges) - 1) // 2
            result.duty_percent = 100 * sum(high_widths[:cycles]) / (edges[2 * cycles] - edges[0])
    return result


def crossing_offset(current: dict, reference: dict, level_v: float, slope: str, offset_s: float) -> dict:
    """Suggest an offset from two independent shots taken with the same edge trigger and scale."""
    dt = current["time_increment_s"]
    if current["channel"] != reference["channel"] or dt != reference["time_increment_s"]:
        return {"reason": "Channel or sample interval changed between acquisitions."}
    period = assess_timing(current).period_s
    reference_period = assess_timing(reference).period_s
    if period is None or reference_period is None or abs(period - reference_period) > 0.02 * period:
        return {"reason": "The two acquisitions do not establish a consistent period."}

    tolerance = max(2 * dt, 0.01 * period)
    phases = []
    for record in (current, reference):
        edges, first_rising = _crossings(record, level_v)
        first = 0 if first_rising == (slope == "POS") else 1
        requested = edges[first::2]
        if len(requested) < 2 or any(abs(b - a - period) > 2 * tolerance for a, b in zip(requested, requested[1:])):
            return {"reason": "The requested crossing is not resolved once per cycle."}
        phases.append(requested)
    anchor = min(phases[0], key=abs)
    error = max(abs((t - anchor + period / 2) % period - period / 2) for times in phases for t in times)
    if error > tolerance:
        return {"reason": "The requested crossing changes phase relative to the trigger."}
    crossing = phases[0][-1]
    return {"offset_s": offset_s + crossing - current["time_end_s"], "crossing_time_s": crossing,
            "phase_error_s": error, "phase_tolerance_s": tolerance}
