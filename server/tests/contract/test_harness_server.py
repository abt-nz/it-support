# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The harness server takes a socket that is already bound, so no other process can take its port before uvicorn serves it."""
import socket
import time

import httpx
import pytest

from contract_harness import _Server


async def app(scope, receive, send):
    if scope["type"] == "lifespan":
        while True:
            message = await receive()
            await send({"type": message["type"] + ".complete"})
            if message["type"] == "lifespan.shutdown":
                return
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
    await send({"type": "http.response.body", "body": b"harness-server-test"})


def bound_socket() -> socket.socket:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    return sock


# the server thread dies with an exception here; that is the case under test
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_start_fails_at_once_when_the_server_thread_ends():
    sock = bound_socket()
    sock.close()
    server = _Server(app, sock)
    try:
        t0 = time.monotonic()
        with pytest.raises(RuntimeError, match="(?i)thread"):
            server.start()
        assert time.monotonic() - t0 < 5
    finally:
        server.stop()
    server.stop()


def test_serves_on_the_given_socket_and_stop_closes_it():
    sock = bound_socket()
    port = sock.getsockname()[1]
    server = _Server(app, sock)
    try:
        server.start()
        r = httpx.get(f"http://127.0.0.1:{port}/", timeout=5, trust_env=False)
        assert (r.status_code, r.text) == (200, "harness-server-test")
    finally:
        server.stop()
    assert sock.fileno() == -1
    server.stop()


def test_port_stays_taken_until_the_server_starts():
    sock = bound_socket()
    port = sock.getsockname()[1]
    server = _Server(app, sock)
    try:
        with socket.socket() as other, pytest.raises(OSError):
            other.bind(("127.0.0.1", port))
    finally:
        server.stop()
    assert sock.fileno() == -1
