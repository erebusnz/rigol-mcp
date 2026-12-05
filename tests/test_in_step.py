"""Reject misaligned LAN replies before returning values or sending dependent writes."""

from collections import deque

import pyvisa
import pytest

from rigol_mcp import acquisition_settings, memory_export, scope as sc, server
from tests.conftest import FakeResourceManager, FakeScope, configure_lan as lan

DHO = "RIGOL TECHNOLOGIES,DHO804,DHO8A000000000,00.01.01"


class QueuedScope(FakeScope):
    """A text reply stays in the FIFO until a query consumes it."""

    def __init__(self, *leftovers, **kwargs):
        super().__init__(**kwargs)
        self.replies = deque(leftovers)
        self.queries = []

    def query(self, cmd):
        self.queries.append(cmd)
        self.replies.append(super().query(cmd))
        return self.replies.popleft()


def test_a_connection_in_step_is_accepted(monkeypatch):
    scope = FakeScope(responses={"*IDN?": DHO})
    scope.timeout = None
    lan(monkeypatch, scope)
    assert sc.get_scope() is scope
    assert sc._idn == DHO
    assert scope.timeout == sc._LAN_TIMEOUT_MS      # the short check timeout is not left behind


@pytest.mark.parametrize("leftover", ["1", "1.250000E+6", '0,"No error"', DHO, "TD"])
def test_a_connection_one_reply_late_is_refused(monkeypatch, leftover):
    scope = QueuedScope(leftover, responses={"*IDN?": DHO})
    rm = lan(monkeypatch, scope)
    with pytest.raises(sc.OutOfStepError, match="out of step"):
        sc.get_scope()
    assert scope.closed and rm.closed and sc._scope is sc._idn is None


def test_a_closed_session_that_rejects_attribute_writes_does_not_hide_the_error(monkeypatch):
    class Strict(QueuedScope):                    # as a real pyvisa resource behaves
        def __setattr__(self, name, value):
            if name == "timeout" and getattr(self, "closed", False):
                raise pyvisa.errors.InvalidSession()
            super().__setattr__(name, value)

    lan(monkeypatch, Strict("1", responses={"*IDN?": DHO}))
    with pytest.raises(sc.OutOfStepError):
        sc.get_scope()


def test_the_error_names_what_came_back(monkeypatch):
    lan(monkeypatch, QueuedScope("1.250000E+6", responses={"*IDN?": DHO}))
    with pytest.raises(sc.OutOfStepError, match=r"\*IDN\? returned '1.250000E\+6', :TRIGger:STATus\? returned 'RIGOL"):
        sc.get_scope()


def test_a_scope_that_does_not_answer_stays_a_timeout(monkeypatch):
    def silent():
        raise pyvisa.errors.VisaIOError(pyvisa.constants.VI_ERROR_TMO)

    scope = FakeScope(responses={"*IDN?": silent})
    rm = lan(monkeypatch, scope)
    with pytest.raises(pyvisa.errors.VisaIOError):
        sc.get_scope()
    assert scope.closed and rm.closed and sc._scope is sc._rm is sc._idn is None
    fresh = QueuedScope()
    lan(monkeypatch, fresh)
    assert sc.get_scope() is fresh
    assert fresh.queries == ["*IDN?", ":TRIGger:STATus?"]


def test_usb_connections_are_not_checked(monkeypatch):
    scope = FakeScope(responses={":TRIGger:STATus?": "not asked"}, resource_name="USB0::0x1AB1::0x04CE::DS1ZA::INSTR")
    monkeypatch.setenv("RIGOL_USB", "1")
    monkeypatch.setattr(sc, "_open_usb_scope", lambda: (FakeResourceManager(scope=scope), scope))
    assert sc.get_scope() is scope


def test_out_of_step_is_not_retried_as_a_transport_fault():
    assert not issubclass(sc.OutOfStepError, server._RETRYABLE)


def test_info_tool_notices_a_connection_that_went_out_of_step(monkeypatch):
    scope = FakeScope(responses={"*IDN?": DHO, ":ACQ:SRAT?": "1000", ":ACQ:MDEP?": "AUTO",
                                 ":ACQ:TYPE?": "NORM", ":ACQ:AVER?": "2"})
    lan(monkeypatch, scope)
    sc.get_scope()
    scope.responses["*IDN?"] = "5.000000E-4"              # later, a reply to an earlier query
    monkeypatch.setattr(memory_export, "get_scope_state",
                        lambda _: {"trigger": {"status": "TD"}, "channels": {}})
    with pytest.raises(sc.OutOfStepError, match=r"\*IDN\? returned '5.000000E-4'"):
        memory_export.get_acquisition_info(scope)
    assert scope.closed and sc._scope is None


