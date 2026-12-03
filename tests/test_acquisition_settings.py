"""Trigger options, acquisition settings and waiting for a trigger.

The fake scope behaves as a DHO804 (firmware 00.01.01) did on the bench: a memory depth
above what it can give is replaced by the deepest available one and a holdoff beyond its
range by the limit, both without an error; an invalid average count is replaced by 2 with
error -200.
"""

import json
from types import SimpleNamespace

import pytest

import rigol_mcp.acquisition_settings as acq
import rigol_mcp.server as srv
from tests.conftest import FakeScope

DHO = "RIGOL TECHNOLOGIES,DHO804,DHO8A000000000,00.01.01"
DEPTHS = {"1k": 1e3, "10k": 1e4, "100k": 1e5, "1M": 1e6, "10M": 1e7, "25M": 2.5e7}


class SettingsScope(FakeScope):
    """A scope that keeps the settings written to it, with the DHO804's quiet corrections."""

    def __init__(self, idn=DHO, status="TD", **state):
        super().__init__(responses={"*IDN?": idn})
        self.state = {":TRIGger:SWEep": "AUTO", ":TRIGger:HOLDoff": "8.000000E-9", ":TRIGger:COUPling": "DC",
                      ":ACQuire:TYPE": "NORM", ":ACQuire:AVERages": "2", ":ACQuire:MDEPth": "1.0000E+04"}
        self.state.update(state)
        self.status = status if isinstance(status, list) else [status]
        self.errors: list[str] = []

    def write(self, cmd):
        super().write(cmd)
        key, _, value = cmd.partition(" ")
        if key == ":TRIGger:HOLDoff":
            self.state[key] = f"{min(float(value), 10.0):.6E}"
        elif key == ":ACQuire:MDEPth":
            if value == "AUTO":
                self.state[key] = "7.8125E+05"
            elif value in DEPTHS:
                self.state[key] = f"{DEPTHS[value]:.4E}"
            elif value == "50M":            # more than it has: the deepest available, no error
                self.state[key] = "2.5000E+07"
            else:
                self.errors.append('-222,"Data out of range"')
        elif key == ":ACQuire:AVERages":
            count = int(value)
            if count & (count - 1):
                self.errors.append('-200,"Command execute failed"')
                count = 2
            self.state[key] = str(min(count, 65536))
        elif key in self.state:
            self.state[key] = value

    def query(self, cmd):
        key = cmd.strip()
        if key == ":SYSTem:ERRor?":
            return self.errors.pop(0) if self.errors else '0,"No error"'
        if key == ":TRIGger:STATus?":
            return self.status.pop(0) if len(self.status) > 1 else self.status[0]
        if key == ":ACQuire:SRATe?":
            return "1.250000E+6"
        if key.endswith("?") and key[:-1] in self.state:
            return self.state[key[:-1]]
        return super().query(cmd)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """A clock for this module only: sleeping moves it on, nothing waits."""
    clock = [0.0]
    monkeypatch.setattr(acq, "time", SimpleNamespace(
        sleep=lambda s: clock.__setitem__(0, clock[0] + s), monotonic=lambda: clock[0]))
    return clock


# --- trigger options ---------------------------------------------------------------

def test_trigger_options_set_and_read_back():
    scope = SettingsScope()
    result = acq.set_trigger_options(scope, sweep="normal", holdoff_s=0.001, coupling="HFReject")
    assert scope.written == [":TRIGger:SWEep NORM", ":TRIGger:HOLDoff 0.001", ":TRIGger:COUPling HFR"]
    assert result == {"sweep": "NORM", "holdoff_s": 0.001, "coupling": "HFR", "status": "TD"}


def test_trigger_options_change_only_what_is_given():
    scope = SettingsScope()
    acq.set_trigger_options(scope, coupling="AC")
    assert scope.written == [":TRIGger:COUPling AC"]


