# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The journal of an agent's file transfer and of a viewer download (PROTOCOL.md): every FILE_GET / FILE_PUT start line gets exactly one
result line, whatever ends the transfer; when a place leaves or a session ends, it is written before PARTICIPANT_LEAVE / SESSION_END."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import shutil
from types import SimpleNamespace

import pytest

from conftest import MEMBERS, OP_ALICE, OP_BOB, run
from it_support import file_links, mcp_tools, ops, private_files, recorder, storage, viewer_ws
from it_support.journal import JournalError, quote_value
from it_support.sessions import LINE_PC_OFFLINE, LINE_PLACE_LEFT, LINE_SESSION_ENDED, LINE_UNEXPECTED
from it_support.tunnel import TunnelClosed
from test_jobs_limits_spec import Usage, fake_disks
from test_multi_operator import two
from test_prelogin_raw import until
from test_tools import session, tmp_slot
from test_viewer import attach, ticket_of
from test_viewer_files import HeldPulls, errors, watching
from test_viewer_sender import closed_with, session_of
from test_viewer_upload_result import before_the_end, end_session, rows

ALICE, BOB = MEMBERS[OP_ALICE], MEMBERS[OP_BOB]
PATH = "C:\\data\\report.txt"  # the fake PC has it
BODY = b"hello report"
SHA = hashlib.sha256(BODY).hexdigest()
DEST = "C:\\drop\\tool.exe"
SOURCE = b"MZ tool"
MISSING = "not_found: no such file"
EXISTS = "exists: file exists"
DISK = "cannot write the tmp slot (OSError)"
UNEXPECTED = "text-of-the-unexpected-error"
TOOL_EVENT = {"pull": "FILE_GET", "push": "FILE_PUT"}


@pytest.fixture()
def env(env_factory):
    """Sessions here may stay without a screen stream for as long as a test takes."""
    return env_factory(settings={"stream_start_s": 60.0})


# ------------------------------------------------------------------ the journal

def lines_of(env, sid: str, event: str) -> list[list[str]]:
    return [r for r in rows(env, sid) if r[3] == event]


def one_result(env, sid: str, event: str, name: str = ALICE) -> list[str]:
    """Exactly one start line and one result line; returns the result line."""
    got = lines_of(env, sid, event)
    assert len(got) == 2, got
    start, result = got
    assert " via=" in start[4] and " result=" not in start[4], got
    assert " result=" in result[4] and result[2] == name and start[2] == name, got
    return result


def failed(path: str, error: str) -> str:
    return f"path={quote_value(path)} result=error error={quote_value(error)}"


def says(r: dict, error: str) -> bool:
    """An agent's answer to the PC's error "<code>: <detail>": the code is plain, the detail is marked as data."""
    code, _, detail = error.partition(": ")
    return r["isError"] and r["text"].startswith(f"Tool Access Error: {code}: ") and detail in r["text"]


def got_ok() -> str:
    return f"path={quote_value(PATH)} size={len(BODY)} sha256={SHA} result=ok"


def put_ok() -> str:
    return f"path={quote_value(DEST)} result=ok"


# ------------------------------------------------------------------ calls and files

def source(env, user: str = OP_ALICE) -> str:
    (tmp_slot(env, user) / "tool.exe").write_bytes(SOURCE)
    return f"storage/tmp/{user}/tool.exe"


def args_of(env, tool: str, sid: str, user: str = OP_ALICE) -> dict:
    if tool == "pull":
        return {"session_id": sid, "path": PATH}
    return {"session_id": sid, "file_path": source(env, user), "dest_path": DEST}


async def call(env, tool: str, sid: str, user: str = OP_ALICE) -> dict:
    return await env.tool(f"support_file_{tool}", args_of(env, tool, sid, user), user=user)


async def direct(env, tool: str, sid: str, cancel_when=None):
    """The tool's handler on the relay's loop, so that the test sees what it raises; cancelled once `cancel_when()` holds."""
    args = args_of(env, tool, sid)

    async def go():
        s = env.relay.sessions.get(sid)
        c = mcp_tools.Ctx(env.relay, next(iter(s.participants.values())).operator, None)
        task = asyncio.create_task(mcp_tools.HANDLERS[f"support_file_{tool}"](c, args))
        if cancel_when is not None:
            await until(cancel_when)
            task.cancel()
        return await task
    return await env.on_relay_loop(go)


