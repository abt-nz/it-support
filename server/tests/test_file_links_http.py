# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""File links at the edge of the protocol: one use, wrong tickets, two at once, the limits of a body, time, disk and storage,
clients that leave, and the links that run."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import threading

import httpx
import pytest

from conftest import OP_ALICE, run
from fake_daemon import new_key, pub_b64
from it_support import bodies, file_links, recorder, storage
from it_support.config import parse_networks
from test_file_links import (answer, audit_on, connect, done_events, drop, expire, get, link, own_file, put, refused, row_link,
                             rows, send_rest, sha, spent, started_download, started_upload, ticket_in, tool_error, up,
                             upload_dirs)
from test_jobs_limits_spec import fake_disks
from test_prelogin_bodies import chunked, send
from test_prelogin_raw import until
from test_review_nits_16 import audit_events

MIB = 1 << 20


async def no_upload_left(env) -> None:
    await until(lambda: not upload_dirs(env))  # the cleaning runs in a thread


async def upload_link(env, **args) -> str:
    return (await link(env, direction="upload", **{"name": "f.bin", **args}))["url"]


async def download_link(env, data: bytes = b"saved data", name: str = "f.bin"):
    path, disk = own_file(env, name, data)
    return (await link(env, direction="download", executor_path=path))["url"], disk


async def idle(env) -> None:
    await until(lambda: env.relay.file_links.running == {})


# ------------------------------------------------------------------ one use

def test_a_link_is_spent_by_its_first_use(env):
    async def go():
        upload = await upload_link(env)
        download, _ = await download_link(env)
        assert (await put(upload, b"one")).status_code == 200
        assert (await get(download)).status_code == 200
        for _ in range(8):
            refused(await put(upload, b"two"), 410, "link_spent")
            refused(await get(download), 410, "link_spent")
        assert len(upload_dirs(env)) == 1
        assert (await up(env, b"three")).status_code == 200  # 16 refusals of spent links counted against nobody
    run(go())


def test_an_expired_link_answers_link_spent_and_is_not_counted(env):
    async def go():
        upload = await upload_link(env)
        download, _ = await download_link(env)
        expire(env, upload)
        expire(env, download)
        for _ in range(8):
            refused(await put(upload, b"x"), 410, "link_spent")
            refused(await get(download), 410, "link_spent")
        assert not spent(env, upload) and upload_dirs(env) == []
        assert (await up(env, b"y")).status_code == 200
    run(go())


def test_the_time_to_start_is_the_constant(env, monkeypatch):
    async def go():
        monkeypatch.setattr(file_links, "LINK_TTL_S", -1.0)
        refused(await put(await upload_link(env), b"x"), 410, "link_spent")
    run(go())


def test_a_link_is_known_for_a_day_after_it_expired(env):
    async def go():
        kept, gone = await upload_link(env), await upload_link(env)
        expire(env, kept, 23 * 3600)
        expire(env, gone, 25 * 3600)
        await upload_link(env)  # an issue forgets what is older
        refused(await put(kept, b"x"), 410, "link_spent")
        refused(await put(gone, b"x"), 403, "bad_ticket")
    run(go())


# ------------------------------------------------------------------ wrong tickets

def test_a_wrong_or_missing_ticket_and_a_ticket_of_the_other_direction(env):
    async def go():
        upload = await upload_link(env)
        download, _ = await download_link(env)
        refused(await put(f"{env.base}/dist/upload", b"x"), 403, "bad_ticket")
        refused(await get(f"{env.base}/dist/download"), 403, "bad_ticket")
        refused(await put(f"{env.base}/dist/upload?k=unknown", b"x"), 403, "bad_ticket")
        refused(await get(f"{env.base}/dist/download?k=unknown"), 403, "bad_ticket")
        refused(await get(f"{env.base}/dist/download?k={ticket_in(upload)}"), 403, "bad_ticket")
        refused(await put(f"{env.base}/dist/upload?k={ticket_in(download)}", b"x"), 403, "bad_ticket")
        assert not spent(env, upload) and not spent(env, download) and upload_dirs(env) == []
        assert (await put(upload, b"mine")).status_code == 200
        assert (await get(download)).content == b"saved data"
    run(go())


