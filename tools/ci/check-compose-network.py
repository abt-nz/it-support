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
D. A network that Compose keeps: made by `docker network create` with the labels of the project and no config-hash, like one
   of a Compose too old to record it. `up -d` with the shipped file must answer (whether the network was kept is printed),
   then `down` and `up -d`: exactly the pinned gateway.
E. A container of no project is attached to the old network, then the shipped file and `up -d`. The exit code and whether the
   stand-in still answers are printed, not judged. Then the container is disconnected, `down` and `up -d`: exactly the pinned
   gateway.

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


def remove(*command: str) -> None:
    """Cleanup: a failure is printed only."""
    try:
        checked(*command)
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
        print(f"!! cleanup: {e}", file=sys.stderr)


@contextlib.contextmanager
def labelled_network(installation: Installation) -> Iterator[str]:
    """The project's default network as made without Compose: its two labels, no config-hash."""
    name = f"{installation.name}_default"
    try:
        checked("network", "create", "--label", f"com.docker.compose.project={installation.name}",
                "--label", "com.docker.compose.network=default", name)
        yield name
    finally:
        # `down` of the project normally has removed it already
        try:
            left = checked("network", "ls", "-q", "--filter", f"name=^{name}$")
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            print(f"!! cleanup: {e}", file=sys.stderr)
        else:
            if left:
                remove("network", "rm", name)


@contextlib.contextmanager
def foreign_container(installation: Installation, network: str) -> Iterator[str]:
    """A container outside the project, attached to `network`. It ends by itself if the cleanup is never reached."""
    name = f"{installation.name}-foreign"
    try:
        checked("run", "-d", "--name", name, "--network", network, "--entrypoint", "sleep", IMAGE, "900")
        yield name
    finally:
        remove("rm", "-f", name)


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


def kept_network(root: Path, shipped: str, gateway: object) -> bool:
    scenario = "D (network without config-hash)"
    try:
        installation = Installation(root, "kept", shipped)
        # the network is left after the project is down
        with labelled_network(installation) as network, cleaned_up(installation):
            before = checked("network", "inspect", "-f", "{{.Id}}", network)
            installation.up()
            peer = installation.peer()
            kept = installation.network_id() == before
            if not kept:
                expect_gateway(peer, gateway)
            print(f">> {scenario}: up -d {'kept' if kept else 'recreated'} the network; the peer is {peer}", flush=True)
            installation.down()
            installation.up()
            peer = installation.peer()
            expect_gateway(peer, gateway)
    except ERRORS as e:
        failed(scenario, e)
        return False
    passed(scenario, f"after down and up -d a request from the host arrives from {peer}, the pinned gateway")
    return True


def attached_container(root: Path, shipped: str, old: str, gateway: object) -> bool:
    scenario = "E (foreign container on the old network)"
    try:
        with cleaned_up(Installation(root, "foreign", old)) as installation:
            installation.up()
            installation.peer()
            network = f"{installation.name}_default"
            with foreign_container(installation, network) as container:
                installation.write(shipped)  # git pull
                result = docker(*installation.args("up", "-d"))
                try:
                    answer = f"answers, the peer is {installation.peer()}"
                except (RuntimeError, ValueError) as e:
                    answer = f"does not answer: {e}"
                tail = "\n".join(result.stderr.strip().splitlines()[-4:])
                print(f">> {scenario}: up -d exited with {result.returncode}; the stand-in {answer}\n{tail}", flush=True)
                left = docker("network", "disconnect", network, container)
                if left.returncode != 0:
                    print(f">> {scenario}: not disconnected: {left.stderr.strip()}", flush=True)
                installation.down()
                installation.up()
                peer = installation.peer()
                expect_gateway(peer, gateway)
    except ERRORS as e:
        failed(scenario, e)
        return False
    passed(scenario, f"after disconnect, down and up -d a request from the host arrives from {peer}, the pinned gateway")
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
            root = Path(tmp)
            # one after the other: the projects take the same subnet and port
            results = [new_installation(root, shipped, gateway), update(root, shipped, old, gateway, version),
                       kept_network(root, shipped, gateway), attached_container(root, shipped, old, gateway)]
    except ERRORS as e:
        print(f"!! {e}", file=sys.stderr)
        return 1
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
