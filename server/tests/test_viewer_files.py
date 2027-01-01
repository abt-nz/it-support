# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Files through the viewer (PROTOCOL.md): how many downloads and uploads there are at once, the relay's transfers folder,
and what an unexpected error of a viewer's action does."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import stat
import uuid

import pytest
import websockets

from conftest import Env, run
from it_support import app as srv
from it_support import frames, ops, viewer_ws
from it_support.tunnel import TunnelClosed
from test_prelogin_raw import until
from test_prelogin_relay import server_log  # noqa: F401  (fixture)
from test_viewer import Viewer, attach, open_quiet, ticket_of
from test_viewer_sender import closed_with, log_lines, session_of

posix = pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")


@pytest.fixture()
def env(env_factory):
    """Sessions here may stay without a screen stream for as long as a test takes."""
    return env_factory(settings={"stream_start_s": 60.0})


async def watching(env) -> tuple:
    """A quiet session with one attached viewer: (daemon, data, viewer, its participant)."""
    d, _pc, data = await open_quiet(env)
    v = await attach(env, ticket_of(data))
    await v.wait(lambda: v.of("attached"), 10)
    return d, data, v, session_of(env, data).participants[v.of("attached")[0]["participant_id"]]


async def resumed(env, v: Viewer) -> Viewer:
    """Another connection of `v`'s place."""
    token = v.of("attached")[0]["resume_token"]
    w = Viewer(await websockets.connect(f"{env.ws_base}/viewer/ws", max_size=None))
    await w.send({"t": "resume", "resume_token": token})
    await w.wait(lambda: w.of("attached"), 10)
    return w


def errors(v: Viewer, ref: str) -> list[str]:
    return [m["reason"] for m in v.of("error") if m.get("ref") == ref]


async def round_trip(v: Viewer) -> None:
    """What the viewer sent before, and what the PC sent before, has been handled."""
    n = len(v.of("clip"))
    await v.send({"t": "clip_fetch"})
    await v.wait(lambda: len(v.of("clip")) > n, 10)


# ------------------------------------------------------------------ downloads

class HeldPulls:
    """`ops.pull` that ends only when the test says how: with the file's bytes, or with an exception."""

    def __init__(self, env, monkeypatch) -> None:
        self.env = env
        self.waiting: dict[str, asyncio.Future] = {}

        async def pull(s, path, sink, max_bytes, line=None):
            self.waiting[path] = asyncio.get_running_loop().create_future()
            outcome = await self.waiting[path]
            if isinstance(outcome, BaseException):
                raise outcome
            sink(outcome)
            return len(outcome), hashlib.sha256(outcome).hexdigest()
        monkeypatch.setattr(ops, "pull", pull)

    def finish(self, path: str, outcome) -> None:
        self.env.loop.call_soon_threadsafe(self.waiting[path].set_result, outcome)


def test_downloads_under_way_and_ready_together_are_at_most_eight(env, monkeypatch, caplog):
    assert viewer_ws.MAX_DOWNLOADS_PER_SESSION == 8
    caplog.set_level(logging.INFO, logger="support")
    paths = [f"C:\\data\\f{i}.bin" for i in range(12)]

    async def go():
        pulls = HeldPulls(env, monkeypatch)
        d, data, v, p = await watching(env)

        async def get(w, i):
            await w.send({"t": "file_get", "path": paths[i]})

        async def started(w, i):
            await get(w, i)
            await until(lambda: paths[i] in pulls.waiting)

        async def one_too_many(i):
            count = len(errors(v, "file_get"))
            await get(v, i)
            await v.wait(lambda: len(errors(v, "file_get")) == count + 1, 10)
            assert "too many pending downloads" in errors(v, "file_get")[-1]
            assert paths[i] not in pulls.waiting

        for i in range(8):
            await get(v, i)  # the place is taken when the message is handled
        await until(lambda: len(pulls.waiting) == 8)
        await one_too_many(8)
        assert p.pulling == 8

        pulls.finish(paths[0], ops.OpError("not_found: no such file"))
        await v.wait(lambda: len(errors(v, "file_get")) == 2, 10)
        assert p.pulling == 7
        await started(v, 9)

        pulls.finish(paths[1], b"data")
        await v.wait(lambda: v.of("file_ready"), 10)
        assert (len(p.downloads), p.pulling) == (1, 7)
        await one_too_many(10)

        pulls.finish(paths[2], KeyError("text-of-the-pull-error"))  # unexpected: the viewer is closed, the place is free
        await closed_with(v, 1011)
        await until(lambda: p.pulling == 6)
        failed = log_lines(caplog, "viewer action failed")
        assert len(failed) == 1 and "KeyError" in failed[0] and "text-of-the-pull-error" not in caplog.text, failed
        w = await resumed(env, v)
        await started(w, 11)
        assert p.pulling == 7

        for i in (3, 4, 5, 6, 7, 9, 11):
            pulls.finish(paths[i], ops.OpError("not_found: no such file"))
        await until(lambda: p.pulling == 0)
        assert len(p.downloads) == 1 and not list((env.settings.data_dir / "transfers").glob("*.part"))
        await w.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ the folder

