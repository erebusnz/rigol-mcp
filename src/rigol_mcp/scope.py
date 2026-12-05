"""VISA connection and SCPI helpers for Rigol oscilloscopes.

Family-specific SCPI differences (DS1000Z vs DHO vs …) live in :mod:`rigol_mcp.drivers`;
the functions here handle the generic orchestration and delegate the parts that differ to
the active :class:`~rigol_mcp.drivers.ScopeDriver`, selected once per connection.
"""

import math
import os
import select
import time
from contextlib import suppress
from functools import wraps

import pyvisa

from rigol_mcp.lan import CHECK_TIMEOUT_MS, REPLY_ERRORS, LanBatch, OutOfStepError, verify_in_step
from rigol_mcp.models import ModelCapabilities, capabilities_for
from rigol_mcp.scpi import program_headers

from rigol_mcp.drivers import (
    ScopeDriver,
    driver_for,
    ALL_SINGLE_SOURCE_ITEMS,
    ALL_TWO_SOURCE_ITEMS,
    # Re-exported so existing callers/tests keep reaching these via rigol_mcp.scope.
    screen_x_to_time,  # noqa: F401
    time_to_screen_x,  # noqa: F401
    _SCREEN_CENTER,    # noqa: F401
)

# Rigol Technologies USB vendor ID — used to identify the scope among USB devices.
_RIGOL_USB_VID = 0x1AB1


def _prefer_bundled_libusb1() -> None:
    """Force pyusb (used by the pyvisa-py @py backend) onto the libusb-1.0 backend
    bundled with ``libusb-package``.

    Without this, pyusb's auto-detection can latch onto a stray system ``libusb0``
    backend that enumerates zero devices. Because that path returns empty *without*
    raising ``NoBackendError``, pyvisa-py never triggers its own libusb-package
    fallback, so a perfectly reachable WinUSB-bound scope shows up nowhere. Making
    ``usb.backend.libusb1.get_backend`` return the bundled backend puts the working
    libusb1 first in pyusb's search order. No-op if the pieces aren't importable.
    """
    try:
        import usb.backend.libusb1 as _libusb1
        import libusb_package
    except Exception:
        return
    backend = libusb_package.get_libusb1_backend()
    if backend is not None:
        _libusb1.get_backend = lambda *a, **k: backend


_prefer_bundled_libusb1()

# Per-transport default I/O timeout (ms). USB uses a shorter timeout so the rare USBTMC
# read that hangs recovers quickly: pyvisa-py sends the USBTMC Bulk-IN abort on read
# failure (pyvisa-py PR #179) and our caller reconnects, so a stuck read costs ~10 s
# instead of 30 s. LAN keeps the longer timeout. Genuinely slow operations (autoscale)
# raise the timeout locally — see autoscale().
_USB_TIMEOUT_MS = 10_000
_LAN_TIMEOUT_MS = 30_000
# Headroom for blocking operations such as :AUToscale;*OPC? (measured ~4 s over USB).
_SLOW_OP_TIMEOUT_MS = 30_000
# Firmware can acknowledge a write before its status/readout cache is refreshed.
_READBACK_TIMEOUT = 1.0
_READBACK_INTERVAL = 0.05

# Module-level cached connection
_rm: pyvisa.ResourceManager | None = None
_scope: pyvisa.resources.Resource | None = None
_verified_lan_scope: pyvisa.resources.Resource | None = None
_driver: ScopeDriver | None = None
_idn: str | None = None  # identity/capabilities belong to this connection, not the driver


