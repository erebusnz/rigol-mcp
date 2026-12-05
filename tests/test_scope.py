"""Unit tests for rigol_mcp.scope — transport selection, backend-aware block reads,
SCPI helpers and parsing. All VISA interaction is faked (see conftest)."""

import pytest

from rigol_mcp import scope as sc
from rigol_mcp import drivers
from tests.conftest import FakeScope, FakeResourceManager, make_block


# --------------------------------------------------------------------------- env / transport

def test_disconnect_releases_cached_resources_without_device_commands():
    scope = FakeScope()
    rm = FakeResourceManager(scope=scope)
    sc._scope, sc._rm, sc._driver = scope, rm, drivers.DS1000Z
    result = sc.disconnect_scope()
    assert result["disconnected"] and not result["connected"]
    assert scope.closed and rm.closed
    assert scope.cleared == 0 and scope.written == []
    assert sc._scope is sc._rm is sc._driver is None
    assert not sc.disconnect_scope()["disconnected"]


def test_disconnect_does_not_hide_close_failure():
    class CannotClose(FakeScope):
        def close(self):
            raise OSError("close failed")

    scope = CannotClose()
    sc._scope = scope
    with pytest.raises(OSError, match="close failed"):
        sc.disconnect_scope()
    assert sc._scope is scope  # retained for retry; never claim access was released
    assert not scope.cleared and not scope.written

@pytest.mark.parametrize("value,expected", [
    ("1", True), ("true", True), ("yes", True), ("on", True), ("anything", True),
    ("0", False), ("false", False), ("no", False), ("off", False), ("", False),
    ("  ", False), ("FALSE", False),
])
def test_usb_preferred(monkeypatch, value, expected):
    monkeypatch.setenv("RIGOL_USB", value)
    assert sc._usb_preferred() is expected
    assert sc.usb_in_use() is expected


def test_usb_preferred_unset():
    assert sc._usb_preferred() is False


def test_lan_resource_string(monkeypatch):
    monkeypatch.setenv("RIGOL_IP", "192.168.1.50")
    assert sc.get_lan_resource_string() == "TCPIP0::192.168.1.50::5555::SOCKET"


def test_lan_resource_string_missing_ip_raises():
    with pytest.raises(RuntimeError, match="RIGOL_IP"):
        sc.get_lan_resource_string()


# --------------------------------------------------------------------------- USB discovery

def _rm(*resources):
    return FakeResourceManager(resources=resources)


def test_find_usb_decimal_format():
    # pyvisa-py style: decimal VID/PID, trailing interface field
    rm = _rm("USB0::6833::1230::DS1ZA111::0::INSTR", "ASRL1::INSTR")
    assert sc.find_usb_resource_string(rm) == "USB0::6833::1230::DS1ZA111::0::INSTR"


def test_find_usb_hex_format():
    # NI-VISA style: 0x-prefixed VID/PID
    rm = _rm("USB0::0x1AB1::0x04CE::DS1ZA222::INSTR")
    assert sc.find_usb_resource_string(rm) == "USB0::0x1AB1::0x04CE::DS1ZA222::INSTR"


def test_find_usb_ignores_non_rigol():
    rm = _rm("USB0::0x0699::0x0368::TEK1::INSTR")  # Tektronix VID
    with pytest.raises(RuntimeError, match="no Rigol USB scope"):
        sc.find_usb_resource_string(rm)


def test_find_usb_none_present():
    rm = _rm("ASRL3::INSTR")
    with pytest.raises(RuntimeError, match="no Rigol USB scope"):
        sc.find_usb_resource_string(rm)


def test_find_usb_multiple_without_serial_raises():
    rm = _rm("USB0::0x1AB1::0x04CE::DS1ZA111::INSTR",
             "USB0::0x1AB1::0x04CE::DS1ZA222::INSTR")
    with pytest.raises(RuntimeError, match="Multiple Rigol USB scopes"):
        sc.find_usb_resource_string(rm)


def test_find_usb_serial_override_selects(monkeypatch):
    monkeypatch.setenv("RIGOL_USB_SERIAL", "DS1ZA222")
    rm = _rm("USB0::0x1AB1::0x04CE::DS1ZA111::INSTR",
             "USB0::0x1AB1::0x04CE::DS1ZA222::INSTR")
    assert sc.find_usb_resource_string(rm).endswith("DS1ZA222::INSTR")


def test_find_usb_serial_override_not_found(monkeypatch):
    monkeypatch.setenv("RIGOL_USB_SERIAL", "NOPE")
    rm = _rm("USB0::0x1AB1::0x04CE::DS1ZA111::INSTR")
    with pytest.raises(RuntimeError, match="RIGOL_USB_SERIAL='NOPE'"):
        sc.find_usb_resource_string(rm)


# --------------------------------------------------------------------------- backend selection

def _patch_rms(monkeypatch, mapping):
    """Patch pyvisa.ResourceManager(backend) -> mapping[backend]."""
    def factory(backend=None):
        if backend not in mapping:
            raise AssertionError(f"unexpected backend requested: {backend!r}")
        return mapping[backend]
    monkeypatch.setattr(sc.pyvisa, "ResourceManager", factory)


def test_open_usb_prefers_py_when_present(monkeypatch):
    winusb_scope = FakeScope(resource_name="USB0::6833::1230::DS1ZA1::0::INSTR")
    mapping = {
        "@py": FakeResourceManager(("USB0::6833::1230::DS1ZA1::0::INSTR",), scope=winusb_scope),
        "@ivi": FakeResourceManager(()),  # not consulted
    }
    _patch_rms(monkeypatch, mapping)
    rm, scope = sc._open_usb_scope()
    assert scope is winusb_scope
    assert sc.active_backend() == "@py"


def test_open_usb_falls_back_to_ivi(monkeypatch):
    ivi_scope = FakeScope(resource_name="USB0::0x1AB1::0x04CE::DS1ZA1::INSTR")
    mapping = {
        "@py": FakeResourceManager(()),  # WinUSB sees nothing
        "@ivi": FakeResourceManager(("USB0::0x1AB1::0x04CE::DS1ZA1::INSTR",), scope=ivi_scope),
    }
    _patch_rms(monkeypatch, mapping)
    rm, scope = sc._open_usb_scope()
    assert scope is ivi_scope
    assert sc.active_backend() == "@ivi"