@posix
def test_the_transfers_folder_is_private_and_empty_after_a_start(tmp_path):
    env = Env(tmp_path / "relay")
    tdir = env.settings.data_dir / "transfers"
    tdir.mkdir(parents=True)
    tdir.chmod(0o755)
    (tdir / "old.bin").write_bytes(b"x")
    (tdir / "old.part").write_bytes(b"x")
    (tdir / "sub").mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("kept")
    (tdir / "link").symlink_to(outside)
    (tdir / "dangling").symlink_to(tmp_path / "nowhere")
    everything = ["dangling", "link", "old.bin", "old.part", "sub"]
    srv.create_app(env.relay)  # building the app removes nothing
    assert sorted(p.name for p in tdir.iterdir()) == everything and stat.S_IMODE(tdir.stat().st_mode) == 0o755
    env.start()
    try:
        assert sorted(p.name for p in tdir.iterdir()) == ["sub"]
        assert stat.S_IMODE(tdir.stat().st_mode) == 0o700
        assert outside.read_text() == "kept"  # a link is removed, not followed
    finally:
        env.stop()


@posix
def test_a_transfers_folder_that_is_a_link_is_left_as_it_is_at_start(tmp_path, caplog):
    env = Env(tmp_path / "relay")
    target = tmp_path / "elsewhere"
    target.mkdir()
    target.chmod(0o755)
    (target / "old.bin").write_bytes(b"x")
    env.settings.data_dir.mkdir(parents=True, exist_ok=True)
    (env.settings.data_dir / "transfers").symlink_to(target, target_is_directory=True)
    caplog.set_level(logging.INFO)
    env.start()
    try:
        assert [f.name for f in target.iterdir()] == ["old.bin"] and stat.S_IMODE(target.stat().st_mode) == 0o755
        got = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and "transfers" in r.getMessage()]
        assert len(got) == 1 and "symbolic link" in got[0], got
    finally:
        env.stop()


def test_a_folder_that_cannot_be_restricted_does_not_stop_the_start(tmp_path, monkeypatch, caplog):
    env = Env(tmp_path / "relay")
    tdir = env.settings.data_dir / "transfers"
    tdir.mkdir(parents=True)
    for name in ("old-1.bin", "stuck.bin", "old-2.bin"):
        (tdir / name).write_bytes(b"old")
    real, real_unlink = os.chmod, os.unlink

    def chmod(path, mode, *args, **kwargs):
        if str(path).endswith("transfers"):
            raise PermissionError("text-of-the-chmod-error")
        return real(path, mode, *args, **kwargs)

    def unlink(path, *args, **kwargs):
        if str(path).endswith("stuck.bin"):
            raise OSError("text-of-the-unlink-error")
        return real_unlink(path, *args, **kwargs)
    monkeypatch.setattr(os, "chmod", chmod)
    monkeypatch.setattr(os, "unlink", unlink)
    caplog.set_level(logging.INFO)
    env.start()
    try:
        got = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and "transfers" in r.getMessage()]
        assert len(got) == 1 and "PermissionError" in got[0], got
        assert [f.name for f in tdir.iterdir()] == ["stuck.bin"]  # one failure does not keep the others
    finally:
        env.stop()


@posix
def test_a_pulled_file_is_readable_by_the_relay_alone(env):
    async def go():
        d, _data, v, _p = await watching(env)
        d.files["C:\\data\\report.txt"] = b"data"
        old = os.umask(0)
        try:
            await v.send({"t": "file_get", "path": "C:\\data\\report.txt"})
            await v.wait(lambda: v.of("file_ready"), 10)
        finally:
            os.umask(old)
        tdir = env.settings.data_dir / "transfers"
        (got,) = list(tdir.iterdir())
        assert got.read_bytes() == b"data" and stat.S_IMODE(got.stat().st_mode) == 0o600
        assert stat.S_IMODE(tdir.stat().st_mode) == 0o700
        await v.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ uploads