def pulled(env) -> list:
    """Files the relay kept for an agent's download (the source of a push is not one)."""
    return [p for p in (env.root / "storage" / "tmp").rglob("*") if p.is_file() and p.name != "tool.exe"]


def transfers(env) -> list:
    tdir = env.settings.data_dir / "transfers"
    return list(tdir.iterdir()) if tdir.exists() else []


def hold_answer(d, kind: str) -> tuple:
    """The PC does not answer requests of this kind until `release()`: (what it holds, release)."""
    real, held = d._res, []

    async def res(req, ok=True, **fields):
        if req["t"] == kind:
            held.append((req, ok, fields))
            return
        await real(req, ok, **fields)
    d._res = res

    async def release():
        for req, ok, fields in held:
            await real(req, ok, **fields)
    return held, release


def break_source(monkeypatch, exc: BaseException) -> None:
    """The source of a push is read once for its hash; the read for the upload, after the start line, raises `exc`."""
    real, reads = storage.SourceFile.chunks, []

    def chunks(self, *args, **kwargs):
        reads.append(1)
        if len(reads) > 1:
            raise exc
        yield from real(self, *args, **kwargs)
    monkeypatch.setattr(storage.SourceFile, "chunks", chunks)


# ------------------------------------------------------------------ agent pull

def test_a_pull_that_works_has_one_ok_line(env):
    async def go():
        d, _, sid = await session(env)
        r = await call(env, "pull", sid)
        assert not r["isError"], r["text"]
        assert one_result(env, sid, "FILE_GET")[4] == got_ok()
        await d.close()
    run(go())


def test_a_pull_that_the_pc_refuses_has_one_line(env):
    async def go():
        d, _, sid = await session(env)
        d.files.clear()
        r = await call(env, "pull", sid)
        assert says(r, MISSING), r["text"]
        assert one_result(env, sid, "FILE_GET")[4] == failed(PATH, MISSING)
        assert pulled(env) == []
        await d.close()
    run(go())


def test_a_pull_whose_transfer_breaks_has_one_line(env):
    async def go():
        d, _, sid = await session(env)
        d.file_get_script = {"chunks": [(5, b"abc", True)]}
        r = await call(env, "pull", sid)
        assert r["isError"] and "transfer failed" in r["text"], r["text"]
        line = one_result(env, sid, "FILE_GET")[4]
        assert line.startswith(f'path={quote_value(PATH)} result=error error="transfer failed: '), line
        assert pulled(env) == []
        await d.close()
    run(go())


@pytest.mark.parametrize("step", ["__init__", "write", "commit"], ids=["at_start", "during_write", "at_commit"])
def test_a_pull_with_a_storage_error_has_one_line(env, monkeypatch, step):
    async def go():
        d, _, sid = await session(env)

        def broken(*args, **kwargs):
            raise storage.StorageError(DISK)
        monkeypatch.setattr(storage.TmpWriter, step, broken)
        r = await call(env, "pull", sid)
        assert r["isError"] and DISK in r["text"], r["text"]
        error = f"transfer failed: {DISK}" if step == "write" else DISK  # a chunk that cannot be written fails the transfer
        assert one_result(env, sid, "FILE_GET")[4] == failed(PATH, error)
        assert pulled(env) == []
        await d.close()
    run(go())


@pytest.mark.parametrize("tool", ["pull", "push"])
def test_a_cancelled_call_has_one_line(env, tool):
    async def go():
        d, _, sid = await session(env)
        held, release = hold_answer(d, "file_get" if tool == "pull" else "file_put")
        with pytest.raises(asyncio.CancelledError):
            await direct(env, tool, sid, cancel_when=lambda: held)
        await release()  # the PC's late word changes nothing
        path = PATH if tool == "pull" else DEST
        assert one_result(env, sid, TOOL_EVENT[tool])[4] == failed(path, "cancelled")
        assert pulled(env) == []
        await d.close()
    run(go())