@pytest.mark.parametrize("arguments, message", [
    ({}, "at least one"),
    ({"sweep": "SINGLE"}, "sweep must be one of"),
    ({"coupling": "GND"}, "coupling must be one of"),
    ({"holdoff_s": 20}, "between 8e-09 and 10 seconds"),
    ({"holdoff_s": 0}, "between 8e-09 and 10 seconds"),
    ({"holdoff_s": float("nan")}, "between 8e-09 and 10 seconds"),
    ({"sweep": "NORM", "coupling": "DC", "holdoff_s": 11}, "between 8e-09 and 10 seconds"),
])
def test_trigger_options_are_checked_before_any_write(arguments, message):
    scope = SettingsScope()
    with pytest.raises(ValueError, match=message):
        acq.set_trigger_options(scope, **arguments)
    assert scope.written == []


def test_holdoff_changed_by_the_scope_is_an_error():
    scope = SettingsScope()
    scope.write = lambda cmd: scope.state.__setitem__(":TRIGger:HOLDoff", "1.600000E-8")   # a scope with a coarser step
    with pytest.raises(RuntimeError, match="Holdoff readback mismatch: requested 1e-08 s, the scope reads 1.600000E-8"):
        acq.set_trigger_options(scope, holdoff_s=1e-8)


def test_trigger_options_report_a_scpi_error():
    scope = SettingsScope()
    scope.errors.append('-113,"Undefined header"')
    with pytest.raises(RuntimeError, match="SCPI error in set_trigger_options: -113"):
        acq.set_trigger_options(scope, sweep="AUTO")


# --- acquisition -------------------------------------------------------------------

def test_acquisition_set_and_read_back():
    scope = SettingsScope()
    result = acq.set_acquisition(scope, acquisition_type="averages", averages=16, memory_depth="1M")
    assert scope.written == [":ACQuire:TYPE AVER", ":ACQuire:AVERages 16", ":ACQuire:MDEPth 1M"]
    assert result == {"acquisition_type": "AVER", "averages": "16", "memory_depth_points": 1e6,
                      "memory_depth_requested": 1_000_000, "sample_rate_hz": 1.25e6}


@pytest.mark.parametrize("given, sent", [(10000, "10k"), ("10k", "10k"), (1e6, "1M"), ("25m", "25M"),
                                         ("100000", "100k"), ("auto", "AUTO")])
def test_memory_depth_forms(given, sent):
    scope = SettingsScope()
    result = acq.set_acquisition(scope, memory_depth=given)
    assert scope.written == [f":ACQuire:MDEPth {sent}"]
    assert result["memory_depth_requested"] == ("AUTO" if sent == "AUTO" else acq._depth_points(sent))


def test_auto_depth_reports_what_the_scope_chose():
    assert acq.set_acquisition(SettingsScope(), memory_depth="AUTO")["memory_depth_points"] == 781250.0


def test_depth_the_scope_replaces_without_an_error_is_an_error():
    scope = SettingsScope()
    with pytest.raises(RuntimeError, match="requested 50M, the scope is now at 2.5000E\\+07 points"):
        acq.set_acquisition(scope, memory_depth="50M")


def test_depth_the_scope_refuses_is_an_error():
    with pytest.raises(RuntimeError, match="SCPI error in set_acquisition: -222"):
        acq.set_acquisition(SettingsScope(), memory_depth="3k")


@pytest.mark.parametrize("arguments, message", [
    ({}, "at least one"),
    ({"acquisition_type": "HRES"}, "acquisition_type must be one of"),
    ({"acquisition_type": "ULTRA"}, "acquisition_type must be one of"),
    ({"averages": 3}, "power of two from 2 to 65536"),
    ({"averages": 1}, "power of two"),
    ({"averages": 131072}, "power of two"),
    ({"averages": 16.0}, "power of two"),
    ({"averages": True}, "power of two"),
    ({"memory_depth": "deep"}, "memory_depth must be"),
    ({"memory_depth": 0}, "whole number of points"),
    ({"memory_depth": 1500.5}, "whole number of points"),
    ({"memory_depth": True}, "memory_depth must be"),
])
def test_acquisition_is_checked_before_any_write(arguments, message):
    scope = SettingsScope()
    with pytest.raises(ValueError, match=message):
        acq.set_acquisition(scope, **arguments)
    assert scope.written == []


