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
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest

from conftest import OP_ALICE, OP_BOB, run
from it_support import file_links, mcp_tools, storage
from it_support.config import Settings
from it_support.state import Store
from test_log_without_query import assert_absent, capture, info_lines_on, request_line, wait_for  # noqa: F401 — `capture` is a fixture
from test_prelogin_bodies import head, response
from test_prelogin_raw import until
from test_review_nits_16 import audit_events
from test_tools import session

TOOL = "support_file_link"
HEX = "0123456789abcdef" * 2
UPLOAD_KEYS = {"executor_path", "size", "sha256", "name", "link_id"}
NOTE = ("On Windows use curl.exe: in PowerShell curl is another command. The first attempt spends the link; give it to the command, "
        "not to a chat.")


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
    reader, writer = await connect(env, "GET", url, {}, rcvbuf=8192)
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


@pytest.mark.parametrize("which,without", TOOL_SETS, ids=["default", "consent"])
def test_the_list_without_links_lacks_exactly_one_tool(which, without):
    full, less = [t["name"] for t in getattr(mcp_tools, which)], [t["name"] for t in getattr(mcp_tools, without)]
    assert less == [n for n in full if n != TOOL] and len(less) == len(full) - 1
    assert TOOL not in json.dumps(getattr(mcp_tools, without))


def test_the_setting():
    assert Settings.from_env({}).file_links is True
    for value in ("false", "off", "0", "no"):
        assert Settings.from_env({"IT_SUPPORT_FILE_LINKS": value}).file_links is False, value
    for value in ("true", "on", "1", "yes"):
        assert Settings.from_env({"IT_SUPPORT_FILE_LINKS": value}).file_links is True, value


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
        assert got["command"] == f'curl -sS -T "FILE" "{got["url"]}"'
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
        assert got["command"] == f'curl -fsS -o "blob.bin" "{got["url"]}"'
        assert got["note"] == NOTE and got["file_note"] == storage.FILE_NOTE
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
        assert got["command"] == f'curl -fsS -o "{got["name"]}" "{got["url"]}"'
        check_download(env, await get(got["url"]), b"abc", got["name"])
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


def test_the_ticket_of_a_file_link_is_in_no_log_line(capture, env_factory):  # noqa: F811
    with capture() as out:
        env = env_factory()
        info_lines_on()

        async def go():
            issued = await link(env, direction="upload", name="f")
            r = await put(issued["url"], b"abc")
            codes = [r.status_code, (await put(issued["url"], b"abc")).status_code]
            fetched = await link(env, direction="download", executor_path=r.json()["executor_path"])
            codes.append((await get(fetched["url"])).status_code)
            return [ticket_in(issued["url"]), ticket_in(fetched["url"])], codes

        tickets, codes = run(go())
        assert codes == [200, 410, 200]
        wait_for(out, request_line("PUT", "/dist/upload", 200))
        wait_for(out, request_line("PUT", "/dist/upload", 410))
        wait_for(out, request_line("GET", "/dist/download", 200))
        assert_absent(out.getvalue(), *tickets)
