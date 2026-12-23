#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Run deploy/Caddyfile.example in a real Caddy (the `python` job of pr.yml).

1. `caddy validate` on the unmodified file.
2. Caddy with only the site address changed to a plain-HTTP local port, a stub on 127.0.0.1:8130 (the relay's address in the
   file) that records the raw request target it gets, and requests whose targets nothing on the way here normalises. An allowed
   target must reach the stub byte for byte; a refused one must get 404 and never reach it.
3. The body limit of `/enroll`: a body of the limit reaches the stub whole, one byte more gets 413 and no complete body does;
   `/mcp` takes the larger one.

Needs docker on a Linux host (the container uses the host network) and a free port 8130. Standard library only.
"""
from __future__ import annotations

import http.client
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

IMAGE = "docker.io/library/caddy:2.11.4@sha256:0c994536bddb66445885237f1a5dcc1916bccea922661c76b4e9fc24061f9b52"
EXAMPLE = Path(__file__).resolve().parents[2] / "deploy" / "Caddyfile.example"
SITE_LINE = r"(?m)^support\.example\.com \{$"
UPSTREAM_PORT = 8130
READY_TIMEOUT_S = 30
PULL_TIMEOUT_S = 300
ENROLL_LIMIT = 64 * 1024  # max_size in the file, the relay's own limit
# an unprivileged user: what Caddy writes (certificate storage, the autosaved config) goes to the container's /tmp
SANDBOX = ["--user", "65534:65534", "-e", "HOME=/tmp", "-e", "XDG_DATA_HOME=/tmp/data", "-e", "XDG_CONFIG_HOME=/tmp/config"]
RUN_ARGS = ["caddy", "run", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile"]
VALIDATE_ARGS = ["caddy", "validate", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile"]

ALLOWED = [
    "/tunnel",
    "/enroll",
    "/mcp",
    "/view",
    "/view/",
    "/view/viewer.js",
    "/viewer/ws",
    "/viewer/download/3f2b8c1e-9a4d-4e6b-8f10-2c5d7a9b0e13",
    "/dist/manifest.json",
    "/dist/file?name=it-support-daemon.exe&v=1.2.3",
    "/dist/update-report",
    "/oauth/authorize?redirect_uri=https%3A%2F%2Fclient.example.com%2Fcb&state=a.b",
    "/.well-known/oauth-protected-resource/support/mcp",
    "/view?x=/../%2e%2e//y",
]
REFUSED = [
    "/view/../admin/operators",
    "/view/%2e%2e/admin/operators",
    "/view/%2E%2E/admin/operators",
    "/view/..%2fadmin/operators",
    "/mcp/../admin/operators",
    "/.well-known/../admin/operators",
    # cleaned, these name an open route: a `path` matcher forwards them
    "/admin/../view/viewer.js",
    "/admin/%2e%2e/view/viewer.js",
    "/admin/..%2fview/viewer.js",
    "/healthz/../mcp",
    "/bot/../dist/manifest.json",
    "/dist/./manifest.json",
    "//mcp",
    "/view//viewer.js",
    "/view/.env",
    "/admin/operators",
    "/healthz",
    "/bot/reply",
    "/",
    "/dist/",
    "/mcp/",
    "/enrollx",
    "/MCP",
]


class Stub(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen: list[str] = []
    bodies: list[tuple[str, int]] = []  # (target, length) of the bodies that arrived whole

    def do_GET(self) -> None:
        # not self.path: http.server rewrites a leading "//"
        target = self.requestline.split()[1]
        self.seen.append(target)
        body = target.encode("latin-1")
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        target = self.requestline.split()[1]
        length = int(self.headers.get("Content-Length") or 0)
        if len(self.rfile.read(length)) != length:
            self.close_connection = True
            return
        self.bodies.append((target, length))
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        pass


def docker(*args: str, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def get(port: int, target: str) -> tuple[int, str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("GET", target)  # sent as written: http.client does not normalise the target
        response = conn.getresponse()
        return response.status, response.read().decode("latin-1")
    finally:
        conn.close()


def wait_ready(port: int, container: str) -> None:
    deadline = time.monotonic() + READY_TIMEOUT_S
    while True:
        try:
            get(port, "/healthz")
            return
        except (OSError, http.client.HTTPException) as e:
            if docker("inspect", "-f", "{{.State.Running}}", container).stdout.strip() != "true":
                raise RuntimeError("the Caddy container exited before it answered") from e
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Caddy did not answer within {READY_TIMEOUT_S}s: {e}") from e
        time.sleep(0.5)


def check(port: int) -> list[str]:
    failures = []
    for target, allowed in [(t, True) for t in ALLOWED] + [(t, False) for t in REFUSED]:
        before = len(Stub.seen)
        status, body = get(port, target)
        reached = Stub.seen[before:]
        if allowed and (status != 200 or reached != [target] or body != target):
            failures.append(f"allowed {target!r}: status {status}, upstream got {reached}")
        if not allowed and (status != 404 or reached):
            failures.append(f"refused {target!r}: status {status}, upstream got {reached}")
    return failures


def post(port: int, target: str, size: int) -> int:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        try:
            conn.request("POST", target, body=b"x" * size)  # sends a Content-Length
        except (BrokenPipeError, ConnectionResetError):
            pass  # answered and closed before the whole body was sent: the answer is still to be read
        response = conn.getresponse()
        response.read()
        return response.status
    finally:
        conn.close()


def check_bodies(port: int) -> list[str]:
    failures = []
    for target, size, allowed in [("/enroll", ENROLL_LIMIT, True), ("/enroll", ENROLL_LIMIT + 1, False), ("/mcp", ENROLL_LIMIT + 1, True)]:
        before = len(Stub.bodies)
        status = post(port, target, size)
        reached = Stub.bodies[before:]
        if allowed and (status != 200 or reached != [(target, size)]):
            failures.append(f"{target} with {size} bytes: status {status}, upstream got {reached}")
        if not allowed and (status != 413 or reached):
            failures.append(f"{target} with {size} bytes: status {status} (want 413), upstream got {reached}")
    return failures


def mount(path: Path) -> list[str]:
    path.chmod(0o644)  # readable by the unprivileged user of the container
    return ["-v", f"{path}:/etc/caddy/Caddyfile:ro"]


def validate(config: Path) -> None:
    result = docker("run", "--rm", *SANDBOX, *mount(config), IMAGE, *VALIDATE_ARGS, timeout=PULL_TIMEOUT_S)
    if result.returncode != 0:
        raise RuntimeError(f"caddy validate failed:\n{result.stdout}{result.stderr}")


def run_and_request(config: Path, port: int) -> None:
    container = f"caddy-example-{os.getpid()}-{port}"
    try:
        # the admin endpoint gets its own free port too: the network is the host's
        started = docker("run", "-d", "--name", container, "--network", "host", *SANDBOX,
                         "-e", f"CADDY_ADMIN=127.0.0.1:{free_port()}", *mount(config), IMAGE, *RUN_ARGS)
        if started.returncode != 0:
            raise RuntimeError(f"docker run failed: {started.stderr}")
        try:
            wait_ready(port, container)
            failures = check(port) + check_bodies(port)
            if failures:
                raise RuntimeError("\n".join(failures))
        except Exception:
            logs = docker("logs", container)
            print(f"--- Caddy log ---\n{logs.stdout}{logs.stderr}", file=sys.stderr)
            raise
    finally:
        docker("rm", "-f", container)


def main() -> int:
    source = EXAMPLE.read_text(encoding="utf-8")
    port = free_port()
    local, replaced = re.subn(SITE_LINE, f"http://127.0.0.1:{port} {{", source)
    if replaced != 1:
        print(f"!! expected one site address line in {EXAMPLE.name}, found {replaced}", file=sys.stderr)
        return 1
    stub = ThreadingHTTPServer(("127.0.0.1", UPSTREAM_PORT), Stub)
    stub.daemon_threads = True
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            unmodified, changed = Path(tmp, "Caddyfile"), Path(tmp, "Caddyfile.local")
            unmodified.write_bytes(EXAMPLE.read_bytes())
            changed.write_text(local, encoding="utf-8")
            validate(unmodified)
            run_and_request(changed, port)
    except (RuntimeError, OSError, subprocess.TimeoutExpired, http.client.HTTPException) as e:
        print(f"!! {e}", file=sys.stderr)
        return 1
    finally:
        stub.shutdown()
        stub.server_close()
    print(f">> {EXAMPLE.name}: valid; {len(ALLOWED)} targets forwarded unchanged, {len(REFUSED)} refused; /enroll bodies limited to {ENROLL_LIMIT} bytes ({IMAGE})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
