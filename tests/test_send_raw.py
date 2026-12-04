import pytest

from rigol_mcp.scope import send_raw
from tests.conftest import FakeScope


@pytest.mark.parametrize("command, reply", [
    (":MEASure:ITEM? VPP,CHAN1", "3.06"),
    (":MEAS:ITEM? VPP,CHAN1;:TIM:SCAL?", "3.06;0.001"),
    (":MEAS:ITEM? VPP,CHAN1;:RUN", "3.06"),
    (":RUN;*OPC?", "1"),
])
def test_query_response_is_consumed_before_the_next_read(command, reply):
    scope = FakeScope(responses={command: reply, ":TIM:OFFS?": "0.25"})
    assert send_raw(scope, command) == reply
    assert send_raw(scope, ":TIM:OFFS?") == "0.25"
    assert scope.written == []


@pytest.mark.parametrize("command", [
    ':CHAN1:LABel "one;is ""this?""";:RUN',
    ":CHAN1:LABel 'one;*IDN?'",
    ":DATA #16;*IDN?",
])
def test_query_characters_in_arguments_are_data(command):
    scope = FakeScope(responses={":SYSTem:ERRor?": "0"})
    assert send_raw(scope, command) == ""
    assert scope.written == [command]


def test_separate_program_messages_are_rejected_before_writing():
    scope = FakeScope()
    with pytest.raises(ValueError, match="one SCPI program message"):
        send_raw(scope, ":RUN\n*IDN?")
    assert scope.written == []
