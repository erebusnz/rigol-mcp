"""Trigger and acquisition settings for supported scope families."""

import json
import math
from types import SimpleNamespace

import pytest

import rigol_mcp.acquisition_settings as acq
import rigol_mcp.server as srv
from tests.conftest import FakeScope, make_block

DHO = "RIGOL TECHNOLOGIES,DHO804,DHO8A000000000,00.01.01"
MHO = "RIGOL TECHNOLOGIES,MHO954,MHO9A000000000,00.01.00"
MHO98 = "RIGOL TECHNOLOGIES,MHO98,MHO9A000000000,00.01.00"
DS = FakeScope.DEFAULT_IDN
DEPTHS = {"1k": 1e3, "10k": 1e4, "100k": 1e5, "1M": 1e6, "10M": 1e7, "25M": 2.5e7}
DS_DEPTHS = {"12000", "120000", "1200000", "12000000", "24000000"}


class SettingsScope(FakeScope):
    """A scope that keeps settings and can simulate silent depth corrections."""

    def __init__(self, idn=DHO, status="TD", **state):
        super().__init__(responses={"*IDN?": idn})
        self.is_ds = idn == DS
        self.timeout = 30_000
        self.queries = []
        self.state = {":TRIGger:MODE": "EDGE", ":TRIGger:EDGE:SOURce": "CHAN1",
                      ":TRIGger:SWEep": "AUTO", ":TRIGger:HOLDoff": "8.000000E-9", ":TRIGger:COUPling": "DC",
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
                self.state[key] = "AUTO" if self.is_ds else "7.8125E+05"
            elif self.is_ds and value in DS_DEPTHS:
                self.state[key] = value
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
        self.queries.append(key)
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


@pytest.mark.parametrize("mode,source,holdoff_available", [
    ("IIC", "CHAN1", False),
    ("PULS", "CHAN1", True),
    ("EDGE", "EXT", True),
])
def test_sweep_skips_unavailable_trigger_queries(mode, source, holdoff_available):
    scope = SettingsScope()
    scope.state[":TRIGger:MODE"] = mode
    scope.state[":TRIGger:EDGE:SOURce"] = source
    result = acq.set_trigger_options(scope, sweep="NORM")
    assert result["coupling"] is None
    assert (result["holdoff_s"] is not None) == holdoff_available
    assert ":TRIGger:COUPling?" not in scope.queries
    assert (":TRIGger:HOLDoff?" in scope.queries) == holdoff_available


@pytest.mark.parametrize("mode,source,option", [
    ("IIC", "CHAN1", {"holdoff_s": 0.001}),
    ("PULS", "CHAN1", {"coupling": "AC"}),
    ("EDGE", "EXT", {"coupling": "AC"}),
])
def test_unavailable_trigger_option_rejected_before_any_write(mode, source, option):
    scope = SettingsScope()
    scope.state[":TRIGger:MODE"] = mode
    scope.state[":TRIGger:EDGE:SOURce"] = source
    with pytest.raises(ValueError, match="holdoff|coupling"):
        acq.set_trigger_options(scope, sweep="NORM", **option)
    assert scope.written == []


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
                      "memory_depth_requested": 1_000_000, "memory_depth_verification": "confirmed",
                      "sample_rate_hz": 1.25e6}


@pytest.mark.parametrize("given, sent", [(10000, "10k"), ("10k", "10k"), (1e6, "1M"), ("25m", "25M"),
                                         ("100000", "100k"), ("auto", "AUTO")])
def test_memory_depth_forms(given, sent):
    scope = SettingsScope()
    result = acq.set_acquisition(scope, memory_depth=given)
    assert scope.written == [f":ACQuire:MDEPth {sent}"]
    assert result["memory_depth_requested"] == ("AUTO" if sent == "AUTO" else acq._depth_points(sent))


def test_auto_depth_reports_what_the_scope_chose():
    result = acq.set_acquisition(SettingsScope(), memory_depth="AUTO")
    assert result["memory_depth_points"] == 781250.0
    assert result["memory_depth_verification"] == "unavailable"


def test_auto_depth_is_not_claimed_verified_if_the_scope_ignores_it():
    scope = SettingsScope()
    scope.write = lambda cmd: scope.written.append(cmd)
    result = acq.set_acquisition(scope, memory_depth="AUTO")
    assert result["memory_depth_points"] == 10000
    assert result["memory_depth_verification"] == "unavailable"