def put_msg(tid: str, size: int = 3) -> dict:
    return {"t": "file_put", "transfer_id": tid, "name": f"{tid}.bin", "size": size, "sha256": hashlib.sha256(b"abc"[:size]).hexdigest(),
            "dest_dir": "C:\\in"}


def new_ids(count: int) -> list[str]:
    return [str(uuid.uuid4()) for _ in range(count)]


def done_of(v: Viewer, tid: str) -> list[dict]:
    return [m for m in v.of("file_done") if m["transfer_id"] == tid]


class Pc:
    """The fake PC takes the data of an upload and answers only when the test says so."""

    def __init__(self, d) -> None:
        self.d = d
        self.complete: list[str] = []  # transfer ids whose data has fully arrived

        async def on_binary(raw):
            chunk = frames.decode_chunk(raw)
            up = d.uploads.get(chunk.transfer_uuid)
            if up is not None:
                up["next"] += len(chunk.data)
                if chunk.last:
                    self.complete.append(chunk.transfer_uuid)
        d._on_binary = on_binary

    async def asked(self, *tids: str) -> None:
        await self.d.wait_for(lambda: set(tids) <= set(self.d.uploads), 10)

    async def confirm(self, tid: str) -> None:
        req = self.d.uploads[tid]["req"]
        await self.d._res(req, path=req["path"])

    async def refuse(self, tid: str) -> None:
        await self.d._res(self.d.uploads[tid]["req"], ok=False, error="exists: file exists")


async def send_data(v: Viewer, tid: str, data: bytes = b"abc", offset: int = 0) -> None:
    await v.ws.send(frames.encode_chunk(tid, offset, data, True))


async def sent_whole(pc: Pc, v: Viewer, tid: str) -> None:
    """One upload whose data is with the PC and waits for its confirmation."""
    await v.send(put_msg(tid))
    await pc.asked(tid)
    await send_data(v, tid)
    await pc.d.wait_for(lambda: tid in pc.complete, 10)


async def upload_refused(pc: Pc, v: Viewer, tid: str, text: str) -> None:
    count = len(errors(v, "file_put"))
    await v.send(put_msg(tid))
    await v.wait(lambda: len(errors(v, "file_put")) == count + 1, 10)
    assert text in errors(v, "file_put")[-1], errors(v, "file_put")
    await round_trip(v)
    assert tid not in pc.d.uploads  # nothing went to the PC


def test_at_most_eight_uploads_of_a_connection_have_data_to_send(env):
    assert viewer_ws.MAX_OPEN_UPLOADS == 8 and viewer_ws.MAX_WAITING_UPLOADS == 256

    async def go():
        d, _data, v, p = await watching(env)
        pc = Pc(d)
        tids = new_ids(8)
        for tid in tids:
            await v.send(put_msg(tid))
        await pc.asked(*tids)
        ninth, tenth, eleventh = new_ids(3)
        await upload_refused(pc, v, ninth, "too many uploads at once")
        assert p.uploads == 8

        await pc.refuse(tids[0])  # the PC answers before the data is complete: it does not count
        await round_trip(v)
        await v.send(put_msg(tenth))
        await pc.asked(tenth)
        await v.wait(lambda: done_of(v, tids[0]), 10)
        assert done_of(v, tids[0])[0]["ok"] is False and p.uploads == 8

        await send_data(v, tids[1])  # all its data is sent: it makes room while it waits for the PC
        await d.wait_for(lambda: tids[1] in pc.complete, 10)
        await v.send(put_msg(eleventh))
        await pc.asked(eleventh)
        assert p.uploads == 9 and len(errors(v, "file_put")) == 1

        await v.ws.close()  # the connection is gone: what was not sent is given up, what waits still counts
        await until(lambda: p.uploads == 1)
        await pc.confirm(tids[1])
        await until(lambda: p.uploads == 0)
        await d.close()
    run(go())