def test_a_pull_that_raises_an_unexpected_exception_has_one_line(env, monkeypatch):
    async def go():
        d, _, sid = await session(env)

        async def broken(*args, **kwargs):
            raise KeyError(UNEXPECTED)
        monkeypatch.setattr(ops, "pull", broken)
        with pytest.raises(KeyError):
            await direct(env, "pull", sid)
        assert one_result(env, sid, "FILE_GET")[4] == failed(PATH, LINE_UNEXPECTED)
        assert UNEXPECTED not in env.journal() and pulled(env) == []
        await d.close()
    run(go())


# ------------------------------------------------------------------ agent pull: the reserve of the storage disk

BIG = os.urandom(600_000)  # three chunks


def reserve(env) -> int:
    return recorder.reserve_mb(env.settings.min_free_mb) << 20


def asked(d) -> list:
    """The `file_get` requests that reached the PC."""
    return [m for m in d.received if m.get("t") == "file_get"]


def disk_after_the_first_bytes(env, monkeypatch, then) -> None:
    """The storage disk has plenty of room until bytes of a pull are on it; from then on `then` (free bytes, or an exception)."""
    root, real = str(env.root / "storage"), shutil.disk_usage

    def disk_usage(path):
        if not os.path.abspath(path).startswith(root):
            return real(path)
        written = False
        with contextlib.suppress(FileNotFoundError):
            written = any(p.stat().st_size for p in (env.root / "storage" / "tmp").rglob("*.part"))
        free = then if written else 1 << 39
        if isinstance(free, Exception):
            raise free
        return Usage(1 << 40, (1 << 40) - free, free)
    monkeypatch.setattr(shutil, "disk_usage", disk_usage)


def send_big(d, order: str) -> None:
    """The PC has BIG at PATH. ``chunks-first``: its chunks come before the res, so the stated size is not known in time."""
    d.files[PATH] = BIG
    if order == "chunks-first":
        step = 262144
        d.file_get_script = {"chunks": [(i, BIG[i:i + step], i + step >= len(BIG)) for i in range(0, len(BIG), step)]}


def test_a_pull_on_a_low_disk_does_not_ask_the_pc(env, monkeypatch):
    async def go():
        d, _, sid = await session(env)
        fake_disks(monkeypatch, {str(env.root / "storage"): reserve(env) + file_links.SPACE_EVERY - 1})
        r = await call(env, "pull", sid)
        assert r["isError"] and r["text"].startswith("Tool Access Error: low_disk: "), r["text"]
        assert asked(d) == [] and pulled(env) == []
        line = one_result(env, sid, "FILE_GET")[4]
        assert line.startswith(f"path={quote_value(PATH)} result=error error=") and "low_disk: " in line, line
        await d.close()
    run(go())


def test_a_pull_with_just_enough_room_is_made(env, monkeypatch):
    async def go():
        d, _, sid = await session(env)
        monkeypatch.setattr(file_links, "MAX_KEPT_FILES", 0)  # the ceiling of uploads is not for pulled files
        monkeypatch.setattr(file_links, "MAX_KEPT_SIZES", 0)
        fake_disks(monkeypatch, {str(env.root / "storage"): reserve(env) + file_links.SPACE_EVERY})
        r = await call(env, "pull", sid)
        assert not r["isError"], r["text"]
        assert (env.root / r["data"]["executor_path"]).read_bytes() == BODY
        assert one_result(env, sid, "FILE_GET")[4] == got_ok()
        await d.close()
    run(go())


@pytest.mark.parametrize("order", ["res-first", "chunks-first"])
def test_a_pull_that_runs_the_disk_low_leaves_no_part_file(env, monkeypatch, order):
    async def go():
        d, _, sid = await session(env)
        monkeypatch.setattr(file_links, "SPACE_EVERY", 100_000)
        send_big(d, order)
        disk_after_the_first_bytes(env, monkeypatch, reserve(env) - 1)
        r = await call(env, "pull", sid)
        assert r["isError"] and r["text"].startswith("Tool Access Error: low_disk: "), r["text"]
        assert asked(d) and pulled(env) == []
        line = one_result(env, sid, "FILE_GET")[4]
        assert line.startswith(f"path={quote_value(PATH)} result=error error=") and "low_disk: " in line, line
        await d.close()
    run(go())