class DirectResourceManager(FakeResourceManager):
    def list_resources(self):
        pytest.fail("Direct addressing must never enumerate VISA resources")


@pytest.mark.parametrize("resource", [
    "USB0::0x1AB1::0x04CE::DS1ZA1::INSTR",
    "USB0::6833::1230::DS1ZA1::0::INSTR",
    "USB::0x1AB1::0x04CE::DS1ZA1::INSTR",
])
def test_direct_usb_skips_discovery_on_open_and_reconnect(monkeypatch, resource):
    monkeypatch.setenv("RIGOL_USB", "1")
    monkeypatch.setenv("RIGOL_USB_RESOURCE", f" {resource} ")
    monkeypatch.setenv("RIGOL_USB_SERIAL", "ignored")
    opened = []

    def open_scope(name):
        scope = FakeScope(resource_name=name)
        opened.append(scope)
        return scope

    rm = DirectResourceManager(scope_factory=open_scope)
    _patch_rms(monkeypatch, {"@py": rm})
    first = sc.get_scope()
    assert sc.get_scope() is first
    assert first.cleared == 1 and first.written == ["*CLS"]
    info = sc.connection_info()
    assert info["RIGOL_USB_RESOURCE"] == resource
    assert info["RIGOL_USB_SERIAL"] == "(ignored with explicit resource)"
    sc.invalidate_scope()
    second = sc.get_scope()
    assert first.closed and second is not first
    assert [scope.resource_name for scope in opened] == [resource, resource]


def test_direct_usb_tries_other_backend_without_discovery(monkeypatch):
    resource = "USB0::0x1AB1::0x04CE::DS1ZA1::INSTR"
    monkeypatch.setenv("RIGOL_USB_RESOURCE", resource)
    attempts = []

    def unavailable(name):
        attempts.append(name)
        raise ValueError("No device found")

    winusb = DirectResourceManager(scope_factory=unavailable)
    ivi = DirectResourceManager()
    _patch_rms(monkeypatch, {"@py": winusb, "@ivi": ivi})
    rm, scope = sc._open_usb_scope()
    assert winusb.closed and rm is ivi
    assert scope.resource_name == resource and sc.active_backend() == "@ivi"
    assert sc._open_usb_scope()[0] is ivi  # working backend is tried first next time
    assert attempts == [resource]


def test_direct_usb_open_failure_never_falls_back_to_discovery(monkeypatch):
    resource = "USB0::0x1AB1::0x04CE::DS1ZA1::INSTR"
    monkeypatch.setenv("RIGOL_USB_RESOURCE", resource)
    attempts = []

    def unavailable(name):
        attempts.append(name)
        raise ValueError("No device found")

    mapping = {backend: DirectResourceManager(scope_factory=unavailable)
               for backend in ("@py", "@ivi")}
    _patch_rms(monkeypatch, mapping)
    with pytest.raises(RuntimeError) as exc:
        sc._open_usb_scope()
    assert attempts == [resource, resource]
    assert all(rm.closed for rm in mapping.values())
    assert sc.active_backend() is None
    assert all(f"{backend}: could not open {resource}" in str(exc.value) for backend in mapping)


@pytest.mark.parametrize("resource", [
    "USB0::0x0699::0x0368::TEK1::INSTR",
    "USB0::0x1AB1::0x04CE::DS1ZA1::RAW",
    "TCPIP0::192.168.1.50::5555::SOCKET",
    "not a VISA address",
    "USB0::invalid::0x04CE::DS1ZA1::INSTR",
    "USB0::0x1AB1::INSTR",
])
def test_direct_usb_rejects_invalid_address_before_visa_io(monkeypatch, resource):
    monkeypatch.setenv("RIGOL_USB", "1")
    monkeypatch.setenv("RIGOL_USB_RESOURCE", resource)

    def forbidden(*args, **kwargs):
        pytest.fail("Invalid direct addresses must fail before creating a VISA manager")

    monkeypatch.setattr(sc.pyvisa, "ResourceManager", forbidden)
    with pytest.raises(RuntimeError, match="RIGOL_USB_RESOURCE must be"):
        sc.get_scope()
    assert sc.connection_info()["RIGOL_USB_RESOURCE"] == resource


@pytest.mark.parametrize("resource", ["", "  "])
def test_blank_direct_usb_address_keeps_discovery(monkeypatch, resource):
    monkeypatch.setenv("RIGOL_USB_RESOURCE", resource)
    monkeypatch.setenv("RIGOL_USB_SERIAL", "DS1ZA2")
    resources = ("USB0::6833::1230::DS1ZA1::0::INSTR", "USB0::6833::1230::DS1ZA2::0::INSTR")
    _patch_rms(monkeypatch, {"@py": FakeResourceManager(resources)})
    assert sc._open_usb_scope()[1].resource_name == resources[1]


def test_open_usb_none_found_raises_with_guidance(monkeypatch):
    mapping = {"@py": FakeResourceManager(()), "@ivi": FakeResourceManager(())}
    _patch_rms(monkeypatch, mapping)
    with pytest.raises(RuntimeError) as exc:
        sc._open_usb_scope()
    msg = str(exc.value)
    assert "WinUSB" in msg and "USBTMC" in msg  # actionable driver guidance


def test_open_usb_backend_unavailable_is_skipped(monkeypatch):
    ivi_scope = FakeScope()
    def factory(backend=None):
        if backend == "@py":
            raise OSError("libusb not found")
        return FakeResourceManager(("USB0::0x1AB1::0x04CE::DS1ZA1::INSTR",), scope=ivi_scope)
    monkeypatch.setattr(sc.pyvisa, "ResourceManager", factory)
    rm, scope = sc._open_usb_scope()
    assert scope is ivi_scope
    assert sc.active_backend() == "@ivi"


# --------------------------------------------------------------------------- get_scope

