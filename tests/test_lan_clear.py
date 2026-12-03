"""Device clear on a raw LAN socket must return, whatever the peer does.

These use real sockets and the real pyvisa-py backend: the fault is in how its clear()
reads a socket the peer has closed, which a fake resource would not show.
"""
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
    thread = threading.Thread(target=lambda: (function(), done.set()), daemon=True)
    started = time.monotonic()
    thread.start()
    return done.wait(within_s), time.monotonic() - started


def test_clear_returns_when_the_peer_has_closed(peer):
    port, accepted, ready = peer
    resource = _open(port)
    assert ready.wait(2)
    accepted[0].close()
    time.sleep(0.2)
    finished, took = _finishes(lambda: sc._device_clear(resource), within_s=3)
    assert finished, "device clear did not return on a connection the peer closed"
    assert took < 1.0


def test_clear_discards_stale_data(peer):
    port, accepted, ready = peer
    resource = _open(port)
    assert ready.wait(2)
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
        finished, took = _finishes(lambda: sc._device_clear(resource), within_s=3)
    finally:
        stop.set()
    assert finished and took < 1.5


def test_other_resources_still_get_a_visa_clear():
    class Resource:
        cleared = 0

        def clear(self):
            self.cleared += 1

    resource = Resource()
    sc._device_clear(resource)
    assert resource.cleared == 1