def test_ds_auto_readback_is_reported_without_nan():
    result = acq.set_acquisition(SettingsScope(idn=DS), memory_depth="AUTO")
    assert result["memory_depth_points"] is None
    assert result["memory_depth_verification"] == "confirmed"
    json.dumps(result, allow_nan=False)


def test_ds_depth_uses_the_documented_integer_form():
    scope = SettingsScope(idn=DS)
    result = acq.set_acquisition(scope, memory_depth="1.2M")
    assert scope.written == [":ACQuire:MDEPth 1200000"]
    assert result["memory_depth_points"] == 1_200_000


@pytest.mark.parametrize("idn", [DS, MHO, MHO98])
def test_high_resolution_is_available_on_ds_and_mho(idn):
    scope = SettingsScope(idn=idn)
    assert acq.set_acquisition(scope, acquisition_type="HRES")["acquisition_type"] == "HRES"


@pytest.mark.parametrize("idn,minimum,maximum", [
    (DS, 16e-9, 1024), (DHO, 8e-9, 65536), (MHO, 8e-9, 65536), (MHO98, 8e-9, 65536),
])
def test_family_limit_boundaries_are_accepted(idn, minimum, maximum):
    scope = SettingsScope(idn=idn)
    assert acq.set_trigger_options(scope, holdoff_s=minimum)["holdoff_s"] == minimum
    assert acq.set_acquisition(scope, averages=maximum)["averages"] == str(maximum)


@pytest.mark.parametrize("option", [{"averages": 2048}, {"holdoff_s": 8e-9}])
def test_ds_limits_are_checked_before_any_write(option):
    scope = SettingsScope(idn=DS)
    with pytest.raises(ValueError):
        if "averages" in option:
            acq.set_acquisition(scope, acquisition_type="NORM", **option)
        else:
            acq.set_trigger_options(scope, sweep="AUTO", **option)
    assert scope.written == []


def test_depth_the_scope_replaces_without_an_error_is_an_error():
    scope = SettingsScope()
    with pytest.raises(RuntimeError, match="requested 50M, the scope is now at 2.5000E\\+07 points"):
        acq.set_acquisition(scope, memory_depth="50M")


def test_nearby_but_different_memory_depth_is_not_confirmed():
    scope = SettingsScope()
    scope.write = lambda cmd: scope.written.append(cmd)
    with pytest.raises(RuntimeError, match="Memory depth readback mismatch"):
        acq.set_acquisition(scope, memory_depth=10001)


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
    assert result["triggered"] is None and result["waited_s"] == 0.4 and "stopped" in result["note"]


def test_single_capture_stop_does_not_claim_it_failed_to_trigger():
    result = acq.wait_for_trigger(SettingsScope(status=["WAIT", "STOP"]), timeout_s=2)
    assert result["status"] == "STOP" and result["triggered"] is None
    assert "single capture" in result["note"]


def test_short_timeout_does_not_query_after_the_deadline():
    scope = SettingsScope(status="TD")
    result = acq.wait_for_trigger(scope, timeout_s=0.1)
    assert result["triggered"] is False and result["status"] is None
    assert ":TRIGger:STATus?" not in scope.queries
    assert scope.timeout == 30_000


def test_slow_identification_uses_the_same_deadline(no_sleep):
    scope = SettingsScope(status="TD")
    original = scope.query

    def delayed_query(cmd):
        if cmd == "*IDN?":
            no_sleep[0] += 0.6
        return original(cmd)

    scope.query = delayed_query
    result = acq.wait_for_trigger(scope, timeout_s=0.5)
    assert result["triggered"] is False and result["status"] is None
    assert ":TRIGger:STATus?" not in scope.queries
    assert scope.timeout == 30_000


def test_late_trigger_is_not_counted_and_query_timeout_is_restored(no_sleep):
    scope = SettingsScope(status="TD")
    original = scope.query
    observed_timeouts = []

    def delayed_query(cmd):
        if cmd == ":TRIGger:STATus?":
            observed_timeouts.append(scope.timeout)
            no_sleep[0] += 0.2
        return original(cmd)

    scope.query = delayed_query
    result = acq.wait_for_trigger(scope, timeout_s=0.5)
    assert result["triggered"] is False and result["status"] is None
    assert observed_timeouts[0] <= 101
    assert scope.timeout == 30_000


