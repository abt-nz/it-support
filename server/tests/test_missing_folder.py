# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""`support_file_push` with a dest_path whose folder is not on the PC: the error names the first missing folder, found by listing the
parents (at most 6, within the time of the call). Whatever keeps the relay from telling leaves the PC's own error."""
from __future__ import annotations

import asyncio

import pytest

from conftest import OP_ALICE, OP_BOB, run
from fake_daemon import DEFAULT_FEATURES
from it_support import mcp_tools
from it_support.journal import JournalError, quote_value
from test_tools import session, tmp_slot

NOT_FOUND = "not_found: The system cannot find the path specified."


def listed(d) -> list[str]:
    return [m["path"] for m in d.received if m["t"] == "file_list"]


def lines(env, event) -> list[str]:
    return [ln for ln in env.journal().splitlines() if f" | {event} | " in ln]


async def push(env, sid, dest=None) -> dict:
    (tmp_slot(env) / "in.bin").write_bytes(b"abc")
    args = {"session_id": sid, "file_path": f"storage/tmp/{OP_ALICE}/in.bin", **({"dest_path": dest} if dest is not None else {})}
    return await env.tool("support_file_push", args)


async def refused_push(env, dest, *, missing=(), error=NOT_FOUND, errors=None, features=None):
    """An upload to ``dest`` that the PC refuses with ``error``: (the listings, the agent's error text)."""
    d, _, sid = await session(env, **({"features": features} if features else {}))
    d.put_error = {"error": error}
    d.missing_folders = set(missing)
    d.list_errors = dict(errors or {})
    r = await push(env, sid, dest)
    assert r["isError"], r["text"]
    out = listed(d), r["text"]
    await d.close()
    return out


def names(text: str, folder: str) -> None:
    assert (f"not_found: the folder {quote_value(folder)} does not exist on the PC (first missing folder of dest_path); "
            "nothing was uploaded and no folder is created: create it with support_exec or pass another dest_path") in text, text


def plain(text: str) -> None:
    """The message as it was: the PC's own not_found, no folder named."""
    assert "not_found" in text and "first missing folder" not in text and "does not exist on the PC" not in text, text


@pytest.mark.parametrize("dest, missing, lookups, first", [
    ("C:\\a\\f.txt", ["C:\\a"], ["C:\\a", "C:\\"], "C:\\a"),
    ("C:\\a\\b\\f.txt", ["C:\\a", "C:\\a\\b"], ["C:\\a\\b", "C:\\a", "C:\\"], "C:\\a"),
    ("C:\\a\\b\\f.txt", ["C:\\a\\b"], ["C:\\a\\b", "C:\\a"], "C:\\a\\b"),
    ("C:\\Data\\My Reports\\f.txt", ["C:\\Data\\My Reports"], ["C:\\Data\\My Reports", "C:\\Data"], "C:\\Data\\My Reports"),
    # five folders missing: the sixth listing is the drive's
    ("C:\\1\\2\\3\\4\\5\\f.txt", ["C:\\1", "C:\\1\\2", "C:\\1\\2\\3", "C:\\1\\2\\3\\4", "C:\\1\\2\\3\\4\\5"],
     ["C:\\1\\2\\3\\4\\5", "C:\\1\\2\\3\\4", "C:\\1\\2\\3", "C:\\1\\2", "C:\\1", "C:\\"], "C:\\1"),
], ids=["depth-1", "depth-2", "only-the-last", "blank-in-the-name", "depth-6"])
def test_the_first_missing_folder_is_named(env, dest, missing, lookups, first):
    async def go():
        asked, text = await refused_push(env, dest, missing=missing)
        assert asked == lookups
        names(text, first)
    run(go())


def test_seven_folders_deep_is_not_looked_up_to_the_drive(env):
    async def go():
        parts = ["C:\\1"]
        for i in range(2, 7):
            parts.append(f"{parts[-1]}\\{i}")
        asked, text = await refused_push(env, parts[-1] + "\\f.txt", missing=parts)
        assert asked == parts[::-1] and len(asked) == mcp_tools.FOLDER_LOOKUPS == 6  # C:\ itself was not listed
        plain(text)
    run(go())


def test_a_missing_drive_is_named(env):
    async def go():
        asked, text = await refused_push(env, "E:\\x\\f.txt", missing=["E:\\x", "E:\\"])
        assert asked == ["E:\\x", "E:\\"]
        assert ("not_found: the drive E: is not there for the program on the PC (a drive mapped by a user is not seen); "
                "nothing was uploaded: pass another dest_path") in text, text
        assert "create it with support_exec" not in text, text
    run(go())


def test_forward_slashes_are_read_as_folders(env):
    async def go():
        asked, text = await refused_push(env, "C:/a/b/f.txt", missing=["C:\\a\\b", "C:\\a"])
        assert asked == ["C:\\a\\b", "C:\\a", "C:\\"]
        names(text, "C:\\a")
    run(go())


def test_nothing_missing_leaves_the_message(env):
    async def go():
        asked, text = await refused_push(env, "C:\\a\\b\\f.txt")
        assert asked == ["C:\\a\\b"]
        plain(text)
    run(go())


@pytest.mark.parametrize("folder", ["C:\\a\\b", "C:\\a"], ids=["first-listing", "after-a-missing-one"])
def test_a_listing_that_fails_tells_nothing(env, folder):
    async def go():
        asked, text = await refused_push(env, "C:\\a\\b\\f.txt", missing=["C:\\a\\b"], errors={folder: "access_denied: no"})
        assert asked[-1] == folder
        plain(text)
    run(go())