def test_a_pull_whose_stated_size_does_not_fit_is_refused_before_its_bytes(env, monkeypatch):
    async def go():
        d, _, sid = await session(env)
        monkeypatch.setattr(file_links, "SPACE_EVERY", 1000)
        monkeypatch.setattr(ops, "TRANSFER_TIMEOUT_S", 5.0)  # without the look at the stated size the pull would wait for chunks
        d.files[PATH] = BIG
        d.file_get_script = {"chunks": []}
        fake_disks(monkeypatch, {str(env.root / "storage"): reserve(env) + 1000})
        r = await call(env, "pull", sid)
        assert r["isError"] and r["text"].startswith("Tool Access Error: low_disk: "), r["text"]
        assert asked(d) and pulled(env) == []
        line = one_result(env, sid, "FILE_GET")[4]
        assert line.startswith(f"path={quote_value(PATH)} result=error error=") and "low_disk: " in line, line
        await d.close()
    run(go())


def test_the_last_look_of_a_pull_asks_only_for_what_is_still_to_come(env, monkeypatch):
    async def go():
        d, _, sid = await session(env)
        monkeypatch.setattr(file_links, "SPACE_EVERY", 500_000)
        send_big(d, "res-first")
        real = d._send_chunks

        async def later(transfer_id, data):
            await asyncio.sleep(0.2)  # so the relay has the stated size before the first chunk
            await real(transfer_id, data)
        monkeypatch.setattr(d, "_send_chunks", later)
        disk_after_the_first_bytes(env, monkeypatch, reserve(env) + 100_000)  # 600000 bytes: the look after 524288 needs 75712
        r = await call(env, "pull", sid)
        assert not r["isError"], r["text"]
        assert (env.root / r["data"]["executor_path"]).read_bytes() == BIG
        await d.close()
    run(go())


@pytest.mark.parametrize("order", ["res-first", "chunks-first"])
def test_a_large_pull_on_a_disk_with_room_is_not_affected(env, monkeypatch, order):
    async def go():
        d, _, sid = await session(env)
        monkeypatch.setattr(file_links, "SPACE_EVERY", 100_000)
        send_big(d, order)
        fake_disks(monkeypatch, {str(env.root / "storage"): reserve(env) + 10_000_000})
        r = await call(env, "pull", sid)
        assert not r["isError"], r["text"]
        assert (env.root / r["data"]["executor_path"]).read_bytes() == BIG
        await d.close()
    run(go())


@pytest.mark.parametrize("when", ["before", "midway"])
def test_a_pull_whose_free_space_cannot_be_measured_is_a_storage_error(env, monkeypatch, when):
    async def go():
        d, _, sid = await session(env)
        monkeypatch.setattr(file_links, "SPACE_EVERY", 100_000)
        send_big(d, "res-first")
        if when == "before":
            fake_disks(monkeypatch, {str(env.root / "storage"): OSError("gone")})
        else:
            disk_after_the_first_bytes(env, monkeypatch, OSError("gone"))
        r = await call(env, "pull", sid)
        assert r["isError"] and "cannot measure the free space" in r["text"] and "low_disk" not in r["text"], r["text"]
        assert bool(asked(d)) == (when == "midway") and pulled(env) == []
        line = one_result(env, sid, "FILE_GET")[4]
        assert "result=error" in line and "cannot measure the free space" in line, line
        await d.close()
    run(go())


# ------------------------------------------------------------------ agent push

def test_a_push_that_works_has_one_ok_line(env):
    async def go():
        d, _, sid = await session(env)
        r = await call(env, "push", sid)
        assert not r["isError"], r["text"]
        assert one_result(env, sid, "FILE_PUT")[4] == put_ok()
        await d.close()
    run(go())


def test_a_push_into_the_protected_folder_says_so_in_its_one_line(env):
    async def go():
        d, _, sid = await session(env)
        r = await env.tool("support_file_push", {"session_id": sid, "file_path": source(env)})
        assert not r["isError"] and r["data"]["folder"] == "protected", r["text"]
        assert one_result(env, sid, "FILE_PUT")[4] == f"path={quote_value(r['data']['path'])} result=ok folder=protected"
        await d.close()
    run(go())


def test_a_push_that_the_pc_refuses_has_one_line(env):
    async def go():
        d, _, sid = await session(env)
        d.put_error = {"error": EXISTS}
        r = await call(env, "push", sid)
        assert says(r, EXISTS), r["text"]
        assert one_result(env, sid, "FILE_PUT")[4] == failed(DEST, EXISTS)
        await d.close()
    run(go())