def test_query_error_restores_scope_timeout():
    scope = SettingsScope()
    original = scope.query

    def failing_query(cmd):
        if cmd == ":TRIGger:STATus?":
            raise OSError("communication failed")
        return original(cmd)

    scope.query = failing_query
    with pytest.raises(OSError, match="communication failed"):
        acq.wait_for_trigger(scope, timeout_s=1)
    assert scope.timeout == 30_000


@pytest.mark.parametrize("timeout", [0, -1, 121, float("inf"), float("nan"), True])
def test_wait_timeout_is_checked(timeout):
    with pytest.raises(ValueError, match="timeout_s"):
        acq.wait_for_trigger(SettingsScope(), timeout_s=timeout)


# --- other models and the server ------------------------------------------------------

@pytest.mark.parametrize("call", [
    lambda s: acq.set_trigger_options(s, sweep="AUTO"),
    lambda s: acq.set_acquisition(s, memory_depth="10k"),
    lambda s: acq.wait_for_trigger(s),
    lambda s: acq.arm_and_get_waveforms(s, ["CHAN1"]),
])
def test_unsupported_capability_is_refused_before_io(call, monkeypatch):
    scope = SettingsScope()
    monkeypatch.setattr(acq, "get_driver", lambda _: SimpleNamespace(name="unsupported"))
    with pytest.raises(NotImplementedError, match="not implemented for"):
        call(scope)
    assert scope.written == [] and scope.queries == []


@pytest.mark.parametrize("idn", [DHO, DS, MHO, MHO98])
def test_supported_families_can_use_all_three_tools(idn):
    scope = SettingsScope(idn=idn)
    assert acq.set_trigger_options(scope, sweep="NORM")["sweep"] == "NORM"
    depth = "12k" if idn == DS else "10k"
    result = acq.set_acquisition(scope, averages=64, memory_depth=depth)
    assert result["averages"] == "64" and result["memory_depth_verification"] == "confirmed"
    assert acq.wait_for_trigger(scope, timeout_s=1)["triggered"] is True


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


# --- single-shot waveform capture ---------------------------------------------------

def capture_scope(status, idn=DHO, *, before_arm="WAIT"):
    after_arm = status if isinstance(status, list) else [status]
    scope = SettingsScope(status=[before_arm, *after_arm], idn=idn)
    scope.state.update({":TRIGger:EDGE:SLOPe": "POS", ":TRIGger:EDGE:LEVel": "0.25"})
    scope.responses.update({
        ":CHAN1:DISP?": "1", ":CHAN2:DISP?": "ON", ":CHAN3:DISP?": "OFF",
        ":WAV:PRE?": "2,0,4,1,1e-6,0,0,1,0,0", ":WAV:DATA?": "1,2,3,2",
        ":CHAN1:SCAL?": "1", ":CHAN1:OFFS?": "0", ":CHAN2:SCAL?": "1", ":CHAN2:OFFS?": "0",
    })
    return scope


@pytest.mark.parametrize("idn", [DS, MHO, MHO98])
def test_capture_uses_the_model_waveform_reader(idn):
    scope = capture_scope("STOP", idn)
    if idn == DS:
        scope.load(make_block(b"1,2,3,2"))
    result = acq.arm_and_get_waveforms(scope, ["CHAN1"])
    assert "=== Waveform: CHAN1 ===" in result and "Vpp=2 V" in result


@pytest.mark.parametrize("statuses,header", [
    (["WAIT", "TD", "STOP"], "trigger observed (TD → STOP)"),
    (["STOP"], "TD status not observed"),
    (["WAIT", "STOP"], "TD status not observed"),
])
def test_capture_returns_stopped_waveforms_in_order(statuses, header):
    scope = capture_scope(statuses)
    result = acq.arm_and_get_waveforms(scope, ["CHAN2", "CHAN1"],
                                       trigger={"source": "CHAN1", "slope": "NEG", "level": 0.5})
    assert result.startswith(f"Acquisition stopped | {header}\nTrigger setup: EDGE on CHAN1, falling, level 0.5 V\n\n")
    assert result.count("Trigger setup:") == 1
    assert result.index("=== Waveform: CHAN2 ===") < result.index("=== Waveform: CHAN1 ===")
    assert scope.written[:5] == [":TRIGger:MODE EDGE", ":TRIGger:EDGE:SOURce CHAN1",
                                 ":TRIGger:EDGE:SLOPe NEG", ":TRIGger:EDGE:LEVel 0.5", ":SINGle"]
    assert all(command.startswith(":WAV:") for command in scope.written[5:])
    assert scope.status == ["STOP"] and scope.timeout == 30_000