def test_a_listing_without_an_answer_tells_nothing(env, monkeypatch):
    monkeypatch.setattr(mcp_tools, "FOLDER_LOOKUP_S", 1.0)  # under 1 s no listing is started at all

    async def go():
        asked, text = await refused_push(env, "C:\\a\\b\\f.txt", missing=["C:\\a\\b"], errors={"C:\\a": None})
        assert asked == ["C:\\a\\b", "C:\\a"]
        plain(text)
    run(go())


def test_no_listing_is_started_when_the_time_of_the_call_is_used_up(env, monkeypatch):
    monkeypatch.setattr(mcp_tools, "CALL_MAX_S", 0.5)

    async def go():
        asked, text = await refused_push(env, "C:\\a\\f.txt", missing=["C:\\a"])
        assert asked == []
        plain(text)
    run(go())


@pytest.mark.parametrize("dest", ["\\\\server\\share\\x\\f.txt", "C:\\a\\..\\b\\f.txt", "x\\y\\f.txt"], ids=["network", "dot-dot", "relative"])
def test_only_a_local_path_without_dot_dot_is_looked_up(env, dest):
    async def go():
        asked, text = await refused_push(env, dest, missing=["C:\\a"])
        assert asked == []
        plain(text)
    run(go())


def test_another_error_is_not_looked_up(env):
    async def go():
        asked, text = await refused_push(env, "C:\\a\\f.txt", missing=["C:\\a"], error="access_denied: no")
        assert asked == [] and "access_denied" in text
    run(go())


def test_the_protected_folder_upload_is_as_before(env):
    async def go():
        d, _, sid = await session(env)
        d.put_error = {"error": NOT_FOUND}
        r = await push(env, sid)
        assert r["isError"] and "protected_folder_gone" in r["text"], r["text"]
        assert listed(d) == [] and not lines(env, "FILE_LIST")
        await d.close()
    run(go())


def test_one_journal_line_after_the_result_of_the_upload(env):
    async def go():
        asked, _ = await refused_push(env, "C:\\a b\\c\\f.txt", missing=["C:\\a b\\c", "C:\\a b"])
        assert len(asked) == 3
        (line,) = lines(env, "FILE_LIST")
        deepest = quote_value("C:\\a b\\c")
        assert f"path={deepest} why=missing_folder lookups=3" in line, line
        journal = env.journal().splitlines()
        (result,) = [ln for ln in lines(env, "FILE_PUT") if "result=error" in ln]
        assert journal.index(result) < journal.index(line)
    run(go())


def test_the_listings_carry_no_ai_action(env):
    async def go():
        d, _, sid = await session(env, features=DEFAULT_FEATURES + ["ai_actions"])
        d.put_error = {"error": NOT_FOUND}
        d.missing_folders = {"C:\\a"}
        r = await push(env, sid, "C:\\a\\f.txt")
        names(r["text"], "C:\\a")
        assert [("ai_action" in m) for m in d.received if m["t"] in ("file_put", "file_list")] == [True, False, False]
        await d.close()
    run(go())


def test_the_session_ends_during_the_lookup(env):
    async def go():
        d, _, sid = await session(env)
        d.put_error = {"error": NOT_FOUND}
        d.missing_folders = {"C:\\a\\b", "C:\\a"}
        d.list_gate = asyncio.Event()
        task = asyncio.create_task(push(env, sid, "C:\\a\\b\\f.txt"))
        await d.wait_for(lambda: listed(d))
        await d.end_session()
        await d.wait_for(lambda: env.relay.sessions.get(sid).state == "ended")
        d.list_gate.set()
        r = await asyncio.wait_for(task, 15)
        assert r["isError"] and "first missing folder" not in r["text"], r["text"]
        assert listed(d) == ["C:\\a\\b"]
        await d.close()
    run(go())


def test_the_ai_place_leaves_during_the_lookup(env):
    """The session stays (another operator is in it): the place that has left asks the PC no more and is told no folder."""
    async def go():
        d, pc_id, sid = await session(env)
        other = await env.tool("support_session_open", {"pc": pc_id, "purpose": "bob joins"}, user=OP_BOB)
        assert not other["isError"], other["text"]
        d.put_error = {"error": NOT_FOUND}
        d.missing_folders = {"C:\\a\\b", "C:\\a"}
        d.list_gate = asyncio.Event()
        task = asyncio.create_task(push(env, sid, "C:\\a\\b\\f.txt"))
        await d.wait_for(lambda: listed(d))
        closed = await env.tool("support_session_close", {"session_id": sid, "kind": "ai"})
        assert not closed["isError"], closed["text"]
        assert env.relay.sessions.get(sid).state == "active"
        d.list_gate.set()
        r = await asyncio.wait_for(task, 15)
        assert r["isError"], r["text"]
        plain(r["text"])
        assert listed(d) == ["C:\\a\\b"]
        await d.close()
    run(go())


def test_a_journal_that_cannot_take_the_lookup_line_is_told(env, monkeypatch):
    async def go():
        append = env.relay.journal.append

        def full(*args, **kwargs):
            if "FILE_LIST" in args:
                raise JournalError("disk full")
            return append(*args, **kwargs)
        monkeypatch.setattr(env.relay.journal, "append", full)
        asked, text = await refused_push(env, "C:\\a\\f.txt", missing=["C:\\a"])
        assert asked == []
        assert "journal_failed" in text, text
    run(go())