def _env_enabled(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() not in ("", "0", "false", "no", "off")


def _usb_preferred() -> bool:
    """True if RIGOL_USB is set to a truthy value, requesting USB transport."""
    return _env_enabled("RIGOL_USB")


def usb_in_use() -> bool:
    """True when the active transport is USB (USBTMC) rather than LAN."""
    return _usb_preferred()


def _skip_usb_clear() -> bool:
    """Whether USB device clear is disabled for connection setup and recovery."""
    return usb_in_use() and _env_enabled("RIGOL_USB_SKIP_CLEAR")


def active_backend() -> str | None:
    """The pyvisa backend the live USB connection was opened on ("@py" or "@ivi"),
    or None if no USB connection has been established yet."""
    return _usb_backend_hint


def get_lan_resource_string() -> str:
    ip = os.environ.get("RIGOL_IP")
    if not ip:
        raise RuntimeError("RIGOL_IP environment variable is not set")
    return f"TCPIP0::{ip}::5555::SOCKET"


def find_usb_resource_string(rm: pyvisa.ResourceManager) -> str:
    """Find a Rigol USBTMC resource string.

    Honours RIGOL_USB_SERIAL when set to disambiguate between multiple scopes.
    Raises RuntimeError if no matching Rigol USB device is present.
    """
    wanted_serial = os.environ.get("RIGOL_USB_SERIAL", "").strip()
    all_resources = rm.list_resources()
    usb_resources = [r for r in all_resources if r.upper().startswith("USB")]

    rigol: list[tuple[str, str]] = []  # (resource_string, serial)
    for r in usb_resources:
        # USB resource format varies by backend:
        #   pyvisa-py : USB[board]::<vid_dec>::<pid_dec>::<serial>::<interface>::INSTR
        #   NI-VISA   : USB[board]::0x<vid_hex>::0x<pid_hex>::<serial>::INSTR
        # In both, field 1 is the vendor id and field 3 is the serial.
        parts = r.split("::")
        if len(parts) < 5:
            continue
        try:
            # base 0 parses decimal "6833" and "0x1AB1" alike.
            vid = int(parts[1], 0)
        except ValueError:
            continue
        if vid == _RIGOL_USB_VID:
            rigol.append((r, parts[3]))

    if wanted_serial:
        for resource, serial in rigol:
            if serial == wanted_serial:
                return resource
        found = [s for _, s in rigol] or ["none"]
        raise RuntimeError(
            f"RIGOL_USB_SERIAL='{wanted_serial}' requested but no matching Rigol USB "
            f"scope was found. Detected Rigol serials: {found}"
        )

    if not rigol:
        detected = ", ".join(usb_resources) if usb_resources else "none"
        raise RuntimeError(
            "RIGOL_USB is set but no Rigol USB scope (vendor 0x1AB1) was found. "
            f"USB resources detected: {detected}"
        )
    if len(rigol) > 1:
        serials = [s for _, s in rigol]
        raise RuntimeError(
            f"Multiple Rigol USB scopes found (serials: {serials}). "
            "Set RIGOL_USB_SERIAL to choose one."
        )
    return rigol[0][0]


# USB backends tried in priority order. The right one depends on which driver is bound
# to the scope's USB interface, so we auto-detect rather than assume:
#   "@py"  -> pyvisa-py + pyusb; works when the interface is bound to WinUSB (e.g. Zadig)
#   "@ivi" -> NI-VISA / IVI VISA (visa32.dll); works with the native USBTMC driver
_USB_BACKENDS = ("@py", "@ivi")
_usb_backend_hint: str | None = None  # last backend that worked; tried first on reconnect


def _close_rm(rm: pyvisa.ResourceManager) -> None:
    try:
        rm.close()
    except Exception:
        pass


def _usb_resource_override() -> str:
    """Validate an optional direct USBTMC address without enumerating devices."""
    resource = os.environ.get("RIGOL_USB_RESOURCE", "").strip()
    if not resource:
        return ""
    try:
        address = pyvisa.rname.ResourceName.from_string(resource)
        if (isinstance(address, pyvisa.rname.USBInstr)
                and int(address.manufacturer_id, 0) == _RIGOL_USB_VID):
            return resource
    except ValueError:
        pass
    raise RuntimeError(
        "RIGOL_USB_RESOURCE must be a Rigol USB VISA instrument address (vendor 0x1AB1)."
    )


def _open_usb_scope() -> tuple[pyvisa.ResourceManager, pyvisa.resources.Resource]:
    """Open the Rigol USB scope, auto-selecting a suitable backend.

    A scope whose USB interface is bound to WinUSB is reachable via pyvisa-py (@py);
    a scope on the native USBTMC driver is reachable via an installed NI-VISA backend
    (@ivi). Each backend only sees devices bound to its kind of driver, so we try them
    in turn and use the first that finds the scope. RIGOL_USB_RESOURCE bypasses
    discovery on every backend, including after open failures and reconnects.
    Returns (resource_manager, resource).
    """
    global _usb_backend_hint
    explicit_resource = _usb_resource_override()
    # Try the last-known-good backend first, then the rest (dedup, preserve order).
    order = list(dict.fromkeys(
        ([_usb_backend_hint] if _usb_backend_hint else []) + list(_USB_BACKENDS)
    ))
    problems: list[str] = []
    retryable_open_error: Exception | None = None
    for backend in order:
        try:
            rm = pyvisa.ResourceManager(backend)
        except Exception as exc:  # backend or its VISA library is not installed
            problems.append(f"{backend}: backend unavailable ({type(exc).__name__}: {exc})")
            continue
        try:
            resource = explicit_resource or find_usb_resource_string(rm)
        except RuntimeError as exc:           # backend works but scope not found on it
            problems.append(f"{backend}: {exc}")
            _close_rm(rm)
            continue
        except Exception as exc:              # enumeration itself failed
            problems.append(f"{backend}: enumeration failed ({type(exc).__name__}: {exc})")
            _close_rm(rm)
            continue
        try:
            scope = rm.open_resource(resource)
        except Exception as exc:
            _close_rm(rm)
            if not explicit_resource:
                raise  # preserve the existing discovery path's retry behavior
            problems.append(f"{backend}: could not open {resource} ({type(exc).__name__}: {exc})")
            # A direct address may be inaccessible on this backend's USB driver.
            # Try the others, but retain communication errors for server._call's retries.
            if isinstance(exc, (pyvisa.errors.VisaIOError, UnicodeDecodeError, OSError)):
                retryable_open_error = exc
            continue
        _usb_backend_hint = backend
        return rm, scope

    message = (
        "RIGOL_USB is set but no Rigol USB scope could be opened on any backend:\n  "
        + "\n  ".join(problems)
        + "\n\nThe scope's USB interface must be bound to a supported driver:\n"
        "  - WinUSB (install via Zadig) -> handled by the built-in pyvisa-py backend\n"
        "  - USBTMC (native driver)     -> requires NI-VISA / IVI VISA (visa32.dll) installed\n"
        "\nIf the @py USB backend is unavailable, install libusb 1.0 for your platform."
    )
    if retryable_open_error is not None:
        retryable_open_error.add_note(message)
        raise retryable_open_error
    raise RuntimeError(message)


_LAN_DRAIN_LIMIT_S = 1.0


def _raw_socket(scope):
    """The socket behind a pyvisa-py raw-socket (``::SOCKET``) session, else None."""
    try:
        interface = scope.visalib.sessions[scope.session].interface
    except Exception:
        return None
    return interface if hasattr(interface, "recv") and hasattr(interface, "fileno") else None


def _device_clear(scope) -> None:
    """Clear a VISA resource, bounding raw socket drains.

    A closed socket stays readable, so pyvisa-py's clear can spin indefinitely.
    An incomplete drain must fail so later commands cannot consume stale replies.
    """
    sock = _raw_socket(scope)
    if sock is None:
        scope.clear()
        return
    pending = getattr(scope.visalib.sessions[scope.session], "_pending_buffer", None)
    if pending is not None:
        pending.clear()
    deadline = time.monotonic() + _LAN_DRAIN_LIMIT_S
    while (remaining := deadline - time.monotonic()) > 0:
        readable, _, _ = select.select([sock], [], [], min(0.1, remaining))
        if not readable and time.monotonic() < deadline:
            return
        if readable and not sock.recv(4096):
            raise ConnectionError("Scope closed the LAN connection")
    raise TimeoutError("Scope LAN receive buffer did not drain")


def get_scope() -> pyvisa.resources.Resource:
    """Return a fully initialized connection, opening it if needed."""
    global _rm, _scope, _idn, _verified_lan_scope
    if _scope is not None:
        return _scope

    usb = usb_in_use()
    rm = scope = None
    try:
        if usb:
            rm, scope = _open_usb_scope()
        else:
            address = get_lan_resource_string()
            rm = pyvisa.ResourceManager("@py")
            scope = rm.open_resource(address)
        scope.timeout = _USB_TIMEOUT_MS if usb else _LAN_TIMEOUT_MS
        scope.chunk_size = 1024 * 1024
        scope.write_termination = "\n"
        scope.read_termination = "\n"
        if not _skip_usb_clear():
            try:
                _device_clear(scope)
            except pyvisa.errors.VisaIOError:
                pass  # Some VISA backends do not support device clear.
        scope.write("*CLS")
        identity = None
        if not usb:
            scope.timeout = CHECK_TIMEOUT_MS
            identity = verify_in_step(scope)
            scope.timeout = _LAN_TIMEOUT_MS
    except BaseException:
        if scope is not None:
            with suppress(Exception):
                scope.close()
        if rm is not None:
            _close_rm(rm)
            if _rm is rm:
                _rm = None
        raise
    _rm, _scope, _idn = rm, scope, identity
    _verified_lan_scope = None if usb else scope
    return scope


def checked_lan_operation(fn):
    """Verify one complete operation on the cached LAN connection, including nested reads."""
    @wraps(fn)
    def checked(scope, *args, **kwargs):
        if _verified_lan_scope is None or scope is not _verified_lan_scope:
            return fn(scope, *args, **kwargs)
        batch = LanBatch(scope, _idn)
        try:
            try:
                return fn(batch, *args, **kwargs)
            except Exception:
                if scope is _scope and batch.pending == "block":
                    invalidate_scope()  # An incomplete binary payload cannot accept a text check.
                raise
            finally:
                if scope is _scope:
                    batch.verify()  # A refusal can depend on a read just as a success can.
        except REPLY_ERRORS as exc:
            if batch.io_failure is None and batch.pending != "block":
                raise  # Local errors, e.g. a file that could not be opened.
            if scope is _scope:
                invalidate_scope()
            if batch.wrote:
                raise RuntimeError("Scope commands may already have taken effect. Their outcome "
                                   f"is unverified. Read the scope state before retrying. ({exc})") from exc
            raise
    return checked


def invalidate_scope() -> None:
    """Close and discard the cached connection so the next call reconnects."""
    global _scope, _driver, _idn, _verified_lan_scope
    if _scope is not None:
        if not _skip_usb_clear():
            try:
                _device_clear(_scope)
            except Exception:
                pass
        try:
            _scope.close()
        except Exception:
            pass
        _scope = None
    _driver = None
    _idn = None
    _verified_lan_scope = None


def disconnect_scope() -> dict:
    """Release cached VISA access without opening a connection or clearing the device.

    The caller must hold the server's scope lock. A later tool may reconnect.
    """
    global _scope, _driver, _rm, _idn, _verified_lan_scope
    connected = _scope is not None
    if _scope is not None:
        _scope.close()  # keep the reference and propagate failure if close fails
        _scope = None
    _driver = None
    _idn = None
    _verified_lan_scope = None
    if _rm is not None:
        _rm.close()
        _rm = None
    return {"disconnected": connected, "connected": False,
            "message": "Cached scope access released; a later scope tool may reconnect."
            if connected else "No cached scope connection was open."}


def _get_idn(scope: pyvisa.resources.Resource) -> str:
    global _idn
    if _idn is None:
        _idn = scope.query("*IDN?").strip()
    return _idn


def get_capabilities(scope: pyvisa.resources.Resource) -> ModelCapabilities:
    """Return this connection's documented model capabilities."""
    return capabilities_for(_get_idn(scope))


def validate_analog_channel(scope: pyvisa.resources.Resource, channel: str) -> str:
    """Normalize a channel and reject unavailable inputs before channel I/O."""
    channel = channel.upper()
    model = get_capabilities(scope)
    if channel not in model.analog_channels:
        raise ValueError(
            f"{channel} is not available on {model.model}; "
            f"available analog channels: {', '.join(model.analog_channels)}"
        )
    return channel


def get_driver(scope: pyvisa.resources.Resource) -> ScopeDriver:
    """Return the dialect driver for the connected scope.

    Detected once from ``*IDN?`` and cached until :func:`invalidate_scope`.
    """
    global _driver
    if _driver is None:
        _driver = driver_for(_get_idn(scope))
    return _driver


def set_driver_from_idn(idn_str: str) -> ScopeDriver | None:
    """Set the cached driver from an already-known ``*IDN?`` string.

    Lets callers populate the driver cache without a second device round-trip when
    they've just queried ``*IDN?`` themselves (the ``idn`` tool, for example).
    Returns the selected driver, or None if no driver matched.
    """
    global _driver, _idn
    identity = idn_str.strip()
    if _verified_lan_scope is not None and identity != _idn:
        invalidate_scope()
        raise OutOfStepError("The live identity differs from the verified LAN connection.")
    _idn = identity
    _driver = None
    try:
        _driver = driver_for(idn_str)
    except RuntimeError:
        # No driver matched — leave _driver as None so a later dialect call surfaces
        # the same error against a concrete tool invocation.
        return None
    return _driver


def confirm_identity(scope, identity: str) -> str:
    """Compare a fresh identity reply with the one used to select the driver."""
    identity = identity.strip()
    if identity != _get_idn(scope):
        invalidate_scope()
        raise OutOfStepError(f"Scope replies may be out of step: *IDN? returned {identity[:60]!r}.")
    return identity


@checked_lan_operation
def check_scpi_error(scope: pyvisa.resources.Resource) -> str | None:
    """Drain the SCPI error queue. Returns the first error encountered, None if queue was clear.

    Draining (not just reading one) prevents stale errors from a prior failed command
    leaking into the next tool's result. Capped to avoid pathological loops.
    """
    return _drain_scpi_errors(scope)[0]


def _drain_scpi_errors(
    scope: pyvisa.resources.Resource, *, completion_marker: bool = False,
) -> tuple[str | None, bool]:
    """Return the first error and whether the instrument omitted any error replies."""
    command = ":SYSTem:ERRor?" + (";*OPC?" if completion_marker else "")
    first_err: str | None = None
    missing_reply = False
    for _ in range(16):
        response = scope.query(command).strip()
        if completion_marker:
            # DS1104Z 00.04.05.SP1 can omit the first error reply after a
            # trigger-limit write. The following *OPC? still replies, avoiding
            # an empty USB read. A marker alone is not a "No error" response.
            if response == "1":
                missing_reply = True
                continue
            response, separator, marker = response.rpartition(";")
            if not separator or marker.strip() != "1" or not response.strip():
                raise RuntimeError("Incomplete SCPI error/completion response")
            response = response.strip()
        # No error returns '0' or '0,"No error"'
        if response == "0" or response.startswith("0,"):
            return first_err, missing_reply
        if first_err is None:
            first_err = response
    if completion_marker:
        raise RuntimeError(f"SCPI error queue did not clear after 16 reads: {first_err or 'missing replies'}")
    return first_err, missing_reply


@checked_lan_operation
def get_cursor_mode(scope: pyvisa.resources.Resource) -> str:
    return scope.query(":CURSor:MODE?").strip()


@checked_lan_operation
def set_cursor_mode(scope: pyvisa.resources.Resource, mode: str) -> None:
    """Set cursor mode: OFF, MANUAL, TRACK."""
    scope.write(f":CURSor:MODE {mode.upper()}")
    if err := check_scpi_error(scope):
        raise RuntimeError(f"SCPI error after :CURSor:MODE: {err}")


@checked_lan_operation
def set_cursor_positions(
    scope: pyvisa.resources.Resource,
    mode: str,
    ax: float | None = None,
    bx: float | None = None,
) -> None:
    """Set cursor A and/or B X positions (in seconds). mode: MANUAL or TRACK.

    The axis addressing differs per family (pixels on DS1000Z, seconds on DHO); the active
    driver handles that — see ScopeDriver.write_cursor_axis.
    """
    prefix = ":CURSor:TRACk" if mode.upper() in ("TRACK", "TRAC") else ":CURSor:MANual"
    driver = get_driver(scope)
    for name, value in (("A", ax), ("B", bx)):
        if value is None:
            continue
        cmd = driver.write_cursor_axis(scope, prefix, name, value)
        if err := check_scpi_error(scope):
            raise RuntimeError(f"SCPI error after '{cmd}': {err}")


def _read_cursor_values(scope: pyvisa.resources.Resource) -> dict:
    """Read one cursor snapshot. AX_s/BX_s are in seconds."""
    mode = scope.query(":CURSor:MODE?").strip()
    result: dict = {"mode": mode}
    if mode not in ("MANUAL", "MAN", "TRACK", "TRAC"):
        return result
    p = ":CURSor:TRACk" if mode in ("TRACK", "TRAC") else ":CURSor:MANual"
    ax_s, bx_s = get_driver(scope).read_cursor_axes_s(scope, p)
    result.update({
        "AX_s":        ax_s,
        "BX_s":        bx_s,
        "AX_value":    scope.query(f"{p}:AXValue?").strip(),
        "BX_value":    scope.query(f"{p}:BXValue?").strip(),
        "delta_x":     scope.query(f"{p}:XDELta?").strip(),
        "inv_delta_x": scope.query(f"{p}:IXDELta?").strip(),
    })
    if mode in ("TRACK", "TRAC"):
        result.update({
            "AY_value": scope.query(f"{p}:AYValue?").strip(),
            "BY_value": scope.query(f"{p}:BYValue?").strip(),
            "delta_y":  scope.query(f"{p}:YDELta?").strip(),
        })
    return result


def _invalid_readout(value) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return True
    return not math.isfinite(number) or abs(number) >= _INVALID_SENTINEL


@checked_lan_operation
def get_cursor_values(scope: pyvisa.resources.Resource) -> dict:
    """Retry unavailable cursor readouts briefly, then label any remaining invalid values."""
    deadline = time.monotonic() + _READBACK_TIMEOUT
    while True:
        result = _read_cursor_values(scope)
        invalid = [key for key, value in result.items()
                   if key != "mode" and _invalid_readout(value)]
        # Coincident X cursors have a valid zero delta but no finite inverse delta.
        # Waiting for another acquisition cannot make 1/0 meaningful.
        if ("inv_delta_x" in invalid and "delta_x" not in invalid
                and float(result["delta_x"]) == 0):
            result["inv_delta_x"] = "undefined (delta_x is zero)"
            invalid.remove("inv_delta_x")
        if not invalid:
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            for key in invalid:
                result[key] = f"{result[key]} (unavailable: scope invalid/overflow readout)"
            result["warning"] = (
                "Cursor readouts did not become valid within the settling interval. "
                "Check cursor sources, positions and acquired waveform data."
            )
            return result
        time.sleep(min(_READBACK_INTERVAL, remaining))


@checked_lan_operation
def send_raw(scope: pyvisa.resources.Resource, command: str) -> str:
    """Send an arbitrary SCPI command; returns response for queries, empty string otherwise.
    Automatically checks the error queue after writes and raises on SCPI errors."""
    command = command.strip("\r\n")
    if any(header.endswith("?") for header in program_headers(command)):
        response = scope.query(command).strip()
        if isinstance(scope, LanBatch):
            # A raw query can itself return an identity-shaped string.
            scope.verify(pair=True)
        return response
    scope.write(command)
    if err := check_scpi_error(scope):
        raise RuntimeError(f"SCPI error after '{command}': {err}")
    return ""


def write_acquisition_command(scope, command: str) -> None:
    scope.write(command)
    if err := check_scpi_error(scope):
        raise RuntimeError(f"SCPI error after {command}: {err}")


def _acquisition_command(scope, command: str, expected: set[str]) -> str:
    write_acquisition_command(scope, command)
    deadline = time.monotonic() + _READBACK_TIMEOUT
    while True:
        status = scope.query(":TRIGger:STATus?").strip()
        if status in expected:
            return status
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            # RuntimeError is deliberate: a state timeout must not trigger the
            # transport's reconnect-and-reissue policy (TimeoutError is OSError).
            raise RuntimeError(f"{command} did not reach {sorted(expected)}; last trigger status: {status}")
        time.sleep(min(_READBACK_INTERVAL, remaining))


@checked_lan_operation
def run(scope: pyvisa.resources.Resource) -> str:
    """Start continuous acquisition and wait briefly for an active trigger status."""
    return _acquisition_command(scope, ":RUN", {"TD", "WAIT", "RUN", "AUTO"})


@checked_lan_operation
def stop(scope: pyvisa.resources.Resource) -> str:
    """Stop acquisition and confirm STOP before returning."""
    return _acquisition_command(scope, ":STOP", {"STOP"})


@checked_lan_operation
def arm_single(scope: pyvisa.resources.Resource) -> str:
    """Arm one acquisition; return a settled status snapshot without waiting for a trigger."""
    write_acquisition_command(scope, ":SINGle")
    # The shot may already be complete or wait indefinitely for an edge.
    time.sleep(_READBACK_TIMEOUT)
    return scope.query(":TRIGger:STATus?").strip()


single = arm_single


@checked_lan_operation
def autoscale(scope: pyvisa.resources.Resource) -> None:
    """Run the scope's auto-setup (timebase, vertical scale, trigger).

    The action command differs per family (:AUToscale vs :AUToset) — the active driver
    issues it and blocks until it completes.
    """
    # Autoscale blocks for several seconds; raise the timeout for this one call so the
    # shorter USB default doesn't abort the *OPC? wait, then restore it.
    prev_timeout = scope.timeout
    scope.timeout = max(prev_timeout, _SLOW_OP_TIMEOUT_MS)
    try:
        get_driver(scope).autoscale(scope)
    finally:
        scope.timeout = prev_timeout
    if err := check_scpi_error(scope):
        raise RuntimeError(f"SCPI error after autoscale: {err}")


@checked_lan_operation
def idn(scope: pyvisa.resources.Resource) -> str:
    """Return the instrument identification string."""
    identity = scope.query("*IDN?").strip()
    if scope is _scope or isinstance(scope, LanBatch):
        set_driver_from_idn(identity)
    return identity


def connection_info() -> dict:
    """Report connection configuration and current session state.

    Performs NO device I/O and never raises — safe to call before, during, or after a
    connection failure. Use to build diagnostic output that surfaces what the server was
    *trying* to do, separately from whether the device responded. Without this, every
    failure surfaces as the same opaque ``VI_ERROR_TMO`` regardless of whether the server
    was configured for LAN-to-an-unreachable-IP or USB-with-a-wedged-endpoint.
    """
    rigol_usb    = os.environ.get("RIGOL_USB", "").strip()
    rigol_ip     = os.environ.get("RIGOL_IP", "").strip()
    rigol_serial = os.environ.get("RIGOL_USB_SERIAL", "").strip()
    info: dict = {
        "transport": "USB" if usb_in_use() else "LAN",
        "RIGOL_USB": rigol_usb or "(unset → LAN)",
        "RIGOL_IP":  rigol_ip or "(unset)",
    }
    if usb_in_use():
        explicit_resource = os.environ.get("RIGOL_USB_RESOURCE", "").strip()
        info["RIGOL_USB_RESOURCE"] = explicit_resource or "(unset → discover)"
        info["RIGOL_USB_SERIAL"] = ("(ignored with explicit resource)" if explicit_resource
                                    else rigol_serial or "(unset → any Rigol scope)")
        info["RIGOL_USB_SKIP_CLEAR"] = _skip_usb_clear()
        info["backend_hint"]     = _usb_backend_hint or "(none yet — will auto-detect)"
    else:
        info["lan_target"] = (f"TCPIP0::{rigol_ip}::5555::SOCKET"
                              if rigol_ip else "(RIGOL_IP not set)")
    if _scope is not None:
        info["session"]  = "cached/open"
        info["resource"] = getattr(_scope, "resource_name", "?")
        # _driver is set lazily on first dialect-using call; report it if known. Never
        # query *IDN? here — connection_info must remain I/O-free even when the device
        # has gone unresponsive.
        info["driver"]   = _driver.name if _driver is not None else "(not detected yet)"
        if _idn is not None:
            try:
                model = capabilities_for(_idn)
            except RuntimeError:
                info["model_capabilities"] = "(unknown model)"
            else:
                info["model"] = model.model
                info["analog_channels"] = list(model.analog_channels)
    else:
        info["session"] = "not yet opened"
    return info


# Known single-source items across registered drivers.
MEASURE_ITEMS = ALL_SINGLE_SOURCE_ITEMS

# Two-source (delay/phase) items across all families — used to reject them from the
# single-source measure(). Each family's own accepted set lives on its driver.
MEASURE_ITEMS_TWO_SOURCE = ALL_TWO_SOURCE_ITEMS


@checked_lan_operation
def measure(scope: pyvisa.resources.Resource, channel: str, item: str) -> str:
    """Query a single-source built-in measurement. Returns the raw value string."""
    ch = channel.upper()
    it = item.upper()
    if it in MEASURE_ITEMS_TWO_SOURCE:
        raise ValueError(f"'{item}' requires two sources — use measure_between()")
    if it not in MEASURE_ITEMS:
        raise ValueError(f"Unknown item '{item}'. Valid: {sorted(MEASURE_ITEMS)}")
    ch = validate_analog_channel(scope, ch)
    driver = get_driver(scope)
    driver.validate_measure_item(it)
    note = ensure_channel_displayed(scope, ch)
    driver.register_measure_item(scope, it, ch)
    value = annotate_measurement_value(scope.query(f":MEASure:ITEM? {it},{ch}").strip())
    if note:
        value += f"\n⚠ {note}"
    return value


@checked_lan_operation
def measure_between(
    scope: pyvisa.resources.Resource,
    source1: str,
    source2: str,
    item: str,
) -> str:
    """Query a two-source measurement (delay or phase) between two channels.

    Accepts the canonical DS1000Z names (RDELAY, FDELAY, RPHASE, FPHASE); on families that
    use a different naming the driver maps/validates them (e.g. DHO's rising/falling matrix,
    where RDELAY→RRDELAY etc. and RFDELAY/FRDELAY are also accepted verbatim).

    source1/source2 must be analog channels available on the connected model.
    Returns the raw value string (delay in seconds, phase in degrees).
    """
    driver = get_driver(scope)
    it = driver.resolve_two_source_item(item)
    s1 = validate_analog_channel(scope, source1)
    s2 = validate_analog_channel(scope, source2)
    notes = [n for src in (s1, s2) if (n := ensure_channel_displayed(scope, src))]
    driver.register_measure_item(scope, it, s1, s2)
    value = annotate_measurement_value(scope.query(f":MEASure:ITEM? {it},{s1},{s2}").strip())
    for note in notes:
        value += f"\n⚠ {note}"
    return value


# How long get_waveform keeps polling for a non-empty payload before reporting that the
# channel has no data. Covers a few sweeps at moderate timebases; very slow timebases
# (>~500 ms/div) may still need a manual re-capture after the first sweep completes.
_WAVEFORM_DATA_RETRY_S = 6.0

# Rigol scopes return ±9.9E37 when a measurement cannot be made (overflow, no signal,
# or — indistinguishably — the source channel being disabled). Anything at or beyond
# this magnitude is the sentinel, never a real reading.
_INVALID_SENTINEL = 9.0e37


@checked_lan_operation
def ensure_channel_displayed(scope: pyvisa.resources.Resource, channel: str) -> str | None:
    """Enable a CHANn source's display if it is OFF, so measurements don't silently
    return the 9.9E37 invalid sentinel.

    Returns a note string when the channel had to be enabled (for surfacing in the
    tool result), None if it was already on. Non-CHAN sources (MATH, digital) use
    different display SCPI, so they are left untouched.
    """
    ch = channel.upper()
    if not ch.startswith("CHAN"):
        return None
    ch = validate_analog_channel(scope, ch)
    if scope.query(f":{ch}:DISP?").strip() not in ("0", "OFF"):
        return None
    scope.write(f":{ch}:DISP ON")
    if err := check_scpi_error(scope):
        raise RuntimeError(f"SCPI error enabling {ch} display: {err}")
    # Let at least one acquisition complete before measuring; a just-enabled channel
    # has no data yet and would still return the invalid sentinel.
    time.sleep(0.5)
    return (
        f"{ch} display was OFF — auto-enabled it. If the value looks invalid, the scope "
        "may need more time to acquire (slow timebase); re-run the measurement."
    )


def annotate_measurement_value(value: str) -> str:
    """Append an explanation when the scope returned its invalid/overflow sentinel."""
    try:
        f = float(value)
    except ValueError:
        return value
    if abs(f) >= _INVALID_SENTINEL:
        return (
            f"{value} (scope invalid/overflow sentinel — measurement could not be made; "
            "check timebase, V/div, trigger, and that the signal is on screen)"
        )
    return value


@checked_lan_operation
def get_scope_state(scope: pyvisa.resources.Resource) -> dict:
    """Return a snapshot of the scope's current configuration."""
    channels = get_capabilities(scope).analog_channels
    state: dict = {}

    state["timebase"] = {
        "scale_s_div": scope.query(":TIM:SCAL?").strip(),
        "offset_s":    scope.query(":TIM:OFFS?").strip(),
        "mode":        scope.query(":TIM:MODE?").strip(),
    }

    state["channels"] = {}
    for ch in channels:
        state["channels"][ch] = {
            "display":    scope.query(f":{ch}:DISP?").strip(),
            "scale_v_div": scope.query(f":{ch}:SCAL?").strip(),
            "offset_v":   scope.query(f":{ch}:OFFS?").strip(),
            "coupling":   scope.query(f":{ch}:COUP?").strip(),
            "probe":      scope.query(f":{ch}:PROB?").strip(),
        }

    state["trigger"] = get_trigger_settings(scope, include_status=True)
    return state


@checked_lan_operation
def get_trigger_settings(scope, *, include_status: bool = False) -> dict:
    """Read the active trigger mode and its edge settings when applicable."""
    trigger = {"mode": scope.query(":TRIGger:MODE?").strip()}
    if include_status:
        trigger["status"] = scope.query(":TRIGger:STATus?").strip()
    if trigger["mode"].upper() in ("EDGE", "EDGMODE"):
        trigger.update({
            "source":  scope.query(":TRIGger:EDGE:SOURce?").strip(),
            "slope":   scope.query(":TRIGger:EDGE:SLOPe?").strip(),
            "level_v": scope.query(":TRIGger:EDGE:LEVel?").strip(),
        })
    return trigger


@checked_lan_operation
def set_channel(
    scope: pyvisa.resources.Resource,
    channel: str,
    display: bool | None = None,
    scale: float | None = None,
    offset: float | None = None,
    coupling: str | None = None,
    probe: float | None = None,
) -> None:
    """Configure a channel. Only specified parameters are changed.

    Order matters: PROBe is written before SCALe/OFFSet because changing
    probe attenuation rescales the displayed scale by the probe ratio on
    both DS1000Z and DHO — writing SCAL first would cause a subsequent
    PROB change to multiply it and land at the wrong V/div.
    """
    ch = validate_analog_channel(scope, channel)
    # Catalog-only models retain generic channel configuration. Registered dialects
    # can reject a request before any writes when firmware has additional prerequisites.
    try:
        driver = get_driver(scope)
    except RuntimeError:
        driver = None
    if driver is not None:
        driver.validate_channel_configuration(
            scope, ch, display=display, vertical=scale is not None or offset is not None,
        )
    if display is not None:
        scope.write(f":{ch}:DISP {'ON' if display else 'OFF'}")
    if probe is not None:
        # Format with :g so 10.0 → "10" (DHO rejects "10.0" with -222 because its
        # probe enum lists integers, not floats); fractional values like 0.1 stay "0.1".
        scope.write(f":{ch}:PROB {probe:g}")
    if coupling is not None:
        scope.write(f":{ch}:COUP {coupling.upper()}")
    if scale is not None:
        scope.write(f":{ch}:SCAL {scale}")
    if offset is not None:
        scope.write(f":{ch}:OFFS {offset}")
    if err := check_scpi_error(scope):
        raise RuntimeError(f"SCPI error in set_channel({ch}): {err}")


@checked_lan_operation
def set_timebase(
    scope: pyvisa.resources.Resource,
    scale: float | None = None,
    offset: float | None = None,
) -> None:
    """Set timebase scale (s/div) and/or offset (s)."""
    if scale is not None:
        scope.write(f":TIM:SCAL {scale}")
    if offset is not None:
        scope.write(f":TIM:OFFS {offset}")
    if err := check_scpi_error(scope):
        raise RuntimeError(f"SCPI error in set_timebase: {err}")


@checked_lan_operation
def set_trigger(
    scope: pyvisa.resources.Resource,
    source: str | None = None,
    slope: str | None = None,
    level: float | None = None,
) -> list[str]:
    """Configure edge trigger and return warnings about incomplete verification."""
    if source is not None and source.upper().startswith("CHAN"):
        source = validate_analog_channel(scope, source)
    usb_marker = usb_in_use() and get_capabilities(scope).family == "DS1000Z"
    scope.write(":TRIGger:MODE EDGE")
    if source is not None:
        scope.write(f":TRIGger:EDGE:SOURce {source.upper()}")
    if slope is not None:
        scope.write(f":TRIGger:EDGE:SLOPe {slope.upper()}")
    if level is not None:
        scope.write(f":TRIGger:EDGE:LEVel {level}")
    previous_timeout = scope.timeout
    verification_failed = False
    try:
        if usb_marker:
            scope.timeout = min(previous_timeout, 1000)
        err, missing_reply = _drain_scpi_errors(scope, completion_marker=usb_marker)
        if err:
            raise RuntimeError(f"SCPI error in set_trigger: {err}")
        if missing_reply:
            # Confirm each requested setting; a later empty error queue cannot
            # establish what the missing reply would have said.
            expected = {":TRIGger:MODE?": "EDGE"}
            if source is not None:
                expected[":TRIGger:EDGE:SOURce?"] = source.upper()
            if slope is not None:
                expected[":TRIGger:EDGE:SLOPe?"] = slope.upper()
            for command, value in expected.items():
                observed = scope.query(command).strip()
                if observed != value:
                    raise RuntimeError(f"Trigger readback mismatch for {command}: expected {value}, got {observed}")
            if level is not None:
                observed = float(scope.query(":TRIGger:EDGE:LEVel?").strip())
                if not math.isclose(observed, level, rel_tol=1e-6, abs_tol=1e-9):
                    raise RuntimeError(f"Trigger level readback mismatch: requested {level} V, got {observed} V")
            return ["Scope omitted an error-queue reply. Requested trigger settings were confirmed "
                    "by readback, but SCPI error verification is incomplete."]
        return []
    except (pyvisa.errors.VisaIOError, UnicodeDecodeError, OSError) as exc:
        verification_failed = True
        # The writes already completed. Replaying them can reproduce the same
        # missing reply; leave reconnection to the next tool instead.
        raise RuntimeError("Trigger commands were sent, but verification failed; "
                           "settings were not replayed. Read the scope state before retrying.") from exc
    finally:
        scope.timeout = previous_timeout
        if verification_failed:
            invalidate_scope()


def require_channel_enabled(scope, channel: str) -> None:
    if scope.query(f":{channel}:DISP?").strip().upper() not in ("1", "ON"):
        raise ValueError(f"{channel} must be enabled to acquire its waveform")


@checked_lan_operation
def get_waveform(scope: pyvisa.resources.Resource, channel: str, *, require_enabled: bool = False) -> dict:
    """Download waveform data for a channel (screen buffer, NORM mode).

    Returns time/voltage arrays plus summary statistics.
    Stop or single-trigger the scope first for consistent data.
    """
    ch = validate_analog_channel(scope, channel)
    driver = get_driver(scope)
    warnings = []
    if require_enabled:
        require_channel_enabled(scope, ch)
    elif note := ensure_channel_displayed(scope, ch):
        warnings.append(note)
    scope.write(f":WAV:SOUR {ch}")
    scope.write(":WAV:MODE NORM")
    scope.write(":WAV:FORM ASC")
    driver.prepare_waveform(scope)

    pre_str = scope.query(":WAV:PRE?").strip()
    pre = pre_str.split(",")
    x_inc   = float(pre[4])
    x_origin = float(pre[5])
    x_ref   = float(pre[6])

    # Read the ASCII waveform payload. The framing differs by family (DS1000Z wraps the CSV
    # in an IEEE 488.2 definite-length block, DHO sends bare CSV) so the read strategy is
    # delegated to the driver — see ScopeDriver.read_waveform_data.
    data_str = get_driver(scope).read_waveform_data(scope)
    voltages = [float(v) for v in data_str.split(",") if v.strip()]
    # A just-enabled channel serves an empty payload until a full sweep lands (~2 s after
    # DISP ON at 50 ms/div on a DS1104Z), so poll briefly before giving up.
    deadline = time.monotonic() + _WAVEFORM_DATA_RETRY_S
    while not voltages and time.monotonic() < deadline:
        time.sleep(1.0)
        data_str = get_driver(scope).read_waveform_data(scope)
        voltages = [float(v) for v in data_str.split(",") if v.strip()]
    if not voltages:
        reason = (
            f"{ch} returned no waveform data — the channel has not acquired anything yet. "
            "Ensure acquisition is running (run tool, or single/autoscale) and re-capture."
        )
        if warnings:
            reason += f" Note: {warnings[0]}"
        raise RuntimeError(reason)
    if x_inc == 0:
        # The preamble was read before the first sweep on a just-enabled channel completed —
        # the scope reports 0 s/point until then. Refresh it now that data exists.
        pre = scope.query(":WAV:PRE?").strip().split(",")
        x_inc    = float(pre[4])
        x_origin = float(pre[5])
        x_ref    = float(pre[6])
    n = len(voltages)
    times = [x_origin + (i - x_ref) * x_inc for i in range(n)]

    # Vertical scale/offset let the analyser judge amplitude against the full-screen range
    # (8 vertical divisions) and flag noise-floor captures. Best-effort: if the scope does
    # not answer, the analysis degrades gracefully to amplitude-only reporting.
    try:
        y_scale = float(scope.query(f":{ch}:SCAL?"))
    except Exception:
        y_scale = None
    try:
        y_offset = float(scope.query(f":{ch}:OFFS?"))
    except Exception:
        y_offset = None

    if any(abs(v) >= _INVALID_SENTINEL for v in voltages):
        warnings.append(
            "Waveform contains 9.9E37 invalid-sentinel samples — the scope had no valid "
            "data for this channel; min/max/mean statistics are unreliable. Re-capture "
            "after the channel has acquired data."
        )

    return {
        "channel":        ch,
        "points":         n,
        "time_increment_s": x_inc,
        "time_start_s":   times[0] if times else 0.0,
        "time_end_s":     times[-1] if times else 0.0,
        "vmin_v":         min(voltages),
        "vmax_v":         max(voltages),
        "vmean_v":        sum(voltages) / n if n else 0.0,
        "y_scale_v_per_div": y_scale,
        "y_offset_v":     y_offset,
        "times_s":        times,
        "voltages_v":     voltages,
        "warnings":       warnings,
    }


def _read_definite_block(scope: pyvisa.resources.Resource, *, expected_length: int | None = None) -> bytes:
    """Read an IEEE 488.2 definite-length block response (``#N<length><data>\\n``).

    The safe way to read this depends on the backend, so dispatch on it. Issue the query
    (e.g. ``:WAV:DATA?``) with scope.write() before calling this. Returns the payload.

    NI-VISA (@ivi) frames every USBTMC read as a message transaction terminated by an EOM
    bit. Reading raw byte counts that don't land on the device's message boundary leaves a
    transaction half-complete with no abort, which desynchronises and can *wedge the scope*
    — so on @ivi we read the whole message natively (read_raw) and slice the payload from
    the parsed header. pyvisa-py (@py, used for WinUSB and LAN sockets) is the opposite:
    read_raw()/query time out on large blocks there, so read by exact byte count instead.
    """
    # Acquisition exports opt into exact payload/message validation. Existing
    # screen/screenshot callers retain their original framing behavior.
    if active_backend() == "@ivi":
        return _read_block_via_message(scope, expected_length=expected_length)
    return _read_block_via_bytecount(scope, expected_length=expected_length)


def _parse_definite_block_header(raw: bytes) -> tuple[int, int]:
    """Return (data_start_index, data_length) for a ``#N<length>...`` block prefix."""
    if raw[0:1] != b"#":
        raise ValueError(f"Expected TMC block header starting with '#', got {raw[:8]!r}")
    n = int(raw[1:2])
    if not 1 <= n <= 9 or len(raw) < 2 + n:
        raise ValueError("Invalid or truncated definite-length block header")
    data_length = int(raw[2:2 + n])
    return 2 + n, data_length


def _read_block_via_message(scope: pyvisa.resources.Resource, *, expected_length: int | None = None) -> bytes:
    """Read the block using the backend's native message framing (NI-VISA / USBTMC).

    read_raw() reads the complete USBTMC message (it stops on the device's EOM, not on a
    byte count), so the transaction always completes cleanly. Termination matching is
    disabled for the read because the binary payload can contain 0x0A bytes.
    """
    saved_read_termination = scope.read_termination
    scope.read_termination = None  # do not stop at a 0x0A inside the block
    try:
        raw = scope.read_raw()
    finally:
        scope.read_termination = saved_read_termination
    start, data_length = _parse_definite_block_header(raw)
    if expected_length is not None:
        if data_length != expected_length:
            raise ValueError(f"Unexpected payload length: expected {expected_length}, header declared {data_length}")
        # Native VISA supplies message boundaries, so EOM alone is also valid.
        if raw[start + data_length:] not in (b"", b"\n", b"\r\n"):
            raise ValueError("Unexpected bytes after acquisition-memory block payload")
    data = raw[start:start + data_length]
    if len(data) != data_length:
        raise ValueError(
            f"Truncated block: header declared {data_length} bytes, received {len(data)}"
        )
    return data


def _read_block_via_bytecount(scope: pyvisa.resources.Resource, *, expected_length: int | None = None) -> bytes:
    """Read the block by exact byte count (required for the pyvisa-py backend).

    PNG data contains 0x0A bytes and large blocks over pyvisa-py USBTMC time out on
    termination/EOM-based reads, so read precisely the declared number of bytes.
    """
    prefix = scope.read_bytes(2)  # '#' + digit-count byte
    if prefix[0:1] != b"#":
        raise ValueError(f"Expected TMC block header starting with '#', got {prefix!r}")
    n = int(prefix[1:2])
    if not 1 <= n <= 9:
        raise ValueError("Invalid definite-length block digit count")
    length_bytes = scope.read_bytes(n)
    if len(length_bytes) != n:
        raise ValueError("Truncated definite-length block header")
    data_length = int(length_bytes)
    if expected_length is not None and data_length != expected_length:
        # Reject a corrupt length before requesting an unbounded read. The caller
        # must invalidate this connection: the payload is deliberately unread.
        raise ValueError(f"Unexpected payload length: expected {expected_length}, header declared {data_length}")
    count = data_length + 1  # Include the trailing newline.
    # With a 12-byte USBTMC header, a full final packet can leave pyvisa-py
    # waiting for a short packet. Bulk packet sizes are multiples of 8, so
    # read the newline separately when the request could hit that boundary.
    if usb_in_use() and (12 + count) % 8 == 0:
        raw = scope.read_bytes(data_length) + scope.read_bytes(1)
    else:
        raw = scope.read_bytes(count)
    if len(raw) != count:
        raise ValueError(f"Truncated block: expected {count} bytes, received {len(raw)}")
    if raw[-1:] != b'\n':
        raise ValueError(f"Expected \\n after definite-length block, got {raw[-1:]!r}")
    return raw[:-1]


@checked_lan_operation
def screenshot_png(scope: pyvisa.resources.Resource) -> bytes:
    """Return raw PNG bytes from the scope display.

    The `:DISP:DATA?` query form differs per family (the active driver supplies it).
    Strips the IEEE 488.2 TMC block header (#NXXXXXXXXX) and trailing \\n.
    """
    scope.write(get_driver(scope).screenshot_query())
    return _read_definite_block(scope)
