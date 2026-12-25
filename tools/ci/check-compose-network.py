#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Run the network of deploy/docker-compose.yml in a real Docker Compose (the `python` job of pr.yml).

The unmodified compose file and deploy/.env.example (as .env) are copied into a temporary directory. An override file replaces
only the relay's image: a Caddy that listens on 8130 and answers with the address the connection comes from. It does not touch
the network. Requests go from this host to the published port, as those of a reverse proxy on it do.

A. A new installation: `up -d`; the container sees exactly the gateway pinned in the compose file.
B. An update: an installation made from the file without its `networks` block, then the shipped file and `up -d` only. It must
   succeed and answer, from an address inside 172.16.0.0/12 (what an older .env trusts). Whether this Compose recreated the
   network or kept it is printed.
C. After B, `down` (volumes kept) and `up -d`: exactly the pinned gateway.

Needs docker with the compose plugin on a Linux host, a free port 8130, a free pinned subnet and PyYAML.
"""
from __future__ import annotations

import contextlib
import http.client
import ipaddress
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import yaml

IMAGE = "docker.io/library/caddy:2.11.4@sha256:0c994536bddb66445885237f1a5dcc1916bccea922661c76b4e9fc24061f9b52"
DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
PORT = 8130
OLD_RANGE = ipaddress.ip_network("172.16.0.0/12")
NETWORKS_BLOCK = r"(?m)^networks:\n(?:(?:[ \t].*)?\n)+"
READY_TIMEOUT_S = 30
COMMAND_TIMEOUT_S = 120
PULL_TIMEOUT_S = 300
STAND_IN = """\
{
\tadmin off
}

