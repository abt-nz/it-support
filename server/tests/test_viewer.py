# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Viewer WS (PROTOCOL.md §D): tickets, tiles byte-for-byte, input, clipboard, files, resume, late join, end."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import socket
import struct
import uuid

import httpx
import pytest
import uvloop
import websockets

from it_support import frames
from conftest import OP_ALICE, new_daemon, run
from fake_daemon import png
from test_http_limits import logged  # noqa: F401  (fixture)


class Viewer:
    def __init__(self, ws):
        self.ws = ws
        self.msgs: list[dict] = []
        self.tiles: list[bytes] = []
        self.task = asyncio.create_task(self._read())
        self.closed = asyncio.Event()

    async def _read(self):
        try:
            async for raw in self.ws:
                if isinstance(raw, bytes):
                    self.tiles.append(raw)
                else:
                    self.msgs.append(json.loads(raw))
        except websockets.ConnectionClosed:
            pass
        self.closed.set()

    def of(self, t):
        return [m for m in self.msgs if m["t"] == t]

    async def wait(self, predicate, timeout=30.0):
        # long on purpose: a stalled runner must not fail a test
        end = asyncio.get_running_loop().time() + timeout
        while not predicate():
            if asyncio.get_running_loop().time() > end:
                raise AssertionError(f"condition not reached; msgs={self.msgs[-5:]}")
            await asyncio.sleep(0.02)

    async def send(self, obj):
        await self.ws.send(json.dumps(obj))


async def open_session(env, kind="manual", **dkw):
    d, pc_id = await new_daemon(env, **dkw)
    await d.connect()
    r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "viewer tests", "kind": kind})
    assert not r["isError"], r["text"]
    return d, pc_id, r["data"]


def ticket_of(data):
    return data["viewer_url"].split("#k=", 1)[1]


async def attach(env, ticket) -> Viewer:
    ws = await websockets.connect(f"{env.ws_base}/viewer/ws", max_size=None)
    await ws.send(json.dumps({"t": "attach", "ticket": ticket}))
    return Viewer(ws)


def test_attach_tiles_and_fps_follow_the_viewer(env):
    async def go():
        d, pc_id, data = await open_session(env)
        await d.wait_for(lambda: d.screen_configs)
        assert d.screen_configs[-1]["fps_max"] == 2
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached") and v.of("state"))
        a = v.of("attached")[0]
        assert a["session_id"] == data["session_id"] and a["pc_name"] == "WIN-TEST" and a["operator"] == "Алиса Админова"
        assert a["mode"] == "ask" and a["kind"] == "manual" and a["state"] == "active" and a["monitors"][0]["w"] == 640
        assert a["resume_token"] and v.of("state")[0]["state"] == "active"
        await d.wait_for(lambda: d.screen_configs[-1]["fps_max"] == 15 and d.screen_configs[-1]["keyframe"])
        await v.wait(lambda: len(v.tiles) >= 8)
        # (a recorder-canvas snapshot, seq 0, may come first, before the restarted stream delivers: not a daemon tile)
        live = [x for x in v.tiles if frames.decode_tile(x).seq != 0]
        t = frames.decode_tile(live[0])
        assert t.screen_w == 640 and t.screen_h == 360 and len(live[0]) == 20 + len(t.jpeg)
        # tiles reach the viewer byte for byte as the daemon sent them (the relay never re-encodes the live stream)
        sent = {frames.decode_tile(x).seq for x in v.tiles} - {0}
        assert sent <= set(range(1, d.frames_sent + 1))
        await v.ws.close()
        await d.wait_for(lambda: d.screen_configs[-1]["fps_max"] == 2, 5)  # last viewer gone: back to the recording rate
        assert "VIEWER_ATTACH | ip=127.0.0.1" in env.journal()
        await d.close()
    run(go())


def test_tiles_are_forwarded_unchanged(env):
    async def go():
        d, pc_id, data = await open_session(env)
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        d_sent: list[bytes] = []
        orig = d.ws.send

        async def spy(x, *a, **k):
            if isinstance(x, bytes) and x[:1] == b"\x01":
                d_sent.append(x)
            return await orig(x, *a, **k)
        d.ws.send = spy
        await v.wait(lambda: len(d_sent) >= 4 and len(v.tiles) >= 8)
        got = set(v.tiles)
        assert any(x in got for x in d_sent)
        await v.ws.close()
        await d.close()
    run(go())


def test_first_open_ticket_expires_and_reopen_needs_the_secret(env_factory):
    env = env_factory(settings={"ticket_ttl_s": 0.5})

    async def go():
        d, pc_id, data = await open_session(env)
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        v2 = await attach(env, ticket_of(data))
        await v2.wait(lambda: v2.closed.is_set())
        assert v2.of("error")[0]["reason"] == "link_secret_required" and v2.ws.close_code == 4401
        link = await env.tool("support_session_link", {"session_id": data["session_id"]})
        t = ticket_of(link["data"])
        await asyncio.sleep(0.7)
        v3 = await attach(env, t)
        await v3.wait(lambda: v3.closed.is_set())
        assert v3.ws.close_code == 4401
        v4 = await attach(env, "not-a-ticket")
        await v4.wait(lambda: v4.closed.is_set())
        assert v4.ws.close_code == 4401
        await v.ws.close()
        await d.close()
    run(go())