def test_a_wrong_argument_stops_the_right_ones_too():
    scope = SettingsScope()
    with pytest.raises(ValueError):
        acq.set_acquisition(scope, acquisition_type="PEAK", averages=3)
    assert scope.written == []


def test_depth_readback_waits_for_the_scope(no_sleep):
    scope = SettingsScope()
    late = iter(["1.0000E+04", "1.0000E+04", "1.0000E+06"])
    original = scope.query
    scope.query = lambda cmd: next(late, "1.0000E+06") if cmd == ":ACQuire:MDEPth?" else original(cmd)
    assert acq.set_acquisition(scope, memory_depth="1M")["memory_depth_points"] == 1e6
    assert 0 < no_sleep[0] < acq._READBACK_TIMEOUT


# --- waiting for a trigger -----------------------------------------------------------

def test_wait_returns_when_triggered(no_sleep):
    scope = SettingsScope(status=["WAIT", "WAIT", "TD"])
    result = acq.wait_for_trigger(scope, timeout_s=5)
    assert result == {"triggered": True, "status": "TD", "waited_s": 0.5}


def test_wait_takes_the_first_reading_after_the_status_has_settled(no_sleep):
    acq.wait_for_trigger(SettingsScope(status="TD"))
    assert no_sleep[0] == pytest.approx(acq._STATUS_SETTLE)


@pytest.mark.parametrize("status", ["WAIT", "AUTO", "RUN"])
def test_no_trigger_is_a_result(status):
    result = acq.wait_for_trigger(SettingsScope(status=status), timeout_s=2)
    assert result["triggered"] is False and result["status"] == status
    assert 2 <= result["waited_s"] < 2.2


def test_a_stopped_scope_is_reported_at_once():
    result = acq.wait_for_trigger(SettingsScope(status="STOP"), timeout_s=30)
    assert result["triggered"] is False and result["waited_s"] == 0.4 and "stopped" in result["note"]


@pytest.mark.parametrize("timeout", [0, -1, 121, float("inf"), float("nan"), True])
def test_wait_timeout_is_checked(timeout):
    with pytest.raises(ValueError, match="timeout_s"):
        acq.wait_for_trigger(SettingsScope(), timeout_s=timeout)


# --- other models and the server ------------------------------------------------------

@pytest.mark.parametrize("call", [
    lambda s: acq.set_trigger_options(s, sweep="AUTO"),
    lambda s: acq.set_acquisition(s, memory_depth="10k"),
    lambda s: acq.wait_for_trigger(s),
])
@pytest.mark.parametrize("idn", [FakeScope.DEFAULT_IDN, "RIGOL TECHNOLOGIES,MHO954,MHO9A000000000,00.01.00"])
def test_other_families_are_refused_before_any_io(call, idn):
    scope = SettingsScope(idn=idn)
    with pytest.raises(NotImplementedError, match="not implemented for"):
        call(scope)
    assert scope.written == []


async def test_tools_through_the_server(monkeypatch):
    scope = SettingsScope(status=["AUTO", "TD"])
    monkeypatch.setattr(srv, "get_scope", lambda: scope)
    names = {tool.name for tool in await srv.list_tools()}
    assert {"set_trigger_options", "set_acquisition", "wait_for_trigger"} <= names

    result = json.loads((await srv._dispatch_tool("set_trigger_options", {"sweep": "NORM", "holdoff_s": "0.002"}))[0].text)
    assert result["sweep"] == "NORM" and result["holdoff_s"] == 0.002
    result = json.loads((await srv._dispatch_tool("set_acquisition", {"averages": "64", "memory_depth": "100k"}))[0].text)
    assert result["averages"] == "64" and result["memory_depth_points"] == 1e5
    result = json.loads((await srv._dispatch_tool("wait_for_trigger", {"timeout_s": 1}))[0].text)
    assert result["triggered"] is True
