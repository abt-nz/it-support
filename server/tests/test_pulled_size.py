# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""A pulled file must agree with the res of the PC (PROTOCOL.md), also when the res says size 0: the agent tool and the viewer download.

Chunks sent before the res are handled by the relay before the res (one tunnel, frames in order), so no test here waits on time."""
from __future__ import annotations

import hashlib

import pytest

from conftest import OP_ALICE, run
from test_journal_format import details, written
from test_tools import session
from test_viewer import attach, open_session, ticket_of

PATH = "C:\\data\\f.bin"
EMPTY = hashlib.sha256(b"").hexdigest()

# the chunks as (offset, data, last), and the sha256 the res carries
CONTENT = {
    "one_chunk_ended": ([(0, b"abc", True)], EMPTY),
    "one_chunk_open": ([(0, b"abc", False)], EMPTY),
    "two_chunks_ended": ([(0, b"abc", False), (3, b"def", True)], EMPTY),
    "two_chunks_open": ([(0, b"abc", False), (3, b"def", False)], EMPTY),
    "hash_of_the_content": ([(0, b"abc", False)], hashlib.sha256(b"abc").hexdigest()),
}


def answer_with(d, chunks, **res):
    """The PC has an empty file at PATH; ``chunks`` and ``res`` change what it sends for it."""
    d.files[PATH] = b""
    d.file_get_script = {"chunks": chunks, "res": res}


async def agent_pull(env, chunks, **res):
    d, _, sid = await session(env)
    answer_with(d, chunks, **res)
    r = await env.tool("support_file_pull", {"session_id": sid, "path": PATH})
    await d.close()
    return r


def agent_files(env) -> list:
    return [p for p in (env.root / "storage" / "tmp" / OP_ALICE).rglob("*") if p.is_file()]


def check_agent_refused(env, r, reason):
    assert r["isError"] and reason in r["text"], r["text"]
    assert agent_files(env) == []
    assert details(env, "FILE_GET") == [f"path={PATH} via=agent", f'path={PATH} result=error error="{reason}"']


def check_agent_empty_file(env, r):
    assert not r["isError"], r["text"]
    assert (r["data"]["size"], r["data"]["sha256"]) == (0, EMPTY)
    assert (env.root / r["data"]["executor_path"]).read_bytes() == b""
    assert agent_files(env) == [env.root / r["data"]["executor_path"]]
    assert details(env, "FILE_GET") == [f"path={PATH} via=agent", f"path={PATH} size=0 sha256={EMPTY} result=ok"]


async def viewer_pull(env, chunks, **res):
    """One download through the viewer, until the relay answered it: (daemon, viewer)."""
    d, _, data = await open_session(env)
    v = await attach(env, ticket_of(data))
    await v.wait(lambda: v.of("attached"), 10)
    answer_with(d, chunks, **res)
    await v.send({"t": "file_get", "path": PATH})
    await v.wait(lambda: v.of("file_ready") or any(m.get("ref") == "file_get" for m in v.of("error")), 10)
    return d, v


def transfers(env) -> list:
    return list((env.settings.data_dir / "transfers").iterdir())


async def check_viewer_refused(env, d, v, reason):
    assert [m["reason"] for m in v.of("error") if m.get("ref") == "file_get"] == [reason]
    assert not v.of("file_ready")
    assert transfers(env) == []
    assert await written(env, "FILE_GET", 2) == [f"path={PATH} via=viewer", f'path={PATH} result=error error="{reason}"']
    await v.ws.close()
    await d.close()


# ------------------------------------------------------------------ content with size 0

@pytest.mark.parametrize("case", list(CONTENT))
def test_agent_pull_refuses_content_with_size_0(env, case):
    chunks, sha = CONTENT[case]

    async def go():
        check_agent_refused(env, await agent_pull(env, chunks, size=0, sha256=sha), "size mismatch")
    run(go())


@pytest.mark.parametrize("case", list(CONTENT))
def test_viewer_download_refuses_content_with_size_0(env, case):
    chunks, sha = CONTENT[case]

    async def go():
        d, v = await viewer_pull(env, chunks, size=0, sha256=sha)
        await check_viewer_refused(env, d, v, "size mismatch")
    run(go())


# ------------------------------------------------------------------ another hash with size 0

def test_agent_pull_refuses_another_hash_with_size_0(env):
    async def go():
        check_agent_refused(env, await agent_pull(env, [], sha256="0" * 64), "sha256 mismatch")
    run(go())


def test_viewer_download_refuses_another_hash_with_size_0(env):
    async def go():
        d, v = await viewer_pull(env, [], sha256="0" * 64)
        await check_viewer_refused(env, d, v, "sha256 mismatch")
    run(go())


# ------------------------------------------------------------------ an empty file

def test_agent_pull_of_an_empty_file_without_a_chunk(env):
    async def go():
        check_agent_empty_file(env, await agent_pull(env, []))
    run(go())


def test_viewer_download_of_an_empty_file_without_a_chunk(env):
    async def go():
        d, v = await viewer_pull(env, [])
        assert not v.of("error"), v.of("error")
        (ready,) = v.of("file_ready")
        assert ready["size"] == 0
        (got,) = transfers(env)
        assert got.suffix == ".bin" and got.read_bytes() == b""
        assert await written(env, "FILE_GET", 2) == [f"path={PATH} via=viewer", f"path={PATH} size=0 sha256={EMPTY} result=ok"]
        await v.ws.close()
        await d.close()
    run(go())


@pytest.mark.parametrize("chunks, res", [([(0, b"", True)], {}), ([], {"sha256": None}), ([], {"sha256": EMPTY.upper()})],
                         ids=["empty_last_chunk", "no_sha256", "sha256_in_capitals"])
def test_agent_pull_accepts_an_empty_file(env, chunks, res):
    async def go():
        check_agent_empty_file(env, await agent_pull(env, chunks, **res))
    run(go())


def test_agent_pull_with_size_0_of_a_failed_transfer(env):
    async def go():
        check_agent_refused(env, await agent_pull(env, [(5, b"abc", True)]), "transfer failed: chunk offset 5 != expected 0")
    run(go())
