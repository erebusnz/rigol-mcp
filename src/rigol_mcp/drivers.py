"""Per-family SCPI dialect drivers for Rigol oscilloscopes.

Each supported scope family is a :class:`ScopeDriver` subclass encapsulating the SCPI
commands and conventions that differ between families. Generic connection and tool logic
lives in ``scope.py`` and delegates the family-specific parts to the active driver, which
is selected from ``*IDN?`` once per connection.

To add support for a new Rigol family:
  1. Subclass :class:`ScopeDriver` below and override the attributes/methods that differ.
  2. Register documented model capabilities in models.toml with the driver's family name.
  3. Add an instance to ``_DRIVERS``. Matching uses the exact catalog family, not prefixes.
Shared command implementations can be inherited independently of model identification.

Drivers are stateless singletons: every method receives the live pyvisa ``scope`` rather
than holding a reference, so one instance per family is shared across all connections.
"""

from decimal import Decimal, InvalidOperation

import pyvisa

from rigol_mcp.models import capabilities_for


_COMMON_SINGLE_SOURCE_ITEMS = frozenset({
    "VMAX", "VMIN", "VPP", "VTOP", "VBASE", "VAMP", "VAVG", "VRMS",
    "OVERSHOOT", "PRESHOOT", "MAREA", "MPAREA",
    "VUPPER", "VMID", "VLOWER", "PVRMS",
    "PERIOD", "FREQUENCY", "RTIME", "FTIME",
    "PWIDTH", "NWIDTH", "PDUTY", "NDUTY",
    "TVMAX", "TVMIN", "PSLEWRATE", "NSLEWRATE",
    "PPULSES", "NPULSES", "PEDGES", "NEDGES",
})


class MemoryTransferError(RuntimeError):
    """A RAW binary transfer failed; its VISA stream may be desynchronized."""

# DS1000Z screen geometry, used for pixel-based cursor positioning. These live here
# because the pixel addressing is itself a DS1000Z-family trait (DHO addresses cursors
# in seconds and never touches them).
_SCREEN_DIVISIONS = 12
_POINTS_PER_DIV = 50          # empirically confirmed: 600 points across 12 divisions
_SCREEN_POINTS = _SCREEN_DIVISIONS * _POINTS_PER_DIV  # 600
_SCREEN_CENTER = _SCREEN_POINTS // 2                  # 300


def screen_x_to_time(scope: pyvisa.resources.Resource, screen_x: int) -> float:
    """Convert a screen X pixel position back to time in seconds."""
    scale = float(scope.query(":TIM:SCAL?").strip())
    offset = float(scope.query(":TIM:OFFS?").strip())
    return (screen_x - _SCREEN_CENTER) * scale / _POINTS_PER_DIV + offset


def time_to_screen_x(scope: pyvisa.resources.Resource, time_s: float) -> int:
    """Convert a time value (seconds) to a screen X position integer for cursor commands.

    Formula derived from DS1000Z geometry (50 pts/div, 12 div, 600 total):
        screen_x = (time - offset) * points_per_div / scale + screen_center
    """
    scale = float(scope.query(":TIM:SCAL?").strip())
    offset = float(scope.query(":TIM:OFFS?").strip())
    screen_x = int(round((time_s - offset) * _POINTS_PER_DIV / scale + _SCREEN_CENTER))
    return max(5, min(594, screen_x))  # DS1000Z cursor range per manual: 5–594