def test_ticket_of_an_ended_session_is_refused(env):
    async def go():
        d, pc_id, data = await open_session(env)
        await env.tool("support_session_close", {"session_id": data["session_id"]})
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.closed.is_set())
        assert v.ws.close_code == 4401
        await d.close()
    run(go())


def test_viewer_input_clipboard_and_validation(env):
    async def go():
        d, pc_id, data = await open_session(env)
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        evs = [{"k": "move", "x": 10, "y": 20}, {"k": "down", "b": "left"}, {"k": "up", "b": "left"}, {"k": "wheel", "dy": 5},
               {"k": "key", "code": "KeyA", "down": True}, {"k": "text", "s": "hi"}]
        await v.send({"t": "input", "ev": evs})
        await d.wait_for(lambda: len(d.inputs) >= 6)
        assert d.inputs == evs
        before = len(d.inputs)
        for bad in ([{"k": "move", "x": "a", "y": 1}], [{"k": "down", "b": "thumb"}], [{"k": "zap"}], "nope", [{"k": "key", "code": "../x", "down": True}]):
            await v.send({"t": "input", "ev": bad})
        await v.wait(lambda: len(v.of("error")) >= 5)
        assert len(d.inputs) == before
        await v.send({"t": "clip_send", "text": "from viewer"})
        await d.wait_for(lambda: d.clipboard == "from viewer")
        await v.send({"t": "clip_fetch"})
        await v.wait(lambda: v.of("clip"))
        assert v.of("clip")[0]["text"] == "from viewer"
        j = env.journal()
        assert "CLIP_SET | length=11" in j and "CLIP_GET" in j and "from viewer" not in j
        await v.send({"t": "screen_config", "monitor": 9, "quality": 50})
        await v.send({"t": "screen_config", "monitor": 0, "quality": 999})
        await d.wait_for(lambda: d.screen_configs[-1]["quality"] == 100)
        await v.ws.close()
        await d.close()
    run(go())


def test_viewer_file_upload_default_desktop_and_dest_dir(env):
    async def go():
        d, pc_id, data = await open_session(env)
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        payload = os.urandom(600_000)
        for name, dest, expect in (("a.bin", None, "C:\\Users\\alice\\Desktop\\a.bin"), ("../b.bin", "D:\\in", "D:\\in\\b.bin")):
            tid = str(uuid.uuid4())
            msg = {"t": "file_put", "transfer_id": tid, "name": name, "size": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}
            if dest:
                msg["dest_dir"] = dest
            await v.send(msg)
            off = 0
            await d.wait_for(lambda: tid in d.uploads)
            while off < len(payload):
                part = payload[off:off + frames.CHUNK_MAX]
                await v.ws.send(frames.encode_chunk(tid, off, part, off + len(part) >= len(payload)))
                off += len(part)
            await v.wait(lambda: any(m.get("transfer_id") == tid for m in v.of("file_done")))
            done = [m for m in v.of("file_done") if m["transfer_id"] == tid][0]
            assert done["ok"] is True and done["path"] == expect
            assert d.files[expect] == payload
        r = [m for m in d.received if m["t"] == "exec"]
        assert len(r) == 1 and r[0]["run_as"] == "user" and "GetFolderPath('Desktop')" in r[0]["command"]  # resolved once
        assert "FILE_PUT | path=C:\\Users\\alice\\Desktop\\a.bin" in env.journal()
        # an existing file is not overwritten from the viewer
        tid = str(uuid.uuid4())
        await v.send({"t": "file_put", "transfer_id": tid, "name": "a.bin", "size": 3, "sha256": hashlib.sha256(b"abc").hexdigest()})
        await d.wait_for(lambda: tid in d.uploads)
        await v.ws.send(frames.encode_chunk(tid, 0, b"abc", True))
        await v.wait(lambda: any(m.get("transfer_id") == tid for m in v.of("file_done")))
        assert [m for m in v.of("file_done") if m["transfer_id"] == tid][0]["ok"] is False
        await v.ws.close()
        await d.close()
    run(go())


async def put(d, v, name, dest=None):
    """One viewer upload of b"abc": ("done", path) after the file arrived, or ("error", reason) when the relay refused file_put."""
    tid, errors = str(uuid.uuid4()), len(v.of("error"))
    msg = {"t": "file_put", "transfer_id": tid, "name": name, "size": 3, "sha256": hashlib.sha256(b"abc").hexdigest()}
    if dest:
        msg["dest_dir"] = dest
    await v.send(msg)
    await v.wait(lambda: tid in d.uploads or len(v.of("error")) > errors)
    if tid not in d.uploads:
        assert v.of("error")[-1]["ref"] == "file_put"
        return "error", v.of("error")[-1]["reason"]
    await v.ws.send(frames.encode_chunk(tid, 0, b"abc", True))
    await v.wait(lambda: any(m.get("transfer_id") == tid for m in v.of("file_done")))
    done = [m for m in v.of("file_done") if m["transfer_id"] == tid][0]
    assert done["ok"] is True, done
    return "done", done["path"]