def test_get_scope_lan_configures_session(monkeypatch):
    monkeypatch.setenv("RIGOL_IP", "10.0.0.9")
    fake = FakeScope()
    _patch_rms(monkeypatch, {"@py": FakeResourceManager(scope=fake)})
    s = sc.get_scope()
    assert s is fake
    assert s.timeout == sc._LAN_TIMEOUT_MS
    assert s.write_termination == "\n" and s.read_termination == "\n"
    assert s.chunk_size == 1024 * 1024
    assert s.cleared == 1            # initial flush attempted
    # cached on second call
    assert sc.get_scope() is fake


def test_direct_usb_address_does_not_change_lan_transport(monkeypatch):
    monkeypatch.setenv("RIGOL_USB_RESOURCE", "not a valid USB address")
    monkeypatch.setenv("RIGOL_IP", "10.0.0.9")
    _patch_rms(monkeypatch, {"@py": DirectResourceManager()})
    assert sc.get_scope().resource_name == "TCPIP0::10.0.0.9::5555::SOCKET"
    assert sc.connection_info()["transport"] == "LAN"


def test_get_scope_usb_uses_usb_timeout(monkeypatch):
    monkeypatch.setenv("RIGOL_USB", "1")
    ivi_scope = FakeScope(resource_name="USB0::0x1AB1::0x04CE::DS1ZA1::INSTR")
    mapping = {
        "@py": FakeResourceManager(()),
        "@ivi": FakeResourceManager(("USB0::0x1AB1::0x04CE::DS1ZA1::INSTR",), scope=ivi_scope),
    }
    _patch_rms(monkeypatch, mapping)
    s = sc.get_scope()
    assert s is ivi_scope
    assert s.timeout == sc._USB_TIMEOUT_MS
    assert sc.active_backend() == "@ivi"


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("value,skip_clear", [
    (None, False), ("", False), ("  ", False), ("0", False), (" FALSE ", False),
    ("no", False), ("off", False), ("1", True), (" true ", True), ("yes", True), ("on", True),
])
def test_usb_clear_setting_applies_on_open_cleanup_and_reconnect(monkeypatch, direct, value, skip_clear):
    resource = "USB0::0x1AB1::0x04CE::DS1ZA1::INSTR"
    monkeypatch.setenv("RIGOL_USB", "1")
    if value is not None:
        monkeypatch.setenv("RIGOL_USB_SKIP_CLEAR", value)
    if direct:
        monkeypatch.setenv("RIGOL_USB_RESOURCE", resource)
    rm_type = DirectResourceManager if direct else FakeResourceManager
    rm = rm_type(resources=(resource,), scope_factory=lambda name: FakeScope(resource_name=name))
    _patch_rms(monkeypatch, {"@py": rm})

    first = sc.get_scope()
    expected_clears = 0 if skip_clear else 1
    assert first.cleared == expected_clears
    assert first.written == ["*CLS"]
    assert sc.connection_info()["RIGOL_USB_SKIP_CLEAR"] is skip_clear
    sc._driver = drivers.DS1000Z
    sc.invalidate_scope()
    assert first.closed and first.cleared == 2 * expected_clears
    assert sc._scope is None and sc._driver is None

    second = sc.get_scope()
    assert second is not first and second.cleared == expected_clears
    assert second.written == ["*CLS"]


@pytest.mark.parametrize("usb", [None, "0"])
def test_usb_skip_clear_does_not_change_lan_cleanup(monkeypatch, usb):
    monkeypatch.setenv("RIGOL_IP", "10.0.0.9")
    monkeypatch.setenv("RIGOL_USB_SKIP_CLEAR", "1")
    if usb is not None:
        monkeypatch.setenv("RIGOL_USB", usb)
    _patch_rms(monkeypatch, {"@py": FakeResourceManager()})
    scope = sc.get_scope()
    assert scope.cleared == 1
    assert scope.written == ["*CLS"]
    sc.invalidate_scope()
    assert scope.cleared == 2 and scope.closed


def test_get_scope_clear_unsupported_is_tolerated(monkeypatch):
    import pyvisa
    monkeypatch.setenv("RIGOL_IP", "10.0.0.9")
    fake = FakeScope()
    def boom():
        raise pyvisa.errors.VisaIOError(-1073807257)  # VI_ERROR_NSUP_OPER
    fake.clear = boom
    _patch_rms(monkeypatch, {"@py": FakeResourceManager(scope=fake)})
    # must not raise despite clear() being unsupported
    assert sc.get_scope() is fake


def test_invalidate_scope_closes_and_resets(monkeypatch):
    monkeypatch.setenv("RIGOL_IP", "10.0.0.9")
    fake = FakeScope()
    _patch_rms(monkeypatch, {"@py": FakeResourceManager(scope=fake)})
    sc.get_scope()
    sc.invalidate_scope()
    assert fake.closed is True
    assert sc._scope is None


# --------------------------------------------------------------------------- connection_info

def test_connection_info_lan_unconfigured():
    """No env vars set: report LAN as the default with the unset markers visible."""
    info = sc.connection_info()
    assert info["transport"] == "LAN"
    assert "unset" in info["RIGOL_USB"]
    assert "(unset)" in info["RIGOL_IP"]
    assert "RIGOL_IP not set" in info["lan_target"]
    assert info["session"] == "not yet opened"


def test_connection_info_lan_configured(monkeypatch):
    monkeypatch.setenv("RIGOL_IP", "192.168.1.47")
    info = sc.connection_info()
    assert info["transport"] == "LAN"
    assert info["RIGOL_IP"] == "192.168.1.47"
    # The full resource string is exposed so users can spot a wrong IP at a glance.
    assert info["lan_target"] == "TCPIP0::192.168.1.47::5555::SOCKET"


def test_connection_info_usb_configured(monkeypatch):
    monkeypatch.setenv("RIGOL_USB", "1")
    monkeypatch.setenv("RIGOL_IP", "192.168.1.47")  # kept but not used
    info = sc.connection_info()
    assert info["transport"] == "USB"
    assert info["RIGOL_USB"] == "1"
    # RIGOL_IP is still reported even when unused — surprising values stay visible.
    assert info["RIGOL_IP"] == "192.168.1.47"
    assert "any Rigol" in info["RIGOL_USB_SERIAL"]
    assert "lan_target" not in info  # USB mode hides LAN target