class ScopeDriver:
    """Base class for a Rigol scope family. Subclasses override only what differs.

    Command-producing methods require an override or explicit capability opt-in so a
    partially implemented driver cannot silently send DS1000Z commands.
    """

    name: str = "generic"
    memory_chunk_points: int = 0  # zero means full-memory export is unsupported
    # RAW acquisition-memory sample encoding. 8-bit families transfer uint8 (BYTE);
    # 12-bit families transfer little-endian uint16 (WORD) so no resolution is lost.
    memory_format: str = "BYTE"
    memory_format_code: int = 0   # the format field :WAV:PRE? reports for memory_format
    memory_sample_bytes: int = 1
    memory_dtype: str = "uint8"
    # True when :WAV:PRE? reports the selected STARt/STOP range instead of the record
    # length, so the complete range must be selected again before each preamble check.
    preamble_tracks_selected_range: bool = False
    supports_acquisition_info: bool = False
    supports_trigger_options: bool = False
    supports_acquisition_settings: bool = False
    supports_trigger_wait: bool = False
    holdoff_range_s: tuple[float, float] = (0.0, 0.0)
    max_averages: int = 0
    acquisition_types: frozenset[str] = frozenset()
    holdoff_unavailable_modes: frozenset[str] = frozenset()
    single_source_items: frozenset[str] = frozenset()

    def memory_depth_token(self, points: int) -> str:
        """Format a fixed memory depth in the family's documented SCPI dialect."""
        return str(points)

    def acquisition_info(self, scope) -> dict:
        if not self.supports_acquisition_info:
            raise NotImplementedError(f"Acquisition information is unsupported for {self.name}")
        return {
            "sample_rate_hz": float(scope.query(":ACQ:SRAT?")),
            "memory_depth_setting": scope.query(":ACQ:MDEP?").strip(),
            "acquisition_type": scope.query(":ACQ:TYPE?").strip(),
            "averages": scope.query(":ACQ:AVER?").strip(),
        }

    def validate_channel_configuration(self, scope, channel: str, *,
                                       display: bool | None, vertical: bool) -> None:
        """Check family-specific prerequisites before any configuration writes."""

    def prepare_memory(self, scope, channel: str) -> int | None:
        """Select RAW memory transfer for ``channel``.

        Returns the independently queried record length when the preamble describes
        a selected range. Otherwise the preamble supplies the record length.
        """
        raise NotImplementedError(f"RAW export is unsupported for {self.name}")

    def read_memory_chunk(self, scope, start: int, stop: int) -> bytes:
        raise NotImplementedError(f"RAW export is unsupported for {self.name}")
    # Two-source (delay/phase) item names this family accepts, and aliases mapping the
    # canonical DS1000Z names onto family-specific ones (e.g. RDELAY -> RRDELAY on DHO).
    two_source_items: frozenset[str] = frozenset()
    two_source_aliases: dict[str, str] = {}

    @classmethod
    def matches(cls, idn: str) -> bool:
        """True if this driver handles the scope identified by ``idn`` (an ``*IDN?`` string)."""
        try:
            return capabilities_for(idn).family == cls.name
        except RuntimeError:
            return False

    # --- screenshot ---
    def screenshot_query(self) -> str:
        """The ``:DISPlay:DATA?`` query that returns a PNG TMC block for this family."""
        raise NotImplementedError

    # --- autoscale ---
    def autoscale(self, scope: pyvisa.resources.Resource) -> None:
        """Issue the auto-setup action and block until it completes."""
        raise NotImplementedError

    # --- waveform ---
    def prepare_waveform(self, scope: pyvisa.resources.Resource) -> None:
        """Any setup needed before ``:WAV:PRE?``/``:WAV:DATA?`` (default: nothing)."""

    def read_waveform_data(self, scope: pyvisa.resources.Resource) -> str:
        """Read ``:WAV:DATA?`` and return the CSV payload as a string (header stripped).

        Implementations differ per family: DS1000Z wraps the ASCII payload in an IEEE
        488.2 definite-length block (``#N<len><csv>``) which must be read with the
        backend-aware exact-byte-count reader to avoid hanging USBTMC bulk-IN on
        pyvisa-py/WinUSB; DHO sends bare CSV with no header and can be read to the
        newline terminator (safe because ASCII payloads never contain 0x0A).
        """
        raise NotImplementedError

    # --- cursors ---
    def write_cursor_axis(self, scope: pyvisa.resources.Resource,
                          prefix: str, name: str, value_s: float) -> str:
        """Set cursor axis ``name`` ('A' or 'B') under ``prefix`` to ``value_s`` seconds.

        Returns the command string sent (so the caller can report it in errors).
        """
        raise NotImplementedError

    def read_cursor_axes_s(self, scope: pyvisa.resources.Resource,
                           prefix: str) -> tuple[float, float]:
        """Return the (A, B) cursor X positions in seconds for the given ``prefix``."""
        raise NotImplementedError

    # --- measurement ---
    def validate_measure_item(self, item: str) -> None:
        """Validate a single-source item before channel or measurement I/O."""
        if item not in self.single_source_items:
            raise ValueError(
                f"'{item}' is not a valid single-source item for {self.name}. "
                f"Valid: {sorted(self.single_source_items)}"
            )

    def register_measure_item(self, scope: pyvisa.resources.Resource,
                              item: str, *sources: str) -> None:
        """Activate ``item`` for the given source channel(s) so the next
        ``:MEASure:ITEM?`` returns its value."""
        raise NotImplementedError

    def resolve_two_source_item(self, item: str) -> str:
        """Map a requested two-source item onto this family's name, validating it.

        Raises ValueError if the (post-alias) item is not supported by this family.
        """
        it = self.two_source_aliases.get(item.upper(), item.upper())
        if it not in self.two_source_items:
            raise ValueError(
                f"'{item}' is not a valid two-source item for {self.name}. "
                f"Valid: {sorted(self.two_source_items)}"
            )
        return it