def test_the_uploads_of_a_place_that_wait_for_the_pc_are_bounded(env, monkeypatch):
    monkeypatch.setattr(viewer_ws, "MAX_WAITING_UPLOADS", 3)

    async def go():
        d, _data, v, p = await watching(env)
        pc = Pc(d)
        tids = new_ids(3)
        for tid in tids:
            await sent_whole(pc, v, tid)
        assert p.uploads == 3
        await upload_refused(pc, v, new_ids(1)[0], "too many files wait")

        other = await resumed(env, v)  # the bound is the place's, over all its connections
        await upload_refused(pc, other, new_ids(1)[0], "too many files wait")

        await pc.confirm(tids[0])
        await v.wait(lambda: done_of(v, tids[0]), 10)
        assert done_of(v, tids[0])[0]["ok"] is True and p.uploads == 2
        fourth = new_ids(1)[0]
        await sent_whole(pc, v, fourth)

        await pc.refuse(tids[1])
        await v.wait(lambda: done_of(v, tids[1]), 10)
        assert done_of(v, tids[1])[0]["ok"] is False and p.uploads == 2

        bad = new_ids(1)[0]
        await v.send(put_msg(bad))
        await pc.asked(bad)
        await send_data(v, bad, b"c", offset=2)  # out of order
        await v.wait(lambda: done_of(v, bad), 10)
        assert done_of(v, bad)[0]["ok"] is False and p.uploads == 2

        await pc.confirm(tids[2])
        await pc.confirm(fourth)
        await until(lambda: p.uploads == 0)
        await other.ws.close()
        await v.ws.close()
        await d.close()
    run(go())


def test_the_uploads_are_given_back_when_the_pc_goes_offline(env):
    async def go():
        d, _data, v, p = await watching(env)
        pc = Pc(d)
        waiting, unsent = new_ids(2)
        await sent_whole(pc, v, waiting)
        await v.send(put_msg(unsent))
        await pc.asked(unsent)
        assert p.uploads == 2
        await d.close()
        await until(lambda: p.uploads == 0)
        await v.ws.close()
    run(go())


def test_empty_files_are_confirmed_once_each_and_leave_no_upload_open(env):
    async def go():
        d, _data, v, p = await watching(env)
        tids = new_ids(10)
        for tid in tids:
            await v.send(put_msg(tid, size=0))
            await send_data(v, tid, b"")  # the page sends one empty chunk too
        await v.wait(lambda: len(v.of("file_done")) >= 10, 15)
        await round_trip(v)
        assert sorted(m["transfer_id"] for m in v.of("file_done")) == sorted(tids)
        assert all(m["ok"] for m in v.of("file_done")) and not errors(v, "file_put")
        assert p.uploads == 0
        await v.ws.close()
        await d.close()
    run(go())


def test_a_transfer_id_in_use_is_refused(env):
    async def go():
        d, _data, v, p = await watching(env)
        tid = new_ids(1)[0]
        await v.send(put_msg(tid))
        await v.send(put_msg(tid))
        await v.wait(lambda: errors(v, "file_put"), 10)
        assert "transfer_id is in use" in errors(v, "file_put")[0]
        await round_trip(v)
        assert len([m for m in d.received if m["t"] == "file_put"]) == 1 and p.uploads == 1
        await send_data(v, tid)
        await v.wait(lambda: done_of(v, tid), 10)
        assert done_of(v, tid)[0]["ok"] is True and p.uploads == 0
        await v.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ errors of an action

ACTION_TEXT = "text-of-the-action-error"


@pytest.mark.parametrize("error, code, count", [(RuntimeError(ACTION_TEXT), 1011, 1), (KeyError(ACTION_TEXT), 1011, 1), (TunnelClosed(ACTION_TEXT), 1000, 0)],
                         ids=["a_runtime_error", "a_key_error", "the_pc_went_offline"])
def test_an_error_of_an_action_closes_that_viewer_alone(env, monkeypatch, caplog, server_log, error, code, count):  # noqa: F811
    async def broken(s, p, events):  # an action of the reader; those beside it: test_clipboard.py
        raise error
    monkeypatch.setattr(ops, "send_viewer_input", broken)
    server_log()
    caplog.set_level(logging.INFO, logger="support")

    async def go():
        d, data, v, _p = await watching(env)
        s = session_of(env, data)
        (link,) = env.relay.sessions.links.values()
        await v.send({"t": "input", "ev": [{"k": "move", "x": 1, "y": 1}]})
        await closed_with(v, code)
        await until(lambda: link.viewers == 0)  # the relay is done with the connection
        w = await resumed(env, v)  # the session goes on
        failed = log_lines(caplog, "viewer action failed")
        assert len(failed) == count and all(type(error).__name__ in line for line in failed), failed
        assert ACTION_TEXT not in caplog.text and "Exception in ASGI application" not in caplog.text
        assert s.state == "active"
        await w.ws.close()
        await d.close()
    run(go())