def test_too_many_wrong_tickets_block_only_further_wrong_ones(env):
    async def go():
        upload = await upload_link(env)
        download, _ = await download_link(env)
        wrong = [lambda: put(f"{env.base}/dist/upload", b"x"), lambda: get(f"{env.base}/dist/download?k=unknown"),
                 lambda: get(f"{env.base}/dist/download?k={ticket_in(upload)}")]  # missing, unknown, of the other direction: all count
        for i in range(file_links.BAD_LINKS_PER_10MIN):
            refused(await wrong[i % 3](), 403, "bad_ticket")
        assert (await put(upload, b"x")).status_code == 200  # a good link from the same address still works
        assert (await get(download)).status_code == 200
        refused(await put(upload, b"x"), 410, "link_spent")  # and a spent one is told so
        refused(await get(download), 410, "link_spent")
        for r in (await put(f"{env.base}/dist/upload?k=unknown", b"x"), await get(f"{env.base}/dist/download?k=unknown")):
            refused(r, 429, "rate_limited")
            assert r.headers["retry-after"] == "60"

        # the limiter of /enroll and /dist/quick is another one
        r = await env.enroll(pubkey=pub_b64(new_key()))
        assert r.status_code == 200, r.text
        assert (await get(f"{env.base}/dist/quick?k=unknown")).status_code == 403
    run(go())


def test_wrong_install_keys_do_not_block_the_links(env_factory):
    env = env_factory(settings={"enroll_bad_key_per_10min": 3, "enroll_per_min": 1000})

    async def go():
        upload = await upload_link(env)
        codes = [(await env.enroll(pubkey=pub_b64(new_key()), key="wrong")).status_code for _ in range(6)]
        assert codes[-1] == 429, codes
        assert (await get(f"{env.base}/dist/quick?k=unknown")).status_code == 429  # their shared limiter is used up
        assert (await put(upload, b"x")).status_code == 200
    run(go())


# ------------------------------------------------------------------ two at once

@pytest.mark.parametrize("direction", ["upload", "download"])
def test_two_requests_at_once_on_one_link(env, caplog, direction):
    audit_on(caplog)

    async def go():
        body = os.urandom(64 * 1024)
        path, _ = own_file(env, "f.bin", body)
        for n in range(10):
            if direction == "upload":
                url = await upload_link(env)
                both = await asyncio.gather(put(url, body), put(url, body))
            else:
                url = (await link(env, direction="download", executor_path=path))["url"]
                both = await asyncio.gather(get(url), get(url))
            won, lost = sorted(both, key=lambda r: r.status_code)
            assert won.status_code == 200, [r.text[:200] for r in both]
            # it came before the winner spent the link, or after
            assert (lost.status_code, lost.json()) in ((409, {"error": "link_busy"}), (410, {"error": "link_spent"})), lost.text[:200]
            if direction == "upload":
                await until(lambda: len(upload_dirs(env)) == n + 1)  # the loser's empty directory is gone
            else:
                assert next(r for r in both if r.status_code == 200).content == body
        await idle(env)
        assert len(audit_events(caplog, "file_link_used")) == 10
    run(go())


@pytest.mark.parametrize("direction", ["upload", "download"])
def test_a_second_request_before_the_link_is_spent_opens_nothing(env, monkeypatch, direction):
    async def go():
        if direction == "upload":
            url, holder = await upload_link(env), file_links._Upload
            again = lambda: put(url, b"mine")  # noqa: E731
        else:
            (url, _), holder = await download_link(env), file_links._Source
            again = lambda: get(url)  # noqa: E731
        inside, release = threading.Event(), threading.Event()
        opened: list[int] = []
        real = holder.open

        def slow(self, *args):
            opened.append(1)
            inside.set()
            release.wait(15)
            real(self, *args)
        with monkeypatch.context() as patch:
            patch.setattr(holder, "open", slow)
            first = asyncio.create_task(again())
            try:
                await until(inside.is_set)
                refused(await again(), 409, "link_busy")
                assert len(opened) == 1 and not spent(env, url)
            finally:
                release.set()
            assert (await first).status_code == 200
        refused(await again(), 410, "link_spent")
        await idle(env)
        assert env.relay.file_links.opening == set()
    run(go())