def execs(d):
    return [m for m in d.received if m["t"] == "exec"]


def desktop_answer(stdout="", stderr="", exit_code=0):
    return {"exit_code": exit_code, "stdout": stdout, "stderr": stderr, "truncated": False, "duration_ms": 3}


def test_viewer_desktop_lookup_command(env):
    async def go():
        d, pc_id, data = await open_session(env)
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        assert await put(d, v, "a.bin") == ("done", "C:\\Users\\alice\\Desktop\\a.bin")
        assert await put(d, v, "b.bin") == ("done", "C:\\Users\\alice\\Desktop\\b.bin")
        assert len(execs(d)) == 1  # resolved once per session
        m = execs(d)[0]
        assert m["shell"] == "powershell" and m["run_as"] == "user" and m["max_output"] == 262144
        cmd = m["command"]
        assert cmd.index("try") < cmd.index("[Environment]::GetFolderPath('Desktop')") < cmd.index("catch")
        fallback = cmd[cmd.index("catch"):]
        assert "Get-ItemProperty" in fallback
        assert "HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Explorer\\User Shell Folders" in fallback
        assert "Desktop" in fallback
        assert "[" not in fallback and "::" not in fallback  # no .NET call and no cast: Constrained Language Mode blocks them
        await v.ws.close()
        await d.close()
    run(go())


def test_viewer_desktop_lookup_keeps_the_agent_error_and_retries(env):
    async def go():
        d, pc_id, data = await open_session(env)
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        for n, error in enumerate(("no_user: nobody is logged on", "exec_failed: the shell did not start"), 1):
            d.desktop_result = {"ok": False, "error": error}
            assert await put(d, v, "a.bin") == ("error", error)
            assert len(execs(d)) == n  # a failure is not cached, and there is no second attempt with another shell
        assert not any(m["t"] == "file_put" for m in d.received)
        d.desktop_result = None
        assert await put(d, v, "a.bin") == ("done", "C:\\Users\\alice\\Desktop\\a.bin")
        assert len(execs(d)) == 3
        await v.ws.close()
        await d.close()
    run(go())


_SECRET = "PCOUTPUT7f3a"
_CLM_ID = "MethodInvocationNotSupportedInConstrainedLanguage"
_CLM_ERR = f"{_SECRET}\r\n    + FullyQualifiedErrorId : {_CLM_ID}\r\n"
_CLM_CLIXML = ('#< CLIXML\r\n<Objs Version="1.1.0.1" xmlns="http://schemas.microsoft.com/powershell/2004/04"><S S="Error">'
               f'{_SECRET}_x000D__x000A_</S><S S="Error">    + FullyQualifiedErrorId : {_CLM_ID[:41]}_x000D__x000A_</S><S S="Error">'
               f'{_CLM_ID[41:]}_x000D__x000A_</S></Objs>')


@pytest.mark.parametrize("answer, restricted", [
    (desktop_answer(""), False),
    (desktop_answer("  \r\n"), False),
    (desktop_answer(f"C:\\{_SECRET}\r\nC:\\{_SECRET}\\Desktop\r\n"), False),
    (desktop_answer("C:\\" + _SECRET + "a" * (1022 - len(_SECRET)) + "\r\n"), False),  # 1025 characters
    (desktop_answer(f"C:\\{_SECRET}\\Desktop\r\n", f"{_SECRET} failed", exit_code=1), False),
    (desktop_answer(f"{_SECRET}\\Desktop\r\n"), False),
    (desktop_answer(f"\\{_SECRET}\\Desktop\r\n"), False),
    (desktop_answer(f"C:{_SECRET}\r\n"), False),
    (desktop_answer(f"\\\\{_SECRET}\r\n"), False),  # a server without a share
    (desktop_answer(f"%USERPROFILE%\\{_SECRET}\r\n"), False),
    (desktop_answer("", _CLM_ERR, exit_code=1), True),
    (desktop_answer("", _CLM_ERR), True),
    (desktop_answer("", _CLM_CLIXML, exit_code=1), True),
    (desktop_answer("", _SECRET + "x" * 8000 + "\r\n" + _CLM_ERR, exit_code=1), True),
], ids=["empty", "blank", "two-lines", "too-long", "nonzero-exit", "relative", "no-drive", "drive-relative", "no-share", "unexpanded",
        "clm", "clm-exit-0", "clm-clixml", "clm-far-into-stderr"])
def test_viewer_desktop_unknown(env, answer, restricted):
    async def go():
        d, pc_id, data = await open_session(env)
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        d.desktop_result = answer
        kind, reason = await put(d, v, "a.bin")
        assert kind == "error" and reason.startswith("desktop_unknown: "), reason
        assert "Desktop" in reason and "destination folder" in reason.lower()
        assert ("Constrained Language Mode" in reason) is restricted
        assert _SECRET not in reason and "NotSupportedIn" not in reason and "USERPROFILE" not in reason
        assert len(execs(d)) == 1 and not any(m["t"] == "file_put" for m in d.received)
        d.desktop_result = None  # nothing was cached: the next upload asks again
        assert await put(d, v, "a.bin") == ("done", "C:\\Users\\alice\\Desktop\\a.bin")
        assert len(execs(d)) == 2
        await v.ws.close()
        await d.close()
    run(go())


