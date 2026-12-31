# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Harness: the real relay app on a real uvicorn server (thread), operators with bearer tokens in the auth store, a fake notify webhook, fake recorder."""
from __future__ import annotations

import asyncio
import socket
import struct
import threading
import time
import uuid
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("cryptography")
pytest.importorskip("websockets")
pytest.importorskip("PIL")
pytest.importorskip("httpx")

import httpx  # noqa: E402
from fastapi import FastAPI  # noqa: E402

from it_support import app as srv  # noqa: E402
from it_support.cli import relay_server, server_config  # noqa: E402
from it_support.config import Settings  # noqa: E402
from it_support import notify as notify_mod  # noqa: E402
from it_support.notify import Notifier  # noqa: E402

PROJECT_NUM = "1901"
OP_ALICE = "11111111-1111-4111-8111-111111111111"
OP_BOB = "22222222-2222-4222-8222-222222222222"
OP_EVE = "33333333-3333-4333-8333-333333333333"  # not an operator: no token
MEMBERS = {OP_ALICE: "Алиса Админова", OP_BOB: "Bob"}  # operator id -> name; Env creates each on first use
# Settings of a test that ages the idle clock by hand (Env.rewind_activity); a stalled runner must not end anything by another limit.
IDLE_CLOCK = {"idle_s": 600.0, "dead_after_s": 600.0, "stream_start_s": 600.0}


def run(coro):
    return asyncio.run(coro)


def read_journal(journal, pc_name: str, pc_id: str, *, max_bytes: int = 64 << 20, **kw) -> list[str]:
    """The lines of one page of a PC's journal (``Journal.open_page``)."""
    with journal.open_page(pc_name, pc_id, max_bytes=max_bytes, **kw) as page:
        return list(page.lines)


def fake_exe(file_version: str = "26.11.10.1718", body: bytes = b"") -> bytes:
    """A stand-in exe with just the VERSIONINFO header the MSI builder reads (msi.pe_file_version)."""
    a, b, c, d = (int(x) for x in file_version.split("."))
    fixed = struct.pack("<13I", 0xFEEF04BD, 0x10000, a << 16 | b, c << 16 | d, a << 16 | b, c << 16 | d, 0x3F, 0, 4, 1, 0, 0, 0)
    key = "VS_VERSION_INFO\0".encode("utf-16-le")
    return b"MZ" + body + b"\0" * 64 + struct.pack("<HHH", 6 + len(key) + 2 + len(fixed), len(fixed), 0) + key + b"\0\0" + fixed


class FakeRecorder:
    """Stands in for the ffmpeg Recorder on hosts without ffmpeg; same surface."""

    instances: list["FakeRecorder"] = []

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.failed: str | None = None
        self.tiles = []
        self.monitor = 0
        self.stopped = False
        # what the session manager reads or sets besides the above; a test changes them directly
        self.backlog_bytes = 0
        self.bytes_written = 0
        self.frame_bytes = 0
        self.interval: float | None = None
        self.fits_result = True
        self.stop_signalled = False
        FakeRecorder.instances.append(self)

    def start(self, monitor: int = 0) -> None:
        self.monitor = monitor
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(b"FAKE-MKV")

    def set_monitor(self, monitor: int) -> None:
        self.monitor = monitor

    def feed(self, tile) -> None:
        if self.failed:
            from it_support.recorder import RecorderError
            raise RecorderError(self.failed)
        self.tiles.append(tile)

    def pending(self) -> int:
        return 0

    def backlog(self) -> int:
        return self.backlog_bytes

    def fits(self, w: int, h: int) -> bool:
        return self.fits_result

    def set_interval(self, seconds: float) -> None:
        self.interval = seconds

    def signal_stop(self) -> None:
        self.stop_signalled = True

    def snapshot(self):
        if not self.tiles:
            return None
        t = self.tiles[-1]
        return t.jpeg, t.w, t.h

    def stop(self, timeout: float = 10.0) -> None:
        self.stopped = True


def make_hook() -> FastAPI:
    """The notify webhook receiver: tests add `/notify` themselves."""
    hook = FastAPI()
    hook.state.calls = []
    return hook