# ------------------------------------------------------------------ the size of an upload

def test_a_declared_length_over_the_limit_keeps_the_link(env_factory):
    env = env_factory(settings={"file_max_bytes": 100_000})

    async def go():
        url = await upload_link(env)
        path = url[len(env.base):]
        status, headers, body = await send(env, "PUT", path, {"Content-Length": "100001"})  # no body is sent
        assert status == 413 and json.loads(body) == {"error": "too_large"}, (status, body)
        assert headers.get("connection") == "close" and headers["cache-control"] == "no-store"
        assert not spent(env, url) and upload_dirs(env) == []
        data = os.urandom(100_000)
        r = await put(url, data)
        assert r.status_code == 200 and r.json()["size"] == 100_000, r.text
        assert (env.root / r.json()["executor_path"]).read_bytes() == data
    run(go())


def test_a_content_length_that_is_no_number(env):
    async def go():
        url = await upload_link(env)
        reader, writer = await connect(env, "PUT", url, {"Content-Length": "abc"})
        try:
            got = await asyncio.wait_for(reader.read(64), 20)
            assert got == b"" or got.startswith(b"HTTP/1.1 400"), got
        finally:
            drop(writer)
        assert not spent(env, url) and upload_dirs(env) == []
    run(go())


def test_a_chunked_upload(env_factory):
    env = env_factory(settings={"file_max_bytes": 100_000})

    async def go():
        data = os.urandom(100_000)
        url = await upload_link(env)
        status, _, body = await send(env, "PUT", url[len(env.base):], {"Transfer-Encoding": "chunked"},
                                     chunked(data, 7000) + b"0\r\n\r\n")
        assert status == 200, body
        saved = json.loads(body)
        assert (saved["size"], saved["sha256"]) == (100_000, sha(data))
        assert (env.root / saved["executor_path"]).read_bytes() == data
    run(go())


def test_a_chunked_upload_over_the_limit_spends_the_link(env_factory, caplog):
    env = env_factory(settings={"file_max_bytes": 100_000})
    audit_on(caplog)

    async def go():
        url = await upload_link(env)
        status, headers, body = await send(env, "PUT", url[len(env.base):], {"Transfer-Encoding": "chunked"},
                                           chunked(os.urandom(100_001), 7000))  # the body does not end
        assert status == 413 and json.loads(body) == {"error": "too_large"}, (status, body)
        assert headers.get("connection") == "close"
        assert spent(env, url)
        await no_upload_left(env)
        [done] = await done_events(caplog)
        assert done["result"] == "too_large" and not done.get("sha256") and not done.get("path")
        refused(await put(url, b"x"), 410, "link_spent")
        await idle(env)
    run(go())


# ------------------------------------------------------------------ Expect: 100-continue

async def expecting(env, url: str, size: int) -> tuple[int, dict]:
    """The first status line of a PUT that waits before it sends its body."""
    reader, writer = await connect(env, "PUT", url, {"Content-Length": str(size), "Expect": "100-continue"})
    try:
        status, _, body = await answer(reader)
        return status, json.loads(body) if body else {}
    finally:
        drop(writer)


def test_a_refusal_comes_before_100_continue(env_factory):
    env = env_factory(settings={"file_max_bytes": 1000})

    async def go():
        used = await upload_link(env)
        assert (await put(used, b"x")).status_code == 200
        good = await upload_link(env)
        assert await expecting(env, f"{env.base}/dist/upload?k=unknown", 10) == (403, {"error": "bad_ticket"})
        assert await expecting(env, used, 10) == (410, {"error": "link_spent"})
        assert await expecting(env, good, 1001) == (413, {"error": "too_large"})
        assert not spent(env, good)

        reader, writer = await connect(env, "PUT", good, {"Content-Length": "10", "Expect": "100-continue"})
        try:
            first = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 20)
            assert first.startswith(b"HTTP/1.1 100 Continue"), first
            assert spent(env, good)  # before the first body byte
            await send_rest(writer, b"0123456789")
            status, _, body = await answer(reader)
            assert status == 200 and json.loads(body)["size"] == 10, body
        finally:
            drop(writer)
    run(go())


