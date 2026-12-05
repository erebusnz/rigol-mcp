"""Device clear on a raw LAN socket must return, whatever the peer does.

These use real sockets and the real pyvisa-py backend: the fault is in how its clear()
reads a socket the peer has closed, which a fake resource would not show.
"""
import asyncio
import socket
import threading
import time

import pytest
import pyvisa

from rigol_mcp import scope as sc


@pytest.fixture
def peer():
    """A listening socket; yields (port, connections) where connections fills on accept."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    accepted = []
    ready = threading.Event()

    def accept():
        connection, _ = server.accept()
        accepted.append(connection)
        ready.set()

    threading.Thread(target=accept, daemon=True).start()
    yield server.getsockname()[1], accepted, ready
    for connection in accepted:
        connection.close()
    server.close()


def _open(port):
    manager = pyvisa.ResourceManager("@py")
    resource = manager.open_resource(f"TCPIP0::127.0.0.1::{port}::SOCKET")
    resource.timeout = 1000
    return resource


def _finishes(function, within_s):
    done = threading.Event()
    errors = []

    def run():
        try:
            function()
        except Exception as exc:
            errors.append(exc)
        finally:
            done.set()

    thread = threading.Thread(target=run, daemon=True)
    started = time.monotonic()
    thread.start()
    return done.wait(within_s), time.monotonic() - started, errors


def test_clear_returns_when_the_peer_has_closed(peer):
    port, accepted, ready = peer
    resource = _open(port)
    assert ready.wait(2)
    accepted[0].close()
    time.sleep(0.2)
    finished, took, errors = _finishes(lambda: sc._device_clear(resource), within_s=3)
    assert finished, "device clear did not return on a connection the peer closed"
    assert took < 1.0
    assert len(errors) == 1 and isinstance(errors[0], ConnectionError)


def test_clear_discards_stale_data(peer):
    port, accepted, ready = peer
    resource = _open(port)
    assert ready.wait(2)
    resource.visalib.sessions[resource.session]._pending_buffer.extend(b"buffered reply\n")
    accepted[0].sendall(b"stale reply\n")
    time.sleep(0.2)
    sc._device_clear(resource)
    accepted[0].sendall(b"fresh\n")
    assert resource.read(termination="\n") == "fresh"


def test_clear_gives_up_on_a_peer_that_never_stops_sending(peer, monkeypatch):
    port, accepted, ready = peer
    monkeypatch.setattr(sc, "_LAN_DRAIN_LIMIT_S", 0.3)
    resource = _open(port)
    assert ready.wait(2)
    stop = threading.Event()

    def flood():
        try:
            while not stop.is_set():
                accepted[0].sendall(b"x" * 1024)
        except OSError:
            pass

    threading.Thread(target=flood, daemon=True).start()
    try:
        finished, took, errors = _finishes(lambda: sc._device_clear(resource), within_s=3)
    finally:
        stop.set()
    assert finished and took < 1.5
    assert len(errors) == 1 and isinstance(errors[0], TimeoutError)


def test_other_resources_still_get_a_visa_clear():
    class Resource:
        cleared = 0

        def clear(self):
            self.cleared += 1

    resource = Resource()
    sc._device_clear(resource)
    assert resource.cleared == 1


async def test_call_reconnects_before_writing_to_a_closed_peer(monkeypatch):
    from rigol_mcp import server as srv

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(2)
    listener.settimeout(3)
    first_closed = threading.Event()
    first_writes = []
    peer_errors = []

    def serve():
        try:
            first, _ = listener.accept()
            with first:
                first.settimeout(3)
                first.shutdown(socket.SHUT_WR)
                first_closed.set()
                data = bytearray()
                while chunk := first.recv(4096):
                    data.extend(chunk)
                first_writes.append(bytes(data))

            second, _ = listener.accept()
            with second:
                second.settimeout(3)
                with second.makefile("rb") as commands:
                    for expected, reply in (
                        (b"*CLS\n", None),
                        (b"*IDN?\n", b"RIGOL,TEST,SERIAL,1.0\n"),
                        (b":TRIGger:STATus?\n", b"TD\n"),
                        (b"*IDN?\n", b"RIGOL,TEST,SERIAL,1.0\n"),
                        (b":TRIGger:STATus?\n", b"TD\n"),
                    ):
                        command = commands.readline()
                        if command != expected:
                            raise AssertionError(f"Expected {expected!r}, got {command!r}")
                        if reply is not None:
                            second.sendall(reply)
        except Exception as exc:
            peer_errors.append(exc)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    clear = sc._device_clear

    def coordinated_clear(resource):
        assert first_closed.wait(2)
        clear(resource)

    monkeypatch.setattr(sc, "_device_clear", coordinated_clear)
    monkeypatch.setattr(sc, "get_lan_resource_string", lambda: (
        f"TCPIP0::127.0.0.1::{listener.getsockname()[1]}::SOCKET"
    ))
    monkeypatch.setattr(sc, "_LAN_TIMEOUT_MS", 300)
    monkeypatch.setattr(srv, "_scope_lock", asyncio.Lock())
    monkeypatch.setattr(srv, "_MIN_INTERVAL", 0)
    monkeypatch.setattr(srv, "_RETRY_BACKOFF", 0)
    monkeypatch.setattr(srv, "_MAX_ATTEMPTS", 2)
    try:
        assert await srv._call(sc.idn) == "RIGOL,TEST,SERIAL,1.0"
    finally:
        sc.disconnect_scope()
        listener.close()
        thread.join(timeout=3)
    assert not thread.is_alive() and not peer_errors
    assert first_writes == [b""]