def test_viewer_desktop_on_a_network_share(env):
    async def go():
        d, pc_id, data = await open_session(env)
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        d.desktop = "\\\\fileserver\\profiles\\alice\\Desktop"
        assert await put(d, v, "a.bin") == ("done", "\\\\fileserver\\profiles\\alice\\Desktop\\a.bin")
        await v.ws.close()
        await d.close()
    run(go())


def test_viewer_upload_with_dest_dir_does_not_ask_for_the_desktop(env):
    async def go():
        d, pc_id, data = await open_session(env)
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        d.desktop_result = {"ok": False, "error": "no_user: nobody is logged on"}
        assert await put(d, v, "a.bin", "D:\\in") == ("done", "D:\\in\\a.bin")
        assert not execs(d)
        await v.ws.close()
        await d.close()
    run(go())


def test_viewer_upload_validation(env):
    async def go():
        d, pc_id, data = await open_session(env)
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        base = {"t": "file_put", "transfer_id": str(uuid.uuid4()), "name": "x", "size": 3, "sha256": "0" * 64}
        for patch in ({"transfer_id": "nope"}, {"size": -1}, {"size": 10 ** 12}, {"sha256": "xyz"}, {"dest_dir": ""}, {"size": "3"}):
            await v.send({**base, **patch})
        await v.wait(lambda: len(v.of("error")) >= 6)
        assert not any(m["t"] == "file_put" for m in d.received)
        # out-of-order chunk aborts that upload
        tid = str(uuid.uuid4())
        await v.send({**base, "transfer_id": tid, "dest_dir": "C:\\x", "size": 10})
        await d.wait_for(lambda: tid in d.uploads)
        await v.ws.send(frames.encode_chunk(tid, 5, b"12345", True))
        await v.wait(lambda: any(m.get("transfer_id") == tid and m["ok"] is False for m in v.of("file_done")))
        await v.ws.close()
        await d.close()
    run(go())


def test_viewer_file_download_via_http_resume_token(env):
    async def go():
        d, pc_id, data = await open_session(env)
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        blob = os.urandom(300_000)
        d.files["C:\\logs\\big.log"] = blob
        await v.send({"t": "file_get", "path": "C:\\logs\\big.log"})
        await v.wait(lambda: v.of("file_ready"))
        ready = v.of("file_ready")[0]
        assert ready["name"] == "big.log" and ready["size"] == 300_000
        token = v.of("attached")[0]["resume_token"]
        async with httpx.AsyncClient() as c:
            url = f"{env.base}/viewer/download/{ready['transfer_id']}"
            assert (await c.get(url)).status_code == 404  # no resume token
            assert (await c.get(url, headers={"X-Support-Resume": "wrong"})).status_code == 404
            ok = await c.get(url, headers={"X-Support-Resume": token})
            assert ok.status_code == 200 and ok.content == blob and "big.log" in ok.headers["content-disposition"]
            assert (await c.get(url, headers={"X-Support-Resume": token})).status_code == 404  # one download
        await v.send({"t": "file_get", "path": "C:\\missing.txt"})
        await v.wait(lambda: any(m.get("ref") == "file_get" for m in v.of("error")))
        assert not list((env.settings.data_dir / "transfers").glob("*.part"))
        assert "FILE_GET | path=C:\\logs\\big.log" in env.journal()
        await v.ws.close()
        await d.close()
    run(go())


@pytest.fixture()
def uvloop_env(env_factory, monkeypatch):
    """A relay on uvloop, the loop `it-support serve` runs on."""
    with monkeypatch.context() as patched:
        patched.setattr(asyncio, "new_event_loop", uvloop.new_event_loop)  # what the harness's server thread calls
        return env_factory()


def test_an_interrupted_download_removes_its_file(uvloop_env, logged):  # noqa: F811
    env = uvloop_env  # `logged` after it: the server's start configures logging

    async def go():
        assert isinstance(env.loop, uvloop.Loop)
        d, pc_id, data = await open_session(env)
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        blob = bytes(24 * 1024 * 1024)  # far more than the socket buffers take
        d.files["C:\\logs\\big.log"] = blob
        await v.send({"t": "file_get", "path": "C:\\logs\\big.log"})
        await v.wait(lambda: v.of("file_ready"), 30)
        tid = v.of("file_ready")[0]["transfer_id"]
        token = v.of("attached")[0]["resume_token"]
        transfers = env.settings.data_dir / "transfers"
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            s.settimeout(10)
            s.connect(("127.0.0.1", env.port))
            s.sendall(f"GET /viewer/download/{tid} HTTP/1.1\r\nHost: relay\r\nX-Support-Resume: {token}\r\n\r\n"
                      "GET /healthz HTTP/1.1\r\nHost: relay\r\n\r\n".encode())  # the second one waits behind the download
            assert s.recv(1000).startswith(b"HTTP/1.1 200")
            assert list(transfers.iterdir()), "the download is over already"
            s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))  # leaving is a reset
        end = asyncio.get_running_loop().time() + 10
        while list(transfers.iterdir()):
            assert asyncio.get_running_loop().time() < end, "the file of an interrupted download stays"
            await asyncio.sleep(0.02)
        await v.ws.close()
        await d.close()
    run(go())
    assert [r.getMessage() for r in logged if r.levelno >= logging.ERROR] == []