# ------------------------------------------------------------------ a body that is not what was declared

def test_a_client_that_leaves_in_the_middle_of_an_upload(env, caplog):
    audit_on(caplog)

    async def go():
        url = await upload_link(env)
        _reader, writer = await started_upload(env, url, 200_000)
        await send_rest(writer, b"x" * 100_000)
        drop(writer)
        [done] = await done_events(caplog)
        assert done["result"] == "incomplete_body" and not done.get("sha256") and not done.get("path")
        await no_upload_left(env)
        await idle(env)
        refused(await put(url, b"x"), 410, "link_spent")
    run(go())


@pytest.mark.parametrize("with_sha256", [False, True], ids=["cut", "sha256"])
def test_a_content_length_that_is_too_small(env, with_sha256):
    async def go():
        whole = b"0123456789" + b"and the rest of the file"
        url = await upload_link(env, **({"sha256": sha(whole)} if with_sha256 else {}))
        reader, writer = await connect(env, "PUT", url, {"Content-Length": "10"}, whole)
        try:
            status, _, body = await answer(reader)
        finally:
            drop(writer)
        if with_sha256:
            assert status == 422 and json.loads(body) == {"error": "sha256_mismatch"}, (status, body)
            await no_upload_left(env)
        else:
            saved = json.loads(body)
            assert status == 200 and saved["size"] == 10, (status, body)
            assert (env.root / saved["executor_path"]).read_bytes() == whole[:10]
    run(go())


@pytest.mark.parametrize("headers", [{}, {"Content-Length": "0"}], ids=["no-body-headers", "length-0"])
def test_an_empty_upload(env, headers):
    async def go():
        url = await upload_link(env)
        status, _, body = await send(env, "PUT", url[len(env.base):], headers)
        saved = json.loads(body)
        assert status == 200 and (saved["size"], saved["sha256"]) == (0, sha(b"")), (status, body)
        assert (env.root / saved["executor_path"]).read_bytes() == b""
    run(go())


def test_content_encoding_is_not_looked_at(env):
    async def go():
        r = await put(await upload_link(env), b"not gzip at all", headers={"Content-Encoding": "gzip"})
        assert r.status_code == 200, r.text
        assert (env.root / r.json()["executor_path"]).read_bytes() == b"not gzip at all"
    run(go())


# ------------------------------------------------------------------ time

def test_the_time_of_an_upload_follows_the_size_limit():
    assert file_links.upload_time_s(100 << 20) == 1660
    assert file_links.upload_time_s(200 << 20) == 3260


@pytest.mark.parametrize("drip", [True, False], ids=["a-byte-at-a-time", "silent"])
def test_an_upload_that_takes_too_long(env, monkeypatch, caplog, drip):
    monkeypatch.setattr(file_links, "UPLOAD_GRACE_S", 0.5)
    monkeypatch.setattr(file_links, "UPLOAD_MIN_RATE", 1 << 40)
    audit_on(caplog)

    async def go():
        url = await upload_link(env)
        reader, writer = await started_upload(env, url, 1000)

        async def dripping():
            with contextlib.suppress(ConnectionError, OSError):
                while True:
                    await send_rest(writer, b"x")
                    await asyncio.sleep(0.1)
        task = asyncio.create_task(dripping()) if drip else None
        # A byte that is unread when the relay closes makes the kernel reset the connection, and the answer can be lost with it.
        lost = (ConnectionError,) if drip else ()
        try:
            if not drip:
                await send_rest(writer, b"x" * 10)
            with contextlib.suppress(*lost):
                status, headers, body = await answer(reader)
                assert status == 408 and json.loads(body) == {"error": "request_timeout"}, (status, body)
                assert headers.get("connection") == "close"
            await idle(env)  # the relay's own end of the transfer, with or without the answer
        finally:
            if task:
                task.cancel()
            drop(writer)
        await no_upload_left(env)
        assert (await done_events(caplog))[0]["result"] == "request_timeout"
        assert spent(env, url)
    run(go())


