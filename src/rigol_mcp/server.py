"""Rigol DS1000Z MCP server."""

import argparse
import base64
import hmac
import json
import sys
import os
import ssl
from contextlib import asynccontextmanager
from datetime import datetime
from importlib.metadata import version
from pathlib import Path
from threading import Event
from time import perf_counter


import asyncio

from dotenv import load_dotenv

# Load configuration from a local .env file (e.g. RIGOL_IP, RIGOL_USB, RIGOL_USB_SERIAL)
# before anything reads os.environ. Existing environment variables (e.g. those passed via
# the MCP client's `env` block) take precedence and are not overridden.
load_dotenv()

import mcp.types as types
import pyvisa
from mcp.server import Server
from mcp.server.stdio import stdio_server

from rigol_mcp.waveform_analysis import describe_waveform as _describe_waveform
from rigol_mcp.memory_export import get_acquisition_info, export_acquisition
from rigol_mcp.acquisition_settings import (
    arm_and_get_waveforms, set_acquisition, set_trigger_options, suggest_timebase_offset, wait_for_trigger,
)
from rigol_mcp.models import ANALOG_CHANNELS
from rigol_mcp.worker import InstrumentWorker
from rigol_mcp.scope import (
    get_scope, invalidate_scope, disconnect_scope, usb_in_use, active_backend,
    screenshot_png,
    get_cursor_mode, set_cursor_mode, set_cursor_positions, get_cursor_values,
    send_raw, check_scpi_error,
    run, stop, arm_single, single, autoscale,
    idn, connection_info,
    measure, measure_between, MEASURE_ITEMS, MEASURE_ITEMS_TWO_SOURCE,
    get_scope_state, set_channel, set_timebase, set_trigger, get_waveform,
)

_worker: InstrumentWorker | None = None
_worker_users = 0


async def _close_scope():
    async with _scope_lock:
        disconnect_scope()


@asynccontextmanager
async def _instrument_lifespan(_server):
    """Share one worker across sessions; HTTP also retains it between sessions."""
    global _worker, _worker_users, _scope_lock
    if _worker is None:
        _scope_lock = asyncio.Lock()
        _worker = InstrumentWorker(_close_scope)
    elif _worker_users == 0:
        raise RuntimeError("Instrument worker is shutting down")
    _worker_users += 1
    try:
        yield {}
    finally:
        _worker_users -= 1
        if _worker_users == 0:
            try:
                await _worker.aclose()
            finally:
                _worker = None


server = Server(
    "rigol-mcp",
    version=version("rigol-mcp"),
    lifespan=_instrument_lifespan,
    instructions=(
        "Rigol oscilloscope control over SCPI.\n"
        "- Read the scope with the data tools first: measure/measure_between for numeric "
        "readings, get_waveform for trace shape/frequency/amplitude analysis, "
        "get_scope_state for configuration. They return compact structured text that is "
        "far cheaper and easier to reason over than an image.\n"
        "- screenshot is a fallback for genuinely visual checks only (on-screen menus, "
        "cursor placement, confirming what a human sees) — do not use it as the default "
        "way to inspect signals.\n"
        "- Call tools strictly sequentially, never concurrently: all commands share one "
        "instrument connection."
    ),
)

# Protects individual VISA operations within the instrument worker. Its queue
# additionally serialises complete tools, including readback and screenshot cleanup.
_scope_lock = asyncio.Lock()
_last_call_time: float = 0.0
_MIN_INTERVAL = 0.1          # 100 ms minimum between SCPI operations
_POST_SCREENSHOT_DELAY = 2.0 # scope needs recovery time after large display transfer
_MAX_ATTEMPTS = 3            # initial try + 2 reconnect-and-retry attempts
_RETRY_BACKOFF = 0.2         # seconds to let a flaky USB link settle before retrying

# Communication faults that warrant a reconnect-and-retry. Other exceptions (e.g. bad
# arguments, SCPI errors) are bugs/usage errors and must propagate unretried.
_RETRYABLE = (pyvisa.errors.VisaIOError, UnicodeDecodeError, OSError)

# send_raw sends arbitrary SCPI and can put the scope in any state, so it is opt-in:
# it is only advertised and accepted when RIGOL_ENABLE_SEND_RAW is set to a truthy value.
_SEND_RAW_ENV = "RIGOL_ENABLE_SEND_RAW"


def _send_raw_enabled() -> bool:
    return os.environ.get(_SEND_RAW_ENV, "").strip().lower() not in ("", "0", "false", "no", "off")


async def _call(fn, *args, _retry=True, **kwargs):
    """Call fn(scope, *args, **kwargs) with the cached connection.

    Serialises concurrent calls via a lock, enforces a minimum inter-command gap, and
    recovers from communication faults by reconnecting and retrying (up to _MAX_ATTEMPTS).
    USBTMC links in particular occasionally drop the first access after opening or after a
    large transfer; a reconnect on a fresh session clears it. The last failure propagates.
    """
    global _last_call_time
    async with _scope_lock:
        deadline = _last_call_time + _MIN_INTERVAL
        # Use a high-resolution clock and recheck after sleeps, which can wake early.
        while (remaining := deadline - perf_counter()) > 0:
            await asyncio.sleep(remaining)
        try:
            for attempt in range(1, _MAX_ATTEMPTS + 1):
                try:
                    return fn(get_scope(), *args, **kwargs)
                except _RETRYABLE:
                    invalidate_scope()  # drop the session so the next attempt reconnects
                    if not _retry or attempt == _MAX_ATTEMPTS:
                        raise
                    await asyncio.sleep(_RETRY_BACKOFF)
        finally:
            _last_call_time = perf_counter()