class RawMemoryTransfer:
    """RAW acquisition-memory transfer shared by families that implement it.

    Mixed into a :class:`ScopeDriver`; the sample encoding comes from its
    ``memory_format`` attributes.
    """

    def _configure_raw_transfer(self, scope) -> None:
        scope.write(":WAV:MODE RAW")
        scope.write(f":WAV:FORM {self.memory_format}")
        scope.write(":WAV:STAR 1")

    def prepare_memory(self, scope, channel: str) -> int | None:
        from rigol_mcp.scope import check_scpi_error
        fmt = self.memory_format
        scope.write(f":WAV:SOUR {channel}")
        self._configure_raw_transfer(scope)
        if err := check_scpi_error(scope):
            raise RuntimeError(f"Cannot select RAW/{fmt} acquisition memory: {err}")
        if (scope.query(":WAV:MODE?").strip() != "RAW"
                or scope.query(":WAV:FORM?").strip() != fmt
                or scope.query(":WAV:SOUR?").strip() != channel):
            raise RuntimeError(f"Scope did not accept RAW/{fmt}/source; screen fallback is forbidden")
        return None

    def read_memory_chunk(self, scope, start: int, stop: int) -> bytes:
        from rigol_mcp.scope import _read_definite_block, check_scpi_error
        samples = stop - start + 1
        if not 1 <= samples <= self.memory_chunk_points or start < 1:
            raise ValueError("Invalid acquisition-memory chunk range")
        scope.write(f":WAV:STAR {start}")
        scope.write(f":WAV:STOP {stop}")
        if err := check_scpi_error(scope):
            raise RuntimeError(f"Cannot select sample range {start}:{stop}: {err}")
        if (int(scope.query(":WAV:STAR?")) != start
                or int(scope.query(":WAV:STOP?")) != stop):
            raise RuntimeError(f"Scope clamped sample range {start}:{stop}")
        expected_bytes = samples * self.memory_sample_bytes
        try:
            scope.write(":WAV:DATA?")
            data = _read_definite_block(scope, expected_length=expected_bytes)
        except (pyvisa.errors.VisaIOError, OSError, ValueError) as exc:
            raise MemoryTransferError(f"Binary transfer {start}:{stop} failed: {exc}") from exc
        if len(data) != expected_bytes:
            raise RuntimeError(f"Truncated chunk {start}:{stop}: received "
                               f"{len(data) // self.memory_sample_bytes} samples")
        return data


