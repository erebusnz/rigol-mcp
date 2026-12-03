"""A connection whose replies do not belong to its queries is refused.

Seen on a DHO804 (firmware 00.01.01): every query was answered with the reply to the
previous one, on each new connection, until the scope was power-cycled.
"""

import pyvisa
import pytest

from rigol_mcp import memory_export, scope as sc
from tests.conftest import FakeResourceManager, FakeScope

DHO = "RIGOL TECHNOLOGIES,DHO804,DHO8A000000000,00.01.01"


class LateScope(FakeScope):
    """Answers each query with the reply to the one before it."""

    def __init__(self, leftover, **kwargs):
        super().__init__(**kwargs)
        self.held = leftover

    def query(self, cmd):
        reply, self.held = self.held, super().query(cmd)
        return reply


def lan(monkeypatch, scope):
    monkeypatch.setenv("RIGOL_IP", "192.0.2.1")
    monkeypatch.setattr(sc.pyvisa, "ResourceManager", lambda *_: FakeResourceManager(scope=scope))


def test_a_connection_in_step_is_accepted(monkeypatch):
    scope = FakeScope(responses={"*IDN?": DHO})
    scope.timeout = None
    lan(monkeypatch, scope)
    assert sc.get_scope() is scope
    assert scope.timeout == sc._LAN_TIMEOUT_MS      # the short check timeout is not left behind


@pytest.mark.parametrize("leftover", ["1", "1.250000E+6", '0,"No error"', DHO, "TD"])
def test_a_connection_one_reply_late_is_refused(monkeypatch, leftover):
    scope = LateScope(leftover, responses={"*IDN?": DHO})
    lan(monkeypatch, scope)
    with pytest.raises(sc.OutOfStepError, match="out of step.*Power-cycle the scope"):
        sc.get_scope()
    assert scope.closed and sc._scope is None


def test_a_closed_session_that_rejects_attribute_writes_does_not_hide_the_error(monkeypatch):
    class Strict(LateScope):                      # as a real pyvisa resource behaves
        def __setattr__(self, name, value):
            if name == "timeout" and getattr(self, "closed", False):
                raise pyvisa.errors.InvalidSession()
            super().__setattr__(name, value)

    lan(monkeypatch, Strict("1", responses={"*IDN?": DHO}))
    with pytest.raises(sc.OutOfStepError):
        sc.get_scope()


def test_the_error_names_what_came_back(monkeypatch):
    lan(monkeypatch, LateScope("1.250000E+6", responses={"*IDN?": DHO}))
    with pytest.raises(sc.OutOfStepError, match=r"\*IDN\? returned '1.250000E\+6', :TRIGger:STATus\? returned 'RIGOL"):
        sc.get_scope()


def test_a_scope_that_does_not_answer_stays_a_timeout(monkeypatch):
    def silent():
        raise pyvisa.errors.VisaIOError(pyvisa.constants.VI_ERROR_TMO)

    scope = FakeScope(responses={"*IDN?": silent})
    lan(monkeypatch, scope)
    with pytest.raises(pyvisa.errors.VisaIOError):
        sc.get_scope()
    assert scope.timeout == sc._LAN_TIMEOUT_MS


def test_usb_connections_are_not_checked(monkeypatch):
    scope = FakeScope(responses={":TRIGger:STATus?": "not asked"}, resource_name="USB0::0x1AB1::0x04CE::DS1ZA::INSTR")
    monkeypatch.setenv("RIGOL_USB", "1")
    monkeypatch.setattr(sc, "_open_usb_scope", lambda: (FakeResourceManager(scope=scope), scope))
    assert sc.get_scope() is scope


def test_out_of_step_is_not_retried_as_a_transport_fault():
    import rigol_mcp.server as srv
    assert not issubclass(sc.OutOfStepError, srv._RETRYABLE)


def test_info_tool_notices_a_connection_that_went_out_of_step(monkeypatch):
    scope = FakeScope(responses={"*IDN?": DHO})
    sc._scope = scope
    assert sc._get_idn(scope) == DHO                      # the identity read while in step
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