def test_the_30_seconds_of_other_bodies_do_not_apply(env, monkeypatch):
    monkeypatch.setattr(bodies, "BODY_DEADLINE_S", 0.3)

    async def go():
        url = await upload_link(env)
        reader, writer = await started_upload(env, url, 20)
        try:
            await send_rest(writer, b"x" * 10)
            await asyncio.sleep(0.6)  # longer than the other deadline
            await send_rest(writer, b"y" * 10)
            status, _, body = await answer(reader)
        finally:
            drop(writer)
        assert status == 200 and json.loads(body)["size"] == 20, (status, body)
    run(go())


# ------------------------------------------------------------------ other methods, Range

def test_other_methods_spend_nothing(env):
    async def go():
        upload = await upload_link(env)
        download, _ = await download_link(env)
        async with httpx.AsyncClient() as c:
            for method, url in (("HEAD", upload), ("HEAD", download), ("POST", upload), ("POST", download), ("GET", upload),
                                ("PUT", download), ("DELETE", upload)):
                r = await c.request(method, url)
                assert r.status_code == 405, (method, url, r.status_code)
        assert not spent(env, upload) and not spent(env, download)
        assert (await put(upload, b"x")).status_code == 200
        assert (await get(download)).status_code == 200
    run(go())


def test_a_range_is_ignored(env):
    async def go():
        data = os.urandom(5000)
        url, _ = await download_link(env, data)
        r = await get(url, headers={"Range": "bytes=0-9"})
        assert r.status_code == 200 and r.content == data
        assert "content-range" not in r.headers and r.headers["accept-ranges"] == "none"
    run(go())


# ------------------------------------------------------------------ disk and storage

def reserve(env) -> int:
    return recorder.reserve_mb(env.settings.min_free_mb) << 20


def test_low_disk_before_the_body_keeps_the_link(env, monkeypatch):
    async def go():
        url = await upload_link(env)
        root = str(env.root / "storage")
        free = {root: reserve(env) + 5000 - 1}
        fake_disks(monkeypatch, free)
        r = await put(url, b"x" * 5000)
        refused(r, 507, "low_disk")
        assert not spent(env, url) and upload_dirs(env) == []
        assert await expecting(env, url, 5000) == (507, {"error": "low_disk"})

        free[root] = OSError("gone")  # the free space cannot be measured
        refused(await put(url, b"x" * 5000), 503, "storage_failed")
        assert not spent(env, url) and upload_dirs(env) == []

        free[root] = reserve(env) + 5000
        r = await put(url, b"x" * 5000)
        assert r.status_code == 200, r.text
    run(go())


def test_low_disk_while_the_body_streams_spends_the_link(env, monkeypatch, caplog):
    monkeypatch.setattr(file_links, "SPACE_EVERY", 1000)
    monkeypatch.setattr(file_links, "PIECE", 4096)
    audit_on(caplog)

    async def go():
        url = await upload_link(env)
        free = {str(env.root / "storage"): 1 << 30}
        fake_disks(monkeypatch, free)
        reader, writer = await started_upload(env, url, MIB)
        try:
            free[str(env.root / "storage")] = reserve(env) - 1
            with contextlib.suppress(ConnectionError):
                await send_rest(writer, b"x" * (64 * 1024))  # the rest of the declared body is never sent
            # the relay may refuse before it has read all of these: its close then resets the connection, and the answer can be lost
            with contextlib.suppress(ConnectionError):
                status, headers, body = await answer(reader)
                assert status == 507 and json.loads(body) == {"error": "low_disk"}, (status, body)
                assert headers.get("connection") == "close"
            await idle(env)  # the relay's own end of the transfer, with or without the answer
        finally:
            drop(writer)
        assert spent(env, url)
        await no_upload_left(env)
        assert (await done_events(caplog))[0]["result"] == "low_disk"
    run(go())