def test_connection_info_reflects_open_session(monkeypatch):
    """Once a session is open, the resource string is exposed for debugging."""
    monkeypatch.setenv("RIGOL_IP", "10.0.0.9")
    fake = FakeScope(resource_name="TCPIP0::10.0.0.9::5555::SOCKET")
    _patch_rms(monkeypatch, {"@py": FakeResourceManager(scope=fake)})
    sc.get_scope()  # populates the cached session
    info = sc.connection_info()
    assert info["session"] == "cached/open"
    assert info["resource"] == "TCPIP0::10.0.0.9::5555::SOCKET"


def test_connection_info_never_raises_on_any_env(monkeypatch):
    """connection_info is the diagnostic of last resort — it must survive any env state."""
    for var in ("RIGOL_USB", "RIGOL_IP", "RIGOL_USB_SERIAL"):
        monkeypatch.delenv(var, raising=False)
    sc.connection_info()  # no env vars at all
    monkeypatch.setenv("RIGOL_USB", "weird-value")
    monkeypatch.setenv("RIGOL_IP", "   ")
    sc.connection_info()  # garbled values too — still must not raise


def test_set_driver_from_idn_populates_cache():
    """The idn handler uses this to surface the selected driver without a second *IDN?."""
    drv = sc.set_driver_from_idn("RIGOL TECHNOLOGIES,DS1054Z,SN,1.0")
    assert drv is not None and drv.name == "DS1000Z"
    assert sc._driver is drv  # cached for subsequent dialect calls


def test_set_driver_from_idn_returns_none_for_unknown():
    """Unknown IDN: driver cache stays empty so a later dialect tool raises the real error."""
    assert sc.set_driver_from_idn("RIGOL TECHNOLOGIES,XYZ9000,SN,1.0") is None
    assert sc._driver is None


def test_connection_info_shows_driver_when_session_open(monkeypatch):
    """After idn, connection_info exposes the driver name to the user."""
    monkeypatch.setenv("RIGOL_IP", "10.0.0.9")
    fake = FakeScope(resource_name="TCPIP0::10.0.0.9::5555::SOCKET")
    _patch_rms(monkeypatch, {"@py": FakeResourceManager(scope=fake)})
    sc.get_scope()
    sc.idn(fake)
    info = sc.connection_info()
    assert info["driver"] == "DS1000Z"


# --------------------------------------------------------------------------- block-read framing

def test_parse_definite_block_header():
    assert sc._parse_definite_block_header(b"#9000016199ABC") == (11, 16199)
    assert sc._parse_definite_block_header(b"#800001024XY") == (10, 1024)


def test_parse_definite_block_header_bad():
    with pytest.raises(ValueError, match="TMC block header"):
        sc._parse_definite_block_header(b"NOTBLOCK")


def test_read_block_via_bytecount():
    payload = b"1.0,2.0,3.0"
    s = FakeScope(read_buffer=make_block(payload))
    assert sc._read_block_via_bytecount(s) == payload