@pytest.mark.parametrize("before_arm,statuses,timeout,expected", [
    ("WAIT", ["WAIT"], 1, "last status WAIT (armed)"),
    ("STOP", ["TD", "RUN"], 1, "last status RUN | trigger observed, STOP unconfirmed"),
    ("STOP", ["STOP", "WAIT"], 0.1, "last status WAIT (armed)"),
    ("TD", ["TD"], 1, "last status TD (also reported before arming)"),
])
def test_capture_timeout_returns_status_only(before_arm, statuses, timeout, expected):
    scope = capture_scope(statuses, before_arm=before_arm)
    result = acq.arm_and_get_waveforms(scope, ["CHAN1"], timeout_s=timeout)
    assert result == f"Timed out after {timeout:g} s | {expected}\nTrigger setup: EDGE on CHAN1, rising, level 0.25 V"
    assert scope.written == [":SINGle"] and scope.timeout == 30_000


@pytest.mark.parametrize("before_arm,statuses,evidence", [
    ("STOP", ["TD", "STOP"], "trigger observed (TD → STOP)"),
    ("STOP", ["STOP", "WAIT", "STOP"], "TD status not observed"),
    ("TD", ["TD", "STOP"], "TD status not observed"),
    ("TD", ["WAIT", "TD", "STOP"], "trigger observed (TD → STOP)"),
])
def test_fast_capture_distinguishes_post_arm_status(before_arm, statuses, evidence, no_sleep):
    scope = capture_scope(statuses, before_arm=before_arm)
    result = acq.arm_and_get_waveforms(scope, ["CHAN1"], timeout_s=0.2)
    assert result.splitlines()[0] == f"Acquisition stopped | {evidence}"
    assert no_sleep[0] == pytest.approx((len(statuses) - 1) * acq._READBACK_INTERVAL)
    assert scope.written.count(":SINGle") == 1


def test_prior_stop_needs_time_to_settle_before_waveform_readout(no_sleep):
    scope = capture_scope("STOP", before_arm="STOP")
    result = acq.arm_and_get_waveforms(scope, ["CHAN1"], timeout_s=0.1)
    assert result.startswith("Timed out after 0.1 s | last status STOP (also reported before arming)\n")
    assert scope.written == [":SINGle"]

    scope = capture_scope("STOP", before_arm="STOP")
    started = no_sleep[0]
    result = acq.arm_and_get_waveforms(scope, ["CHAN1"])
    assert result.startswith("Acquisition stopped | TD status not observed\n")
    assert no_sleep[0] - started >= acq._STATUS_SETTLE


def test_deadline_spent_arming_does_not_use_the_pre_arm_status(no_sleep):
    scope = capture_scope("TD", before_arm="STOP")
    write = scope.write

    def slow_arm(command):
        write(command)
        if command == ":SINGle":
            no_sleep[0] += 0.1

    scope.write = slow_arm
    result = acq.arm_and_get_waveforms(scope, ["CHAN1"], timeout_s=0.1)
    assert result.startswith("Timed out after 0.1 s | last status unknown\n")
    assert scope.queries.count(":TRIGger:STATus?") == 1
    assert scope.written == [":SINGle"] and scope.timeout == 30_000


def test_capture_reports_effective_trigger_level_before_arming():
    scope = capture_scope("STOP")
    query = scope.query

    def readback(command):
        if command == ":TRIGger:EDGE:LEVel?":
            assert ":SINGle" not in scope.written
            return "4.800000E-01"
        return query(command)

    scope.query = readback
    result = acq.arm_and_get_waveforms(scope, ["CHAN1"], trigger={"source": "CHAN2", "level": 0.5})
    assert "Trigger setup: EDGE on CHAN2, rising, level 0.48 V" in result


def test_non_edge_capture_reports_the_current_mode():
    scope = capture_scope("STOP")
    scope.state[":TRIGger:MODE"] = "PULS"
    result = acq.arm_and_get_waveforms(scope, ["CHAN1"])
    assert "Trigger setup: PULS\n\n=== Waveform: CHAN1 ===" in result
    assert not any(":TRIGger:EDGE:" in cmd for cmd in scope.queries + scope.written)