def test_a_body_without_a_length_is_counted_as_one_look_at_open(env, monkeypatch):
    monkeypatch.setattr(file_links, "SPACE_EVERY", 10_000)

    async def go():
        url = await upload_link(env)
        root = str(env.root / "storage")
        free = {root: reserve(env) + 10_000 - 1}
        fake_disks(monkeypatch, free)
        headers, body = {"Transfer-Encoding": "chunked"}, chunked(b"x" * 100, 50) + b"0\r\n\r\n"
        status, _, got = await send(env, "PUT", url[len(env.base):], headers, body)
        assert status == 507 and json.loads(got) == {"error": "low_disk"}, (status, got)
        assert not spent(env, url) and upload_dirs(env) == []
        free[root] = reserve(env) + 10_000
        status, _, got = await send(env, "PUT", url[len(env.base):], headers, body)
        assert status == 200, got
    run(go())


def test_a_body_without_a_length_is_counted_as_one_look_while_it_streams(env, monkeypatch):
    monkeypatch.setattr(file_links, "SPACE_EVERY", 1000)
    monkeypatch.setattr(file_links, "PIECE", 4096)

    async def go():
        url = await upload_link(env)
        root = str(env.root / "storage")
        free = {root: 1 << 30}
        fake_disks(monkeypatch, free)
        reader, writer = await connect(env, "PUT", url, {"Transfer-Encoding": "chunked", "Expect": "100-continue"})
        try:
            assert (await answer(reader))[0] == 100
            free[root] = reserve(env) + 999  # above the reserve, but not by the rest that is counted
            with contextlib.suppress(ConnectionError):
                await send_rest(writer, chunked(b"x" * 4096, 4096))  # the body does not end
            status, _, got = await answer(reader)
        finally:
            drop(writer)
        assert status == 507 and json.loads(got) == {"error": "low_disk"}, (status, got)
        assert spent(env, url)
        await no_upload_left(env)
    run(go())


def test_storage_that_cannot_take_a_new_file_keeps_the_link(env, monkeypatch):
    async def go():
        url = await upload_link(env)

        def fail(*a, **k):
            raise storage.StorageError("cannot write the tmp slot (PermissionError)")
        with monkeypatch.context() as patch:
            patch.setattr(storage.TmpWriter, "__init__", fail)
            refused(await put(url, b"x"), 503, "storage_failed")
        assert not spent(env, url)
        await no_upload_left(env)
        assert (await put(url, b"x")).status_code == 200
    run(go())


@pytest.mark.parametrize("step", ["write", "commit"])
def test_storage_that_fails_during_an_upload_spends_the_link(env, monkeypatch, caplog, step):
    audit_on(caplog)

    async def go():
        url = await upload_link(env)

        def fail(*a, **k):
            raise storage.StorageError("cannot write the tmp slot (OSError)")
        with monkeypatch.context() as patch:
            patch.setattr(storage.TmpWriter, step, fail)
            r = await put(url, b"x" * 1000)
        refused(r, 503, "storage_failed")
        assert r.headers.get("connection") == "close" and spent(env, url)
        await no_upload_left(env)
        await idle(env)
        assert (await done_events(caplog))[0]["result"] == "storage_failed"
    run(go())


def test_the_flush_to_disk_does_not_stop_the_relay(env, monkeypatch):
    async def go():
        url = await upload_link(env)
        inside, release = threading.Event(), threading.Event()
        real = os.fsync

        def slow(fd):
            inside.set()
            release.wait(15)
            real(fd)
        with monkeypatch.context() as patch:
            patch.setattr(os, "fsync", slow)
            uploading = asyncio.create_task(put(url, b"x" * 1000))
            try:
                await until(inside.is_set)
                async with httpx.AsyncClient(timeout=5) as c:
                    assert (await c.get(f"{env.base}/healthz")).status_code == 200  # answered while the flush waits
            finally:
                release.set()
            assert (await uploading).status_code == 200
    run(go())


# ------------------------------------------------------------------ the file of a download