:8130 {
\trespond "{remote_host}"
}
"""
# `!reset` drops the build section: nothing is built. Ports, volumes, env_file and the restart policy stay those of the file.
OVERRIDE = f"""\
services:
  relay:
    build: !reset null
    image: {IMAGE}
    command: ["caddy", "run", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile"]
    user: "65534:65534"
    environment:
      HOME: /tmp
      XDG_DATA_HOME: /tmp/data
      XDG_CONFIG_HOME: /tmp/config
    volumes:
      - ./Caddyfile:/etc/caddy/Caddyfile:ro
"""


def docker(*args: str, timeout: int = COMMAND_TIMEOUT_S) -> subprocess.CompletedProcess[str]:
    # no terminal and no input: a question of compose must not hold the run
    return subprocess.run(["docker", *args], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=timeout)


def checked(*args: str, timeout: int = COMMAND_TIMEOUT_S) -> str:
    result = docker(*args, timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError(f"`docker {' '.join(args)}` exited with {result.returncode}:\n{result.stdout}{result.stderr}")
    return result.stdout.strip()


class Installation:
    """One compose project in a directory of its own, laid out like deploy/."""

    def __init__(self, root: Path, name: str, compose_file: str) -> None:
        self.name = f"it-support-net-{name}-{os.getpid()}"
        self.dir = root / name / "deploy"
        (self.dir / "dist").mkdir(parents=True)  # the bind mount of the file, made by the user as its header says
        self.write(compose_file)
        (self.dir / ".env").write_bytes((DEPLOY / ".env.example").read_bytes())
        (self.dir / "override.yml").write_text(OVERRIDE, encoding="utf-8")
        caddyfile = self.dir / "Caddyfile"
        caddyfile.write_text(STAND_IN, encoding="utf-8")
        caddyfile.chmod(0o644)  # readable by the unprivileged user of the container

    def write(self, compose_file: str) -> None:
        (self.dir / "docker-compose.yml").write_text(compose_file, encoding="utf-8")

    def args(self, *command: str) -> list[str]:
        return ["compose", "-p", self.name, "-f", str(self.dir / "docker-compose.yml"), "-f", str(self.dir / "override.yml"),
                *command]

    def up(self) -> None:
        checked(*self.args("up", "-d"), timeout=PULL_TIMEOUT_S)

    def down(self) -> None:
        checked(*self.args("down", "--timeout", "10"))

    def network_id(self) -> str:
        return checked("network", "inspect", "-f", "{{.Id}}", f"{self.name}_default")

    def peer(self) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
        """The address the container sees for a request from this host, once it answers."""
        deadline = time.monotonic() + READY_TIMEOUT_S
        while True:
            conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=5)
            try:
                conn.request("GET", "/")
                response = conn.getresponse()
                body = response.read().decode("latin-1").strip()
                if response.status != 200:
                    raise RuntimeError(f"status {response.status} from port {PORT}")
                address = ipaddress.ip_address(body)
                break
            except (OSError, http.client.HTTPException) as e:
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"no answer on 127.0.0.1:{PORT} within {READY_TIMEOUT_S}s: {e!r}") from e
            finally:
                conn.close()
            time.sleep(0.5)
        state = checked(*self.args("ps", "--status", "running", "--services"))
        if state.split() != ["relay"]:
            raise RuntimeError(f"port {PORT} answered, but the running services of the project are {state.split()}")
        return address


@contextlib.contextmanager
def cleaned_up(installation: Installation) -> Iterator[Installation]:
    try:
        yield installation
    except Exception:
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            logs = docker(*installation.args("logs", "--tail", "40"))
            print(f"--- log of {installation.name} ---\n{logs.stdout}{logs.stderr}", file=sys.stderr)
        raise
    finally:
        # A failure here is printed only: it must not hide the one of the scenario.
        try:
            checked(*installation.args("down", "-v", "--remove-orphans", "--timeout", "10"))
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            print(f"!! cleanup of {installation.name}: {e}", file=sys.stderr)


def expect_gateway(peer: object, gateway: object) -> None:
    if peer != gateway:
        raise RuntimeError(f"the container sees {peer}, not the pinned gateway {gateway}")


def failed(scenario: str, error: object) -> None:
    print(f"!! {scenario}: FAILED: {error}", file=sys.stderr, flush=True)


def passed(scenario: str, result: str) -> None:
    print(f">> {scenario}: ok: {result}", flush=True)


ERRORS = (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired)


def new_installation(root: Path, shipped: str, gateway: object) -> bool:
    scenario = "A (new installation)"
    try:
        with cleaned_up(Installation(root, "new", shipped)) as installation:
            installation.up()
            peer = installation.peer()
            expect_gateway(peer, gateway)
    except ERRORS as e:
        failed(scenario, e)
        return False
    passed(scenario, f"a request from the host arrives from {peer}, the pinned gateway")
    return True


def update(root: Path, shipped: str, old: str, gateway: object, version: str) -> bool:
    b, c = "B (update with up -d)", "C (down, up -d)"
    scenario = b
    try:
        with cleaned_up(Installation(root, "update", old)) as installation:
            installation.up()
            before_peer = installation.peer()
            if before_peer not in OLD_RANGE or before_peer == gateway:
                raise RuntimeError(f"the old installation is no test of an update: it sees {before_peer}")
            before = installation.network_id()
            installation.write(shipped)  # git pull
            installation.up()
            peer = installation.peer()
            recreated = installation.network_id() != before
            if peer not in OLD_RANGE:
                raise RuntimeError(f"the container sees {peer}, outside {OLD_RANGE}")
            if recreated:
                expect_gateway(peer, gateway)
            passed(b, f"Compose {version} {'recreated' if recreated else 'kept'} the network; the peer was {before_peer}, "
                      f"is {peer}, inside {OLD_RANGE}")
            scenario = c
            installation.down()
            installation.up()
            peer = installation.peer()
            expect_gateway(peer, gateway)
            passed(c, f"a request from the host arrives from {peer}, the pinned gateway")
    except ERRORS as e:
        failed(scenario, e)
        if scenario == b:
            failed(c, "not run, it starts from the end of B")
        return False
    return True


def main() -> int:
    shipped = (DEPLOY / "docker-compose.yml").read_text(encoding="utf-8")
    try:
        (pinned,) = yaml.safe_load(shipped)["networks"]["default"]["ipam"]["config"]
        gateway = ipaddress.ip_address(pinned["gateway"])
    except (KeyError, TypeError, ValueError) as e:
        print(f"!! docker-compose.yml does not pin one gateway for the default network: {e!r}", file=sys.stderr)
        return 1
    old, removed = re.subn(NETWORKS_BLOCK, "", shipped)
    if removed != 1 or "networks" in yaml.safe_load(old):
        print(f"!! expected one top-level networks block in docker-compose.yml, removed {removed}", file=sys.stderr)
        return 1
    try:
        version = checked("compose", "version", "--short")
        with tempfile.TemporaryDirectory() as tmp:
            # one after the other: both projects take the same subnet and port
            results = [new_installation(Path(tmp), shipped, gateway), update(Path(tmp), shipped, old, gateway, version)]
    except ERRORS as e:
        print(f"!! {e}", file=sys.stderr)
        return 1
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
