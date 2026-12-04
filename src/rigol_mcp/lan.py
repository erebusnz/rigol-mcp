"""Verify groups of replies on a raw SCPI socket."""

import pyvisa

from rigol_mcp.scpi import program_headers


class OutOfStepError(RuntimeError):
    """The LAN replies could not be matched to the queries."""


CHECK_TIMEOUT_MS = 3_000
REPLY_ERRORS = (pyvisa.errors.VisaIOError, UnicodeDecodeError, OSError, OutOfStepError)
TRIGGER_STATUSES = frozenset({"TD", "WAIT", "RUN", "AUTO", "STOP"})


def verify_in_step(resource) -> str:
    """Two disjoint reply types catch a delayed reply even if the first is an IDN."""
    identity = resource.query("*IDN?").strip()
    status = resource.query(":TRIGger:STATus?").strip()
    fields = identity.split(",", 3)
    if (len(fields) != 4 or fields[0].strip().upper() not in ("RIGOL", "RIGOL TECHNOLOGIES")
            or not fields[1].strip() or status.upper() not in TRIGGER_STATUSES):
        raise OutOfStepError(f"Scope replies may be out of step: *IDN? returned {identity[:60]!r}, "
                             f":TRIGger:STATus? returned {status[:60]!r}. Reconnect before retrying.")
    return identity


class LanBatch:
    """Group reads until a write needs their values or the caller returns its result."""

    def __init__(self, resource, identity):
        self.resource = resource
        self.identity = identity
        self.pending = None  # "text" for query(), "block" for write(query) plus binary reads
        self.wrote = False
        self.io_failure = None

    def __getattr__(self, name):
        return getattr(self.resource, name)

    @property
    def timeout(self):
        return self.resource.timeout

    @timeout.setter
    def timeout(self, value):
        self.resource.timeout = value

    def _io(self, fn, *args, **kwargs):
        # A tool can catch an optional read failure (e.g. waveform metadata).
        # Its next request must not consume the abandoned reply.
        if self.io_failure is not None:
            raise self.io_failure
        try:
            return fn(*args, **kwargs)
        except REPLY_ERRORS as exc:
            self.io_failure = exc
            raise

    def _read_identity(self, *, pair=False):
        previous = self.timeout
        self.timeout = CHECK_TIMEOUT_MS if previous is None else min(previous, CHECK_TIMEOUT_MS)
        try:
            identity = verify_in_step(self.resource) if pair else self.resource.query("*IDN?").strip()
            if identity != self.identity:
                raise OutOfStepError(f"Scope replies may be out of step: *IDN? returned "
                                     f"{identity[:60]!r} instead of this connection's identity.")
        finally:
            self.timeout = previous
        self.pending = None
        return identity

    def verify(self, *, pair=False):
        if self.io_failure is not None:
            raise self.io_failure
        if self.pending:
            self._io(self._read_identity, pair=pair)

    def query(self, command):
        headers = program_headers(command)
        if command.strip().upper() == "*IDN?":
            # Without a preceding data query, a stale IDN can look correct.
            return self._io(self._read_identity, pair=not self.pending)
        if any(not h.endswith("?") for h in headers):
            self.verify()
            self.wrote = True
        self.pending = "text"
        return self._io(self.resource.query, command)

    def write(self, command):
        self.verify()
        headers = program_headers(command)
        if any(not h.endswith("?") for h in headers):
            self.wrote = True
        # A split binary query is read by the caller before the next command.
        self.pending = "block" if any(h.endswith("?") for h in headers) else None
        return self._io(self.resource.write, command)