class DS1000ZDriver(RawMemoryTransfer, ScopeDriver):
    """Rigol DS1000Z / MSO1000Z series (8-bit)."""

    name = "DS1000Z"
    memory_chunk_points = 250_000
    supports_acquisition_info = True
    supports_trigger_options = True
    supports_acquisition_settings = True
    supports_trigger_wait = True
    holdoff_range_s = (16e-9, 10.0)
    max_averages = 1024
    acquisition_types = frozenset({"NORM", "PEAK", "AVER", "HRES"})
    holdoff_unavailable_modes = frozenset({"VID", "TIM", "SET", "NEDG", "RS232", "IIC", "SPI"})
    single_source_items = _COMMON_SINGLE_SOURCE_ITEMS | {"VARIANCE"}

    two_source_items = frozenset({"RDELAY", "FDELAY", "RPHASE", "FPHASE"})

    def screenshot_query(self) -> str:
        return ":DISPlay:DATA? ON,OFF,PNG"  # color, invert, format

    def autoscale(self, scope: pyvisa.resources.Resource) -> None:
        scope.query(":AUToscale;*OPC?")  # chain OPC? so the query blocks until complete

    def read_waveform_data(self, scope: pyvisa.resources.Resource) -> str:
        # DS1000Z wraps the ASCII CSV in an IEEE 488.2 definite-length block. Use the
        # backend-aware reader: on NI-VISA (@ivi) it reads the full message in one
        # read_raw, on pyvisa-py (@py, used for WinUSB and LAN) it reads by exact byte
        # count. A terminator-based read on @py + USBTMC can hang the bulk-IN endpoint
        # for large blocks and has wedged the scope (observed on DS1054Z / WinUSB).
        from rigol_mcp.scope import _read_definite_block  # lazy: avoid drivers↔scope cycle
        scope.write(":WAV:DATA?")
        return _read_definite_block(scope).decode("ascii")

    def write_cursor_axis(self, scope, prefix, name, value_s):
        cmd = f"{prefix}:{name}X {time_to_screen_x(scope, value_s)}"  # seconds -> pixels
        scope.write(cmd)
        return cmd

    def read_cursor_axes_s(self, scope, prefix):
        ax = screen_x_to_time(scope, int(float(scope.query(f"{prefix}:AX?").strip())))
        bx = screen_x_to_time(scope, int(float(scope.query(f"{prefix}:BX?").strip())))
        return ax, bx

    def register_measure_item(self, scope, item, *sources):
        scope.write(f":MEASure:ITEM {','.join((item, *sources))}")