class Env:
    def __init__(self, tmp: Path, **overrides) -> None:
        self.tmp = tmp
        self.root = tmp / "instance"  # storage_dir is <root>/storage; MCP paths are logical `storage/...` below <root>
        (self.root / "storage").mkdir(parents=True)
        self.dist = tmp / "dist"
        self.dist.mkdir()
        viewer = tmp / "viewer"
        viewer.mkdir()
        (viewer / "index.html").write_text("<!doctype html><title>viewer</title>")
        (viewer / "viewer.js").write_text("console.log(1)")
        (viewer / "viewer.css").write_text("body{}")
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        self.sock = sock
        self.base = f"http://127.0.0.1:{self.port}"
        self.ws_base = f"ws://127.0.0.1:{self.port}"
        # dead_after_s and stream_start_s are long: a stalled runner must not end the tunnel or the session under a test.
        # A test that expects either end sets its own value.
        cfg = dict(
            instance_id=PROJECT_NUM, storage_dir=self.root / "storage", data_dir=tmp / "data", dist_dir=self.dist,
            viewer_dir=viewer, wxs_path=tmp / "nowxs.wxs", public_url=f"{self.base}", web_base="",
            heartbeat_s=0.5, dead_after_s=30.0, consent_timeout_s=2.0, open_wait_s=3.0, idle_s=60.0, stream_start_s=30.0,
            watchdog_s=0.1, min_free_mb=1, hello_timeout_s=2.0, proof_timeout_s=2.0,
        )
        cfg.update(overrides.pop("settings", {}))
        self.settings = Settings(**cfg)
        self.hook = make_hook()
        use_fake = overrides.pop("fake_recorder", True)
        FakeRecorder.instances.clear()
        self.relay = srv.Relay(
            self.settings,
            notifier=Notifier("http://hook/notify", "test-secret", transport=httpx.ASGITransport(app=self.hook)),
            recorder_factory=FakeRecorder if use_fake else None,
        )
        self.app = srv.create_app(self.relay)
        self.server = relay_server(server_config(self.app, log_level="warning"))  # the configuration of `it-support serve`
        self.loop: asyncio.AbstractEventLoop | None = None

        def serve() -> None:
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
            self.loop.run_until_complete(self.server.serve(sockets=[sock]))

        self.thread = threading.Thread(target=serve, daemon=True)
        self.tokens: dict[str, str] = {}  # operator id -> its bearer token

    def start(self) -> "Env":
        self.thread.start()
        for _ in range(200):
            if self.server.started:
                return self
            time.sleep(0.02)
        raise RuntimeError("server did not start")

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(10)

    # -- helpers used by tests
    def token_for(self, user: str) -> str:
        """The bearer token of a member operator (created in the auth store on first use); a stranger gets a well-formed unknown one."""
        if user not in self.tokens:
            if user not in MEMBERS:
                return "its_" + "x" * 43
            self.relay.auth.create_operator(MEMBERS[user], operator_id=user)
            self.tokens[user] = self.relay.auth.create_token(user, "tests")[1]
        return self.tokens[user]

    def headers(self, user: str = OP_ALICE) -> dict:
        return {"Authorization": f"Bearer {self.token_for(user)}", "Content-Type": "application/json"}

    async def enroll(self, *, machine_id: str = "machine-1", hostname: str = "WIN-TEST", pubkey: str, key: str | None = None) -> httpx.Response:
        async with httpx.AsyncClient() as c:
            return await c.post(f"{self.base}/enroll", json={
                "install_key": key if key is not None else self.relay.store.install_key(), "machine_id": machine_id,
                "hostname": hostname, "os": {"name": "windows", "build": "22631"}, "daemon_pubkey": pubkey, "daemon_version": "261101-test"})

    async def tool(self, name: str, args: dict, user: str = OP_ALICE, timeout: float = 30) -> dict:
        async with httpx.AsyncClient(timeout=timeout) as c:
            r = await c.post(f"{self.base}/mcp", headers=self.headers(user), json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
        if r.status_code != 200:  # 401: no valid bearer token
            return {"isError": True, "text": r.text, "data": None, "status": r.status_code}
        res = r.json()["result"]
        text = res["content"][0]["text"]
        return {"isError": res["isError"], "text": text, "data": (None if res["isError"] else __import__("json").loads(text))}

    async def on_relay_loop(self, coro_fn):
        """Run ``await coro_fn()`` on the relay's own event loop (relay objects are bound to it) and return its result."""
        import concurrent.futures  # noqa: F401
        fut = asyncio.run_coroutine_threadsafe(coro_fn(), self.loop)
        return await asyncio.wrap_future(fut)

    async def stop_bot_worker(self) -> None:
        """Stop the relay's background bot worker: it must not handle the delivery rows a test is about to edit by hand."""
        await self.on_relay_loop(self.relay.requests.bot.stop)

    async def rewind_activity(self, seconds: float, *participants) -> None:
        """Move these participants' idle clocks ``seconds`` into the past, relative to their value: a missing touch() still shows."""
        async def go() -> None:
            for p in participants:
                p.last_activity -= seconds
        await self.on_relay_loop(go)

    def journal(self) -> str:
        parts = list((self.root / "storage" / "support" / "journal").glob("*.log"))
        return "\n".join(p.read_text() for p in parts)


@pytest.fixture()
def env_factory(tmp_path):
    made: list[Env] = []

    def make(**kw) -> Env:
        e = Env(tmp_path / f"e{len(made)}", **kw)
        (tmp_path / f"e{len(made)}").mkdir(exist_ok=True)
        made.append(e)
        return e.start()

    yield make
    for e in made:
        e.stop()


@pytest.fixture()
def env(env_factory):
    return env_factory()


async def new_daemon(env: Env, **kw):
    """Enroll a fresh PC and return (FakeDaemon, pc_id) — not connected yet."""
    from fake_daemon import FakeDaemon, new_key, pub_b64

    sk = new_key()
    mid = kw.pop("machine_id", f"m-{uuid.uuid4().hex[:8]}")
    r = await env.enroll(machine_id=mid, hostname=kw.pop("hostname", "WIN-TEST"), pubkey=pub_b64(sk))
    assert r.status_code == 200, r.text
    body = r.json()
    d = FakeDaemon(f"{env.ws_base}/tunnel", body["pc_id"], sk, PROJECT_NUM, hostname=kw.pop("hostname_hello", "WIN-TEST"), **kw)
    return d, body["pc_id"]


@pytest.fixture(autouse=True)
def fast_webhook_retries(monkeypatch):
    """The production schedule (0, 10, 30 s) would make every failing-webhook test wait 40 s: same attempts, short waits."""
    monkeypatch.setattr(notify_mod, "RETRY_DELAYS_S", (0, 0.02, 0.02))
    # the bot's redelivery (support_bot.py): the waits after the in-call schedule, also short (production: 1, 2, 5, 15, 30 min, then hourly, 24 h)
    from it_support import support_bot as bot_mod
    monkeypatch.setattr(bot_mod, "BOT_RETRY_EXTRA_S", (0.05, 0.05))
    monkeypatch.setattr(bot_mod, "BOT_RETRY_REPEAT_S", 0.05)