def test_resume_and_late_joiner_snapshot(env):
    async def go():
        d, pc_id, data = await open_session(env)
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached") and len(v.tiles) >= 4)
        token = v.of("attached")[0]["resume_token"]
        await v.ws.close()
        ws = await websockets.connect(f"{env.ws_base}/viewer/ws", max_size=None)
        await ws.send(json.dumps({"t": "resume", "resume_token": token}))
        r = Viewer(ws)
        await r.wait(lambda: r.of("attached") and r.tiles)
        assert r.of("attached")[0]["resume_token"] == token
        first = frames.decode_tile(r.tiles[0])
        assert first.keyframe  # the late joiner starts from a keyframe (a canvas snapshot, or the daemon's)
        await r.ws.close()
        bad = await websockets.connect(f"{env.ws_base}/viewer/ws")
        await bad.send(json.dumps({"t": "resume", "resume_token": "nope"}))
        b = Viewer(bad)
        await b.wait(lambda: b.closed.is_set())
        assert bad.close_code == 4401
        await d.close()
    run(go())


def test_viewer_end_and_state_notifications(env):
    async def go():
        d, pc_id, data = await open_session(env)
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        await v.send({"t": "end"})
        await v.wait(lambda: any(m["state"] == "ended" for m in v.of("state")))
        assert [m for m in v.of("state") if m["state"] == "ended"][0]["reason"] == "operator_close"
        await v.wait(lambda: v.closed.is_set())
        await d.wait_for(lambda: d.stopped_by_relay)
        await d.close()
    run(go())


def test_daemon_abort_is_pushed_to_the_viewer(env):
    async def go():
        d, pc_id, data = await open_session(env)
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        await d.end_session("helper_lost")
        await v.wait(lambda: any(m["state"] == "ended" for m in v.of("state")))
        assert [m for m in v.of("state") if m["state"] == "ended"][0]["reason"] == "helper_lost"
        await d.close()
    run(go())


def test_two_viewers_both_get_tiles_and_cursor(env):
    async def go():
        d, pc_id, data = await open_session(env)
        v1 = await attach(env, ticket_of(data))
        await v1.wait(lambda: v1.of("attached"))
        v2 = await attach(env, ticket_of((await env.tool("support_session_link", {"session_id": data["session_id"]}))["data"]))
        await v2.wait(lambda: v2.of("attached") and v2.tiles)
        await d.send({"t": "cursor", "session_id": data["session_id"], "x": 11, "y": 22})
        await v1.wait(lambda: v1.of("cursor"))
        await v2.wait(lambda: v2.of("cursor"))
        assert v1.of("cursor")[0] == {"t": "cursor", "x": 11, "y": 22}
        await v1.ws.close(); await v2.ws.close()
        await d.close()
    run(go())