def test_a_push_whose_source_cannot_be_read_has_one_line(env, monkeypatch):
    async def go():
        d, _, sid = await session(env)
        text = "cannot read the source file"
        break_source(monkeypatch, storage.StorageError(text))
        r = await call(env, "push", sid)
        assert r["isError"] and text in r["text"], r["text"]
        assert one_result(env, sid, "FILE_PUT")[4] == failed(DEST, text)
        await d.close()
    run(go())


def test_a_push_whose_source_read_fails_on_disk_has_one_line(env, monkeypatch):
    async def go():
        d, _, sid = await session(env)
        real_open, opened = storage.SourceFile.open_fd, []

        def open_fd(self):
            opened.append(1)
            return real_open(self)

        def read(fd, n):
            if len(opened) > 1:  # the read for the upload, after the one for the hash
                raise OSError(5, UNEXPECTED)
            return os.read(fd, n)
        monkeypatch.setattr(storage.SourceFile, "open_fd", open_fd)
        monkeypatch.setattr(storage, "os", SimpleNamespace(**{**vars(os), "read": read}))
        text = "cannot read the file (OSError)"
        r = await call(env, "push", sid)
        assert r["isError"] and text in r["text"], r["text"]
        assert one_result(env, sid, "FILE_PUT")[4] == failed(DEST, text)
        assert UNEXPECTED not in env.journal()
        await d.close()
    run(go())


def test_a_push_that_raises_an_unexpected_exception_has_one_line(env, monkeypatch):
    async def go():
        d, _, sid = await session(env)
        break_source(monkeypatch, KeyError(UNEXPECTED))
        with pytest.raises(KeyError):
            await direct(env, "push", sid)
        assert one_result(env, sid, "FILE_PUT")[4] == failed(DEST, LINE_UNEXPECTED)
        assert UNEXPECTED not in env.journal()
        await d.close()
    run(go())


# ------------------------------------------------------------------ a place leaves, a session ends

ENDINGS = {"operator": LINE_SESSION_ENDED, "pc": LINE_SESSION_ENDED, "tunnel_loss": LINE_PC_OFFLINE, "leave": LINE_PLACE_LEFT}


async def leave(env, sid: str) -> None:
    r = await env.tool("support_session_close", {"session_id": sid}, user=OP_BOB)
    assert not r["isError"], r["text"]
    await until(lambda: lines_of(env, sid, "PARTICIPANT_LEAVE"))


def stands_before(env, sid: str, how: str, line: list[str]) -> None:
    if how != "leave":
        before_the_end(env, sid, line)
        return
    all_rows = rows(env, sid)
    (left,) = lines_of(env, sid, "PARTICIPANT_LEAVE")
    assert left[2] == BOB and all_rows.index(line) < all_rows.index(left), all_rows


@pytest.mark.parametrize("how", list(ENDINGS))
@pytest.mark.parametrize("tool", ["pull", "push"])
def test_a_transfer_under_way_has_its_line_before_the_place_is_gone(env, tool, how):
    async def go():
        if how == "leave":
            d, _pc, a, _b = await two(env, alice_kind="ai", bob_kind="ai")
            sid, user, name = a["session_id"], OP_BOB, BOB
        else:
            d, _, sid = await session(env)
            user, name = OP_ALICE, ALICE
        held, release = hold_answer(d, "file_get" if tool == "pull" else "file_put")
        task = asyncio.create_task(call(env, tool, sid, user))
        await until(lambda: held)
        if how == "leave":
            await leave(env, sid)
        else:
            await end_session(how, env, d, None, sid)
        path, text = PATH if tool == "pull" else DEST, ENDINGS[how]
        line = one_result(env, sid, TOOL_EVENT[tool], name)  # written already, while the call still waits
        assert line[4] == failed(path, text)
        stands_before(env, sid, how, line)
        if how != "tunnel_loss":
            await release()  # the PC says ok, too late
        r = await task
        assert r["isError"] and text in r["text"], r["text"]
        assert one_result(env, sid, TOOL_EVENT[tool], name) == line
        stands_before(env, sid, how, line)
        assert pulled(env) == []
        await d.close()
    run(go())