class ModernRigolDriver(ScopeDriver):
    """Shared DHO and MHO900 SCPI commands; this base is never registered.

    MHO900/MHO98 programming guides: acquisition section 3.3, cursors 3.8,
    display 3.9, measurements 3.17, and waveforms 3.28. See docs/hardware-support.md for sources.
    """

    holdoff_range_s = (8e-9, 10.0)
    max_averages = 65536

    def memory_depth_token(self, points: int) -> str:
        for suffix, factor in (("M", 1_000_000), ("k", 1_000)):
            if points % factor == 0:
                return f"{points // factor}{suffix}"
        return str(points)

    # These families expose a 4-way matrix combining
    # rising/falling edges on each source. DS1000Z names (rise-to-rise, fall-to-fall) map
    # to the homogeneous pairs; rise-to-fall and fall-to-rise are also available.
    two_source_items = frozenset({
        "RRDELAY", "RFDELAY", "FRDELAY", "FFDELAY",
        "RRPHASE", "RFPHASE", "FRPHASE", "FFPHASE",
    })
    two_source_aliases = {
        "RDELAY": "RRDELAY", "FDELAY": "FFDELAY",
        "RPHASE": "RRPHASE", "FPHASE": "FFPHASE",
    }

    def screenshot_query(self) -> str:
        return ":DISPlay:DATA? PNG"  # one format argument, unlike DS1000Z

    def autoscale(self, scope: pyvisa.resources.Resource) -> None:
        # DHO rejects bare :AUToscale (-109 "Missing parameter"); its action is :AUToset,
        # which does not chain with ;*OPC?, so wait on a separate *OPC?.
        scope.write(":AUToset")
        scope.query("*OPC?")

    def prepare_waveform(self, scope: pyvisa.resources.Resource) -> None:
        # Set the documented 1000-point NORM range explicitly. A DHO has been observed
        # retaining a two-point slice; do not depend on firmware's current range.
        scope.write(":WAV:STAR 1")
        scope.write(":WAV:STOP 1000")

    def read_waveform_data(self, scope: pyvisa.resources.Resource) -> str:
        # DHO/MHO900 return bare CSV with no IEEE 488.2 block header, unlike DS1000Z. ASCII
        # waveform data never contains 0x0A, so reading to the newline terminator is
        # safe on every backend (no bulk-IN-hang risk that the byte-count reader exists
        # to avoid for binary blocks).
        return scope.query(":WAV:DATA?").strip()

    def write_cursor_axis(self, scope, prefix, name, value_s):
        cmd = f"{prefix}:C{name}X {value_s}"  # :CAX/:CBX take seconds directly
        scope.write(cmd)
        return cmd

    def read_cursor_axes_s(self, scope, prefix):
        ax = float(scope.query(f"{prefix}:CAX?").strip())
        bx = float(scope.query(f"{prefix}:CBX?").strip())
        return ax, bx

    def register_measure_item(self, scope, item, *sources):
        # :MEAS:STATistic:ITEM registers the item persistently without clearing its cached
        # value, so a stopped DHO returns the last acquisition instead of the 9.9E37
        # sentinel that bare :MEAS:ITEM leaves until the next trigger.
        scope.write(f":MEASure:STATistic:ITEM {','.join((item, *sources))}")


class DHODriver(RawMemoryTransfer, ModernRigolDriver):
    """Registered DHO800/900/1000/1000U/4000 models (12-bit)."""

    name = "DHO"
    single_source_items = _COMMON_SINGLE_SOURCE_ITEMS | {"VARIANCE"}
    supports_trigger_options = True
    supports_acquisition_settings = True
    supports_trigger_wait = True
    acquisition_types = frozenset({"NORM", "PEAK", "AVER"})
    holdoff_unavailable_modes = frozenset({
        "VID", "TIM", "SET", "NEDG", "RS232", "IIC", "SPI", "CAN", "LIN", "FLEX", "IIS", "M1553",
    })
    supports_acquisition_info = True
    # RAW export verified on DHO804 firmware 00.01.01 over LAN (docs/hardware-support.md).
    memory_chunk_points = 250_000
    memory_format = "WORD"
    memory_format_code = 1
    memory_sample_bytes = 2
    memory_dtype = "<u2"
    preamble_tracks_selected_range = True

    def _configure_raw_transfer(self, scope) -> None:
        # Entering RAW from NORM resets the read window, even after a shorter capture.
        scope.write(":WAV:MODE NORM")
        mode = scope.query(":WAV:MODE?").strip()
        if mode != "NORM":
            raise RuntimeError(f"Cannot reset the DHO read window: requested NORM, scope reported {mode!r}")
        scope.write(":WAV:MODE RAW")
        scope.write(f":WAV:FORM {self.memory_format}")

    @staticmethod
    def _record_points(scope, channel: str) -> int:
        raw_points = scope.query(":WAV:POIN?").strip()
        raw_depth = scope.query(":ACQ:MDEP?").strip()
        try:
            points = int(raw_points)
            depth = Decimal(raw_depth)
            if points < 1 or not depth.is_finite() or depth < 1 or depth != depth.to_integral_value():
                raise ValueError
        except (ValueError, InvalidOperation):
            raise RuntimeError(f"{channel}: invalid waveform point count or memory depth "
                               f"(:WAV:POIN? {raw_points!r}, :ACQ:MDEP? {raw_depth!r})") from None

        # MDEP may round up into a new power of ten. The rounding allowance is
        # half the last reported digit at the smaller magnitude.
        exact = Decimal(points)
        magnitude = min(exact.adjusted(), depth.adjusted())
        digits = len(depth.as_tuple().digits)
        half_unit = Decimal("0.5").scaleb(magnitude - digits + 1)
        if not exact - half_unit <= depth <= exact + half_unit:
            raise RuntimeError(f"{channel} reported {points:,} waveform points (:WAV:POIN?) and "
                               f"a memory depth of {raw_depth} (:ACQ:MDEP?). The counts "
                               "disagree beyond the reported precision.")
        return points

    def prepare_memory(self, scope, channel: str) -> int:
        from rigol_mcp.scope import check_scpi_error
        super().prepare_memory(scope, channel)
        points = self._record_points(scope, channel)
        scope.write(f":WAV:STOP {points}")
        if err := check_scpi_error(scope):
            raise RuntimeError(f"{channel}: cannot select the full DHO range 1..{points:,}: {err}")
        start = int(scope.query(":WAV:STAR?"))
        stop = int(scope.query(":WAV:STOP?"))
        if (start, stop) != (1, points):
            raise RuntimeError(f"{channel}: requested DHO range 1..{points:,}, "
                               f"but the scope selected {start:,}..{stop:,}")
        return points