@pytest.mark.parametrize("args", [
    {"channels": []}, {"channels": ["CHAN1", "CHAN1"]}, {"channels": ["CHAN1", "CHAN5"]},
    {"channels": ["CHAN1", "CHAN3"], "trigger": {"slope": "NEG"}},
    {"trigger": {}}, {"trigger": {"source": "CHAN5"}}, {"trigger": {"slope": "BAD"}},
    {"trigger": {"level": float("nan")}}, {"timeout_s": 0}, {"timeout_s": 121},
])
def test_capture_rejects_bad_settings_before_writes(args):
    scope = capture_scope("WAIT")
    with pytest.raises(ValueError):
        acq.arm_and_get_waveforms(scope, **({"channels": ["CHAN1"]} | args))
    assert scope.written == []


def test_capture_channel_hidden_after_arming_is_never_enabled():
    scope = capture_scope("STOP")
    values = iter(["1", "0"])
    scope.responses[":CHAN1:DISP?"] = lambda: next(values)
    with pytest.raises(ValueError, match="CHAN1 must be enabled"):
        acq.arm_and_get_waveforms(scope, ["CHAN1"])
    assert scope.written == [":SINGle"]


def test_capture_rejects_readout_if_acquisition_resumed():
    scope = capture_scope(["STOP", "RUN"])
    with pytest.raises(RuntimeError, match="scope resumed"):
        acq.arm_and_get_waveforms(scope, ["CHAN1", "CHAN2"])
    assert ":WAV:SOUR CHAN2" not in scope.written
    assert scope.written.count(":SINGle") == 1


@pytest.mark.parametrize("slope,shift,change_trigger", [
    ("POS", 0, False), ("NEG", 0, False), ("POS", 0.23, False), ("POS", 0, True),
])
async def test_requested_alignment_uses_crossing_phase_with_065_v_trigger(monkeypatch, slope, shift, change_trigger):
    scope = capture_scope("STOP")
    monkeypatch.setattr(srv, "get_scope", lambda: scope)
    scope.state[":TRIGger:EDGE:LEVel"] = "0.65"
    offset, dt = 80e-6, 2e-6
    start = offset - 1.2e-3
    phase = math.asin(0.65 / 1.2)
    scope.responses.update({":TIM:SCAL?": "0.0002", ":TIM:OFFS?": str(offset), ":TIM:MODE?": "MAIN",
                            ":WAV:PRE?": f"2,0,1200,1,{dt},{start},0,1,0,0"})
    for channel in range(1, 5):
        for field, value in (("DISP", "1"), ("SCAL", "0.5"), ("OFFS", "0"), ("COUP", "DC"), ("PROB", "10")):
            scope.responses[f":CHAN{channel}:{field}?"] = value

    read = scope.query
    def query(command):
        armed = scope.written.count(":SINGle")
        if command == ":TRIGger:STATus?":
            return "RUN" if scope.written.count(":RUN") > armed else "STOP"
        if command == ":WAV:DATA?":
            extra_phase = 2 * math.pi * shift if armed == 2 else 0
            return ",".join(str(1.2 * math.sin(2 * math.pi * 1000 * (start + i * dt) + phase + extra_phase))
                            for i in range(1200))
        if change_trigger and armed == 2 and command == ":TRIGger:EDGE:LEVel?":
            return "0.5"
        return read(command)
    scope.query = query

    reply = await srv._dispatch_tool("suggest_timebase_offset", {"channel": "CHAN1", "crossing_v": 0, "slope": slope})
    result = json.loads(reply[0].text)
    assert scope.written.count(":RUN") == scope.written.count(":SINGle") == 2
    assert not any(cmd.startswith((":TIM", ":TRIG")) for cmd in scope.written)
    if shift or change_trigger:
        assert "reason" in result and "offset_s" not in result
    else:
        end = start + 1199 * dt
        first = ((0 if slope == "POS" else math.pi) - phase) / (2 * math.pi * 1000)
        cross = first + math.floor((end - first) * 1000) / 1000
        assert result["crossing_time_s"] == pytest.approx(cross, abs=dt)
        assert result["offset_s"] == pytest.approx(offset + cross - end, abs=dt)


def test_alignment_timeout_withholds_offset_and_does_not_arm_again(monkeypatch):
    scope = capture_scope("WAIT")
    monkeypatch.setattr(acq, "_alignment_setup", lambda *_: {"timebase": {"offset_s": "0"}})
    result = acq.suggest_timebase_offset(scope, "CHAN1", 0, "POS", timeout_s=0.1)
    assert "timeout" in result["reason"] and "offset_s" not in result
    assert scope.written == [":RUN", ":SINGle"]