def answered(d, kind: str) -> list:
    """Grows once the PC has sent its answer to a request of this kind."""
    real, sent = d._res, []

    async def res(req, ok=True, **fields):
        await real(req, ok, **fields)
        if req["t"] == kind:
            sent.append(req)
    d._res = res
    return sent


@pytest.mark.parametrize("answer", ["ok", "error"])
def test_a_push_the_pc_has_answered_when_the_session_ends_keeps_that_answer(env, monkeypatch, answer):
    async def go():
        d, _, sid = await session(env)
        if answer == "error":
            d.put_error = {"error": EXISTS}
        s = env.relay.sessions.get(sid)
        real, gate = s.tunnel.send_bytes, asyncio.Event()

        async def held(data):
            await real(data)  # the PC has the file, the send has not returned yet
            await gate.wait()
        monkeypatch.setattr(s.tunnel, "send_bytes", held)
        sent = answered(d, "file_put")
        task = asyncio.create_task(call(env, "push", sid))
        await until(lambda: sent)
        await end_session("pc", env, d, None, sid)  # on the same socket: the relay reads the answer first
        want = put_ok() if answer == "ok" else failed(DEST, EXISTS)
        line = one_result(env, sid, "FILE_PUT")
        assert line[4] == want
        before_the_end(env, sid, line)
        env.loop.call_soon_threadsafe(gate.set)
        r = await task
        assert r["isError"] == (answer == "error"), r["text"]
        if answer == "error":
            assert says(r, EXISTS), r["text"]
        assert one_result(env, sid, "FILE_PUT") == line
        await d.close()
    run(go())


@pytest.mark.parametrize("answer", ["ok", "error"])
def test_a_push_the_pc_has_answered_before_its_held_send_fails_keeps_that_answer(env, monkeypatch, answer):
    async def go():
        d, _, sid = await session(env)
        if answer == "error":
            d.put_error = {"error": EXISTS}
        s = env.relay.sessions.get(sid)
        real, gate = s.tunnel.send_bytes, asyncio.Event()

        async def held(data):
            await real(data)
            await gate.wait()
            raise TunnelClosed("PC is offline (tunnel closed)")
        monkeypatch.setattr(s.tunnel, "send_bytes", held)
        sent = answered(d, "file_put")
        task = asyncio.create_task(call(env, "push", sid))
        await until(lambda: sent)
        await end_session("pc", env, d, None, sid)  # on the same socket: the relay reads the answer first
        env.loop.call_soon_threadsafe(gate.set)
        r = await task
        if answer == "ok":
            assert not r["isError"], r["text"]
        else:
            assert says(r, EXISTS), r["text"]
        assert one_result(env, sid, "FILE_PUT")[4] == (put_ok() if answer == "ok" else failed(DEST, EXISTS))
        await d.close()
    run(go())


def test_a_pull_the_pc_has_refused_when_the_session_ends_keeps_that_answer(env, monkeypatch):
    async def go():
        d, _, sid = await session(env)
        d.files.clear()
        s = env.relay.sessions.get(sid)
        real, gate = s.tunnel.send_json, asyncio.Event()

        async def held(obj):
            await real(obj)
            if obj.get("t") == "file_get":
                await gate.wait()
        monkeypatch.setattr(s.tunnel, "send_json", held)
        sent = answered(d, "file_get")
        task = asyncio.create_task(call(env, "pull", sid))
        await until(lambda: sent)
        await end_session("pc", env, d, None, sid)
        line = one_result(env, sid, "FILE_GET")
        assert line[4] == failed(PATH, MISSING)
        before_the_end(env, sid, line)
        env.loop.call_soon_threadsafe(gate.set)
        r = await task
        assert says(r, MISSING), r["text"]
        assert one_result(env, sid, "FILE_GET") == line and pulled(env) == []
        await d.close()
    run(go())


# ------------------------------------------------------------------ viewer download

async def download(v, p) -> None:
    """One download through the viewer, until the relay is done with it."""
    await v.send({"t": "file_get", "path": PATH})
    await v.wait(lambda: v.of("file_ready") or errors(v, "file_get"), 10)
    await until(lambda: p.pulling == 0)


def test_a_viewer_download_that_works_has_one_ok_line(env):
    async def go():
        d, data, v, p = await watching(env)
        await download(v, p)
        assert v.of("file_ready") and not errors(v, "file_get")
        assert one_result(env, data["session_id"], "FILE_GET")[4] == got_ok()
        await v.ws.close()
        await d.close()
    run(go())


