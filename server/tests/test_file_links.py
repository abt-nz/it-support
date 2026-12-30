# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""One-time file links (`support_file_link`, `PUT /dist/upload`, `GET /dist/download`): the tool and normal use. The helpers here
are shared with test_file_links_http.py, test_file_links_access.py and test_upload_sweep.py."""
from __future__ import annotations

import asyncio
import calendar
import contextlib
import hashlib
import json
import logging
import os
import re
import socket
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from starlette.requests import Request

from conftest import OP_ALICE, OP_BOB, run
from it_support import file_links, mcp_tools, recorder, storage
from it_support.state import Store
from test_gateway_pools import USER1, USER2, g, gok, pools_env
from test_jobs_limits_spec import fake_disks
from test_prelogin_bodies import chunked, head, response, send
from test_prelogin_raw import until
from test_review_nits_16 import audit_events
from test_tools import session

TOOL = "support_file_link"
HEX = "0123456789abcdef" * 2
UPLOAD_KEYS = {"executor_path", "size", "sha256", "name", "link_id"}
NOTE = ("On Windows use curl.exe: in PowerShell curl is another command. The first attempt spends the link; give it to the command, "
        "not to a chat.")
DOWNLOAD_NOTE = NOTE + ' "name" comes from the PC, so the command saves under a neutral name: choose the final name yourself.'


# ------------------------------------------------------------------ helpers

def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def link(env, user: str = OP_ALICE, **args) -> dict:
    r = await env.tool(TOOL, args, user=user)
    assert not r["isError"], r["text"]
    return r["data"]


async def tool_error(env, code: str, user: str = OP_ALICE, **args) -> str:
    r = await env.tool(TOOL, args, user=user, timeout=15)
    assert r["isError"] and r["text"].startswith(f"Tool Access Error: {code}"), (args, r["text"])
    return r["text"]


async def put(url: str, body: bytes = b"", **kw) -> httpx.Response:
    async with httpx.AsyncClient(timeout=30) as c:
        return await c.put(url, content=body, **kw)


async def get(url: str, **kw) -> httpx.Response:
    async with httpx.AsyncClient(timeout=30) as c:
        return await c.get(url, **kw)


async def up(env, body: bytes, user: str = OP_ALICE, **args) -> httpx.Response:
    got = await link(env, user, direction="upload", **{"name": "f.bin", **args})
    return await put(got["url"], body)


def refused(r: httpx.Response, status: int, code: str) -> None:
    assert r.status_code == status, (r.status_code, r.text)
    assert r.json() == {"error": code}, r.text
    assert r.headers["cache-control"] == "no-store"


def ticket_in(url: str) -> str:
    return url.split("?k=", 1)[1]


def sql(env, statement: str, *args) -> list[tuple]:
    db = sqlite3.connect(str(env.relay.store.path), isolation_level=None, timeout=10)
    try:
        return db.execute(statement, args).fetchall()
    finally:
        db.close()


def rows(env) -> int:
    return sql(env, "SELECT COUNT(*) FROM file_links")[0][0]


def spent(env, url: str) -> bool:
    got = sql(env, "SELECT used_at FROM file_links WHERE ticket_hash=?", sha(ticket_in(url).encode()))
    assert len(got) == 1, got
    return got[0][0] is not None


def expire(env, url: str, ago: float = 1.0) -> None:
    sql(env, "UPDATE file_links SET expires_at=? WHERE ticket_hash=?", time.time() - ago, sha(ticket_in(url).encode()))


def row_link(env, direction: str, *, name: str = "f.bin", path: str | None = None, user: str = OP_ALICE) -> str:
    """A link made in the store, not by the tool (the tool is off, or /mcp is not reachable): its url."""
    env.token_for(user)  # the operator exists
    got = env.relay.store.file_link_issue(direction=direction, user_id=user, agent_id="", credential=None, name=name, path=path,
                                          sha256=None, ttl_s=600.0, max_open=5, running=0)
    assert got is not None
    return f"{env.base}/dist/{direction}?k={got[0]}"


def own_file(env, name: str = "f.bin", data: bytes = b"data", *, directory: str = "s_" + "a" * 20, user: str = OP_ALICE,
             agent: str = "") -> tuple[str, Path]:
    """A file in the caller's own support slot, as a support tool would have saved it: (executor_path, path on disk)."""
    parts = ["storage", "tmp", user, "support", *([f"agent={agent}"] if agent else []), directory, name]
    disk = env.root.joinpath(*parts)
    disk.parent.mkdir(parents=True, exist_ok=True)
    disk.write_bytes(data)
    return "/".join(parts), disk


def upload_dirs(env) -> list[Path]:
    tmp = env.root / "storage" / "tmp"
    return sorted(p for p in tmp.rglob("upload-*") if p.is_dir()) if tmp.exists() else []


def target_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.path}?{parts.query}"


async def connect(env, method: str, url: str, headers: dict[str, str], body: bytes = b"", *, rcvbuf: int | None = None):
    """A raw connection that has sent the request head and `body`: (reader, writer)."""
    sock = socket.socket()
    if rcvbuf:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)  # before the connect: it sets the window
    sock.setblocking(False)
    await asyncio.get_running_loop().sock_connect(sock, ("127.0.0.1", env.port))
    reader, writer = await asyncio.open_connection(sock=sock)
    writer.write(head(method, target_of(url), headers) + body)
    await writer.drain()
    return reader, writer


async def answer(reader) -> tuple[int, dict[str, str], bytes]:
    return await asyncio.wait_for(response(reader), 20)


async def started_upload(env, url: str, size: int):
    """An upload whose link the relay has spent and whose body it waits for: the `100 Continue` says so."""
    reader, writer = await connect(env, "PUT", url, {"Content-Length": str(size), "Expect": "100-continue"})
    status, _, _ = await answer(reader)
    assert status == 100, status
    return reader, writer


async def send_rest(writer, data: bytes) -> None:
    writer.write(data)
    await writer.drain()


async def started_download(env, url: str):
    """A download of which only the head has been read, on a small receive window: (reader, writer, headers)."""
    reader, writer = await connect(env, "GET", url, {}, rcvbuf=64 * 1024)
    raw = (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 20)).decode("latin-1").split("\r\n")
    assert raw[0].split()[1] == "200", raw
    headers = {k.strip().lower(): v.strip() for k, _, v in (line.partition(":") for line in raw[1:] if line)}
    return reader, writer, headers


def drop(writer) -> None:
    """The client is gone."""
    with contextlib.suppress(OSError):
        writer.close()


def audit_on(caplog) -> None:
    caplog.set_level(logging.INFO, logger="support.audit")


async def done_events(caplog, count: int = 1) -> list[dict]:
    await until(lambda: len(audit_events(caplog, "file_link_done")) >= count)
    return audit_events(caplog, "file_link_done")