def test_slow_viewer_drops_tiles_and_asks_for_a_keyframe(env):
    """Unit-level: a viewer whose byte backlog is full drops only DELTA tiles (queued keyframe tiles stay), skips deltas until
    a keyframe arrives, and asks for one only when none is already in flight."""
    async def go():
        from it_support import sessions
        from it_support.sessions import Viewer as V

        class S:
            kf = 0

            def request_keyframe(self):
                S.kf += 1
        v = V(S(), "ip")
        v.offer_tile(b"\x01first", False)         # a new viewer waits for a keyframe: deltas are skipped
        assert not v.out and v.need_key
        v.offer_tile(b"\x01k0", True)
        big = b"\x01" + bytes(sessions.VIEWER_BACKLOG_BYTES // 4)
        for _ in range(3):
            v.offer_tile(big, False)
        v.send_json({"t": "state"})
        assert v.qbytes > sessions.VIEWER_BACKLOG_BYTES // 2 and S.kf == 0
        v.offer_tile(big, False)
        v.offer_tile(big, False)                   # overflow: drop queued deltas, keep the keyframe tile and control messages
        assert v.need_key and S.kf == 1 and [k for k, _ in v.out] == ["k", "j"]
        assert v.qbytes == len(b"\x01k0") and v.ntiles == 1 and v.drop_events == 1
        v.offer_tile(b"\x01delta", False)         # ignored until a keyframe
        assert len(v.out) == 2
        v.need_key_since = 0.0                     # the wait for a keyframe ran out: deltas flow again, no new request meanwhile
        for _ in range(5):
            v.offer_tile(big, False)
        assert S.kf == 1 and v.drop_events == 2 and [k for k, _ in v.out] == ["k", "j"]
        v.offer_tile(b"\x01key", True)
        assert not v.need_key and not v.key_pending and v.out[-1] == ("k", b"\x01key")
        assert v.take() == ("k", b"\x01k0") and v.ntiles == 1 and v.qbytes == len(b"\x01key")
    run(go())


def test_non_attach_first_frame_is_refused(env):
    async def go():
        ws = await websockets.connect(f"{env.ws_base}/viewer/ws")
        await ws.send(json.dumps({"t": "input", "ev": []}))
        v = Viewer(ws)
        await v.wait(lambda: v.closed.is_set())
        assert ws.close_code == 4401
    run(go())


def test_view_with_trailing_slash_redirects_to_view(env):
    async def go():
        async with httpx.AsyncClient() as c:
            r = await c.get(f"{env.base}/view/", follow_redirects=False)
            assert r.status_code in (301, 302, 307, 308) and r.headers["location"] == "../view"
            r = await c.get(f"{env.base}/view/", follow_redirects=True)
            assert r.status_code == 200 and "viewer" in r.text
            assert (await c.get(f"{env.base}/view/viewer.js")).status_code == 200
    run(go())


# ---------------------------------------------------------------- slow-viewer backlog, snapshot, trace (round 2)

class _KfSession:
    id = "s-test"

    def __init__(self):
        self.kf = 0

    def request_keyframe(self):
        self.kf += 1


def _delta(n: int) -> bytes:
    return b"\x01\x00" + bytes(n - 2)


def _key(n: int, eof: bool = True) -> bytes:
    return b"\x01" + bytes([0x01 | (0x02 if eof else 0)]) + bytes(n - 2)


def _fresh_viewer():
    async def mk():
        from it_support import sessions
        s = _KfSession()
        v = sessions.Viewer(s, "ip")
        v.offer_tile(_key(10), True)  # past the "wait for keyframe" gate
        v.take()
        return sessions, s, v
    return run(mk())


def test_overflow_never_drops_queued_keyframe_tiles():
    async def go():
        from it_support import sessions
        s = _KfSession()
        v = sessions.Viewer(s, "ip")
        keys = [_key(1000 + i) for i in range(5)]
        for k in keys:
            v.offer_tile(k, True)
        chunk = sessions.VIEWER_BACKLOG_BYTES // 3
        for _ in range(4):
            v.offer_tile(_delta(chunk), False)  # the 3rd already overflows
        assert [raw for kind, raw in v.out if kind == "k"] == keys
        assert all(kind != "b" for kind, _ in v.out)
        assert v.ntiles == 5 and v.qbytes == sum(len(k) for k in keys)
    run(go())


def test_overflow_drops_only_delta_tiles_and_keeps_json_order():
    async def go():
        from it_support import sessions
        s = _KfSession()
        v = sessions.Viewer(s, "ip")
        v.offer_tile(_key(100), True)
        v.send_json({"t": "state", "state": "active"})
        chunk = sessions.VIEWER_BACKLOG_BYTES // 2
        v.offer_tile(_delta(chunk), False)  # fits (key 100 + chunk), the next one overflows
        v.offer_tile(_delta(chunk), False)  # overflow: the queued delta and this one are dropped
        assert [k for k, _ in v.out] == ["k", "j"]
        assert v.dropped_tiles == 2 and v.drop_events == 1
        assert v.dropped_bytes == 2 * chunk
    run(go())


def test_backlog_is_bounded_by_bytes_not_count():
    async def go():
        from it_support import sessions
        s = _KfSession()
        v = sessions.Viewer(s, "ip")
        v.offer_tile(_key(10), True)
        for _ in range(5000):  # many tiny deltas stay queued while under the byte bound
            v.offer_tile(_delta(100), False)
        assert v.ntiles == 5001 and v.drop_events == 0 and v.qbytes == 10 + 5000 * 100
        v2 = sessions.Viewer(s, "ip")
        v2.offer_tile(_key(10), True)
        for _ in range(100):
            v2.offer_tile(_delta(sessions.VIEWER_BACKLOG_BYTES // 4), False)
            assert v2.qbytes <= sessions.VIEWER_BACKLOG_BYTES  # delta backlog never grows past the bound
    run(go())


def test_keyframe_requested_only_after_drop_and_only_once_in_flight():
    async def go():
        from it_support import sessions
        s = _KfSession()
        v = sessions.Viewer(s, "ip")
        v.offer_tile(_key(10), True)
        for _ in range(3):
            v.offer_tile(_delta(100), False)
        assert s.kf == 0 and v.key_requests == 0  # no drops: no request
        big = _delta(sessions.VIEWER_BACKLOG_BYTES)
        v.offer_tile(big, False)
        assert s.kf == 1 and v.key_requests == 1 and v.key_pending
        v.need_key_since = 0.0  # let deltas through again, still no keyframe in
        for _ in range(3):
            v.offer_tile(big, False)  # more drops while the request is in flight
        assert s.kf == 1 and v.drop_events >= 2
        v.offer_tile(_key(10), True)  # keyframe arrives: in-flight flag clears
        assert not v.key_pending and not v.need_key
        v.offer_tile(big, False)
        assert s.kf == 2  # a fresh drop after the keyframe asks again
    run(go())


def test_keyframe_request_repeats_after_wait_timeout():
    async def go():
        from it_support import sessions
        s = _KfSession()
        v = sessions.Viewer(s, "ip")
        v.offer_tile(_key(10), True)
        big = _delta(sessions.VIEWER_BACKLOG_BYTES)
        v.offer_tile(big, False)
        assert s.kf == 1
        v.key_requested_at -= sessions.KEYFRAME_WAIT_S + 1
        v.need_key_since = 0.0
        v.offer_tile(big, False)
        assert s.kf == 2
    run(go())


def test_stats_exposes_first_tile_latency_and_drops():
    async def go():
        from it_support import sessions
        s = _KfSession()
        v = sessions.Viewer(s, "ip")
        st = v.stats()
        for k in ("first_tile_ms", "first_keyframe_ms", "drop_events", "dropped_tiles", "dropped_bytes", "keyframe_requests",
                  "sent_tiles", "queued_bytes"):
            assert k in st
        assert st["first_tile_ms"] is None and st["drop_events"] == 0
        v.offer_tile(_key(50, eof=True), True)
        v.take()
        st = v.stats()
        assert isinstance(st["first_tile_ms"], int) and st["first_tile_ms"] >= 0
        assert isinstance(st["first_keyframe_ms"], int)
        assert st["sent_tiles"] == 1 and st["keyframe_tiles_sent"] == 1
        v.offer_tile(_delta(sessions.VIEWER_BACKLOG_BYTES), False)  # delta over bound: counted as drop
        v.offer_tile(_delta(sessions.VIEWER_BACKLOG_BYTES), False)
        st = v.stats()
        assert st["drop_events"] >= 1 and st["dropped_tiles"] >= 1 and st["dropped_bytes"] > 0 and st["keyframe_requests"] == 1
    run(go())


def test_first_tile_ms_is_set_by_the_first_tile_of_any_kind():
    async def go():
        from it_support import sessions
        s = _KfSession()
        v = sessions.Viewer(s, "ip")
        v.offer_tile(_key(50, eof=False), True)  # not end-of-frame: first tile traced, first keyframe not yet
        v.take()
        assert v.stats()["first_tile_ms"] is not None and v.stats()["first_keyframe_ms"] is None
        v.offer_tile(_key(50, eof=True), True)
        v.take()
        assert v.stats()["first_keyframe_ms"] is not None
    run(go())


def test_snapshot_offers_recorder_canvas_as_a_keyframe_tile():
    async def go():
        from it_support import sessions
        from it_support import viewer_ws

        class Rec:
            def snapshot(self):
                return b"\xff\xd8JPEG\xff\xd9", 640, 480

        class S(_KfSession):
            recorder = Rec()
            monitor = 2
        v = sessions.Viewer(S(), "ip")
        assert await viewer_ws._snapshot(S(), v) is True
        assert len(v.out) == 1 and v.out[0][0] == "k"
        t = frames.decode_tile(v.out[0][1])
        assert t.keyframe and t.eof and t.monitor == 2 and (t.x, t.y, t.w, t.h, t.screen_w, t.screen_h) == (0, 0, 640, 480, 640, 480)
        assert t.jpeg == b"\xff\xd8JPEG\xff\xd9"
        assert not v.need_key

        class Empty(_KfSession):
            recorder = type("R", (), {"snapshot": lambda self: None})()
            monitor = 0
        v2 = sessions.Viewer(Empty(), "ip")
        assert await viewer_ws._snapshot(Empty(), v2) is False and not v2.out
    run(go())


def test_snapshot_is_skipped_when_the_stream_already_gave_the_viewer_a_keyframe():
    async def go():
        from it_support import sessions
        from it_support import viewer_ws

        class Rec:
            def snapshot(self):
                return b"\xff\xd8JPEG\xff\xd9", 640, 480

        class S(_KfSession):
            recorder = Rec()
            monitor = 0
        v = sessions.Viewer(S(), "ip")
        v.offer_tile(frames.encode_tile(frames.Tile(frames.FLAG_KEYFRAME, 0, 1, 0, 0, 64, 64, 640, 480, b"\xff\xd8K\xff\xd9")), True)
        assert not v.need_key
        assert await viewer_ws._snapshot(S(), v) is False  # an older canvas must not be queued behind a live keyframe
        assert len(v.out) == 1
    run(go())


def test_first_viewer_gets_the_snapshot_immediately_on_attach(env):
    async def go():
        from conftest import FakeRecorder
        d, pc_id, data = await open_session(env)
        await d.wait_for(lambda: FakeRecorder.instances and FakeRecorder.instances[-1].tiles)
        rec = FakeRecorder.instances[-1]
        known = {t.jpeg for t in rec.tiles}
        snap_jpegs = lambda: known | {t.jpeg for t in rec.tiles}  # noqa: E731
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached") and v.tiles)
        first = frames.decode_tile(v.tiles[0])
        assert first.keyframe and first.eof and first.seq == 0 and (first.x, first.y) == (0, 0)
        assert first.jpeg in snap_jpegs()  # the recorder's canvas, not a daemon tile (those carry non-zero seq/positions)
        # and it is the FIRST frame of the stream, i.e. before the restarted stream could deliver
        assert v.msgs[0]["t"] == "attached"
        await v.ws.close()
        await d.close()
    run(go())


# ---------------------------------------------------------------- recorder limits: refused tiles and monitor switches

async def open_quiet(env, **dkw):
    """A session whose PC streams nothing by itself: the test sends the tiles."""
    d, pc_id = await new_daemon(env, **dkw)
    d.stream_allowed = False
    await d.connect()
    r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "viewer tests", "kind": "manual"})
    assert not r["isError"], r["text"]
    return d, pc_id, r["data"]


async def send_png_as_tile(d, seq: int) -> None:
    await d.ws.send(frames.encode_tile(frames.Tile(3, 0, seq, 0, 0, 64, 64, 640, 360, png(64, 64))))


def refusal_lines(caplog, sid: str) -> list[str]:
    """Relay log lines about refused tiles of this session, without the session id."""
    return [m.replace(sid, "") for m in (r.getMessage() for r in caplog.records)
            if sid in m and ("refused" in m or "JPEG" in m)]


def test_a_tile_that_is_not_a_jpeg_is_neither_recorded_nor_shown(env_factory, caplog):
    env = env_factory(settings={"stream_start_s": 60.0})
    caplog.set_level(logging.INFO, logger="support")

    async def go():
        d, pc_id, data = await open_quiet(env)
        sid = data["session_id"]
        rec = env.relay.sessions.get(sid).recorder
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"), 20)
        seqs = lambda: {frames.decode_tile(t).seq for t in v.tiles}  # noqa: E731
        await d.send_tile(seq=1)
        await v.wait(lambda: 1 in seqs(), 20)
        refused = set(range(101, 108))
        for seq in sorted(refused):
            await send_png_as_tile(d, seq)
        await d.send_tile(seq=2)
        await v.wait(lambda: 2 in seqs(), 20)
        assert not refused & seqs() and not refused & {t.seq for t in rec.tiles}
        await d.wait_for(lambda: refused <= {m["seq"] for m in d.acks_seen}, 20)  # its frame is acked all the same
        assert all(m["session_id"] == sid for m in d.acks_seen if m["seq"] in refused)
        assert env.relay.sessions.get(sid).state == "active"
        assert len(refusal_lines(caplog, sid)) == 1
        assert not (await env.tool("support_session_close", {"session_id": sid}))["isError"]
        lines = refusal_lines(caplog, sid)
        assert len(lines) == 2 and re.search(r"\b7\b", lines[1]), lines
        await v.ws.close()
        await d.close()
    run(go())


def test_refused_tiles_alone_do_not_count_as_a_screen_stream(env_factory):
    env = env_factory(settings={"stream_start_s": 3.0})

    async def go():
        d, pc_id, data = await open_quiet(env)
        s = env.relay.sessions.get(data["session_id"])
        await send_png_as_tile(d, 101)
        await d.wait_for(lambda: any(m["seq"] == 101 for m in d.acks_seen), 20)
        assert s.first_tile_at is None
        await asyncio.wait_for(env.on_relay_loop(s.ended.wait), 30)
        assert s.end_reason == "no_screen_stream"
        await d.close()
    run(go())


def test_a_switch_to_a_monitor_that_cannot_be_recorded_is_refused(env_factory):
    env = env_factory(settings={"stream_start_s": 60.0})
    monitors = [{"i": 0, "x": 0, "y": 0, "w": 640, "h": 360, "primary": True},
                {"i": 1, "x": 640, "y": 0, "w": 10000, "h": 5000, "primary": False},
                {"i": 2, "x": 10640, "y": 0, "w": 800, "h": 600, "primary": False}]

    async def go():
        d, pc_id, data = await open_quiet(env, monitors=monitors)
        s = env.relay.sessions.get(data["session_id"])
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"), 20)
        quality = s.quality

        async def switch(monitor, q):
            await v.send({"t": "screen_config", "monitor": monitor, "quality": q})

        await d.wait_for(lambda: d.screen_configs and d.screen_configs[-1]["fps_max"] == 15, 20)
        journal = env.journal()
        await switch(1, 33)
        await v.wait(lambda: len(v.of("error")) == 1, 20)
        s.recorder.fits_result = False
        await switch(2, 34)
        await v.wait(lambda: len(v.of("error")) == 2, 20)
        assert [(e["reason"], e["ref"], e["monitor"]) for e in v.of("error")] == [("screen_too_large", "screen_config", 0), ("relay_busy", "screen_config", 0)]
        assert (s.state, s.monitor, s.quality, s.recorder.monitor) == ("active", 0, quality, 0)
        assert env.journal() == journal
        await switch(0, 44)  # the current monitor needs no room
        await d.wait_for(lambda: d.screen_configs[-1]["quality"] == 44, 20)
        assert not any(c["monitor"] != 0 or c["quality"] in (33, 34) for c in d.screen_configs)
        s.recorder.fits_result = True
        await switch(2, 45)
        await d.wait_for(lambda: d.screen_configs[-1]["monitor"] == 2, 20)
        assert s.monitor == 2 and s.recorder.monitor == 2 and len(v.of("error")) == 2
        await v.ws.close()
        await d.close()
    run(go())