def test_info_tool_is_unchanged_while_in_step(monkeypatch):
    scope = FakeScope(responses={"*IDN?": DHO, ":ACQ:SRAT?": "1.25E+6", ":ACQ:MDEP?": "1.0000E+04",
                                 ":ACQ:TYPE?": "NORM", ":ACQ:AVER?": "2"})
    monkeypatch.setattr(memory_export, "get_scope_state",
                        lambda _: {"trigger": {"status": "TD"}, "channels": {"CHAN1": {"display": "1"}}})
    info = memory_export.get_acquisition_info(scope)
    assert info["instrument"] == DHO and info["enabled_channels"] == ["CHAN1"]


@pytest.mark.parametrize("leftover", ["NORM", DHO])
async def test_live_idn_never_caches_a_queued_reply(monkeypatch, leftover):
    scope = QueuedScope(responses={"*IDN?": DHO})
    lan(monkeypatch, scope)
    sc.get_scope()
    scope.replies.append(leftover)
    result = await server._dispatch_tool("idn", {})
    assert "out of step" in result[0].text
    assert scope.closed and sc._scope is sc._driver is sc._idn is None


def test_read_dependent_holdoff_is_checked_before_writing(monkeypatch):
    scope = QueuedScope(responses={":TRIGger:MODE?": "EDGE"})
    lan(monkeypatch, scope)
    sc.get_scope()
    scope.replies.append("NORM")
    with pytest.raises(sc.OutOfStepError):
        acquisition_settings.set_trigger_options(scope, holdoff_s=0.001)
    assert scope.closed and scope.written == ["*CLS"]
    assert scope.queries[-2:] == [":TRIGger:MODE?", "*IDN?"]


def timeout():
    raise pyvisa.errors.VisaIOError(pyvisa.constants.VI_ERROR_TMO)


async def test_read_only_marker_timeout_reconnects_and_retries(monkeypatch):
    first = QueuedScope(responses={":CURSor:MODE?": "MAN"})
    fresh = QueuedScope(responses={":CURSor:MODE?": "OFF"})
    lan(monkeypatch, first)
    sc.get_scope()
    first.responses["*IDN?"] = timeout
    lan(monkeypatch, fresh)
    monkeypatch.setattr(server, "_RETRY_BACKOFF", 0)
    assert await server._call(sc.get_cursor_mode) == "OFF"
    assert first.closed and not fresh.closed
    assert fresh.queries == ["*IDN?", ":TRIGger:STATus?", ":CURSor:MODE?", "*IDN?"]


@pytest.mark.parametrize("marker", [timeout, "0"])
async def test_mismatch_or_timeout_after_write_never_replays(monkeypatch, marker):
    scope = QueuedScope(responses={":SYSTem:ERRor?": "0"})
    lan(monkeypatch, scope)
    sc.get_scope()
    scope.responses["*IDN?"] = marker
    with pytest.raises(RuntimeError, match="outcome is unverified"):
        await server._call(sc.set_timebase, scale=0.01)
    assert scope.written == ["*CLS", ":TIM:SCAL 0.01"]
    assert scope.closed and sc._scope is None


def test_correctly_aligned_refusal_keeps_the_connection(monkeypatch):
    scope = QueuedScope(responses={":TRIGger:MODE?": "PULS"})
    lan(monkeypatch, scope)
    sc.get_scope()
    with pytest.raises(ValueError, match="edge trigger"):
        acquisition_settings.set_trigger_options(scope, coupling="DC")
    assert sc.get_scope() is scope and not scope.closed
    assert scope.queries[-2:] == [":TRIGger:MODE?", "*IDN?"]


def test_idn_on_another_resource_does_not_change_the_cached_session(monkeypatch):
    scope = QueuedScope()
    lan(monkeypatch, scope)
    sc.get_scope()
    assert sc.idn(FakeScope(responses={"*IDN?": DHO})) == DHO
    assert sc._idn == scope.DEFAULT_IDN and sc.get_scope() is scope


def test_incomplete_block_closes_without_a_text_probe(monkeypatch):
    scope = QueuedScope(read_buffer=b"bad header")
    lan(monkeypatch, scope)
    sc.get_scope()
    with pytest.raises(ValueError):
        sc.screenshot_png(scope)
    assert scope.closed and scope.queries == ["*IDN?", ":TRIGger:STATus?"]