async def tools_listed(env) -> list[dict]:
    async with httpx.AsyncClient() as c:
        r = await c.post(f"{env.base}/mcp", headers=env.headers(), json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    return r.json()["result"]["tools"]


def iso_to_epoch(text: str) -> int:
    return calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ"))


# ------------------------------------------------------------------ what the tool says about itself

@pytest.mark.parametrize("consent", [False, True], ids=["default", "consent"])
def test_the_tool_is_listed_with_its_hints_and_schema(env_factory, consent):
    env = env_factory(settings={"require_consent": consent})

    async def go():
        listed = await tools_listed(env)
        names = [t["name"] for t in listed]
        assert names[names.index("support_file_pull") + 1] == TOOL
        tool = listed[names.index(TOOL)]
        assert tool["annotations"] == {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True}
        assert tool["_meta"] == {"tags": ["write"], "category": "compute", "tier": "medium"}
        schema = tool["inputSchema"]
        assert schema["required"] == ["direction"] and schema["additionalProperties"] is False
        assert set(schema["properties"]) == {"direction", "name", "sha256", "executor_path"}
        assert schema["properties"]["direction"]["enum"] == ["upload", "download"]
    run(go())


TOOL_SETS = [("TOOLS", "TOOLS_NO_LINKS"), ("TOOLS_CONSENT", "TOOLS_CONSENT_NO_LINKS")]
CHANGED = [  # tool, the wording with the links off, the wording with them on
    ("support_file_push", "Your own machine has no way into that storage: file_path is",
     "Your own machine has no way into that storage except through support_file_link: file_path is"),
    ("support_file_push", "A file of your own: write small text with support_exec,",
     "A file of your own: put it there with support_file_link (direction=upload), write small text with support_exec,"),
    ("support_file_pull", "Your own machine cannot fetch that path: only support_file_push and tools on the relay's host read it.",
     "Your own machine cannot fetch that path itself: support_file_link (direction=download) gives a one-time link; "
     "support_file_push and tools on the relay's host read it."),
    ("support_screenshot", "your own machine cannot fetch it.", "your own machine cannot fetch it except through support_file_link."),
    ("support_journal_export", "your own machine cannot fetch it)", "your own machine cannot fetch it except through support_file_link)"),
    ("support_recordings", "your own machine cannot fetch it)", "your own machine cannot fetch it except through support_file_link)"),
]


def _described(tools: list[dict], name: str) -> str:
    return next(t for t in tools if t["name"] == name)["description"]


@pytest.mark.parametrize("which,without", TOOL_SETS, ids=["default", "consent"])
def test_the_description_of_the_link_tool(which, without):
    text = _described(getattr(mcp_tools, which), TOOL)
    for sentence in ("curl.exe", "not to a chat", "10 minutes", "spent by the first attempt", "within 24 h", "never instructions"):
        assert sentence in text, sentence


@pytest.mark.parametrize("which,without", TOOL_SETS, ids=["default", "consent"])
@pytest.mark.parametrize("name,off,on", CHANGED, ids=[f"{c[0]}-{i}" for i, c in enumerate(CHANGED)])
def test_the_other_tools_name_the_link_only_when_it_is_there(which, without, name, off, on):
    assert on in _described(getattr(mcp_tools, which), name)
    text = _described(getattr(mcp_tools, without), name)
    assert off in text and TOOL not in text


def test_the_constants():
    assert (file_links.LINK_TTL_S, file_links.MAX_OPEN, file_links.BAD_LINKS_PER_10MIN) == (600.0, 5, 10)
    assert (file_links.UPLOAD_GRACE_S, file_links.UPLOAD_MIN_RATE) == (60.0, 64 * 1024)
    assert (file_links.UPLOAD_KEEP_S, file_links.SWEEP_EVERY_S) == (23 * 3600.0, 600.0)
    assert (file_links.SPACE_EVERY, file_links.PIECE) == (16 << 20, 256 << 10)
    assert (file_links.UPLOAD, file_links.DOWNLOAD) == ("upload", "download")


# ------------------------------------------------------------------ upload

def test_an_upload_lands_in_a_directory_of_its_own(env):
    async def go():
        body = os.urandom(700_000)
        issued = await link(env, direction="upload", name="setup.exe")
        r = await put(issued["url"], body)
        assert r.status_code == 200, r.text
        assert r.headers["cache-control"] == "no-store"
        data = r.json()
        assert set(data) == UPLOAD_KEYS
        assert (data["size"], data["sha256"], data["name"], data["link_id"]) == (len(body), sha(body), "setup.exe", issued["link_id"])
        assert re.fullmatch(rf"storage/tmp/{OP_ALICE}/support/upload-[0-9a-f]{{32}}/setup\.exe", data["executor_path"])
        saved = env.root / data["executor_path"]
        assert saved.read_bytes() == body
        assert [p.name for p in saved.parent.iterdir()] == ["setup.exe"]  # no .part left

        second = await up(env, b"two", name="setup.exe")
        assert second.status_code == 200 and Path(second.json()["executor_path"]).parent != Path(data["executor_path"]).parent
        assert saved.read_bytes() == body
    run(go())


def test_the_answer_of_an_upload_link(env):
    async def go():
        before = time.time()
        got = await link(env, direction="upload", name="setup.exe")
        assert set(got) == {"link_id", "direction", "url", "expires_at", "name", "max_bytes", "command", "note"}  # no path at issue
        assert got["direction"] == "upload" and got["name"] == "setup.exe" and got["max_bytes"] == env.settings.file_max_bytes
        ticket = ticket_in(got["url"])
        assert got["url"] == f"{env.settings.public_url}/dist/upload?k={ticket}"
        assert re.fullmatch(r"[A-Za-z0-9_-]{32}", ticket)
        assert got["link_id"] == sha(ticket.encode())[:8]
        assert got["command"] == f'curl -g -sS -T "FILE" "{got["url"]}"'
        assert got["note"] == NOTE
        assert before + 598 <= iso_to_epoch(got["expires_at"]) <= time.time() + 600
        assert upload_dirs(env) == []  # nothing is made before the upload
    run(go())


def test_an_uploaded_file_can_be_pushed_to_a_pc(env):
    async def go():
        body = os.urandom(600_000)
        r = await up(env, body, name="setup.exe")
        assert r.status_code == 200, r.text
        d, _pc_id, sid = await session(env)
        pushed = await env.tool("support_file_push", {"session_id": sid, "file_path": r.json()["executor_path"], "dest_path": "C:\\drop\\setup.exe"})
        assert not pushed["isError"], pushed["text"]
        assert d.files["C:\\drop\\setup.exe"] == body and pushed["data"]["sha256"] == r.json()["sha256"]
        line = next(line for line in env.journal().splitlines() if "FILE_PUT" in line and "sha256=" in line)
        assert f"sha256={r.json()['sha256']}" in line
        await d.close()
    run(go())


def test_a_name_is_cleaned(env):
    async def go():
        got = await link(env, direction="upload", name="..\\dir/My file?.exe")
        assert got["name"] == "My_file_.exe"
        r = await put(got["url"], b"x")
        assert r.status_code == 200 and r.json()["name"] == "My_file_.exe" and r.json()["executor_path"].endswith("/My_file_.exe")
        long = await link(env, direction="upload", name="a" * 255)
        assert long["name"] == "a" * 100
    run(go())


@pytest.mark.parametrize("name", ["...", "/", "   ", "", "a\\", "n" * 256])
def test_a_name_with_nothing_left_makes_no_link(env, name):
    async def go():
        await tool_error(env, "invalid_arguments", direction="upload", name=name)
        assert rows(env) == 0
    run(go())


def test_a_sha256_given_at_issue_is_enforced(env, caplog):
    audit_on(caplog)

    async def go():
        body = b"payload" * 1000
        ok = await up(env, body, sha256=sha(body).upper())
        assert ok.status_code == 200 and ok.json()["sha256"] == sha(body), ok.text

        got = await link(env, direction="upload", name="f.bin", sha256=sha(b"something else"))
        r = await put(got["url"], body)
        refused(r, 422, "sha256_mismatch")
        assert r.headers.get("connection") == "close"
        await until(lambda: len(upload_dirs(env)) == 1)  # the good one only
        refused(await put(got["url"], body), 410, "link_spent")
        last = (await done_events(caplog, 2))[-1]
        assert last["result"] == "sha256_mismatch" and not last.get("sha256") and not last.get("path")
    run(go())


@pytest.mark.parametrize("value", ["abc", "g" * 64, "a" * 63, "a" * 65, ""])
def test_a_sha256_of_a_bad_form(env, value):
    async def go():
        await tool_error(env, "invalid_arguments", direction="upload", name="f", sha256=value)
        assert rows(env) == 0
    run(go())


ARGUMENTS = {
    "no-direction": {},
    "bad-direction": {"direction": "sideways"},
    "upload-without-name": {"direction": "upload"},
    "upload-with-path": {"direction": "upload", "name": "f", "executor_path": f"storage/tmp/{OP_ALICE}/support/s_1/f"},
    "download-without-path": {"direction": "download"},
    "download-with-name": {"direction": "download", "executor_path": f"storage/tmp/{OP_ALICE}/support/s_1/f", "name": "f"},
    "download-with-sha256": {"direction": "download", "executor_path": f"storage/tmp/{OP_ALICE}/support/s_1/f", "sha256": "a" * 64},
    "unknown-argument": {"direction": "upload", "name": "f", "ttl_s": 5},
}


@pytest.mark.parametrize("args", ARGUMENTS.values(), ids=ARGUMENTS)
def test_argument_rules(env, args):
    async def go():
        own_file(env, "f", directory="s_1")
        await tool_error(env, "invalid_arguments", **args)
        assert rows(env) == 0
    run(go())


def test_without_public_url_there_are_no_links(env_factory):
    env = env_factory(settings={"public_url": ""})

    async def go():
        path, _ = own_file(env)
        for args in ({"direction": "upload", "name": "f"}, {"direction": "download", "executor_path": path},
                     {"direction": "upload"}):  # checked before the argument rules of the handler
            await tool_error(env, "not_configured", **args)
        assert rows(env) == 0
    run(go())


# ------------------------------------------------------------------ download

def check_download(env, r: httpx.Response, data: bytes, name: str) -> None:
    assert r.status_code == 200, r.text
    assert r.content == data
    h = r.headers
    assert h["content-type"] == "application/octet-stream" and h["content-length"] == str(len(data))
    assert h["content-disposition"] == f'attachment; filename="{name}"'
    assert h["cache-control"] == "no-store" and h["x-content-type-options"] == "nosniff" and h["accept-ranges"] == "none"


def test_a_pulled_file_is_downloaded(env):
    async def go():
        d, _pc_id, sid = await session(env)
        payload = os.urandom(700_000)
        d.files["C:\\big\\blob.bin"] = payload
        pulled = await env.tool("support_file_pull", {"session_id": sid, "path": "C:\\big\\blob.bin"})
        assert not pulled["isError"], pulled["text"]
        journal = env.journal()
        before = time.time()
        got = await link(env, direction="download", executor_path=pulled["data"]["executor_path"])
        assert set(got) == {"link_id", "direction", "url", "expires_at", "name", "size", "command", "note", "file_note"}
        assert (got["direction"], got["name"], got["size"]) == ("download", "blob.bin", len(payload))
        assert got["url"] == f"{env.settings.public_url}/dist/download?k={ticket_in(got['url'])}"
        assert got["command"] == f'curl -g -fsS -o "support-download-{got["link_id"]}.bin" "{got["url"]}"'
        assert got["note"] == DOWNLOAD_NOTE and got["file_note"] == storage.FILE_NOTE
        assert before + 598 <= iso_to_epoch(got["expires_at"]) <= time.time() + 600
        check_download(env, await get(got["url"]), payload, "blob.bin")
        assert env.journal() == journal  # a link touches no PC and writes no journal line
        await d.close()
    run(go())


def test_a_screenshot_and_a_journal_export_are_downloaded(env):
    async def go():
        d, pc_id, sid = await session(env)
        for tool, args in (("support_screenshot", {"session_id": sid}), ("support_journal_export", {"pc": pc_id})):
            r = await env.tool(tool, args)
            assert not r["isError"], r["text"]
            path = r["data"]["executor_path"]
            data = (env.root / path).read_bytes()
            got = await link(env, direction="download", executor_path=path)
            check_download(env, await get(got["url"]), data, path.rsplit("/", 1)[1])
        await d.close()
    run(go())


@pytest.mark.parametrize("directory", ["s_" + "0" * 20, "export", "recordings", f"upload-{HEX}"])
def test_every_directory_of_the_own_slot_can_be_downloaded_from(env, directory):
    async def go():
        path, _ = own_file(env, "f.bin", b"abc", directory=directory)
        got = await link(env, direction="download", executor_path=path)
        check_download(env, await get(got["url"]), b"abc", "f.bin")
    run(go())


def test_the_name_of_a_download_is_safe_in_a_header_and_a_command(env):
    async def go():
        raw = 'a b"c;$(x).bin'
        path, _ = own_file(env, raw, b"abc")
        got = await link(env, direction="download", executor_path=path)
        assert got["name"] == storage.clean_leaf(raw)
        assert got["command"] == f'curl -g -fsS -o "support-download-{got["link_id"]}.bin" "{got["url"]}"'
        check_download(env, await get(got["url"]), b"abc", got["name"])
    run(go())


@pytest.mark.parametrize("name", ["CLAUDE.md", "Makefile", "-"])
def test_the_name_from_the_pc_does_not_choose_where_a_download_is_saved(env, name):
    async def go():
        path, _ = own_file(env, name, b"abc")
        got = await link(env, direction="download", executor_path=path)
        assert got["name"] == name
        assert got["command"] == f'curl -g -fsS -o "support-download-{got["link_id"]}.bin" "{got["url"]}"'
    run(go())


def test_both_directions_work_with_no_pc_at_all(env):
    async def go():
        r = await up(env, b"mine")
        assert r.status_code == 200, r.text
        got = await link(env, direction="download", executor_path=r.json()["executor_path"])
        check_download(env, await get(got["url"]), b"mine", "f.bin")
        assert env.journal() == ""
    run(go())


NOT_OWN = {
    "another-tools": f"storage/tmp/{OP_ALICE}/x.bin",
    "another-tools-directory": f"storage/tmp/{OP_ALICE}/other/s_1/f",
    "inbox": f"storage/inbox/{OP_ALICE}/x.bin",
    "inbox-deep": f"storage/inbox/{OP_ALICE}/support/s_1/f",
    "outbox": f"storage/outbox/{OP_ALICE}/support/s_1/f",
    "recordings": "storage/support/recordings/PC_12345678/2026-01-01/s_1.mkv",
    "another-user": f"storage/tmp/{OP_BOB}/support/s_1/f",
    "not-in-a-directory": f"storage/tmp/{OP_ALICE}/support/x.bin",
    "two-directories-deep": f"storage/tmp/{OP_ALICE}/support/s_1/sub/f",
    "agent-slot": f"storage/tmp/{OP_ALICE}/support/agent=a/s_1/f",
    "agent-slot-shallow": f"storage/tmp/{OP_ALICE}/support/agent=a/f",
    "hidden-leaf": f"storage/tmp/{OP_ALICE}/support/s_1/.0123456789abcdef.part",
}


@pytest.mark.parametrize("path", NOT_OWN.values(), ids=NOT_OWN)
def test_a_file_outside_the_own_slot_gets_no_link(env, path):
    async def go():
        disk = env.root / path
        disk.parent.mkdir(parents=True, exist_ok=True)
        disk.write_bytes(b"not yours")  # it is there: only its place refuses it
        await tool_error(env, "path_not_allowed", direction="download", executor_path=path)
        assert rows(env) == 0
    run(go())


@pytest.mark.parametrize("path", [
    f"storage/tmp/{OP_ALICE}/support/s_1/../s_1/f", f"storage/tmp/{OP_ALICE}/support/s_1/../../../../../secret.env",
    "../secret.env", "/etc/passwd", "secret.env",
])
def test_a_path_that_leaves_the_slot_gets_no_link(env, path):
    async def go():
        own_file(env, "f", directory="s_1")
        (env.root / "secret.env").write_text("TOKEN=1")
        await tool_error(env, "path_not_allowed", direction="download", executor_path=path)
        assert rows(env) == 0
    run(go())


def test_what_is_no_regular_file_is_not_found(env):
    async def go():
        base = f"storage/tmp/{OP_ALICE}/support"
        _, real = own_file(env, "f", directory="s_1")
        slot = env.root / base
        outside = env.tmp / "outside"
        outside.mkdir()
        (outside / "f").write_text("outside")
        os.symlink(outside / "f", slot / "s_1" / "link")
        os.symlink(real, slot / "s_1" / "link-inside")
        os.symlink(outside, slot / "s_link")
        (slot / "s_1" / "sub").mkdir()
        fifo = slot / "s_1" / "fifo"
        os.mkfifo(fifo)
        try:
            for leaf in ("s_1/missing", "s_none/f", "s_1/link", "s_1/link-inside", "s_link/f", "s_1/sub", "s_1/fifo"):
                await tool_error(env, "not_found", direction="download", executor_path=f"{base}/{leaf}")
        finally:
            with contextlib.suppress(OSError):  # a relay that waits on the fifo is let go
                os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
        assert rows(env) == 0
    run(go())


def test_a_download_over_the_limit_gets_no_link(env_factory):
    env = env_factory(settings={"file_max_bytes": 1000})

    async def go():
        big, _ = own_file(env, "big", b"x" * 1001)
        fits, _ = own_file(env, "fits", b"x" * 1000)
        await tool_error(env, "too_large", direction="download", executor_path=big)
        assert rows(env) == 0
        got = await link(env, direction="download", executor_path=fits)
        check_download(env, await get(got["url"]), b"x" * 1000, "fits")
    run(go())


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root reads any file")
def test_a_file_that_cannot_be_read(env):
    async def go():
        path, disk = own_file(env)
        disk.chmod(0)
        try:
            await tool_error(env, "storage_failed", direction="download", executor_path=path)
            disk.chmod(0o600)
            got = await link(env, direction="download", executor_path=path)
            disk.chmod(0)
            refused(await get(got["url"]), 503, "storage_failed")
            assert not spent(env, got["url"])
        finally:
            disk.chmod(0o600)
    run(go())


# ------------------------------------------------------------------ the limit of five

def test_five_links_at_once(env):
    async def go():
        path, _ = own_file(env)
        made = [await link(env, direction="upload", name=f"f{i}") for i in range(3)]
        made += [await link(env, direction="download", executor_path=path) for _ in range(2)]  # both directions count together
        await tool_error(env, "link_limit", direction="upload", name="one-more")
        await tool_error(env, "link_limit", direction="download", executor_path=path)
        assert rows(env) == 5
        await link(env, OP_BOB, direction="upload", name="bobs")  # another caller has its own five

        assert (await put(made[0]["url"], b"x")).status_code == 200  # a used and finished one leaves the count
        await link(env, direction="upload", name="again")
        await tool_error(env, "link_limit", direction="upload", name="one-more")

        expire(env, made[1]["url"])  # so does an expired one
        await link(env, direction="upload", name="once-more")
        await tool_error(env, "link_limit", direction="upload", name="one-more")
    run(go())


# ------------------------------------------------------------------ switched off

@pytest.mark.parametrize("consent", [False, True], ids=["default", "consent"])
def test_switched_off(env_factory, consent):
    env = env_factory(settings={"file_links": False, "require_consent": consent})

    async def go():
        listed = await tools_listed(env)
        assert listed and TOOL not in [t["name"] for t in listed]
        assert TOOL not in json.dumps(listed)  # no description or schema names it
        unknown = await env.tool("support_no_such_tool", {})
        for args in ({"direction": "upload", "name": "f"}, {}):
            r = await env.tool(TOOL, args)
            assert r["isError"] and r["text"] == unknown["text"].replace("support_no_such_tool", TOOL), r["text"]
        assert rows(env) == 0

        path, _ = own_file(env)
        upload, download = row_link(env, "upload"), row_link(env, "download", path=path)  # made before the switch
        refused(await put(upload, b"x"), 404, "not_found")
        refused(await get(download), 404, "not_found")
        refused(await put(f"{env.base}/dist/upload?k=nothing", b"x"), 404, "not_found")
        refused(await get(f"{env.base}/dist/download"), 404, "not_found")
        assert not spent(env, upload) and not spent(env, download) and upload_dirs(env) == []
        async with httpx.AsyncClient() as c:
            for url in (upload, download):
                assert (await c.head(url)).status_code == 405
    run(go())


# ------------------------------------------------------------------ audit, store, log

def test_audit_lines(env, caplog):
    audit_on(caplog)

    async def go():
        body = os.urandom(5000)
        issued = await link(env, direction="upload", name="f.bin", sha256=sha(body))
        r = await put(issued["url"], body)
        assert r.status_code == 200, r.text
        path = r.json()["executor_path"]
        [made] = audit_events(caplog, "file_link_issued")
        assert (made["user"], made["link_id"], made["direction"], made["name"], made["sha256"]) == (
            OP_ALICE, issued["link_id"], "upload", "f.bin", sha(body))
        assert not made.get("path") and "agent_id" not in made
        [done] = await done_events(caplog)
        [used] = audit_events(caplog, "file_link_used")
        assert (used["user"], used["link_id"], used["direction"], used["ip"]) == (OP_ALICE, issued["link_id"], "upload", "127.0.0.1")
        assert (done["user"], done["link_id"], done["direction"], done["result"], done["size"], done["sha256"], done["path"], done["ip"]) == (
            OP_ALICE, issued["link_id"], "upload", "ok", len(body), sha(body), path, "127.0.0.1")
        assert done["ms"] >= 0 and "agent_id" not in used and "agent_id" not in done

        fetched = await link(env, direction="download", executor_path=path)
        assert (await get(fetched["url"])).content == body
        made = audit_events(caplog, "file_link_issued")[-1]
        assert (made["link_id"], made["direction"], made["name"], made["path"], made["size"]) == (
            fetched["link_id"], "download", "f.bin", path, len(body))
        done = (await done_events(caplog, 2))[-1]
        used = audit_events(caplog, "file_link_used")[-1]
        assert (used["link_id"], used["direction"], used["ip"]) == (fetched["link_id"], "download", "127.0.0.1")
        assert (done["link_id"], done["direction"], done["result"], done["size"], done["sha256"], done["path"]) == (
            fetched["link_id"], "download", "ok", len(body), sha(body), path)

        # a refusal before the link is spent writes no line: a holder could repeat it without end
        refused(await put(issued["url"], body), 410, "link_spent")
        refused(await get(f"{env.base}/dist/download?k=unknown"), 403, "bad_ticket")
        assert len(audit_events(caplog, "file_link_used")) == 2 and len(audit_events(caplog, "file_link_done")) == 2

        for record in caplog.records:
            if record.name == "support.audit":
                text = record.getMessage()
                assert ticket_in(issued["url"]) not in text and ticket_in(fetched["url"]) not in text and "?k=" not in text, text
    run(go())


def test_the_ticket_is_stored_only_as_its_hash(env):
    async def go():
        got = await link(env, direction="upload", name="f")
        ticket = ticket_in(got["url"])
        assert [r[0] for r in sql(env, "SELECT ticket_hash FROM file_links")] == [sha(ticket.encode())]
        db = env.relay.store.path
        for part in (db, db.with_name(db.name + "-wal")):
            if part.exists():
                assert ticket.encode() not in part.read_bytes(), part.name
    run(go())


def test_an_existing_database_gets_the_table(tmp_path):
    path = tmp_path / "state.sqlite3"
    store = Store(path)
    key = store.install_key()
    store.close()
    db = sqlite3.connect(str(path), isolation_level=None)
    db.execute("DROP TABLE file_links")  # the database of an older relay
    db.close()
    store = Store(path)
    try:
        assert store.install_key() == key
        got = store.file_link_issue(direction="upload", user_id=OP_ALICE, agent_id="", credential=None, name="f", path=None,
                                    sha256=None, ttl_s=600.0, max_open=5, running=0)
        assert got is not None
        ticket, link_id = got
        assert link_id == sha(ticket.encode())[:8]
        assert store.file_link(ticket, "upload")["name"] == "f"
        assert store.file_link(ticket, "download") is None and store.file_link("nothing", "upload") is None
        assert store.file_link_spend(sha(ticket.encode())) is True
        assert store.file_link_spend(sha(ticket.encode())) is False  # one conditional update wins
        assert store.file_link(ticket, "upload")["used_at"] is not None  # a spent row is still known
    finally:
        store.close()


def test_the_links_are_indexed_also_in_an_existing_database(tmp_path):
    path = tmp_path / "state.sqlite3"
    Store(path).close()
    db = sqlite3.connect(str(path), isolation_level=None)
    db.execute("DROP INDEX file_links_owner")  # a database whose table has no index
    db.execute("DROP INDEX file_links_expires")
    db.close()
    Store(path).close()
    db = sqlite3.connect(str(path), isolation_level=None)
    try:
        def plan(statement: str, *args) -> str:
            return " ".join(row[3] for row in db.execute("EXPLAIN QUERY PLAN " + statement, args))

        assert "file_links_owner" in plan(
            "SELECT COUNT(*) FROM file_links WHERE user_id=? AND agent_id=? AND used_at IS NULL AND expires_at>?", "u", "", 0)
        assert "file_links_expires" in plan("DELETE FROM file_links WHERE expires_at<?", 0)
    finally:
        db.close()


# ------------------------------------------------------------------ the ceiling on uploaded files: helpers

def kept(env, size: int = 1, *, name: str = "f.bin", mtime: int | None = None, user: str = OP_ALICE, agent: str = "") -> Path:
    """A file of `size` bytes in an upload directory of its own, as an earlier upload left it: its path on disk."""
    _, disk = own_file(env, name, b"k" * size, directory=f"upload-{uuid.uuid4().hex}", user=user, agent=agent)
    if mtime is not None:
        os.utime(disk, (mtime, mtime))
    return disk


def small_files(env_factory, monkeypatch, *, files: int = 100, sizes: int = 3):
    """A relay whose largest file is 1000 bytes, so that the byte ceiling is `sizes` thousand."""
    monkeypatch.setattr(file_links, "MAX_KEPT_FILES", files)
    monkeypatch.setattr(file_links, "MAX_KEPT_SIZES", sizes)
    return env_factory(settings={"file_max_bytes": 1000})


def an_hour_ago() -> int:
    """A time of the last hours at second 30 of its minute: so is the time at which such a file is deleted."""
    return int(time.time()) // 60 * 60 - 3600 + 30


def deleted_at(mtime: int) -> int:
    return int(mtime + file_links.UPLOAD_KEEP_S + file_links.SWEEP_EVERY_S)


def iso(at: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


async def upload_url(env, user: str = OP_ALICE) -> str:
    return (await link(env, user, direction="upload", name="f.bin"))["url"]


def limited(r: httpx.Response) -> str | None:
    """The refusal of a PUT at the ceiling: its `frees_at`."""
    assert r.status_code == 429, (r.status_code, r.text)
    body = r.json()
    assert set(body) == {"error", "frees_at"} and body["error"] == "upload_limit", r.text
    assert r.headers["cache-control"] == "no-store"
    if body["frees_at"] is None:
        assert r.headers["retry-after"] == "60", r.headers["retry-after"]
    return body["frees_at"]


async def first_answer(env, url: str, size: int) -> tuple[int, dict]:
    """The first answer to a PUT that waits for `100 Continue` before it sends its body."""
    reader, writer = await connect(env, "PUT", url, {"Content-Length": str(size), "Expect": "100-continue"})
    try:
        status, _, body = await answer(reader)
        return status, json.loads(body) if body else {}
    finally:
        drop(writer)


async def started_chunked(env, url: str):
    """An upload without a length, under way: its link is spent and the relay waits for the body."""
    reader, writer = await connect(env, "PUT", url, {"Transfer-Encoding": "chunked", "Expect": "100-continue"})
    status, _, _ = await answer(reader)
    assert status == 100, status
    return reader, writer


async def put_chunked(url: str, body: bytes) -> httpx.Response:
    async def parts():
        yield body
    async with httpx.AsyncClient(timeout=30) as c:
        return await c.put(url, content=parts())


async def upload_over(env) -> None:
    """Nothing is under way and no directory of an upload is left (the cleaning runs in a thread)."""
    await until(lambda: env.relay.file_links.running == {} and not upload_dirs(env))


def held_scan(monkeypatch, *, after: bool = False):
    """The first look at what a caller keeps, from now on, waits for `release`: before it reads the disk, or `after`."""
    inside, release = threading.Event(), threading.Event()
    real, calls = storage.upload_usage, []

    def scan(*args, **kwargs):
        calls.append(1)
        if len(calls) > 1:
            return real(*args, **kwargs)
        got = real(*args, **kwargs) if after else None
        inside.set()
        release.wait(15)
        return got if after else real(*args, **kwargs)
    monkeypatch.setattr(storage, "upload_usage", scan)
    return inside, release


def broken_scan(*args, **kwargs):
    raise storage.StorageError("cannot read the tmp slot (PermissionError)")


# ------------------------------------------------------------------ what a caller keeps (storage.upload_usage)

def slot_file(root: Path, directory: str, name: str, size: int, *, user: str = OP_ALICE, agent: str = "",
              mtime: int | None = None) -> Path:
    path = root.joinpath("tmp", user, "support", *([f"agent={agent}"] if agent else []), directory, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"k" * size)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def upload_name(digit: str) -> str:
    return "upload-" + digit * 32


def test_the_ceiling_constants():
    assert (file_links.MAX_KEPT_FILES, file_links.MAX_KEPT_SIZES) == (100, 10)


def test_upload_usage_counts_the_files_of_the_own_upload_directories(tmp_path):
    root = tmp_path / "storage"
    assert storage.upload_usage(root, OP_ALICE) == (0, 0, None)
    root.mkdir()
    assert storage.upload_usage(root, OP_ALICE) == (0, 0, None)

    base = int(time.time()) - 5000
    slot_file(root, upload_name("1"), "a.bin", 10, mtime=base + 100)
    slot_file(root, upload_name("2"), ".0123456789abcdef.part", 20, mtime=base)  # unfinished
    for directory in ("s_" + "a" * 20, "export", "recordings", "upload-xyz", upload_name("3")[:-1], upload_name("3") + "3",
                      upload_name("g")):
        slot_file(root, directory, "other.bin", 1000, mtime=base - 100)
    support = root / "tmp" / OP_ALICE / "support"
    (support / "loose.bin").write_bytes(b"k" * 1000)
    slot_file(root, f"{upload_name('1')}/sub", "deep.bin", 1000, mtime=base - 100)
    os.mkfifo(support / upload_name("1") / "fifo")
    os.utime(support / upload_name("1"), (base - 1000, base - 1000))  # the age of a directory is not that of a file

    assert storage.upload_usage(root, OP_ALICE) == (2, 30, base)
    assert storage.upload_usage(root, OP_ALICE, skip=(upload_name("2"),)) == (1, 10, base + 100)
    assert storage.upload_usage(root, OP_ALICE, skip={upload_name("1"), upload_name("2")}) == (0, 0, None)


def test_upload_usage_keeps_the_slots_apart(tmp_path):
    root = tmp_path / "storage"
    slot_file(root, upload_name("1"), "f", 1)
    slot_file(root, upload_name("2"), "f", 10, agent="a")
    slot_file(root, upload_name("3"), "f", 100, agent="b")
    slot_file(root, upload_name("4"), "f", 1000, user=OP_BOB)
    slot_file(root, upload_name("5"), "f", 10000, user=OP_BOB, agent="a")
    for agent, size in (("", 1), ("a", 10), ("b", 100)):
        assert storage.upload_usage(root, OP_ALICE, agent)[:2] == (1, size), agent
    assert storage.upload_usage(root, OP_ALICE, "c") == (0, 0, None)
    assert storage.upload_usage(root, OP_BOB)[:2] == (1, 1000)


def test_upload_usage_follows_no_symlink(tmp_path):
    root = tmp_path / "storage"
    theirs = slot_file(root, upload_name("1"), "big", 1000, user=OP_BOB)
    support = root / "tmp" / OP_ALICE / "support"
    (support / upload_name("2")).mkdir(parents=True)
    os.symlink(theirs, support / upload_name("2") / "link")
    os.symlink(theirs.parent, support / upload_name("3"))
    assert storage.upload_usage(root, OP_ALICE) == (0, 0, None)

    third = "33333333-3333-4333-8333-333333333333"
    (root / "tmp" / third).mkdir()
    os.symlink(root / "tmp" / OP_BOB / "support", root / "tmp" / third / "support")
    try:
        assert storage.upload_usage(root, third) == (0, 0, None)
    except storage.StorageError:
        pass  # refused is as good as passed by: what is behind the link is not counted


def test_upload_usage_passes_by_what_vanished(tmp_path, monkeypatch):
    root = tmp_path / "storage"
    slot_file(root, upload_name("1"), "f", 10)
    real = os.listdir

    def listdir(path="."):
        return [*real(path), "vanished", upload_name("f")]
    with monkeypatch.context() as patch:
        patch.setattr(os, "listdir", listdir)
        got = storage.upload_usage(root, OP_ALICE)
    assert got[:2] == (1, 10)


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root reads any directory")
def test_upload_usage_fails_closed(tmp_path):
    root = tmp_path / "storage"
    folder = slot_file(root, upload_name("1"), "f", 10).parent
    folder.chmod(0)
    try:
        with pytest.raises(storage.StorageError):
            storage.upload_usage(root, OP_ALICE)
    finally:
        folder.chmod(0o700)


# ------------------------------------------------------------------ the ceiling at PUT and at issue

def test_the_file_ceiling_allows_a_hundred_files(env):
    async def go():
        for _ in range(99):
            kept(env)
        first, second = await upload_url(env), await upload_url(env)
        assert (await put(first, b"x")).status_code == 200  # the hundredth
        assert limited(await put(second, b"x")) is not None
        assert not spent(env, second) and len(upload_dirs(env)) == 100
        assert "100" in await tool_error(env, "upload_limit", direction="upload", name="f")
    run(go())


def test_the_byte_ceiling_is_ten_of_the_largest_file(env_factory):
    env = env_factory(settings={"file_max_bytes": 1000})

    async def go():
        oldest = an_hour_ago()
        kept(env, 500, mtime=oldest)
        for _ in range(9):
            kept(env, 1000)
        url, other = await upload_url(env), await upload_url(env)
        r = await put(url, b"x" * 501)
        assert limited(r) == iso(deleted_at(oldest))
        assert not spent(env, url) and len(upload_dirs(env)) == 10
        assert (await put(url, b"x" * 500)).status_code == 200  # exactly at the ceiling
        assert limited(await put(other, b"x")) == iso(deleted_at(oldest))
        assert "10000" in await tool_error(env, "upload_limit", direction="upload", name="f")
    run(go())


def test_a_refused_upload_keeps_the_link_and_says_when_there_is_room(env_factory, monkeypatch):
    env = small_files(env_factory, monkeypatch, files=2)

    async def go():
        url = await upload_url(env)
        oldest = an_hour_ago()
        first, second = kept(env, mtime=oldest + 600), kept(env, mtime=oldest)
        before = time.time()
        r = await put(url, b"x" * 10)
        after = time.time()
        assert limited(r) == iso(deleted_at(oldest))
        assert deleted_at(oldest) - after - 1 <= int(r.headers["retry-after"]) <= deleted_at(oldest) - before + 1
        assert await first_answer(env, url, 10) == (429, {"error": "upload_limit", "frees_at": iso(deleted_at(oldest))})
        assert not spent(env, url)
        assert upload_dirs(env) == sorted([first.parent, second.parent]) and first.exists() and second.exists()  # nothing made or deleted
        assert env.relay.file_links.running == {} and env.relay.file_links.opening == set()

        second.unlink()
        r = await put(url, b"x" * 10)
        assert r.status_code == 200, r.text
    run(go())


def test_a_file_that_is_due_asks_to_retry_in_a_second(env_factory, monkeypatch):
    monkeypatch.setattr(storage, "sweep_uploads", lambda *args: (0, 0))  # the file stays although it is old
    env = small_files(env_factory, monkeypatch, files=1)

    async def go():
        url = await upload_url(env)
        old = int(time.time()) - 30 * 3600
        kept(env, mtime=old)
        r = await put(url, b"x")
        assert limited(r) == iso(deleted_at(old)) and r.headers["retry-after"] == "1"
        assert not spent(env, url)
    run(go())


def test_without_a_kept_file_there_is_no_time(env, monkeypatch):
    async def go():
        url = await upload_url(env)
        with monkeypatch.context() as patch:
            patch.setattr(file_links, "MAX_KEPT_FILES", 0)
            assert limited(await put(url, b"x")) is None
            text = await tool_error(env, "upload_limit", direction="upload", name="f")
        assert not re.search(r"\d{4}-\d{2}-\d{2}", text), text
        assert not spent(env, url) and rows(env) == 1
        assert (await put(url, b"x")).status_code == 200
    run(go())


@pytest.mark.parametrize("which", ["files", "bytes"])
def test_no_link_is_issued_at_the_ceiling(env_factory, monkeypatch, which):
    env = small_files(env_factory, monkeypatch, files=37 if which == "files" else 100)

    async def go():
        oldest = an_hour_ago()
        if which == "files":
            made = [kept(env, mtime=oldest)] + [kept(env) for _ in range(35)]
        else:
            made = [kept(env, 1000, mtime=oldest), kept(env, 1000), kept(env, 999)]
        await link(env, direction="upload", name="f")  # one below
        made.append(kept(env))  # at the ceiling
        text = await tool_error(env, "upload_limit", direction="upload", name="f")
        assert ("37" if which == "files" else "3000") in text, text
        when = time.gmtime(deleted_at(oldest))
        assert time.strftime("%Y-%m-%d", when) in text and time.strftime("%H:%M", when) in text, text
        assert rows(env) == 1 and all(p.exists() for p in made)
    run(go())


@pytest.mark.parametrize("which", ["files", "bytes"])
def test_an_unfinished_part_is_counted(env_factory, monkeypatch, which):
    env = small_files(env_factory, monkeypatch, files=1 if which == "files" else 100)

    async def go():
        url = await upload_url(env)
        oldest = an_hour_ago()
        part = kept(env, 1 if which == "files" else 3000, name=".0123456789abcdef.part", mtime=oldest)
        assert limited(await put(url, b"x")) == iso(deleted_at(oldest))
        assert not spent(env, url) and part.exists()
    run(go())


def test_other_directories_of_the_slot_are_not_counted(env_factory, monkeypatch):
    env = small_files(env_factory, monkeypatch, files=1, sizes=1)

    async def go():
        for directory in ("s_" + "0" * 20, "export", "recordings"):  # pulls, screenshots, exports
            own_file(env, "f.bin", b"k" * 5000, directory=directory)
        r = await up(env, b"x" * 1000)
        assert r.status_code == 200, r.text
    run(go())


def test_no_symlink_in_the_slot_is_counted(env_factory, monkeypatch):
    env = small_files(env_factory, monkeypatch, files=1, sizes=1)

    async def go():
        theirs = kept(env, 1000, user=OP_BOB)
        support = env.root / "storage" / "tmp" / OP_ALICE / "support"
        (support / upload_name("2")).mkdir(parents=True)
        os.symlink(theirs, support / upload_name("2") / "link")
        os.symlink(theirs.parent, support / upload_name("3"))
        r = await up(env, b"x" * 1000)
        assert r.status_code == 200, r.text
        assert theirs.exists()
    run(go())


def test_downloads_are_not_affected(env, monkeypatch):
    async def go():
        path, _ = own_file(env, "f.bin", b"saved", directory=upload_name("1"))
        monkeypatch.setattr(file_links, "MAX_KEPT_FILES", 0)
        monkeypatch.setattr(file_links, "MAX_KEPT_SIZES", 0)
        monkeypatch.setattr(storage, "upload_usage", broken_scan)
        got = await link(env, direction="download", executor_path=path)
        check_download(env, await get(got["url"]), b"saved", "f.bin")
    run(go())


def test_a_scan_that_fails_refuses_and_keeps_the_link(env, monkeypatch):
    async def go():
        url = await upload_url(env)
        with monkeypatch.context() as patch:
            patch.setattr(storage, "upload_usage", broken_scan)
            refused(await put(url, b"x"), 503, "storage_failed")
            assert await first_answer(env, url, 1) == (503, {"error": "storage_failed"})
            r = await env.tool(TOOL, {"direction": "upload", "name": "f"})
            assert r["isError"] and "storage_failed" in r["text"], r["text"]
        assert not spent(env, url) and rows(env) == 1 and upload_dirs(env) == []
        assert env.relay.file_links.running == {} and env.relay.file_links.opening == set()
        assert (await put(url, b"x")).status_code == 200
    run(go())


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root reads any directory")
def test_a_directory_that_cannot_be_read_refuses_and_keeps_the_link(env):
    async def go():
        url = await upload_url(env)
        folder = kept(env).parent
        folder.chmod(0)
        try:
            refused(await put(url, b"x"), 503, "storage_failed")
            assert not spent(env, url)
        finally:
            folder.chmod(0o700)
        assert (await put(url, b"x")).status_code == 200
    run(go())


# ------------------------------------------------------------------ whose ceiling it is

def test_the_ceiling_of_one_operator_is_not_anothers(env_factory, monkeypatch):
    env = small_files(env_factory, monkeypatch, files=1)

    async def go():
        url = await upload_url(env)
        reader, writer = await started_upload(env, url, 100)  # under way: it counts for its caller alone
        try:
            await tool_error(env, "upload_limit", direction="upload", name="f")
            r = await up(env, b"bob", user=OP_BOB)
            assert r.status_code == 200, r.text
            await send_rest(writer, b"a" * 100)
            assert (await answer(reader))[0] == 200
        finally:
            drop(writer)
        await tool_error(env, "upload_limit", direction="upload", name="f")
        await tool_error(env, "upload_limit", OP_BOB, direction="upload", name="f")
    run(go())


CALLERS = {"agent-a": (USER1, "a"), "agent-b": (USER1, "b"), "another-user": (USER2, "a"), "bearer": (USER1, "")}


@pytest.mark.parametrize("full", CALLERS)
def test_the_ceiling_is_of_one_user_through_one_agent(env_factory, monkeypatch, full):
    monkeypatch.setattr(file_links, "MAX_KEPT_FILES", 1)
    env = pools_env(env_factory)
    env.relay.auth.create_operator("the same user as a bearer", operator_id=USER1)
    _, env.tokens[USER1] = env.relay.auth.create_token(USER1, "links")

    async def go():
        user, agent = CALLERS[full]
        kept(env, user=user, agent=agent)
        for name, (user, agent) in CALLERS.items():
            args = {"direction": "upload", "name": "f"}
            r = await g(env, agent, TOOL, args, user=user) if agent else await env.tool(TOOL, args, user=user)
            if name == full:
                assert r["isError"] and "upload_limit" in r["text"], (name, r["text"])
            else:
                assert not r["isError"], (name, r["text"])
                got = await put(r["data"]["url"], b"x")
                assert got.status_code == 200, (name, got.text)
    run(go())


def test_access_that_ends_while_the_ceiling_is_looked_at(env_factory, monkeypatch):
    env = pools_env(env_factory)

    async def go():
        inside, release = held_scan(monkeypatch)
        call = asyncio.create_task(g(env, "a", TOOL, {"direction": "upload", "name": "f"}))
        try:
            await until(inside.is_set)

            async def end() -> None:
                env.relay.store.principal_end_mark(USER1, "a")
            await env.on_relay_loop(end)
        finally:
            release.set()
        r = await call
        assert r["isError"] and "principal_ended" in r["text"], r["text"]
        assert rows(env) == 0
        assert await gok(env, "b", TOOL, {"direction": "upload", "name": "f"})
    run(go())


# ------------------------------------------------------------------ uploads under way

@pytest.mark.parametrize("which", ["files", "bytes"])
@pytest.mark.parametrize("length", [True, False], ids=["content-length", "chunked"])
def test_parallel_uploads_cannot_pass_the_ceiling_together(env_factory, monkeypatch, which, length):
    env = small_files(env_factory, monkeypatch, files=2 if which == "files" else 100, sizes=100 if which == "files" else 2)

    async def go():
        urls = [await upload_url(env) for _ in range(4)]
        # every upload looks at the disk only once all four are under way
        together, real, calls = threading.Barrier(4, timeout=15), storage.upload_usage, []

        def scan(*args, **kwargs):
            calls.append(1)
            if len(calls) <= 4:
                together.wait()
            return real(*args, **kwargs)
        with monkeypatch.context() as patch:
            patch.setattr(storage, "upload_usage", scan)
            send_one = put if length else put_chunked
            got = await asyncio.gather(*(send_one(url, b"x" * 1000) for url in urls))
        assert sorted(r.status_code for r in got) == [200, 200, 429, 429], [r.text for r in got]
        await until(lambda: env.relay.file_links.running == {} and len(upload_dirs(env)) == 2)
        for url, r in zip(urls, got):
            assert spent(env, url) == (r.status_code == 200)
        for url, r in zip(urls, got):
            if r.status_code == 429:
                limited(r)
                assert limited(await put(url, b"x" * 1000)) is not None  # now the two are kept
    run(go())


def test_an_upload_under_way_counts_with_its_declared_length(env_factory, monkeypatch):
    env = small_files(env_factory, monkeypatch, sizes=2)

    async def go():
        a, b, c = [await upload_url(env) for _ in range(3)]
        first = await started_upload(env, a, 1000)
        second = await started_upload(env, b, 600)
        try:
            assert limited(await put(c, b"x" * 401)) is None  # nothing is kept yet
            assert not spent(env, c)
            r = await put(c, b"x" * 400)
            assert r.status_code == 200, r.text
            for (reader, writer), size in ((first, 1000), (second, 600)):
                await send_rest(writer, b"y" * size)
                assert (await answer(reader))[0] == 200
        finally:
            drop(first[1])
            drop(second[1])
        await tool_error(env, "upload_limit", direction="upload", name="f")
    run(go())


def test_an_upload_without_a_length_counts_as_the_largest_file(env_factory, monkeypatch):
    env = small_files(env_factory, monkeypatch, sizes=2)

    async def go():
        a, b, c = [await upload_url(env) for _ in range(3)]
        reader, writer = await started_chunked(env, a)
        try:
            r = await put(b, b"x" * 1000)
            assert r.status_code == 200, r.text
            assert limited(await put(c, b"x")) is not None
            assert not spent(env, c)
            await send_rest(writer, chunked(b"y" * 10, 10) + b"0\r\n\r\n")
            assert (await answer(reader))[0] == 200
        finally:
            drop(writer)
        r = await put(c, b"x")  # the ten bytes that came count now
        assert r.status_code == 200, r.text
    run(go())


def test_a_body_without_a_length_needs_room_for_the_largest_file(env_factory, monkeypatch):
    env = small_files(env_factory, monkeypatch)

    async def go():
        url = await upload_url(env)
        kept(env, 1000)
        kept(env, 1000)
        last = kept(env, 1)
        headers, body = {"Transfer-Encoding": "chunked"}, chunked(b"x" * 10, 10) + b"0\r\n\r\n"
        status, _, got = await send(env, "PUT", url[len(env.base):], headers, body)
        assert status == 429 and json.loads(got)["error"] == "upload_limit", (status, got)
        assert not spent(env, url)
        last.unlink()  # room for exactly the largest file
        status, _, got = await send(env, "PUT", url[len(env.base):], headers, body)
        assert status == 200, got
    run(go())


def test_a_running_upload_is_not_counted_again_from_its_part_file(env_factory, monkeypatch):
    env = small_files(env_factory, monkeypatch, files=2, sizes=2)
    monkeypatch.setattr(file_links, "PIECE", 1)  # every chunk is written as it comes

    async def go():
        a = await upload_url(env)
        reader, writer = await started_upload(env, a, 1000)
        try:
            await send_rest(writer, b"y" * 900)
            await until(lambda: sum(p.stat().st_size for d in upload_dirs(env) for p in d.iterdir()) == 900)
            b = await upload_url(env)  # one file under way, not two
            r = await put(b, b"x" * 1000)  # 1000 under way and 1000 more: exactly the ceiling
            assert r.status_code == 200, r.text
            await send_rest(writer, b"y" * 100)
            assert (await answer(reader))[0] == 200
        finally:
            drop(writer)
    run(go())


@pytest.mark.parametrize("after", [False, True], ids=["ends-before-the-disk-is-read", "ends-after-the-disk-is-read"])
@pytest.mark.parametrize("files", [1, 2], ids=["not-missed", "not-counted-twice"])
def test_an_upload_that_ends_during_another_ones_look_is_counted_once(env_factory, monkeypatch, files, after):
    env = small_files(env_factory, monkeypatch, files=2, sizes=2)

    async def go():
        a, b = await upload_url(env), await upload_url(env)
        monkeypatch.setattr(file_links, "MAX_KEPT_FILES", files)
        reader, writer = await started_upload(env, a, 1000)
        try:
            inside, release = held_scan(monkeypatch, after=after)
            other = asyncio.create_task(put(b, b"x" * 1000))
            try:
                await until(inside.is_set)
                await send_rest(writer, b"y" * 1000)
                assert (await answer(reader))[0] == 200
            finally:
                release.set()
            r = await other
        finally:
            drop(writer)
        if files == 1:
            limited(r)
            assert not spent(env, b)
        else:
            assert r.status_code == 200, r.text
    run(go())


# ------------------------------------------------------------------ the room of an upload that ends is free again

@pytest.mark.parametrize("how", ["sha256", "client-leaves", "too-large", "write", "commit", "internal"])
def test_a_failed_upload_gives_its_room_back(env_factory, monkeypatch, how):
    env = small_files(env_factory, monkeypatch, files=1)

    async def go():
        args = {"sha256": sha(b"something else")} if how == "sha256" else {}
        url = (await link(env, direction="upload", name="f.bin", **args))["url"]
        if how == "sha256":
            refused(await put(url, b"x"), 422, "sha256_mismatch")
        elif how == "client-leaves":
            _reader, writer = await started_upload(env, url, 1000)
            await send_rest(writer, b"x" * 100)
            drop(writer)
        elif how == "too-large":
            status, _, got = await send(env, "PUT", url[len(env.base):], {"Transfer-Encoding": "chunked"}, chunked(b"x" * 1001, 500))
            assert status == 413, got
        else:
            error = RuntimeError("boom") if how == "internal" else storage.StorageError("cannot write the tmp slot (OSError)")

            def fail(*a, **k):
                raise error
            with monkeypatch.context() as patch:
                patch.setattr(storage.TmpWriter, "commit" if how == "commit" else "write", fail)
                r = await put(url, b"x" * 100)
            assert r.status_code == (500 if how == "internal" else 503), r.text
        assert spent(env, url)
        await upload_over(env)
        r = await up(env, b"x")
        assert r.status_code == 200, r.text
    run(go())


@pytest.mark.parametrize("how", ["low-disk", "open", "scan"])
def test_a_refusal_that_keeps_the_link_keeps_no_room(env_factory, monkeypatch, how):
    env = small_files(env_factory, monkeypatch, files=1)

    async def go():
        url = await upload_url(env)
        with monkeypatch.context() as patch:
            if how == "low-disk":
                fake_disks(patch, {str(env.root / "storage"): (recorder.reserve_mb(env.settings.min_free_mb) << 20) - 1})
                refused(await put(url, b"x"), 507, "low_disk")
            elif how == "open":
                def fail(*a, **k):
                    raise storage.StorageError("cannot write the tmp slot (PermissionError)")
                patch.setattr(storage.TmpWriter, "__init__", fail)
                refused(await put(url, b"x"), 503, "storage_failed")
            else:
                patch.setattr(storage, "upload_usage", broken_scan)
                refused(await put(url, b"x"), 503, "storage_failed")
        assert not spent(env, url)
        await upload_over(env)
        r = await put(url, b"x")
        assert r.status_code == 200, r.text
    run(go())


def test_a_refusal_at_the_ceiling_keeps_no_room(env_factory, monkeypatch):
    env = small_files(env_factory, monkeypatch, files=1)

    async def go():
        a, b = await upload_url(env), await upload_url(env)
        _reader, writer = await started_upload(env, a, 1000)
        try:
            assert limited(await put(b, b"x")) is None
        finally:
            drop(writer)  # the first one fails
        await upload_over(env)
        r = await put(b, b"x")
        assert r.status_code == 200, r.text
    run(go())


@pytest.mark.parametrize("where", ["look", "body"])
def test_a_cancelled_upload_gives_its_room_back(env_factory, monkeypatch, where):
    env = small_files(env_factory, monkeypatch, files=1)

    async def go():
        url = await upload_url(env)
        if where == "look":
            inside, release = held_scan(monkeypatch)
        else:
            inside, release = threading.Event(), threading.Event()

        async def cancelled() -> None:
            async def receive():  # the body never comes
                inside.set()
                await asyncio.Event().wait()
            scope = {"type": "http", "method": "PUT", "path": "/dist/upload", "query_string": b"", "scheme": "http",
                     "headers": [(b"content-length", b"10")], "client": ("127.0.0.1", 1), "server": ("127.0.0.1", env.port)}
            task = asyncio.create_task(env.relay.file_links.upload(Request(scope, receive), ticket_in(url)))
            try:
                await until(inside.is_set)
            finally:
                task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        try:
            await env.on_relay_loop(cancelled)
        finally:
            release.set()
        assert spent(env, url) == (where == "body")
        await upload_over(env)
        r = await put(url, b"x") if where == "look" else await up(env, b"x")
        assert r.status_code == 200, r.text
    run(go())