def test_a_file_that_is_gone_or_changed_keeps_the_link(env_factory):
    env = env_factory(settings={"file_max_bytes": 1000})

    async def go():
        url, disk = await download_link(env, b"x" * 900)
        aside = disk.with_name("aside")

        disk.rename(aside)
        refused(await get(url), 404, "not_found")

        outside = env.tmp / "outside.txt"
        outside.write_text("outside")
        os.symlink(outside, disk)
        refused(await get(url), 404, "not_found")
        disk.unlink()

        disk.mkdir()
        refused(await get(url), 404, "not_found")
        disk.rmdir()

        aside.rename(disk)
        directory = disk.parent
        moved = directory.with_name("moved")
        directory.rename(moved)
        os.symlink(moved, directory)  # a symlink on the way
        refused(await get(url), 404, "not_found")
        directory.unlink()
        moved.rename(directory)

        disk.write_bytes(b"x" * 1001)
        refused(await get(url), 409, "too_large")
        assert not spent(env, url)

        disk.write_bytes(b"y" * 1000)  # the file as it is at use time
        r = await get(url)
        assert r.status_code == 200 and r.content == b"y" * 1000, r.text
        assert spent(env, url)
    run(go())


def test_a_download_sends_the_file_it_opened(env):
    async def go():
        data = os.urandom(16 * MIB)
        url, disk = await download_link(env, data, "big.bin")
        reader, writer, headers = await started_download(env, url)
        try:
            other = disk.with_name("other")
            other.write_bytes(os.urandom(len(data)))
            os.replace(other, disk)
            got = await asyncio.wait_for(reader.readexactly(int(headers["content-length"])), 60)
        finally:
            drop(writer)
        assert got == data
        await idle(env)
    run(go())


def test_a_client_that_leaves_in_the_middle_of_a_download(env, caplog):
    audit_on(caplog)

    async def go():
        data = os.urandom(32 * MIB)
        url, _ = await download_link(env, data, "big.bin")
        _reader, writer, _headers = await started_download(env, url)
        writer.transport.abort()
        [done] = await done_events(caplog)
        assert done["result"] == "broken" and done["direction"] == "download" and not done.get("sha256")
        assert done["size"] < len(data) and done["path"].endswith("/big.bin")
        await idle(env)
        refused(await get(url), 410, "link_spent")
    run(go())


# ------------------------------------------------------------------ running transfers count

@pytest.mark.parametrize("direction", ["upload", "download"])
def test_a_running_transfer_counts_for_the_limit(env, direction):
    async def go():
        if direction == "upload":
            _reader, writer = await started_upload(env, await upload_link(env), 1000)
        else:
            url, _ = await download_link(env, os.urandom(32 * MIB), "big.bin")
            _reader, writer, _headers = await started_download(env, url)
        try:
            assert list(env.relay.file_links.running.values()) == [(OP_ALICE, "")]
            for i in range(4):
                await upload_link(env, name=f"f{i}")
            await tool_error(env, "link_limit", direction="upload", name="one-more")
            assert rows(env) == 5
        finally:
            writer.transport.abort()
        await idle(env)
        await upload_link(env, name="now")
        await tool_error(env, "link_limit", direction="upload", name="one-more")
    run(go())


def test_after_a_restart_a_spent_link_stays_spent_and_nothing_runs(env):
    async def go():
        urls = [await upload_link(env, name=f"f{i}") for i in range(5)]
        for url in urls:  # as a relay that stopped during five uploads leaves them: spent in the store, nothing in memory
            assert env.relay.store.file_link_spend(sha(ticket_in(url).encode()))
        refused(await put(urls[0], b"x"), 410, "link_spent")
        assert env.relay.file_links.running == {}
        assert (await up(env, b"new")).status_code == 200
    run(go())


# ------------------------------------------------------------------ not under mcp_allowed_networks

def test_the_links_are_not_limited_to_the_mcp_networks(env_factory):
    env = env_factory(settings={"mcp_allowed_networks": parse_networks("10.0.0.0/8")})

    async def go():
        path, _ = own_file(env, "f.bin", b"abc")
        upload, download = row_link(env, "upload"), row_link(env, "download", path=path)
        async with httpx.AsyncClient() as c:
            r = await c.post(f"{env.base}/mcp", headers=env.headers(), json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert r.status_code == 403, r.text
        assert (await put(upload, b"x")).status_code == 200
        assert (await get(download)).content == b"abc"
    run(go())