def test_a_viewer_download_that_the_pc_refuses_has_one_line(env):
    async def go():
        d, data, v, p = await watching(env)
        d.files.clear()
        await download(v, p)
        assert errors(v, "file_get") == [MISSING]
        assert one_result(env, data["session_id"], "FILE_GET")[4] == failed(PATH, MISSING)
        assert transfers(env) == []
        await v.ws.close()
        await d.close()
    run(go())


@pytest.mark.parametrize("step", ["folder", "write"])
def test_a_viewer_download_with_a_disk_error_has_one_line(env, monkeypatch, step):
    async def go():
        d, data, v, p = await watching(env)
        if step == "folder":
            real_dirs = private_files.make_private_dirs

            def make_private_dirs(path, *args, **kwargs):
                if str(path).endswith("transfers"):
                    raise OSError(UNEXPECTED)
                return real_dirs(path, *args, **kwargs)
            monkeypatch.setattr(private_files, "make_private_dirs", make_private_dirs)
        else:
            real_pull = ops.pull

            def full(data):
                raise OSError(UNEXPECTED)

            async def pull(s, path, sink, max_bytes, line=None):
                return await real_pull(s, path, full, max_bytes, line=line)
            monkeypatch.setattr(ops, "pull", pull)
        await download(v, p)
        text = "relay storage error (OSError)"
        assert errors(v, "file_get") == [text]
        assert one_result(env, data["session_id"], "FILE_GET")[4] == failed(PATH, text)
        assert transfers(env) == [] and UNEXPECTED not in env.journal()
        await v.ws.close()
        await d.close()
    run(go())


@pytest.mark.parametrize("error, text", [(asyncio.CancelledError(), "cancelled"), (KeyError(UNEXPECTED), LINE_UNEXPECTED)],
                         ids=["cancelled", "an_unexpected_exception"])
def test_a_viewer_download_cut_off_by_an_exception_has_one_line(env, monkeypatch, error, text):
    async def go():
        pulls = HeldPulls(env, monkeypatch)
        d, data, v, p = await watching(env)
        await v.send({"t": "file_get", "path": PATH})
        await until(lambda: PATH in pulls.waiting)
        pulls.finish(PATH, error)
        if isinstance(error, KeyError):
            await closed_with(v, 1011)
        await until(lambda: p.pulling == 0)
        assert one_result(env, data["session_id"], "FILE_GET")[4] == failed(PATH, text)
        assert transfers(env) == [] and UNEXPECTED not in env.journal()
        await v.ws.close()
        await d.close()
    run(go())


@pytest.mark.parametrize("how", list(ENDINGS))
def test_a_viewer_download_under_way_has_its_line_before_the_place_is_gone(env, how):
    async def go():
        if how == "leave":
            d, _pc, _a, b = await two(env)
            sid, name = b["session_id"], BOB
            v = await attach(env, ticket_of(b))
            await v.wait(lambda: v.of("attached"), 10)
            p = session_of(env, b).participants[v.of("attached")[0]["participant_id"]]
        else:
            d, data, v, p = await watching(env)
            sid, name = data["session_id"], ALICE
        held, release = hold_answer(d, "file_get")
        await v.send({"t": "file_get", "path": PATH})
        await until(lambda: held)
        if how == "leave":
            await leave(env, sid)
        else:
            await end_session(how, env, d, v, sid)
        line = one_result(env, sid, "FILE_GET", name)
        assert line[4] == failed(PATH, ENDINGS[how])
        stands_before(env, sid, how, line)
        if how != "tunnel_loss":
            await release()
        await until(lambda: p.pulling == 0)
        assert one_result(env, sid, "FILE_GET", name) == line
        stands_before(env, sid, how, line)
        assert not v.of("file_ready") and not p.downloads and transfers(env) == []
        await v.ws.close()
        await d.close()
    run(go())