@pytest.mark.parametrize("packet_size", [64, 512])
@pytest.mark.parametrize("extra_digit", [False, True], ids=["aligned", "one-byte-over"])
def test_get_waveform_handles_usb_packet_boundaries(monkeypatch, packet_size, extra_digit):
    class PacketScope(FakeScope):
        def read_bytes(self, count):
            if (12 + count) % packet_size == 0:
                raise TimeoutError("No short packet at the end of the USBTMC read")
            return super().read_bytes(count)

    monkeypatch.setenv("RIGOL_USB", "1")
    monkeypatch.setattr(sc, "_usb_backend_hint", "@py")
    samples = [1] * ((packet_size - 12) // 2)
    if extra_digit:
        samples[-1] = 10
    csv = ",".join(map(str, samples)).encode("ascii")
    scope = PacketScope(responses={
        ":CHAN1:DISP?": "1", ":WAV:PRE?": f"2,0,{len(samples)},1,1e-6,0,0,1,0,0",
        ":CHAN1:SCAL?": "1", ":CHAN1:OFFS?": "0",
    }, read_buffer=make_block(csv) + make_block(b"next"))

    assert sc.get_waveform(scope, "CHAN1")["voltages_v"] == samples
    assert sc._read_definite_block(scope) == b"next"
    assert scope.written.count(":WAV:DATA?") == 1


def test_read_block_via_message_returns_payload_and_restores_termination():
    payload = bytes(range(256))  # contains 0x0A, would break termchar-based reads
    seen = {}

    class TermRecordingScope(FakeScope):
        def read_raw(self, size=None):
            seen["term_during_read"] = self.read_termination
            return super().read_raw(size)

    s = TermRecordingScope(read_buffer=make_block(payload))
    s.read_termination = "\n"
    assert sc._read_block_via_message(s) == payload
    assert seen["term_during_read"] is None      # disabled during the raw read
    assert s.read_termination == "\n"            # restored afterwards


def test_read_definite_block_dispatches_on_backend(monkeypatch):
    payload = b"\x89PNG\n\x0a binary"
    # @ivi -> message/read_raw path
    monkeypatch.setattr(sc, "_usb_backend_hint", "@ivi")
    s_ivi = FakeScope(read_buffer=make_block(payload))
    assert sc._read_definite_block(s_ivi) == payload
    # @py -> byte-count path
    monkeypatch.setattr(sc, "_usb_backend_hint", "@py")
    s_py = FakeScope(read_buffer=make_block(payload))
    assert sc._read_definite_block(s_py) == payload


# --------------------------------------------------------------------------- screenshot / waveform

def test_screenshot_png_bytecount(monkeypatch):
    png = b"\x89PNG\r\n\x1a\n" + bytes(range(64))
    monkeypatch.setattr(sc, "_usb_backend_hint", "@py")
    s = FakeScope(read_buffer=make_block(png))
    assert sc.screenshot_png(s) == png
    assert s.written == [":DISPlay:DATA? ON,OFF,PNG"]


def test_screenshot_png_message(monkeypatch):
    png = b"\x89PNG\r\n\x1a\n" + bytes(range(64))
    monkeypatch.setattr(sc, "_usb_backend_hint", "@ivi")
    s = FakeScope(read_buffer=make_block(png))
    assert sc.screenshot_png(s) == png


def test_get_waveform_parses_ds1000z_response_and_stats():
    # PRE fields: [fmt,type,points,count,x_inc,x_origin,x_ref,...]
    pre = "0,0,5,1,1.000000e-06,-2.000000e-06,0,1,0,0"
    # DS1000Z wraps the ASCII CSV in an IEEE 488.2 block; read via _read_definite_block
    # which consumes the read_buffer (matching the byte-count reader's behaviour on @py).
    s = FakeScope(
        responses={":WAV:PRE?": pre, ":CHAN1:DISP?": "1",
                   ":CHAN1:SCAL?": "1.000000e+00", ":CHAN1:OFFS?": "0"},
        read_buffer=make_block(b"-1.0,0.0,2.5,1.0,-0.5"),
    )
    out = sc.get_waveform(s, "chan1")
    assert out["channel"] == "CHAN1"
    assert out["points"] == 5
    assert out["vmin_v"] == -1.0
    assert out["vmax_v"] == 2.5
    assert out["voltages_v"] == [-1.0, 0.0, 2.5, 1.0, -0.5]
    assert out["time_increment_s"] == 1e-6
    # times derived from x_origin + (i - x_ref) * x_inc
    assert out["time_start_s"] == pytest.approx(-2e-6)
    # vertical scale/offset captured for the analyser's noise-floor check
    assert out["y_scale_v_per_div"] == 1.0
    assert out["y_offset_v"] == 0.0


def test_get_waveform_tolerates_missing_vertical_scale():
    # If the scope doesn't answer :SCAL?/:OFFS?, the fields degrade to None (no crash).
    pre = "0,0,5,1,1.000000e-06,-2.000000e-06,0,1,0,0"
    s = FakeScope(
        responses={":WAV:PRE?": pre, ":CHAN1:DISP?": "1"},
        read_buffer=make_block(b"-1.0,0.0,2.5,1.0,-0.5"),
    )
    out = sc.get_waveform(s, "chan1")
    assert out["y_scale_v_per_div"] is None
    assert out["y_offset_v"] is None


# ------------------------------------------------------- delayed instrument readbacks

@pytest.fixture
def readback_clock(monkeypatch):
    class Clock:
        now = 0.0

        def monotonic(self):
            return self.now

        def sleep(self, delay):
            self.now += delay

    clock = Clock()
    monkeypatch.setattr(sc, "time", clock)
    return clock


@pytest.mark.parametrize("operation, command, stale, settled", [
    (sc.run, ":RUN", "STOP", "WAIT"),
    (sc.stop, ":STOP", "TD", "STOP"),
    (sc.single, ":SINGle", "STOP", "WAIT"),  # no trigger arrives
    (sc.single, ":SINGle", "TD", "STOP"),    # capture finishes during settling
])
def test_acquisition_status_waits_for_firmware(readback_clock, operation, command, stale, settled):
    scope = FakeScope(responses={
        ":SYSTem:ERRor?": "0",
        ":TRIGger:STATus?": lambda: stale if readback_clock.now < 0.2 else settled,
    })
    assert operation(scope) == settled
    assert 0.2 <= readback_clock.now <= 1.0
    assert scope.written == [command]


def test_stop_state_timeout_does_not_report_success_or_reissue_command(readback_clock):
    scope = FakeScope(responses={":SYSTem:ERRor?": "0", ":TRIGger:STATus?": "RUN"})
    with pytest.raises(RuntimeError, match="last trigger status: RUN"):
        sc.stop(scope)
    assert readback_clock.now == pytest.approx(1.0)
    assert scope.written == [":STOP"]


@pytest.mark.parametrize("condition", ["settles", "unavailable", "coincident"])
def test_cursor_readback_settling_is_bounded(readback_clock, condition):
    def ready():
        return condition == "coincident" or (condition == "settles" and readback_clock.now >= 0.25)

    prefix = ":CURSor:TRACk"
    scope = FakeScope(responses={
        ":CURSor:MODE?": "TRACK", ":TIM:SCAL?": "0.001", ":TIM:OFFS?": "0",
        f"{prefix}:AX?": "300", f"{prefix}:BX?": "300" if condition == "coincident" else "350",
        f"{prefix}:AXValue?": "0", f"{prefix}:BXValue?": "0" if condition == "coincident" else "0.001",
        f"{prefix}:XDELta?": "0" if condition == "coincident" else "0.001",
        f"{prefix}:IXDELta?": "9.9E37" if condition == "coincident" else "1000",
        f"{prefix}:AYValue?": lambda: "1.56" if ready() else "9.9E37",
        f"{prefix}:BYValue?": "1.60",
        f"{prefix}:YDELta?": lambda: "0.04" if ready() else "9.9E37",
    })
    result = sc.get_cursor_values(scope)
    if condition == "unavailable":
        assert readback_clock.now == pytest.approx(1.0)
        assert "unavailable" in result["AY_value"] and "unavailable" in result["delta_y"]
        assert "warning" in result
    else:
        assert result["AY_value"] == "1.56" and result["delta_y"] == "0.04"
        assert "warning" not in result
        if condition == "coincident":
            assert readback_clock.now == 0
            assert result["inv_delta_x"] == "undefined (delta_x is zero)"
        else:
            assert 0.25 <= readback_clock.now <= 1.0
    assert result["BY_value"] == "1.60"
    assert not scope.written  # reading never changes acquisition or cursor settings


# --------------------------------------------------------------------------- cursor math

def test_time_to_screen_x_roundtrip():
    s = FakeScope(responses={":TIM:SCAL?": "1.000000e-03", ":TIM:OFFS?": "0"})
    # center of screen maps to offset (=0) time
    assert sc.time_to_screen_x(s, 0.0) == sc._SCREEN_CENTER
    # round-trip a representative time
    t = 0.002
    x = sc.time_to_screen_x(s, t)
    assert sc.screen_x_to_time(s, x) == pytest.approx(t, abs=1e-4)


def test_time_to_screen_x_clamps_to_range():
    s = FakeScope(responses={":TIM:SCAL?": "1.000000e-03", ":TIM:OFFS?": "0"})
    assert sc.time_to_screen_x(s, +10.0) == 594   # far right clamps
    assert sc.time_to_screen_x(s, -10.0) == 5     # far left clamps


# --------------------------------------------------------------------------- check_scpi_error

@pytest.mark.parametrize("resp,expected", [
    ("0", None),
    ('0,"No error"', None),
    ('-113,"Undefined header"', '-113,"Undefined header"'),
])
def test_check_scpi_error(resp, expected):
    s = FakeScope(responses={":SYSTem:ERRor?": resp})
    assert sc.check_scpi_error(s) == expected


# --------------------------------------------------------------------------- measure validation

def test_measure_valid():
    s = FakeScope(responses={":MEASure:ITEM?": "1.234000e+00", ":CHAN1:DISP?": "1"})
    assert sc.measure(s, "chan1", "vpp") == "1.234000e+00"
    assert ":MEASure:ITEM VPP,CHAN1" in s.written


def test_measure_rejects_two_source_item():
    s = FakeScope()
    with pytest.raises(ValueError, match="two sources"):
        sc.measure(s, "CHAN1", "RDELAY")


def test_measure_rejects_unknown_item():
    s = FakeScope()
    with pytest.raises(ValueError, match="Unknown item"):
        sc.measure(s, "CHAN1", "BOGUS")


def test_measure_between_rejects_single_source_item():
    s = FakeScope()
    with pytest.raises(ValueError, match="not a valid two-source item"):
        sc.measure_between(s, "CHAN1", "CHAN2", "VPP")


# ----------------------------------------------- disabled-channel auto-enable & 9.9E37 sentinel

def test_measure_auto_enables_disabled_channel(monkeypatch):
    monkeypatch.setattr(sc.time, "sleep", lambda _: None)
    s = FakeScope(responses={":CHAN2:DISP?": "0", ":SYSTem:ERRor?": "0",
                             ":MEASure:ITEM?": "1.000000e+00"})
    out = sc.measure(s, "CHAN2", "VAVG")
    assert ":CHAN2:DISP ON" in s.written
    assert out.startswith("1.000000e+00")
    assert "CHAN2 display was OFF" in out
    assert "auto-enabled" in out


def test_measure_enabled_channel_not_toggled():
    s = FakeScope(responses={":CHAN1:DISP?": "1", ":MEASure:ITEM?": "1.234000e+00"})
    out = sc.measure(s, "CHAN1", "VPP")
    assert out == "1.234000e+00"
    assert not any("DISP ON" in c for c in s.written)


def test_measure_annotates_invalid_sentinel():
    s = FakeScope(responses={":CHAN1:DISP?": "1", ":MEASure:ITEM?": "9.900000e+37"})
    out = sc.measure(s, "CHAN1", "FREQUENCY")
    assert out.startswith("9.900000e+37")
    assert "invalid/overflow sentinel" in out
    assert "auto-enabled" not in out


def test_measure_auto_enable_scpi_error_raises(monkeypatch):
    monkeypatch.setattr(sc.time, "sleep", lambda _: None)
    s = FakeScope(responses={":CHAN2:DISP?": "0",
                             ":SYSTem:ERRor?": '-113,"Undefined header"'})
    with pytest.raises(RuntimeError, match="enabling CHAN2 display"):
        sc.measure(s, "CHAN2", "VAVG")


def test_measure_between_enables_only_disabled_source(monkeypatch):
    monkeypatch.setattr(sc.time, "sleep", lambda _: None)
    s = FakeScope(responses={":CHAN1:DISP?": "1", ":CHAN2:DISP?": "0",
                             ":SYSTem:ERRor?": "0", ":MEASure:ITEM?": "1.0e-06"})
    out = sc.measure_between(s, "CHAN1", "CHAN2", "RDELAY")
    assert ":CHAN2:DISP ON" in s.written
    assert ":CHAN1:DISP ON" not in s.written
    assert "CHAN2 display was OFF" in out
    assert "CHAN1 display" not in out


def test_get_waveform_auto_enables_before_source_select(monkeypatch):
    monkeypatch.setattr(sc.time, "sleep", lambda _: None)
    pre = "0,0,3,1,1.000000e-06,0,0,1,0,0"
    s = FakeScope(
        responses={":CHAN1:DISP?": "0", ":SYSTem:ERRor?": "0", ":WAV:PRE?": pre,
                   ":CHAN1:SCAL?": "1.0", ":CHAN1:OFFS?": "0"},
        read_buffer=make_block(b"0.1,0.2,0.3"),
    )
    out = sc.get_waveform(s, "CHAN1")
    assert s.written.index(":CHAN1:DISP ON") < s.written.index(":WAV:SOUR CHAN1")
    assert any("auto-enabled" in w for w in out["warnings"])


def test_get_waveform_enabled_channel_no_warnings():
    pre = "0,0,3,1,1.000000e-06,0,0,1,0,0"
    s = FakeScope(
        responses={":CHAN1:DISP?": "1", ":WAV:PRE?": pre,
                   ":CHAN1:SCAL?": "1.0", ":CHAN1:OFFS?": "0"},
        read_buffer=make_block(b"0.1,0.2,0.3"),
    )
    out = sc.get_waveform(s, "CHAN1")
    assert out["warnings"] == []


def test_get_waveform_flags_sentinel_samples():
    pre = "0,0,3,1,1.000000e-06,0,0,1,0,0"
    s = FakeScope(
        responses={":CHAN1:DISP?": "1", ":WAV:PRE?": pre,
                   ":CHAN1:SCAL?": "1.0", ":CHAN1:OFFS?": "0"},
        read_buffer=make_block(b"9.9e37,0.2,0.3"),
    )
    out = sc.get_waveform(s, "CHAN1")
    assert any("invalid-sentinel" in w for w in out["warnings"])


def test_get_waveform_empty_payload_raises_clear_error(monkeypatch):
    # A channel with no acquired data (e.g. just auto-enabled on a stopped scope) returns
    # an empty ASCII payload — that must surface as a clear error, not float('').
    monkeypatch.setattr(sc.time, "sleep", lambda _: None)
    monkeypatch.setattr(sc, "_WAVEFORM_DATA_RETRY_S", 0.0)  # skip the live polling window
    pre = "0,0,0,1,1.000000e-06,0,0,1,0,0"
    s = FakeScope(
        responses={":CHAN2:DISP?": "0", ":SYSTem:ERRor?": "0", ":WAV:PRE?": pre},
        read_buffer=make_block(b""),
    )
    with pytest.raises(RuntimeError, match="no waveform data") as exc:
        sc.get_waveform(s, "CHAN2")
    assert "auto-enabled" in str(exc.value)  # the auto-enable context is carried along


def test_get_waveform_refreshes_zero_increment_preamble():
    # Right after a channel is enabled the scope reports 0 s/point in :WAV:PRE? until the
    # first sweep completes — get_waveform must re-read the preamble once data exists.
    pres = iter(["0,0,3,1,0,0,0,1,0,0", "0,0,3,1,1.000000e-06,0,0,1,0,0"])
    s = FakeScope(
        responses={":CHAN1:DISP?": "1", ":WAV:PRE?": lambda: next(pres),
                   ":CHAN1:SCAL?": "1.0", ":CHAN1:OFFS?": "0"},
        read_buffer=make_block(b"0.1,0.2,0.3"),
    )
    out = sc.get_waveform(s, "CHAN1")
    assert out["time_increment_s"] == 1e-6
    assert out["time_end_s"] == pytest.approx(2e-6)


def test_annotate_measurement_value_passthrough():
    assert sc.annotate_measurement_value("1.5e+03") == "1.5e+03"
    assert sc.annotate_measurement_value("not-a-number") == "not-a-number"
    assert "sentinel" in sc.annotate_measurement_value("-9.9e37")


# --------------------------------------------------------------------------- autoscale timeout guard

def test_autoscale_raises_timeout_during_call_and_restores():
    seen = {}

    class TimeoutRecordingScope(FakeScope):
        def query(self, cmd):
            if cmd.startswith(":AUToscale"):
                seen["timeout_during"] = self.timeout
            return super().query(cmd)

    s = TimeoutRecordingScope(responses={
        ":AUToscale;*OPC?": "1",
        ":SYSTem:ERRor?": "0",
    })
    s.timeout = sc._USB_TIMEOUT_MS  # the short USB default
    sc.autoscale(s)
    assert seen["timeout_during"] == sc._SLOW_OP_TIMEOUT_MS   # bumped for the slow op
    assert s.timeout == sc._USB_TIMEOUT_MS                    # restored afterwards


# --------------------------------------------------------------------------- dialect drivers

_DHO_IDN = "RIGOL TECHNOLOGIES,DHO924S,DHO9A000000000,00.01.05"


def test_get_driver_detects_dho_and_caches():
    s = FakeScope(responses={"*IDN?": _DHO_IDN})
    assert sc.get_driver(s).name == "DHO"
    # Result is cached: changing the reported identity does not change the answer until
    # invalidate_scope() resets it.
    s.responses["*IDN?"] = FakeScope.DEFAULT_IDN
    assert sc.get_driver(s).name == "DHO"


def test_get_driver_defaults_to_ds1000z():
    s = FakeScope()  # DEFAULT_IDN is a DS1054Z
    assert sc.get_driver(s).name == "DS1000Z"


def test_driver_for_recognises_families_and_rejects_unknown():
    assert drivers.driver_for("RIGOL TECHNOLOGIES,DHO924S,SN,1.0").name == "DHO"
    assert drivers.driver_for("RIGOL TECHNOLOGIES,DS1054Z,SN,1.0").name == "DS1000Z"
    assert drivers.driver_for("RIGOL TECHNOLOGIES,MSO1104Z,SN,1.0").name == "DS1000Z"
    # An identity no driver claims is an error, not a silent guess.
    with pytest.raises(RuntimeError, match="Unsupported instrument"):
        drivers.driver_for("RIGOL TECHNOLOGIES,XYZ9000,SN,1.0")


def test_autoscale_dho_uses_autoset():
    s = FakeScope(responses={"*IDN?": _DHO_IDN, "*OPC?": "1", ":SYSTem:ERRor?": "0"})
    s.timeout = sc._USB_TIMEOUT_MS
    sc.autoscale(s)
    assert ":AUToset" in s.written
    assert not any(c.startswith(":AUToscale") for c in s.written)


def test_screenshot_png_dho_uses_single_param(monkeypatch):
    monkeypatch.setattr(sc, "_usb_backend_hint", "@py")
    png = b"\x89PNG\r\n\x1a\n" + bytes(range(16))
    s = FakeScope(responses={"*IDN?": _DHO_IDN}, read_buffer=make_block(png))
    assert sc.screenshot_png(s) == png
    assert ":DISPlay:DATA? PNG" in s.written
    assert ":DISPlay:DATA? ON,OFF,PNG" not in s.written


def test_screenshot_png_ds1000z_uses_three_param(monkeypatch):
    monkeypatch.setattr(sc, "_usb_backend_hint", "@py")
    png = b"\x89PNG\r\n\x1a\n" + bytes(range(16))
    s = FakeScope(read_buffer=make_block(png))  # DS1000Z default identity
    assert sc.screenshot_png(s) == png
    assert ":DISPlay:DATA? ON,OFF,PNG" in s.written


def test_get_waveform_dho_sets_point_range():
    pre = "0,0,2,1,1.000000e-06,0,0,1,0,0"
    s = FakeScope(responses={
        "*IDN?":         _DHO_IDN,
        ":WAV:PRE?":     pre,
        ":WAV:DATA?":    "0.1,0.2",  # DHO sends bare CSV — no block header
        ":CHAN1:DISP?":  "1",
        ":CHAN1:SCAL?":  "0.5",
        ":CHAN1:OFFS?":  "0",
    })
    sc.get_waveform(s, "CHAN1")
    assert ":WAV:STAR 1" in s.written
    assert ":WAV:STOP 1000" in s.written


def test_get_waveform_ds1000z_omits_point_range():
    pre = "0,0,2,1,1.000000e-06,0,0,1,0,0"
    s = FakeScope(
        responses={":WAV:PRE?": pre, ":CHAN1:DISP?": "1",
                   ":CHAN1:SCAL?": "0.5", ":CHAN1:OFFS?": "0"},
        read_buffer=make_block(b"0.1,0.2"),
    )
    sc.get_waveform(s, "CHAN1")
    assert not any(c.startswith(":WAV:STAR") for c in s.written)


def test_get_waveform_ds1000z_uses_block_reader():
    """Regression: DS1000Z must use the backend-aware byte-count reader, not a terminator
    read. Verifies the driver dispatches to ``_read_definite_block``: the test relies on
    the fake's ``read_buffer`` path (used by read_bytes / read_raw) rather than the
    ``:WAV:DATA?`` responses dict (used by scope.query)."""
    pre = "0,0,3,1,1.000000e-06,0,0,1,0,0"
    s = FakeScope(
        responses={":WAV:PRE?": pre, ":CHAN1:DISP?": "1",
                   ":CHAN1:SCAL?": "1.0", ":CHAN1:OFFS?": "0"},
        read_buffer=make_block(b"1.5,-2.5,3.0"),
    )
    out = sc.get_waveform(s, "CHAN1")
    assert out["voltages_v"] == [1.5, -2.5, 3.0]
    # The driver dispatches via :WAV:DATA?; the response comes back through the byte-count
    # block reader. Confirm the SCPI write was issued.
    assert ":WAV:DATA?" in s.written


def test_get_waveform_accepts_dho_bare_csv():
    """Regression: DHO returns ASCII waveforms as bare CSV with no block header. The reader
    must not insist on a '#' framing — historically it did, which on DHO consumed 2 bytes,
    raised on the missing header, and left the remaining CSV in the socket buffer for the
    next command to misread (the cause of the spurious -200 errors)."""
    pre = "0,0,3,1,1.000000e-06,0,0,1,0,0"
    s = FakeScope(responses={
        "*IDN?":         _DHO_IDN,
        ":WAV:PRE?":     pre,
        ":WAV:DATA?":    "1.5,-2.5,3.0",  # bare CSV — no block header
        ":CHAN1:DISP?":  "1",
        ":CHAN1:SCAL?":  "1.0",
        ":CHAN1:OFFS?":  "0",
    })
    out = sc.get_waveform(s, "CHAN1")
    assert out["voltages_v"] == [1.5, -2.5, 3.0]


def test_measure_dho_uses_statistic_item():
    s = FakeScope(responses={"*IDN?": _DHO_IDN, ":MEASure:ITEM?": "1.234000e+00",
                             ":CHAN1:DISP?": "1"})
    assert sc.measure(s, "CHAN1", "vpp") == "1.234000e+00"
    assert ":MEASure:STATistic:ITEM VPP,CHAN1" in s.written
    assert ":MEASure:ITEM VPP,CHAN1" not in s.written


def test_measure_between_dho_maps_ds1000z_names():
    s = FakeScope(responses={"*IDN?": _DHO_IDN, ":MEASure:ITEM?": "1.0e-06",
                             ":CHAN1:DISP?": "1", ":CHAN2:DISP?": "1"})
    sc.measure_between(s, "CHAN1", "CHAN2", "RDELAY")
    # DS1000Z RDELAY auto-maps to the DHO rise-to-rise item via STATistic registration.
    assert ":MEASure:STATistic:ITEM RRDELAY,CHAN1,CHAN2" in s.written


def test_measure_between_dho_accepts_native_matrix_item():
    s = FakeScope(responses={"*IDN?": _DHO_IDN, ":MEASure:ITEM?": "1.0e-06",
                             ":CHAN1:DISP?": "1", ":CHAN2:DISP?": "1"})
    sc.measure_between(s, "CHAN1", "CHAN2", "RFDELAY")
    assert ":MEASure:STATistic:ITEM RFDELAY,CHAN1,CHAN2" in s.written


def test_measure_between_dho_rejects_unknown_item():
    s = FakeScope(responses={"*IDN?": _DHO_IDN})
    with pytest.raises(ValueError, match="not a valid two-source item for DHO"):
        sc.measure_between(s, "CHAN1", "CHAN2", "BOGUS")


def test_set_cursor_positions_dho_uses_seconds():
    s = FakeScope(responses={"*IDN?": _DHO_IDN, ":SYSTem:ERRor?": "0"})
    sc.set_cursor_positions(s, mode="MANUAL", ax=0.001, bx=0.002)
    assert ":CURSor:MANual:CAX 0.001" in s.written
    assert ":CURSor:MANual:CBX 0.002" in s.written


def test_set_cursor_positions_ds1000z_uses_pixels():
    s = FakeScope(responses={":TIM:SCAL?": "1.000000e-03", ":TIM:OFFS?": "0",
                             ":SYSTem:ERRor?": "0"})
    sc.set_cursor_positions(s, mode="MANUAL", ax=0.0)  # screen-centre time
    assert f":CURSor:MANual:AX {sc._SCREEN_CENTER}" in s.written


def test_set_channel_writes_probe_before_scale_and_formats_g():
    s = FakeScope(responses={":SYSTem:ERRor?": "0"})
    sc.set_channel(s, "CHAN1", scale=0.5, probe=10.0)
    # PROBe must precede SCALe (probe attenuation rescales V/div), and 10.0 -> "10".
    assert ":CHAN1:PROB 10" in s.written
    assert ":CHAN1:PROB 10.0" not in s.written
    assert s.written.index(":CHAN1:PROB 10") < s.written.index(":CHAN1:SCAL 0.5")


def test_check_scpi_error_drains_queue_returns_first():
    class DrainScope(FakeScope):
        def __init__(self, errors):
            super().__init__()
            self._errs = list(errors)

        def query(self, cmd):
            if cmd.strip() == ":SYSTem:ERRor?":
                return self._errs.pop(0) if self._errs else "0"
            return super().query(cmd)

    s = DrainScope(['-113,"Undefined header"', '-222,"Data out of range"', "0"])
    assert sc.check_scpi_error(s) == '-113,"Undefined header"'
    assert s._errs == []  # queue fully drained, not left for the next tool call