class MHO900Driver(ModernRigolDriver):
    """MHO934, MHO954, MHO984 and MHO98; analog screen transfers only.

    RAW memory export and digital waveform inputs remain unsupported.
    """

    name = "MHO900"
    supports_acquisition_info = True
    supports_trigger_options = True
    supports_acquisition_settings = True
    supports_trigger_wait = True
    acquisition_types = frozenset({"NORM", "PEAK", "AVER", "HRES"})
    holdoff_unavailable_modes = frozenset({
        "VID", "TIM", "NEDG", "RS232", "IIC", "SPI", "CAN", "LIN", "FLEX", "IIS", "M1553",
    })
    single_source_items = _COMMON_SINGLE_SOURCE_ITEMS

    def validate_channel_configuration(self, scope, channel, *, display, vertical):
        # MHO98 firmware 00.01.00 has been reported to silently ignore SCAL/OFFS
        # while the channel is hidden. Require explicit enabling before those writes.
        # Reference: docs/hardware-support.md, MHO900 and MHO98 compatibility notes.
        if not vertical or display is True:
            return
        if display is False or scope.query(f":{channel}:DISP?").strip().upper() not in ("1", "ON"):
            raise ValueError(
                f"{self.name} scale/offset changes require {channel} to be displayed. "
                "Set display=true with the vertical settings, then hide the channel "
                "in a separate call if needed."
            )


# Registry: checked in order, first match wins. An identity matched by no driver is an
# error (see driver_for) — we do not guess a dialect for an unknown instrument.
DS1000Z = DS1000ZDriver()
DHO = DHODriver()
MHO900 = MHO900Driver()
_DRIVERS: tuple[ScopeDriver, ...] = (DHO, DS1000Z, MHO900)

ALL_SINGLE_SOURCE_ITEMS: frozenset[str] = frozenset().union(
    *(d.single_source_items for d in _DRIVERS)
)

# Union of every family's two-source items — used to reject two-source items passed to the
# single-source measure(), and to advertise the full enum in the tool schema.
ALL_TWO_SOURCE_ITEMS: frozenset[str] = frozenset().union(
    *(d.two_source_items for d in _DRIVERS)
)


def driver_for(idn: str) -> ScopeDriver:
    """Select the dialect driver for a scope from its ``*IDN?`` string.

    Raises RuntimeError if no registered driver recognises the identity. We refuse to
    guess a dialect for an unknown instrument rather than send it possibly-wrong SCPI.
    """
    for d in _DRIVERS:
        if d.matches(idn):
            return d
    supported = ", ".join(d.name for d in _DRIVERS)
    raise RuntimeError(
        f"Unsupported instrument identity: {idn.strip()!r}. No dialect driver matched "
        f"(supported families: {supported}). Add a ScopeDriver for it in rigol_mcp/drivers.py."
    )
