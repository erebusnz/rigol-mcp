"""Deterministic heuristics for waveform analysis."""

from rigol_mcp.waveform_timing import NOISE_FILL_FRACTION, SCREEN_V_DIVISIONS, assess_timing

LOW_FILL_FRACTION = 0.20


def _fmt_si(value: float, unit: str) -> str:
    """Format a value with SI prefix (e.g. 1350000 Hz → '1.35 MHz')."""
    if value == 0:
        return f"0 {unit}"
    abs_v = abs(value)
    for threshold, prefix in ((1e9, "G"), (1e6, "M"), (1e3, "k"), (1.0, ""), (1e-3, "m"), (1e-6, "µ"), (1e-9, "n")):
        if abs_v >= threshold:
            return f"{value / threshold:.4g} {prefix}{unit}"
    return f"{value:.4g} {unit}"


def describe_waveform(data: dict) -> str:
    """Produce a human-readable analysis of a waveform capture."""
    voltages = data["voltages_v"]
    times    = data["times_s"]
    n        = len(voltages)
    vmin     = data["vmin_v"]
    vmax     = data["vmax_v"]
    vmean    = data["vmean_v"]
    vpp      = vmax - vmin
    t_start  = data["time_start_s"]
    t_end    = data["time_end_s"]
    window_s = t_end - t_start
    x_inc    = data["time_increment_s"]
    ch       = data["channel"]
    # Warnings raised during capture (e.g. channel auto-enabled) — merged into the
    # analysis warnings so they survive every return path.
    upstream_warnings = list(data.get("warnings") or [])

    lines = [f"=== Waveform: {ch} ==="]

    # --- Time window ---
    lines.append(
        f"Window : {_fmt_si(t_start,'s')} → {_fmt_si(t_end,'s')}  "
        f"({_fmt_si(window_s,'s')} total, {_fmt_si(x_inc,'s')}/point, {n} pts)"
    )

    # --- Amplitude ---
    lines.append(
        f"Voltage: Vpp={_fmt_si(vpp,'V')}, Vmin={_fmt_si(vmin,'V')}, "
        f"Vmax={_fmt_si(vmax,'V')}, DC offset={_fmt_si(vmean,'V')}"
    )

    # --- Vertical scale context (optional: only when the caller passes the channel scale) ---
    # Judging amplitude against the configured V/div is what tells noise apart from signal:
    # 320 mVpp is a real trace at 50 mV/div but pure noise at 1.25 V/div. Without this the
    # analyser would confidently report a frequency for what is just the noise floor.
    y_scale = data.get("y_scale_v_per_div")
    full_scale_vpp = y_scale * SCREEN_V_DIVISIONS if y_scale else None
    fill_frac = vpp / full_scale_vpp if full_scale_vpp else None
    if full_scale_vpp:
        lines.append(
            f"Vert   : {_fmt_si(y_scale,'V')}/div, {_fmt_si(full_scale_vpp,'V')} full screen "
            f"({SCREEN_V_DIVISIONS} div) — signal fills {fill_frac*100:.1f}% of vertical range"
        )

    # --- Noise-floor guard: a trace that barely fills the screen is almost certainly noise
    # (or an unconnected input). Flag it and suppress the shape/frequency interpretation
    # rather than reporting a spurious oscillation. ---
    if fill_frac is not None and fill_frac < NOISE_FILL_FRACTION:
        divs_pp = vpp / y_scale
        lines.append("Shape  : low-amplitude / likely noise — frequency & shape interpretation suppressed")
        lines.append("")
        lines.append("Warnings:")
        for w in upstream_warnings:
            lines.append(f"  ⚠ {w}")
        lines.append(
            f"  ⚠ Vpp ({_fmt_si(vpp,'V')}) is only {fill_frac*100:.1f}% of the {_fmt_si(full_scale_vpp,'V')} "
            f"vertical full-scale window ({_fmt_si(y_scale,'V')}/div, ≈{divs_pp:.2f} divisions peak-to-peak). "
            "At this level the trace is dominated by noise / ADC quantisation, so any frequency or shape "
            "reading would be meaningless. Reduce V/div (zoom in vertically) until the signal fills a few "
            "divisions, then re-capture — or check the probe/connection if you expected a larger signal."
        )
        return "\n".join(lines)

    timing = assess_timing(data)
    period_est = timing.period_s
    is_pulse = timing.two_levels

    if vpp <= 1e-3:
        lines.append("Shape  : DC / flat (Vpp at most 1 mV)")
    elif timing.rate_range_hz:
        low, high = timing.rate_range_hz
        lines.append(f"Shape  : varying period (observed cycle rates {_fmt_si(low, 'Hz')} to {_fmt_si(high, 'Hz')})")
    elif is_pulse:
        if timing.pulse_width_s is not None:
            shape = f"pulse / square wave (one pulse, width {_fmt_si(timing.pulse_width_s, 's')})"
        elif timing.single_interval is not None:
            duration, high_percent = timing.single_interval
            shape = f"pulse / square wave (one like-edge interval of {_fmt_si(duration, 's')}, {high_percent:.0f}% high)"
        elif period_est:
            shape = "pulse / square wave"
            if timing.duty_percent is not None:
                shape += f" (~{timing.duty_percent:.0f}% duty cycle)"
        else:
            shape = "two-level trace"
        lines.append(f"Shape  : {shape}")
    elif period_est is None:
        shape = "complex waveform"
        if timing.edge_count < 2:
            diffs = [voltages[i] - voltages[i - 1] for i in range(1, min(50, n))]
            if sum(d > 0 for d in diffs) > len(diffs) * 0.7:
                shape = "rising ramp / positive slope"
            elif sum(d < 0 for d in diffs) > len(diffs) * 0.7:
                shape = "falling ramp / negative slope"
        lines.append(f"Shape  : {shape}")
    else:
        # Detect envelope trend via RMS of first vs last third
        third = n // 3
        def _rms(seg):
            m = sum(seg) / len(seg)
            return (sum((v - m) ** 2 for v in seg) / len(seg)) ** 0.5

        rms_first = _rms(voltages[:third])
        rms_last  = _rms(voltages[-third:])
        envelope_ratio = rms_last / rms_first if rms_first > 0 else 1.0

        if envelope_ratio < 0.7:
            decay_pct = (1 - envelope_ratio) * 100
            shape = f"damped oscillation (RMS amplitude decays ~{decay_pct:.0f}% over capture)"
        elif envelope_ratio > 1.4:
            grow_pct = (envelope_ratio - 1) * 100
            shape = f"growing oscillation (RMS amplitude grows ~{grow_pct:.0f}% — capture may include startup/ramp-up)"
        else:
            shape = "sustained oscillation"

        lines.append(f"Shape  : {shape}")

    if period_est and period_est > 0:
        crossing_label = "pulse edges" if is_pulse else "level crossings"
        lines.append(
            f"Freq   : ~{_fmt_si(1 / period_est,'Hz')}  (period ~{_fmt_si(period_est,'s')},  "
            f"{window_s / period_est:.1f} cycles visible,  {timing.edge_count} {crossing_label})"
        )

    if timing.reason and vpp > 1e-3:
        label = "Duty" if period_est else "Timing"
        lines.append(f"{label:<7}: unresolved — {timing.reason}")

    # --- Data quality warnings ---
    warnings = list(upstream_warnings)
    edge_thr = max(vpp * 0.05, 4e-3)

    # Low amplitude: real signal, but small relative to full scale so noisy and imprecise.
    # (Below NOISE_FILL_FRACTION we already returned above; this is the 10–20% band.)
    if fill_frac is not None and fill_frac < LOW_FILL_FRACTION:
        warnings.append(
            f"Low amplitude: Vpp ({_fmt_si(vpp,'V')}) fills only {fill_frac*100:.0f}% of the "
            f"{_fmt_si(full_scale_vpp,'V')} vertical window ({_fmt_si(y_scale,'V')}/div). The reading is "
            "usable but noisy — reduce V/div so the signal fills more of the screen for a cleaner measurement."
        )

    # Clipping: a genuinely clipped signal has a FLAT top/bottom — a run of consecutive
    # samples pinned at (nearly) the same extreme voltage. Proximity to a rail alone is not
    # enough: a clean sine dwells near its peaks by curvature (~15% of its samples land within
    # 2% of a rail) without ever going flat, so a near-rail count fires on every clean sine.
    # Look for flat runs instead, where successive samples barely change near the extreme.
    flat_eps  = max(vpp * 0.001, 1e-4)   # max adjacent-sample change within a "flat" run
    rail_band = max(vpp * 0.03, 1e-3)    # how close to the rail the run must sit
    min_run   = max(int(n * 0.01), 8)    # min consecutive flat samples to call it clipping

    def _max_flat_run(target):
        best = run = 0
        for i in range(n):
            if abs(voltages[i] - target) < rail_band:
                run = run + 1 if (run and abs(voltages[i] - voltages[i - 1]) < flat_eps) else 1
                best = max(best, run)
            else:
                run = 0
        return best

    if not is_pulse and vpp > 1e-3:
        flat_run = max(_max_flat_run(vmax), _max_flat_run(vmin))
        if flat_run >= min_run:
            warnings.append(
                f"Possible clipping: flat run of {flat_run} samples pinned at the voltage rail. "
                "Increase V/div or reduce probe attenuation."
            )

    # Burst / partial capture: quiet segments at start or end
    if n >= 10:
        seg = max(n // 5, 2)
        def _seg_rms(s): return (sum((v - vmean) ** 2 for v in s) / len(s)) ** 0.5
        rms_head = _seg_rms(voltages[:seg])
        rms_tail = _seg_rms(voltages[-seg:])
        rms_body = _seg_rms(voltages[seg:-seg]) if n > 2 * seg else _seg_rms(voltages)
        if rms_body > 0:
            if rms_head < rms_body * 0.15:
                warnings.append(
                    "Signal is quiet at the start of the capture compared with the middle."
                )
            if rms_tail < rms_body * 0.15:
                warnings.append(
                    "Signal is quiet at the end of the capture compared with the middle."
                )

    # DC baseline wander: compare head vs tail means, but average each over an integer number
    # of detected cycles rather than a fixed 10% slice. A periodic capture that simply spans a
    # non-integer number of cycles has head/tail slices that differ purely from partial-cycle
    # averaging (e.g. a window starting near +peak and ending near −peak) — that is not a
    # baseline shift. Averaging whole cycles cancels the AC content so each window reflects the
    # true local DC. Needs a trustworthy period (post-hysteresis) and at least ~3 cycles.
    if period_est and period_est > 0 and x_inc > 0:
        cyc_samples = int(round(period_est / x_inc))
        num_cycles = window_s / period_est
        if cyc_samples >= 4 and num_cycles >= 3 and 2 * cyc_samples <= n:
            mean_head = sum(voltages[:cyc_samples]) / cyc_samples
            mean_tail = sum(voltages[-cyc_samples:]) / cyc_samples
            if abs(mean_tail - mean_head) > vpp * 0.15 and vpp > 1e-3:
                warnings.append(
                    f"DC baseline shifts {_fmt_si(mean_tail - mean_head, 'V')} from start to end — "
                    "capture may span a transient or settling event."
                )

    if timing.edge_count < 4 and vpp > 1e-3:
        warnings.append("Fewer than 2 complete cycles identified — the scope's FREQUENCY reading may be unavailable.")

    if period_est and not is_pulse and any(abs(v - vmean) > edge_thr for v in (voltages[0], voltages[-1])):
        lines.append("Window : starts or ends mid-cycle relative to the trace mean.")

    if warnings:
        lines.append("")
        lines.append("Warnings:")
        for w in warnings:
            lines.append(f"  ⚠ {w}")

    return "\n".join(lines)