@pytest.mark.parametrize("how", ["operator", "leave"])
def test_a_viewer_download_that_starts_after_the_place_is_gone_writes_no_line(env, how):
    async def go():
        if how == "leave":
            d, _pc, _a, b = await two(env)
            sid = b["session_id"]
            v = await attach(env, ticket_of(b))
            await v.wait(lambda: v.of("attached"), 10)
            s = session_of(env, b)
            p = s.participants[v.of("attached")[0]["participant_id"]]
            await leave(env, sid)
        else:
            d, data, v, p = await watching(env)
            sid = data["session_id"]
            s = session_of(env, data)
            await end_session(how, env, d, v, sid)
        got: list[dict] = []
        late = SimpleNamespace(participant=p, send_json=got.append)

        async def start():
            p.pulling += 1  # as the reader does before it spawns the download
            await viewer_ws._file_get(env.relay, s, late, PATH)
        await env.on_relay_loop(start)
        assert [(m["ref"], m["reason"]) for m in got] == [("file_get", LINE_SESSION_ENDED)] and p.pulling == 0
        assert lines_of(env, sid, "FILE_GET") == [] and transfers(env) == []
        await v.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ a result line that cannot be written

def refuse_results(env, monkeypatch) -> list[str]:
    """The journal takes every line but the result of a transfer; returns what it refused."""
    real, refused = env.relay.journal.append, []

    def append(pc_name, pc_id, session_id, operator, event, detail="", **kw):
        if event in ("FILE_GET", "FILE_PUT") and " result=" in detail:
            refused.append(detail)
            raise JournalError("journal not writable (OSError)")
        return real(pc_name, pc_id, session_id, operator, event, detail, **kw)
    monkeypatch.setattr(env.relay.journal, "append", append)
    return refused


async def ended_by_the_journal(env, s, refused: list[str]) -> None:
    await until(lambda: s.state == "ended" and lines_of(env, s.id, "SESSION_END"))
    assert s.end_reason == "journal_failed" and len(refused) == 1, (s.end_reason, refused)
    before_the_end(env, s.id)


@pytest.mark.parametrize("answer", ["ok", "error"])
@pytest.mark.parametrize("tool", ["pull", "push"])
def test_an_agent_transfer_whose_line_cannot_be_written_keeps_its_answer(env, monkeypatch, tool, answer):
    async def go():
        d, _, sid = await session(env)
        text = MISSING if tool == "pull" else EXISTS
        if answer == "error":
            d.files.clear()
            d.put_error = {"error": EXISTS}
        s = env.relay.sessions.get(sid)
        refused = refuse_results(env, monkeypatch)
        r = await call(env, tool, sid)
        assert r["isError"] == (answer == "error"), r["text"]
        if answer == "error":
            assert says(r, text), r["text"]
        elif tool == "pull":
            assert (env.root / r["data"]["executor_path"]).read_bytes() == BODY
        await ended_by_the_journal(env, s, refused)
        await d.close()
    run(go())


@pytest.mark.parametrize("tool", ["pull", "push"])
def test_a_transfer_under_way_when_the_journal_fails_answers_by_what_was_written(env, monkeypatch, tool):
    """The line of the ending could not be written: a push keeps the PC's own answer, an unfinished download is still dropped."""
    async def go():
        d, _, sid = await session(env)
        held, release = hold_answer(d, "file_get" if tool == "pull" else "file_put")
        s = env.relay.sessions.get(sid)
        refused = refuse_results(env, monkeypatch)
        task = asyncio.create_task(call(env, tool, sid))
        await until(lambda: held)
        await env.on_relay_loop(lambda: env.relay.sessions.end(s, "relay", "journal_failed"))
        await release()
        r = await task
        if tool == "push":
            assert not r["isError"], r["text"]
        else:
            assert r["isError"] and LINE_SESSION_ENDED in r["text"], r["text"]
            assert pulled(env) == []
        assert len(refused) == 1, refused
        await d.close()
    run(go())


@pytest.mark.parametrize("answer", ["ok", "error"])
def test_a_viewer_download_whose_line_cannot_be_written_keeps_its_answer(env, monkeypatch, answer):
    async def go():
        d, data, v, p = await watching(env)
        if answer == "error":
            d.files.clear()
        s = session_of(env, data)
        refused = refuse_results(env, monkeypatch)
        await download(v, p)
        if answer == "ok":
            assert v.of("file_ready")
        else:
            assert errors(v, "file_get") == [MISSING]
        await ended_by_the_journal(env, s, refused)
        await until(lambda: transfers(env) == [])  # the end of the session deletes what was ready
        await v.ws.close()
        await d.close()
    run(go())