@server.list_tools()
async def list_tools() -> list[types.Tool]:
    tools = [
        types.Tool(
            name="disconnect",
            description="Release this server's cached scope connection without opening one or "
                        "sending acquisition commands. Waits for any current scope operation to "
                        "finish. A later scope tool may reconnect. Does not disconnect other servers.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="get_acquisition_info",
            description="Read acquisition status, sample rate, memory-depth setting, enabled channels, "
                        "and implemented transfer modes. Does not arm or stop the scope. AUTO memory "
                        "depth is a setting; export preambles report actual record lengths.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="export_acquisition",
            description="Export the complete stopped acquisition memory to binary sample files and a "
                        "JSON manifest (DS1000Z: uint8; DHO: little-endian uint16). Returns paths and compact integrity/timing summaries. "
                        "Defaults to all enabled analog channels. Requires STOP; never stops, rearms, "
                        "enables channels, or falls back to screen data. Keep scope controls untouched "
                        "during export. Partial transfers are saved and explicitly marked incomplete.",
            inputSchema={
                "type": "object", "additionalProperties": False,
                "properties": {
                    "channels": {"type": "array", "minItems": 1, "maxItems": len(ANALOG_CHANNELS),
                                 "uniqueItems": True, "items": {"type": "string",
                                 "enum": list(ANALOG_CHANNELS)}},
                    "output_dir": {"type": "string", "description": "Local parent directory; "
                                   "defaults to RIGOL_WAVEFORM_DIR or waveforms/. A unique export "
                                   "subdirectory is created; existing captures are never overwritten."},
                },
            },
        ),
        types.Tool(
            name="screenshot",
            description=(
                "Capture a screenshot of the oscilloscope display. "
                "Returns the image and the absolute path where the PNG was saved. "
                "This is a fallback, not the primary way to read the scope: for numeric "
                "readings use measure/measure_between and for trace data use get_waveform — "
                "they return compact structured text that is faster and cheaper to reason "
                "over than an image. Reach for screenshot only when a genuinely visual check "
                "is needed (on-screen menus/UI state, cursor placement, display rendering, "
                "or confirming what a human sees). "
                "Do not call concurrently with any other rigol tool."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        types.Tool(
            name="idn",
            description=(
                "Identify the instrument and report connection details. "
                "Always returns the connection block (transport, RIGOL_USB/RIGOL_IP env "
                "vars, backend hint, resource string, session state, and the detected "
                "dialect driver — DS1000Z, DHO, …), documented model and available analog "
                "channels, followed by the scope's *IDN? string. "
                "If the *IDN? query fails, the connection block is still returned with "
                "the error — use it to spot LAN-vs-USB misconfig or an unreachable IP "
                "before assuming the scope itself is the problem. "
                "Call this first to verify connectivity and confirm the correct driver "
                "was selected. "
                "Do not call concurrently with any other rigol tool."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        types.Tool(
            name="get_scope_state",
            description=(
                "Return a snapshot of the scope's current configuration: "
                "active channels (scale, offset, coupling, probe), timebase, and trigger. "
                "Call this at the start of a session to understand the current setup. "
                "Do not call concurrently with any other rigol tool."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        types.Tool(
            name="set_channel",
            description=(
                "Configure a channel. Only specified parameters are changed. "
                "channel must exist on the connected model; idn reports available analog channels. "
                "scale_v_div: V/div. offset_v: volts. coupling: AC, DC, or GND. "
                "probe: attenuation ratio (1, 10, 100, …). "
                "On MHO900/MHO98, scale/offset changes require a displayed channel or display=true "
                "in this call; hide the channel in a separate call afterward if needed. "
                "Parameter names match get_scope_state output for easy round-tripping. "
                "Returns the resulting channel configuration. "
                "Do not call concurrently with any other rigol tool."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "channel":    {"type": "string", "enum": list(ANALOG_CHANNELS)},
                    "display":    {"type": "boolean", "description": "Turn channel on/off"},
                    "scale_v_div": {"type": ["number", "string"], "description": "Vertical scale in V/div"},
                    "offset_v":   {"type": ["number", "string"], "description": "Vertical offset in volts"},
                    "coupling":   {"type": "string", "enum": ["AC", "DC", "GND"]},
                    "probe":      {"type": ["number", "string"], "description": "Probe attenuation ratio (e.g. 1, 10, 100)"},
                },
                "required": ["channel"],
            },
        ),
        types.Tool(
            name="set_timebase",
            description=(
                "Set the horizontal timebase. "
                "scale_s_div: seconds per division (e.g. 0.001 for 1 ms/div). "
                "offset_s shifts the displayed window relative to the trigger. "
                "For alignment to a particular voltage crossing, use suggest_timebase_offset. "
                "Parameter names match get_scope_state output for easy round-tripping. "
                "Returns the resulting timebase configuration. "
                "Do not call concurrently with any other rigol tool."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "scale_s_div": {"type": ["number", "string"], "description": "Time per division in seconds"},
                    "offset_s":    {"type": ["number", "string"], "description": "Trigger offset in seconds"},
                },
                "required": [],
            },
        ),
        types.Tool(
            name="set_trigger",
            description=(
                "Configure edge trigger. "
                "source: an analog channel available on the connected model, or EXT. "
                "slope: POS (rising), NEG (falling), or RFAL (either). "
                "level: trigger level in volts. "
                "Returns the resulting trigger configuration and any verification warnings. "
                "Do not call concurrently with any other rigol tool."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "source": {"type": "string", "description": "Trigger source, e.g. CHAN1"},
                    "slope":  {"type": "string", "enum": ["POS", "NEG", "RFAL"]},
                    "level":  {"type": ["number", "string"], "description": "Trigger level in volts"},
                },
                "required": [],
            },
        ),
        types.Tool(
            name="set_trigger_options",
            description=(
                "Set trigger sweep, holdoff, or coupling on supported scopes. "
                "sweep: AUTO (keeps acquiring without a trigger) or NORM (acquires only on a trigger); "
                "arm a single capture with arm_single. "
                "holdoff_s: time after a trigger before the next one is accepted, in seconds. "
                "coupling: AC, DC, LFR (low-frequency reject) or HFR (high-frequency reject). "
                "Coupling requires an analog-channel edge trigger; holdoff is unavailable for some trigger types. "
                "Commands are sent only for the given settings. Each is read back from the scope; "
                "a value the scope changed or refused is an error. "
                "Returns sweep, holdoff, coupling and trigger status; unavailable settings are null. "
                "Do not call concurrently with any other rigol tool."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "sweep":     {"type": "string", "enum": ["AUTO", "NORM"]},
                    "holdoff_s": {"type": ["number", "string"], "description": "Holdoff in seconds, e.g. 0.001"},
                    "coupling":  {"type": "string", "enum": ["AC", "DC", "LFR", "HFR"]},
                },
                "required": [],
            },
        ),
        types.Tool(
            name="set_acquisition",
            description=(
                "Set how samples are acquired. "
                "acquisition_type: NORM, PEAK (peak detect), AVER (average), or HRES "
                "(high resolution, DS1000Z and MHO900/MHO98). "
                "averages: a power of two, up to 1024 on DS1000Z or 65536 on DHO and MHO900/MHO98; "
                "used when the type is AVER. "
                "memory_depth: AUTO, a number of points, or a value such as 10k, 1M or 25M. Which "
                "depths exist depends on the model, the channels in use, the acquisition type and the "
                "timebase. Commands are sent only for the given settings; related settings may also "
                "change on the scope. Fixed values are read back; a value "
                "the scope did not take is an error. AUTO mode cannot always be verified; "
                "memory_depth_verification reports confirmed, unavailable, or null if not requested. "
                "Returns type, averages, memory depth and sample rate. "
                "Do not call concurrently with any other rigol tool."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "acquisition_type": {"type": "string", "enum": ["NORM", "PEAK", "AVER", "HRES"]},
                    "averages":         {"type": ["integer", "string"], "description": "2, 4, 8, ... 65536"},
                    "memory_depth":     {"type": ["string", "number"], "description": "AUTO, 10k, 1M, or points"},
                },
                "required": [],
            },
        ),
        types.Tool(
            name="wait_for_trigger",
            description=(
                "Wait until the running scope reports a trigger (status TD), for up to timeout_s "
                "seconds (default 5, at most 120). Returns triggered (true, false, or null for STOP), the last trigger "
                "status and the time waited. No trigger within the time is a result, not an error: "
                "WAIT (normal sweep) or AUTO (auto sweep) means the scope runs without a trigger. "
                "The status can be null if no reading was made in time. STOP is reported separately; "
                "this tool does not establish whether a single capture completed. "
                "Communication errors are reported separately from a trigger timeout. "
                "Do not call concurrently with any other rigol tool."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "timeout_s": {"type": ["number", "string"], "description": "Longest wait in seconds"},
                },
                "required": [],
            },
        ),
        types.Tool(
            name="measure",
            description=(
                "Query a single-source built-in measurement on a channel. "
                "Preferred over screenshot for reading values — numeric results are "
                "cheaper and easier to analyse than an image. "
                "For stable readings: on DS1000Z, stop acquisition first. "
                "On DHO, keep acquisition running — the DHO measurement engine only populates "
                "item values from live acquisitions; some items (VMAX/VMIN/VTOP/FREQUENCY/…) "
                "return 9.9E37 if first queried on a stopped scope. "
                "channel must exist on the connected model; idn reports available analog channels. "
                "item: VMAX, VMIN, VPP, "
                "VTOP (pulse top flat level, histogram-derived — not the same as VMAX), "
                "VBASE (pulse base flat level — not the same as VMIN), "
                "VAMP (=VTOP−VBASE — not the same as VPP=VMAX−VMIN), "
                "VAVG, VRMS (RMS over screen window), PVRMS (RMS over one period), "
                "VUPPER/VMID/VLOWER (timing thresholds at 90%/50%/10% of VAMP by default), "
                "VARIANCE (statistical variance of voltage samples; unavailable on MHO900/MHO98), "
                "FREQUENCY, PERIOD, PWIDTH, NWIDTH, PDUTY, NDUTY, "
                "RTIME, FTIME, OVERSHOOT, PRESHOOT, "
                "PSLEWRATE, NSLEWRATE (slew rate, V/s), "
                "TVMAX, TVMIN (time position at which VMAX/VMIN occurs), "
                "MAREA (waveform area, V·s over screen window), MPAREA (area per period, V·s), "
                "PPULSES, NPULSES, PEDGES, NEDGES. "
                "A return value of 9.9E37 is the scope's invalid/overflow sentinel — "
                "it means the measurement could not be computed (e.g. FREQUENCY returns 9.9E37 "
                "when the timebase is too narrow to show a complete cycle; widen scale and retry); "
                "such values come back annotated as invalid/overflow. "
                "If the channel's display is OFF it is auto-enabled first (noted in the result). "
                "For delay or phase between two channels use measure_between. "
                "Do not call concurrently with any other rigol tool."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "channel": {"type": "string", "enum": list(ANALOG_CHANNELS)},
                    "item":    {"type": "string", "description": "Measurement item (e.g. FREQUENCY, VPP, VRMS)"},
                },
                "required": ["channel", "item"],
            },
        ),
        types.Tool(
            name="measure_between",
            description=(
                "Query a two-source delay or phase measurement between two channels. "
                "source1 is the reference channel, source2 is the measured channel. "
                "Both must be analog channels available on the connected model. "
                "DS1000Z items: RDELAY (rising-edge delay, seconds), FDELAY (falling-edge delay, seconds), "
                "RPHASE (rising-edge phase, degrees), FPHASE (falling-edge phase, degrees). "
                "DHO and MHO900/MHO98 expose a 4-way matrix: RRDELAY/RFDELAY/FRDELAY/FFDELAY and "
                "RRPHASE/RFPHASE/FRPHASE/FFPHASE (first letter = source1 edge, second = source2 edge). "
                "On those families the DS1000Z names are auto-mapped to their homogeneous equivalents "
                "(RDELAY→RRDELAY, FDELAY→FFDELAY, RPHASE→RRPHASE, FPHASE→FFPHASE). "
                "For stable readings: on DS1000Z, stop acquisition first. "
                "On DHO, keep acquisition running (see `measure` for details). "
                "A 9.9E37 result is the scope's invalid/overflow sentinel and comes back annotated; "
                "any source channel whose display is OFF is auto-enabled first (noted in the result). "
                "Do not call concurrently with any other rigol tool."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "source1": {"type": "string", "enum": list(ANALOG_CHANNELS), "description": "Reference channel"},
                    "source2": {"type": "string", "enum": list(ANALOG_CHANNELS), "description": "Measured channel"},
                    "item":    {"type": "string", "enum": [
                        "RDELAY", "FDELAY", "RPHASE", "FPHASE",
                        "RRDELAY", "RFDELAY", "FRDELAY", "FFDELAY",
                        "RRPHASE", "RFPHASE", "FRPHASE", "FFPHASE",
                    ]},
                },
                "required": ["source1", "source2", "item"],
            },
        ),
        types.Tool(
            name="get_waveform",
            description=(
                "Read the waveform currently displayed for one channel in NORM mode "
                "(up to 1,000 or 1,200 waveform points depending on the model). "
                "The channel must exist on the connected model. "
                "Preferred over screenshot for inspecting the trace — the text analysis is "
                "cheaper and easier to reason over than an image. "
                "Stop or single-trigger the scope first for consistent data. "
                "By default returns a plain-text analysis: signal shape, frequency/period, amplitude, "
                "DC offset, cycle count, and data-quality warnings (e.g. low amplitude or unresolved timing). "
                "Amplitude is judged against the channel's V/div: a trace filling under ~10% of the vertical "
                "screen is flagged as noise floor and its shape/frequency are not reported, and one filling "
                "under ~20% gets a low-amplitude warning (reduce V/div and re-capture for a clean signal). "
                "Set return_points=true for JSON arrays of the displayed waveform's time and voltage points. "
                "Use export_acquisition for the complete record in stopped acquisition memory. "
                "If the channel's display is OFF it is auto-enabled first (flagged in the warnings). "
                "Frequency and duty are reported when repeat timing and pulse widths are resolved. "
                "Do not call concurrently with any other rigol tool."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "channel": {"type": "string", "enum": list(ANALOG_CHANNELS)},
                    "return_points": {
                        "type": "boolean",
                        "description": "Return the time and voltage points for the waveform currently displayed on this channel.",
                    },
                    "raw_data": {
                        "type": "boolean", "deprecated": True,
                        "description": "Legacy alias used when return_points is omitted.",
                    },
                },
                "required": ["channel"],
            },
        ),
        types.Tool(
            name="set_cursors",
            description=(
                "Set cursor mode and/or X positions. "
                "mode: OFF, MANUAL (fixed time positions, reads voltage at those X points), "
                "TRACK (cursors snap to and follow the waveform at the X position). "
                "Omit mode to keep current mode. "
                "ax/bx: cursor A/B time positions in seconds. "
                "Returns the resulting cursor readouts, retrying unavailable values briefly. "
                "Readouts that remain invalid are labelled unavailable. "
                "Do not call concurrently with any other rigol tool."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "enum": ["OFF", "MANUAL", "TRACK"]},
                    "ax":   {"type": ["number", "string"], "description": "Cursor A X position in seconds"},
                    "bx":   {"type": ["number", "string"], "description": "Cursor B X position in seconds"},
                },
                "required": [],
            },
        ),
        types.Tool(
            name="get_cursor_values",
            description=(
                "Read current cursor mode and all cursor readouts. "
                "AX_s and BX_s are time positions in seconds. "
                "inv_delta_x is 1/Δt — the frequency between the two cursors. "
                "Retries unavailable values briefly and labels persistent invalid readouts. "
                "Do not call concurrently with any other rigol tool."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        types.Tool(
            name="send_raw",
            description=(
                "Send one SCPI text program message. A message containing a query returns "
                "its response (for example, :MEASure:ITEM? VPP,CHAN1). A write-only message "
                "checks the error queue and returns an empty string. "
                "Use as an escape hatch when no dedicated tool covers the operation. "
                "Do not call concurrently with any other rigol tool."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "SCPI command, e.g. ':CHAN1:SCAL?' or ':CHAN1:DISP ON'"},
                },
                "required": ["command"],
            },
        ),
        types.Tool(
            name="check_error",
            description="Query the SCPI error queue. Returns the error if present, or 'No error' if clear. Do not call concurrently with any other rigol tool.",
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        types.Tool(
            name="run",
            description="Start continuous acquisition. Waits briefly for an active trigger status, or reports a state timeout. Do not call concurrently with any other rigol tool.",
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        types.Tool(
            name="stop",
            description=(
                "Stop acquisition and freeze the display. "
                "Use before reading measurements or cursors for stable values. "
                "Confirms STOP before returning, or reports a state timeout. "
                "Do not call concurrently with any other rigol tool."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        types.Tool(
            name="arm_single",
            description=(
                "Arm one acquisition and return a settled trigger-status snapshot without waiting "
                "for the event. Use this before generating a stimulus yourself."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        types.Tool(
            name="single",
            description="Compatibility alias for arm_single. Arm once and return a trigger-status snapshot.",
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        types.Tool(
            name="arm_and_get_waveforms",
            description=(
                "Arm one new acquisition, wait for STOP, then return get_waveform text analysis for "
                "each requested enabled channel in order. Reports the trigger setup read back before arming. "
                "The scope stays stopped for inspection. "
                "Use get_waveform to inspect an existing shot. STOP without an observed TD returns "
                "the displayed traces labelled 'TD status not observed'. Timeout returns the last observed "
                "scope state and trigger setup."
            ),
            inputSchema={
                "type": "object", "additionalProperties": False, "required": ["channels"],
                "properties": {
                    "channels": {"type": "array", "minItems": 1, "maxItems": len(ANALOG_CHANNELS),
                                 "uniqueItems": True, "items": {"type": "string", "enum": list(ANALOG_CHANNELS)}},
                    "trigger": {
                        "type": "object", "minProperties": 1, "additionalProperties": False,
                        "description": "Optional edge settings to apply before arming. Explicit settings "
                                       "persist. Omit to use the current trigger.",
                        "properties": {
                            "source": {"type": "string", "enum": [*ANALOG_CHANNELS, "EXT"]},
                            "slope": {"type": "string", "enum": ["POS", "NEG", "RFAL"]},
                            "level": {"type": "number", "description": "Edge trigger level in volts"},
                        },
                    },
                    "timeout_s": {"type": "number", "exclusiveMinimum": 0, "maximum": 120, "default": 5,
                                  "description": "Seconds from arming to observing STOP"},
                },
            },
        ),
        types.Tool(
            name="suggest_timebase_offset",
            description=(
                "For an explicit right-edge alignment target, start and single-trigger two fresh acquisitions "
                "on the enabled channel using its current edge trigger. Return a suggested horizontal offset "
                "in seconds when the requested voltage crossing repeats at the same phase, or a reason timing "
                "is unresolved. The result is advisory. Successful capture leaves the scope stopped."
            ),
            inputSchema={
                "type": "object", "additionalProperties": False, "required": ["channel", "crossing_v", "slope"],
                "properties": {
                    "channel": {"type": "string", "enum": list(ANALOG_CHANNELS)},
                    "crossing_v": {"type": "number", "description": "Voltage to align at the last displayed sample"},
                    "slope": {"type": "string", "enum": ["POS", "NEG"], "description": "Target crossing direction"},
                    "timeout_s": {"type": "number", "exclusiveMinimum": 0, "maximum": 120, "default": 5,
                                  "description": "Trigger wait per acquisition in seconds"},
                },
            },
        ),
        types.Tool(
            name="autoscale",
            description=(
                "Run the scope's auto-setup (timebase, vertical scale, trigger). "
                "Takes a few seconds; call get_scope_state afterwards to see the resulting configuration. "
                "Do not call concurrently with any other rigol tool."
            ),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
    ]
    # send_raw is an arbitrary-SCPI escape hatch — only expose it when explicitly enabled.
    if not _send_raw_enabled():
        tools = [t for t in tools if t.name != "send_raw"]
    return tools


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[types.ContentBlock]:
    # Honour cancellation already pending before handing a job to the worker.
    await asyncio.sleep(0)
    if _worker is None or _worker_users == 0:
        raise RuntimeError("Instrument worker is not running")
    # Trigger waits can release the worker between instrument queries on cancellation.
    cancel_event = Event() if name in ("wait_for_trigger", "arm_and_get_waveforms", "suggest_timebase_offset") else None
    if cancel_event is None:
        future = _worker.submit(_dispatch_tool, name, arguments)
    else:
        future = _worker.submit(_dispatch_tool, name, arguments, cancel_event=cancel_event)
    try:
        return await asyncio.wrap_future(future)
    finally:
        if cancel_event is not None:
            cancel_event.set()


async def _dispatch_tool(name: str, arguments: dict, *, cancel_event=None) -> list[types.ContentBlock]:
    """Execute a complete tool on the instrument thread."""
    global _last_call_time
    if name == "disconnect":
        # Deliberately avoid _call: it would open a scope just to disconnect it.
        async with _scope_lock:
            result = disconnect_scope()
            # Disconnect must not erase a preceding screenshot's recovery deadline.
            _last_call_time = max(_last_call_time, perf_counter())
        return [types.TextContent(type="text", text=json.dumps(result, indent=2))]
    if name == "get_acquisition_info":
        result = await _call(get_acquisition_info)
        return [types.TextContent(type="text", text=json.dumps(result, indent=2))]
    if name == "export_acquisition":
        unknown = set(arguments) - {"channels", "output_dir"}
        if unknown:
            raise ValueError(f"Unsupported export arguments: {sorted(unknown)}; only complete records supported")
        result = await _call(export_acquisition, channels=arguments.get("channels"),
                             output_dir=arguments.get("output_dir"), _retry=False)
        return [types.TextContent(type="text", text=json.dumps(result, indent=2))]
    if name == "screenshot":
        png_bytes = await _call(screenshot_png)
        # pyvisa-py (@py, used with the WinUSB driver) can leave the USBTMC stream in a
        # state where the command right after a large screenshot transfer intermittently
        # times out; dropping the connection forces a clean USBTMC session on the next
        # call (~1 s, within the recovery window below). NI-VISA (@ivi, native USBTMC
        # driver) recovers on its own and a reconnect there actually disrupts the next
        # command — so reconnect only on @py.
        if usb_in_use() and active_backend() == "@py":
            async with _scope_lock:
                invalidate_scope()
        # Advance the cooldown timestamp so the next _call waits for the scope to recover
        # after the large display transfer before sending further SCPI commands.
        _last_call_time = perf_counter() + _POST_SCREENSHOT_DELAY

        save_dir = Path(os.environ.get("RIGOL_SCREENSHOT_DIR", "screenshots")).resolve()
        save_dir.mkdir(parents=True, exist_ok=True)
        filename = save_dir / f"screenshot_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.png"
        filename.write_bytes(png_bytes)

        b64 = base64.standard_b64encode(png_bytes).decode("ascii")
        return [
            types.TextContent(type="text", text=f"Saved: {filename}"),
            types.ImageContent(type="image", data=b64, mimeType="image/png"),
        ]

    if name == "idn":
        # connection_info reads env vars + module-level state with no device I/O. It's
        # safe to call after any outcome: on success we show what got selected (driver,
        # resource, backend), on failure we show what was attempted (transport, env vars).
        # That way the diagnostic surfaces config issues (LAN vs USB, wrong IP) that
        # would otherwise be hidden behind an opaque VI_ERROR_TMO timeout.
        try:
            idn_str = await _call(idn)
            info = connection_info()
            diag = "\n".join(f"  {k:18s}: {v}" for k, v in info.items())
            return [types.TextContent(type="text",
                text=f"Connection:\n{diag}\n\nIDN: {idn_str}")]
        except Exception as exc:
            info = connection_info()
            diag = "\n".join(f"  {k:18s}: {v}" for k, v in info.items())
            return [types.TextContent(type="text",
                text=f"Connection:\n{diag}\n\n"
                     f"*IDN? query FAILED: {type(exc).__name__}: {exc}\n\n"
                     "The connection details above show what the server was attempting "
                     "when the query failed — check that transport (USB/LAN), RIGOL_IP, "
                     "and RIGOL_USB match how the scope is actually connected.")]

    if name == "get_scope_state":
        state = await _call(get_scope_state)
        return [types.TextContent(type="text", text=json.dumps(state, indent=2))]

    if name == "set_channel":
        def _f(key):
            v = arguments.get(key)
            return float(v) if v is not None else None

        await _call(
            set_channel,
            arguments["channel"],
            display=arguments.get("display"),
            scale=_f("scale_v_div"),
            offset=_f("offset_v"),
            coupling=arguments.get("coupling"),
            probe=_f("probe"),
        )
        state = await _call(get_scope_state)
        ch = arguments["channel"].upper()
        return [types.TextContent(type="text", text=json.dumps(state["channels"][ch], indent=2))]

    if name == "set_timebase":
        def _f(key):
            v = arguments.get(key)
            return float(v) if v is not None else None

        await _call(set_timebase, scale=_f("scale_s_div"), offset=_f("offset_s"))
        state = await _call(get_scope_state)
        return [types.TextContent(type="text", text=json.dumps(state["timebase"], indent=2))]

    if name == "set_trigger":
        level = arguments.get("level")
        warnings = await _call(
            set_trigger,
            source=arguments.get("source"),
            slope=arguments.get("slope"),
            level=float(level) if level is not None else None,
        )
        state = await _call(get_scope_state)
        if warnings:
            state["trigger"]["warnings"] = warnings
        return [types.TextContent(type="text", text=json.dumps(state["trigger"], indent=2))]

    if name == "set_trigger_options":
        holdoff = arguments.get("holdoff_s")
        result = await _call(
            set_trigger_options,
            sweep=arguments.get("sweep"),
            holdoff_s=float(holdoff) if holdoff is not None else None,
            coupling=arguments.get("coupling"),
        )
        return [types.TextContent(type="text", text=json.dumps(result, indent=2))]

    if name == "set_acquisition":
        averages = arguments.get("averages")
        result = await _call(
            set_acquisition,
            acquisition_type=arguments.get("acquisition_type"),
            averages=int(averages) if averages is not None else None,
            memory_depth=arguments.get("memory_depth"),
        )
        return [types.TextContent(type="text", text=json.dumps(result, indent=2))]

    if name == "wait_for_trigger":
        timeout = arguments.get("timeout_s")
        result = await _call(wait_for_trigger, timeout_s=float(timeout) if timeout is not None else 5.0,
                             cancel_event=cancel_event, _retry=False)
        return [types.TextContent(type="text", text=json.dumps(result, indent=2))]

    if name == "arm_and_get_waveforms":
        text = await _call(arm_and_get_waveforms, arguments["channels"], trigger=arguments.get("trigger"),
                           timeout_s=arguments.get("timeout_s", 5.0), cancel_event=cancel_event, _retry=False)
        return [types.TextContent(type="text", text=text)]

    if name == "suggest_timebase_offset":
        result = await _call(suggest_timebase_offset, arguments["channel"], arguments["crossing_v"], arguments["slope"],
                             timeout_s=arguments.get("timeout_s", 5.0), cancel_event=cancel_event, _retry=False)
        return [types.TextContent(type="text", text=json.dumps(result, indent=2))]

    if name == "measure":
        value = await _call(measure, arguments["channel"], arguments["item"])
        return [types.TextContent(
            type="text",
            text=f"{arguments['item']} on {arguments['channel']}: {value}",
        )]

    if name == "measure_between":
        value = await _call(measure_between, arguments["source1"], arguments["source2"], arguments["item"])
        return [types.TextContent(
            type="text",
            text=f"{arguments['item']} from {arguments['source1']} to {arguments['source2']}: {value}",
        )]

    if name == "get_waveform":
        data = await _call(get_waveform, arguments["channel"])
        if arguments.get("return_points", arguments.get("raw_data", False)):
            return [types.TextContent(type="text", text=json.dumps(data))]
        return [types.TextContent(type="text", text=_describe_waveform(data))]

    if name == "set_cursors":
        mode = arguments.get("mode")
        ax = float(arguments["ax"]) if "ax" in arguments else None
        bx = float(arguments["bx"]) if "bx" in arguments else None
        if mode is not None:
            await _call(set_cursor_mode, mode)
        else:
            mode = await _call(get_cursor_mode)
        if mode.upper() != "OFF" and (ax is not None or bx is not None):
            await _call(set_cursor_positions, mode, ax=ax, bx=bx)
        values = await _call(get_cursor_values)
        lines = "\n".join(f"{k}: {v}" for k, v in values.items())
        return [types.TextContent(type="text", text=lines)]

    if name == "get_cursor_values":
        values = await _call(get_cursor_values)
        lines = "\n".join(f"{k}: {v}" for k, v in values.items())
        return [types.TextContent(type="text", text=lines)]

    if name == "send_raw":
        if not _send_raw_enabled():
            raise ValueError(
                f"send_raw is disabled. Set {_SEND_RAW_ENV}=1 to enable arbitrary SCPI commands."
            )
        response = await _call(send_raw, arguments["command"])
        return [types.TextContent(type="text", text=response or "(no response)")]

    if name == "check_error":
        err = await _call(check_scpi_error)
        return [types.TextContent(type="text", text=err or "No error")]

    if name in ("run", "stop", "arm_single", "single"):
        fn = {"run": run, "stop": stop, "arm_single": arm_single, "single": single}[name]
        status = await _call(fn, _retry=name in ("run", "stop"))
        return [types.TextContent(type="text", text=f"trigger status: {status}")]

    if name == "autoscale":
        await _call(autoscale)
        state = await _call(get_scope_state)
        return [types.TextContent(type="text", text=json.dumps(state, indent=2))]

    raise ValueError(f"Unknown tool: {name}")


# --- Transports ---------------------------------------------------------------------
#
# stdio (default): started by the MCP client. http: a long-lived service serving MCP over
# streamable HTTP at /mcp, e.g. on a lab host next to the scope. HTTP support is imported
# lazily so stdio users are unaffected by the extra dependencies.

_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_WILDCARD = {"0.0.0.0", "::", ""}


def _host_patterns(hosts) -> list[str]:
    """Host header patterns (any port) for the given names or addresses."""
    patterns = []
    for host in hosts:
        host = host.strip().lower()
        if not host:
            continue
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"  # IPv6 literal, as it appears in a Host header
        patterns += [host, f"{host}:*"]  # without a port (80/443) and with any port
    return patterns


def dns_rebinding_settings(bind_host: str, extra_hosts=()):
    """Host/Origin checks for a server that runs without a token.

    Without a token, a web page in a browser on the same machine could reach the server
    through DNS rebinding (its own name resolving to 127.0.0.1), so only requests addressed
    to the loopback names, the bind address and any extra names are accepted. With a token
    this isn't needed: the page can't know it, and a reverse proxy in front may pass any Host.
    """
    from mcp.server.transport_security import TransportSecuritySettings

    names = set(_LOOPBACK) | set(extra_hosts)
    if bind_host not in _WILDCARD:
        names.add(bind_host)
    hosts = _host_patterns(sorted(names))
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=[f"http://{h}" for h in hosts] + [f"https://{h}" for h in hosts],
    )


async def _run() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def _require_bearer(app, token: str):
    """ASGI wrapper that rejects requests without ``Authorization: Bearer <token>``."""
    expected = token.encode()

    def authorized(header: bytes) -> bool:
        scheme, _, credentials = header.partition(b" ")
        # The scheme is case-insensitive (RFC 7235); the token is compared in constant time.
        return scheme.lower() == b"bearer" and hmac.compare_digest(credentials.strip(), expected)

    async def wrapped(scope, receive, send):
        if scope["type"] == "http":
            provided = dict(scope["headers"]).get(b"authorization", b"")
            if not authorized(provided):
                await send({
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [(b"content-type", b"text/plain"), (b"www-authenticate", b"Bearer")],
                })
                await send({"type": "http.response.body", "body": b"Unauthorized\n"})
                return
        await app(scope, receive, send)

    return wrapped


def _normalize_host_headers(app):
    """Match Host/Origin values against the SDK's lowercase allowlists."""
    async def wrapped(scope, receive, send):
        if scope["type"] == "http":
            # The SDK compares header values case-sensitively. Hosts and origin
            # schemes are case-insensitive; an Origin has no path component.
            scope = dict(scope, headers=[
                (name, value.lower() if name in (b"host", b"origin") else value)
                for name, value in scope["headers"]
            ])
        await app(scope, receive, send)

    return wrapped


class _ASGIEndpoint:
    """Wrap an ASGI callable so Starlette's Route treats it as an app, not a view."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        await self.app(scope, receive, send)


def build_http_app(token: str | None = None, bind_host: str = "127.0.0.1", extra_hosts=()):
    """Starlette app serving the MCP server over streamable HTTP at ``/mcp``.

    Without a token, requests must be addressed to a loopback name, the bind address or one
    of ``extra_hosts`` (DNS-rebinding protection, see ``dns_rebinding_settings``).
    """
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from starlette.applications import Starlette
    from starlette.routing import Route

    security = None if token else dns_rebinding_settings(bind_host, extra_hosts)
    session_manager = StreamableHTTPSessionManager(app=server, security_settings=security)
    handler = session_manager.handle_request
    if token:
        handler = _require_bearer(handler, token)
    else:
        handler = _normalize_host_headers(handler)

    @asynccontextmanager
    async def lifespan(_app):
        async with _instrument_lifespan(server), session_manager.run():
            yield

    return Starlette(routes=[Route("/mcp", endpoint=_ASGIEndpoint(handler))], lifespan=lifespan)


def check_http_exposure(host: str, token: str | None, allow_no_auth: bool) -> None:
    """Refuse to expose scope control on the network without a token."""
    if host not in _LOOPBACK and not token and not allow_no_auth:
        raise SystemExit(
            f"Refusing to serve on {host} without authentication: anyone on the network could "
            "control the oscilloscope. Set RIGOL_MCP_TOKEN (clients send it as "
            "'Authorization: Bearer <token>'), or pass --allow-no-auth if you really mean it."
        )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    env = os.environ
    parser = argparse.ArgumentParser(prog="rigol-mcp", description="Rigol oscilloscope MCP server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "http", "https"],
        default=env.get("RIGOL_MCP_TRANSPORT", "stdio"),
        help="stdio (default), http, or https (requires a certificate and key); HTTP modes serve /mcp",
    )
    parser.add_argument("--host", default=env.get("RIGOL_MCP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(env.get("RIGOL_MCP_PORT", "8000")))
    parser.add_argument(
        "--ssl-certfile",
        default=env.get("RIGOL_MCP_SSL_CERTFILE") or None,
        help="PEM certificate chain for HTTPS (requires --ssl-keyfile and an HTTP transport)",
    )
    parser.add_argument(
        "--ssl-keyfile",
        default=env.get("RIGOL_MCP_SSL_KEYFILE") or None,
        help="unencrypted PEM private key for HTTPS (requires --ssl-certfile)",
    )
    parser.add_argument(
        "--allow-no-auth",
        action="store_true",
        default=env.get("RIGOL_MCP_ALLOW_NO_AUTH", "").strip().lower() in ("1", "true", "yes", "on"),
        help="allow serving on a non-loopback address without RIGOL_MCP_TOKEN",
    )
    parser.add_argument(
        "--allowed-hosts",
        default=env.get("RIGOL_MCP_ALLOWED_HOSTS", ""),
        help="without a token: extra host names clients may use in the URL (comma-separated)",
    )
    args = parser.parse_args(argv)
    if args.transport == "https" or args.ssl_certfile is not None or args.ssl_keyfile is not None:
        if not args.ssl_certfile or not args.ssl_keyfile:
            parser.error(
                "HTTPS requires both --ssl-certfile and --ssl-keyfile "
                "(or their RIGOL_MCP_SSL_* variables)"
            )
        if args.transport not in {"http", "https"}:
            parser.error("TLS certificate/key settings require --transport http or https")
    return args


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    if args.transport == "stdio":
        asyncio.run(_run())
        return

    import uvicorn

    token = os.environ.get("RIGOL_MCP_TOKEN") or None
    check_http_exposure(args.host, token, args.allow_no_auth)
    tls_options = {}
    if args.ssl_certfile:
        try:
            # Validate before starting the service. An explicit empty password prevents
            # OpenSSL from prompting on stdin if an encrypted key is supplied.
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(args.ssl_certfile, args.ssl_keyfile, password="")
        except (OSError, ValueError) as exc:
            raise SystemExit(
                f"Cannot load TLS certificate/key (unencrypted PEM key required): {exc}"
            ) from exc
        tls_options = {
            "ssl_certfile": args.ssl_certfile,
            "ssl_keyfile": args.ssl_keyfile,
            "ssl_keyfile_password": "",
        }
    extra_hosts = [h for h in args.allowed_hosts.split(",") if h.strip()]
    if not token:
        allowed = ", ".join(dns_rebinding_settings(args.host, extra_hosts).allowed_hosts)
        print(f"No token set: accepting requests addressed to {allowed}", file=sys.stderr)
    app = build_http_app(token, bind_host=args.host, extra_hosts=extra_hosts)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info", **tls_options)


if __name__ == "__main__":
    main()
