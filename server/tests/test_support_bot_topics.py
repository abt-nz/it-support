# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Support requests as bot topics (relay side), written from the design only: the conversation id, the company field of `request_msg`,
the responsible-operator tools, the `support_message` / `support_reply` webhook events, the notice when nobody is responsible, the backlog
flush, the `POST /bot/reply` endpoint and the places that must document it. Real uvicorn through `env`, the fake daemon playing the tray
service, the fake webhook recording every call."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi import Request
from fastapi.responses import JSONResponse

from conftest import OP_ALICE, OP_BOB, run
from it_support import mcp_tools, notify as notify_mod
from it_support.config import Settings
from it_support.notify import Notifier
from it_support.requests import RequestStore
from it_support.state import Store
from test_jobs import journal_lines, tool_in, until
from test_mcp_push import initialize, read_events, sse_headers
from test_prelogin_bodies import send
from test_quick import add_notify_route
from test_requests import FEATS, LOGIN, NAME, SECRET, SID, SID2, ok, rdaemon, tool

ROOT = Path(__file__).resolve().parents[2]
BOT_TOKEN = "bot-" + "k" * 40
UID = "1001"
UID2 = "tg:2002"
RNAME = "Мария Петрова"
COMPANY = "ООО Ромашка"
NOTICE_TAIL = "Set the responsible operators for support requests"
MARK = r'<untrusted:support id="(?P<id>[0-9a-f]+)">\n(?P<body>.*?)\n</untrusted:support id="(?P=id)">'


def cvid(pc_id: str, company: str, full_name: str, sid: str = SID) -> str:
    from it_support.conversation import conversation_id
    return conversation_id(pc_id, sid, company, full_name)


def old_cvid(company: str, full_name: str) -> str:
    """The id of earlier releases: company and full name only."""
    from it_support.conversation import old_conversation_id
    return old_conversation_id(company, full_name)


P1 = "pc_abcdefghijklmnopqrstuvwxyz"  # the PC of the pinned vectors


def sid_n(n: int) -> str:
    return f"S-1-5-21-1111111111-2222222222-3333333333-{3000 + n}"


async def cmsg(d, text=SECRET, sid=SID, **kw):
    """One `request_msg` with the company (default COMPANY); pass company=... to change it."""
    kw.setdefault("company", COMPANY)
    return await d.request_msg(sid, text, login=kw.pop("login", LOGIN), full_name=kw.pop("full_name", NAME), **kw)


def ev(notes, name):
    return [c["body"] for c in notes if c["body"]["event"] == name]


def add_gated_route(env):
    """A `/notify` that holds its FIRST call until `gate` is set (the bot worker is then busy sending message 1)."""
    calls: list[dict] = []
    gate = threading.Event()

    @env.hook.post("/notify")
    async def notify(request: Request):
        raw = await request.body()
        calls.append({"body": json.loads(raw), "raw": raw})
        if len(calls) == 1:
            for _ in range(500):
                if gate.is_set():
                    break
                await asyncio.sleep(0.01)
        return JSONResponse({"ok": True})

    return calls, gate


async def add_resp(env, uid=UID, name=RNAME, user=OP_ALICE):
    return await ok(env, "support_responsible_add", {"user_id": uid, "name": name}, user=user)


async def breply(env, body=None, token=BOT_TOKEN, *, raw: bytes | None = None, headers: dict | None = None) -> httpx.Response:
    h = {"Content-Type": "application/json"}
    if token is not None:
        h["Authorization"] = f"Bearer {token}"
    h.update(headers or {})
    content = raw if raw is not None else json.dumps(body, ensure_ascii=False).encode()
    async with httpx.AsyncClient(timeout=15) as c:
        return await c.post(f"{env.base}/bot/reply", content=content, headers=h)


def rbody(cv, text="Перезагрузите, пожалуйста, компьютер.", *, uid=UID, name=RNAME, reply_id="tg-1") -> dict:
    return {"reply_id": reply_id, "conversation_id": cv, "operator": {"user_id": uid, "name": name}, "text": text}


HOOK_URL = {"notify_webhook_url": "http://hook/notify"}  # the test Env hands the Notifier over directly; the setting says the same thing


@pytest.fixture()
def env(env_factory):
    """Shadows the harness fixture: the webhook URL is configured (the Notifier of the Env posts to the fake hook)."""
    return env_factory(settings=dict(HOOK_URL))


@pytest.fixture()
def benv(env_factory):
    """A relay with the bot endpoint on and a webhook that records (`.notes`)."""
    e = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    e.notes = add_notify_route(e)
    return e


async def bot_ready(env, text=SECRET, **kw):
    """A responsible operator, a connected PC and one message that reached the bot: (daemon, pc_id, ack, conversation_id)."""
    await add_resp(env)
    d, pc_id = await rdaemon(env, **kw)
    a = await cmsg(d, text)
    await until(lambda: len(ev(env.notes, "support_message")) >= 1)
    return d, pc_id, a, cvid(pc_id, COMPANY, NAME)


# ================================================================== conversation id

def test_normalize_case_whitespace_yo_and_nfkc():
    from it_support.conversation import normalize
    assert normalize("  Ольга   Петрова ") == "ольга петрова"
    assert normalize("ОЛЬГА ПЕТРОВА") == normalize("ольга петрова")
    assert normalize("Фёдор") == "федор" and normalize("ФЁДОР") == "федор" and normalize("Федор") == "федор"
    assert normalize("a\tb\n c\u00a0d\u2003e") == "a b c d e"           # tabs, newlines, NBSP, em space: one space
    assert normalize("Ａｃｍｅ") == "acme"                                 # NFKC: full-width letters
    assert normalize("ﬁle") == "file"                                    # NFKC + casefold ligature
    assert normalize("Straße") == "strasse"                               # casefold, not lower
    assert normalize("") == "" and normalize("   ") == "" and normalize(None) == ""


def test_conversation_id_shape_vector_and_stability():
    from it_support.conversation import CONVERSATION_RE, conversation_id, old_conversation_id
    sid = "S-1-5-21-1111111111-2222222222-3333333333-1001"
    cid = conversation_id(P1, sid, "ООО Ромашка", "Ольга Петрова")
    assert re.fullmatch(r"cv_[0-9a-f]{20}", cid) and CONVERSATION_RE.fullmatch(cid)
    assert not CONVERSATION_RE.fullmatch(cid + "\n") and not CONVERSATION_RE.fullmatch("cv_" + "g" * 20)
    assert cid == "cv_bb5547c63d461e29bd53"                               # sha256(pc, sid, "ооо ромашка", "ольга петрова" joined by 0x1f)[:20], pinned
    assert conversation_id(P1, sid, "", "Иванов") == "cv_4830ac7f52b0716cee89"
    assert conversation_id(P1, sid, "ООО Ромашка", "Ольга Петрова") == cid        # deterministic
    # the ids of earlier releases, which the record of old ids is keyed by
    assert old_conversation_id("ООО Ромашка", "Ольга Петрова") == "cv_7ff572187ac0585c4fe9"
    assert old_conversation_id("", "Иванов") == "cv_bf9805449f95baedd3f0"


def test_conversation_id_ignores_case_spaces_yo_and_tells_company_apart():
    from it_support.conversation import conversation_id

    def cid(company, full_name, pc_id=P1, sid=SID):
        return conversation_id(pc_id, sid, company, full_name)

    base = cid("ООО Ромашка", "Фёдор Петров")
    assert cid("ооо  ромашка ", "  ФЕДОР   ПЕТРОВ") == base
    assert cid("ООО\tРомашка", "ФЁДОР\u00a0Петров") == base
    assert cid("ООО Ромашка", "Фёдор Петров ") == base
    assert cid("ООО Ромашка 2", "Фёдор Петров") != base
    assert cid("ООО Ромашка", "Фёдор Иванов") != base
    assert cid("", "Иванов") != cid("ООО Ромашка", "Иванов")  # an old daemon's empty company is its own key
    assert cid("", "Иванов") == cid("   ", "иванов")
    # the separator keeps (company, name) pairs apart
    assert cid("a b", "c") != cid("a", "b c")
    assert cid("ab", "") != cid("a", "b")
    # the PC and the Windows account are part of the id
    assert cid("ООО Ромашка", "Фёдор Петров", pc_id="pc_" + "b" * 26) != base
    assert cid("ООО Ромашка", "Фёдор Петров", sid=SID2) != base


# ================================================================== config

def test_bot_token_setting_default_env_validation_and_repr(monkeypatch):
    assert Settings().bot_token == ""
    tok = "t" * 32
    assert Settings.from_env({"IT_SUPPORT_BOT_TOKEN": tok}).bot_token == tok
    assert Settings.from_env({"IT_SUPPORT_BOT_TOKEN": "z" * 512}).bot_token == "z" * 512
    assert Settings.from_env({"IT_SUPPORT_BOT_TOKEN": ""}).bot_token == ""
    for bad in ("short", "t" * 31, "t" * 513, "has space " + "t" * 32, "я" * 40, "tab\t" + "t" * 40, "new\nline" + "t" * 40):
        with pytest.raises(ValueError) as e:
            Settings.from_env({"IT_SUPPORT_BOT_TOKEN": bad})
        assert "IT_SUPPORT_BOT_TOKEN" in str(e.value), bad
    assert tok not in repr(Settings(bot_token=tok))


# ================================================================== storage

OLD_SCHEMA = """
CREATE TABLE support_requests (
  request_id TEXT PRIMARY KEY, pc_id TEXT NOT NULL, pc_name TEXT NOT NULL, user_sid TEXT NOT NULL, windows_login TEXT NOT NULL,
  full_name TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'open', created_at REAL NOT NULL, updated_at REAL NOT NULL,
  closed_at REAL, close_reason TEXT, closed_by TEXT, last_msg_id INTEGER NOT NULL DEFAULT 0, last_from TEXT,
  seen_upto INTEGER NOT NULL DEFAULT 0, shown_upto INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX support_requests_one_open ON support_requests(pc_id, user_sid) WHERE state='open';
CREATE INDEX support_requests_state ON support_requests(state, updated_at);
CREATE TABLE support_request_messages (
  request_id TEXT NOT NULL, id INTEGER NOT NULL, sender TEXT NOT NULL, text TEXT NOT NULL, at REAL NOT NULL,
  full_name TEXT, operator TEXT, kind TEXT, cmid TEXT, shown INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (request_id, id)
);
CREATE TABLE support_request_cmids (
  pc_id TEXT NOT NULL, user_sid TEXT NOT NULL, cmid TEXT NOT NULL, at REAL NOT NULL, ack_json TEXT NOT NULL,
  PRIMARY KEY (pc_id, user_sid, cmid)
);
"""


def test_migration_of_an_old_database_adds_columns_backfills_and_is_idempotent(tmp_path):
    from it_support.conversation import old_conversation_id
    path = tmp_path / "support.sqlite3"
    raw = sqlite3.connect(path)
    raw.executescript(OLD_SCHEMA)
    raw.execute("INSERT INTO support_requests(request_id,pc_id,pc_name,user_sid,windows_login,full_name,state,created_at,updated_at,last_msg_id,last_from) "
                "VALUES('rq_aaaaaaaaaaaaaaaaaaaa','pc_x','WIN','S-1-5-21-1','D\\u','Ольга  Петрова','open',1000,1000,1,'user')")
    raw.execute("INSERT INTO support_request_messages(request_id,id,sender,text,at,full_name,cmid) VALUES('rq_aaaaaaaaaaaaaaaaaaaa',1,'user','hi',1000,'Ольга  Петрова','c1')")
    raw.commit()
    raw.close()

    def look():
        db = sqlite3.connect(path)
        db.row_factory = sqlite3.Row
        req = dict(db.execute("SELECT * FROM support_requests").fetchone())
        m = dict(db.execute("SELECT * FROM support_request_messages").fetchone())
        cols = {r["name"] for r in db.execute("PRAGMA table_info(support_requests)")}
        mcols = {r["name"] for r in db.execute("PRAGMA table_info(support_request_messages)")}
        idx = {r["name"] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        tables = {r["name"] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        db.close()
        return req, m, cols, mcols, idx, tables

    s = Store(path)
    s.close()
    req, m, cols, mcols, idx, tables = look()
    assert {"company", "conversation_id"} <= cols and {"company", "bot_state", "bot_at", "author_id", "reply_id"} <= mcols
    assert req["company"] == "" and req["conversation_id"] == old_conversation_id("", "Ольга  Петрова")  # the backfill; never for the bot, so it keeps the old id
    assert req["full_name"] == "Ольга  Петрова" and req["state"] == "open"  # nothing else touched
    assert m["bot_state"] is None and m["text"] == "hi"  # old messages are never sent to the bot
    assert {"support_requests_conv", "support_request_messages_bot"} <= idx
    assert {"support_responsibles", "support_bot_replies"} <= tables
    again = Store(path)  # a second open is a no-op
    again.close()
    req2, m2, cols2, mcols2, idx2, tables2 = look()
    assert (req2, m2, cols2, mcols2, idx2, tables2) == (req, m, cols, mcols, idx, tables)


@pytest.fixture()
def rstore(tmp_path):
    s = Store(tmp_path / "support.sqlite3")
    yield RequestStore(s, 50), s
    s.close()


def _held(st, rid, sid, cmid, text, now, *, pc="pc_x", company="Acme", name="N"):
    return st.add_user_message(request_id=rid, opened=True, pc_id=pc, pc_name="WIN", sid=sid, login="D\\u", full_name=name, company=company, text=text,
                               cmid=cmid, now=now,  # no responsible operator: the store marks the message `hold` in the same transaction
                               ack={"t": "request_ack", "cmid": cmid, "ok": True, "request_id": rid, "msg_id": 1, "at": "x", "opened": True, "state": "open"})


def test_store_responsibles_flush_only_held_messages_of_open_requests_in_order(rstore):
    st, _ = rstore
    ra, rb, rc = "rq_" + "a" * 20, "rq_" + "b" * 20, "rq_" + "c" * 20
    _held(st, ra, "S-1-5-21-1", "c1", "one", 1000.0)
    _held(st, rb, "S-1-5-21-2", "c2", "two", 1001.0)
    _held(st, rc, "S-1-5-21-3", "c3", "three-closed", 1002.0)
    assert st.close(rc, "support", "Op", 1003.0)
    assert st.responsibles() == []
    added, was_empty, flushed = st.responsible_add("u1", "Мария", "admin", 2000.0)
    assert added is True and was_empty is True
    assert [(r["request_id"], r["id"]) for r in flushed] == [(ra, 1), (rb, 1)]  # ordered, the closed request is left out
    assert {(r["request_id"]): r["bot_state"] for r in [dict(x) for x in [st.messages(ra)[0], st.messages(rb)[0], st.messages(rc)[0]]]} == {ra: "queued", rb: "queued", rc: "hold"}
    assert [r["user_id"] for r in st.responsibles()] == ["u1"] and st.responsibles()[0]["name"] == "Мария"
    assert st.responsible_add("u2", "", "admin", 2001.0)[1:] == (False, [])  # non-empty -> non-empty: nothing to flush
    added, was_empty, flushed = st.responsible_add("u1", "Мария П.", "admin", 2002.0)
    assert added is False and was_empty is False and flushed == []
    assert [r["name"] for r in st.responsibles() if r["user_id"] == "u1"] == ["Мария П."]
    assert st.responsible_remove("u1") is True and st.responsible_remove("u1") is False
    assert st.responsible_remove("u2") is True and st.responsibles() == []
    # empty again: the next add flushes what is hold (the closed request still excluded)
    st.add_user_message(request_id=ra, opened=False, pc_id="pc_x", pc_name="WIN", sid="S-1-5-21-1", login="D\\u", full_name="N", company="Acme", text="later",
                        cmid="c4", now=3000.0, ack={"t": "request_ack", "cmid": "c4", "ok": True, "request_id": ra, "msg_id": 2, "at": "x", "opened": False, "state": "open"})
    assert [(r["request_id"], r["id"]) for r in st.responsible_add("u3", "", "admin", 3001.0)[2]] == [(ra, 2)]


def test_store_bot_state_and_reply_record_roundtrip(rstore):
    st, _ = rstore
    ra = "rq_" + "a" * 20
    _held(st, ra, "S-1-5-21-1", "c1", "one", 1000.0)
    for state in ("queued", "sending", "sent", "failed", "hold"):
        st.set_bot_state(ra, 1, state, 1001.0)
        assert st.messages(ra)[0]["bot_state"] == state
    assert st.messages(ra)[0]["company"] == "Acme"
    assert st.get(ra)["company"] == "Acme" and re.fullmatch(r"cv_[0-9a-f]{20}", st.get(ra)["conversation_id"])


# ================================================================== the company field of request_msg

def test_company_missing_or_null_is_empty_and_the_ack_is_ok(env):
    async def go():
        d, pc_id = await rdaemon(env)
        cmid = "no-company-1"
        await d.send({"t": "request_msg", "cmid": cmid, "user": {"sid": SID, "login": LOGIN}, "full_name": NAME, "text": "from an old daemon", "at": "x"})
        await d.wait_for(lambda: cmid in d.acks)
        assert d.acks[cmid]["ok"] is True
        rid = d.acks[cmid]["request_id"]
        st = env.relay.requests.store
        assert st.get(rid)["company"] == "" and st.get(rid)["conversation_id"] == cvid(pc_id, "", NAME)
        assert st.messages(rid)[0]["company"] == ""
        ack = await cmsg(d, "null company", company=None)
        assert ack["ok"] is True and st.get(rid)["company"] == "" and [m["company"] for m in st.messages(rid)] == ["", ""]
        ack = await cmsg(d, "empty company", company="")
        assert ack["ok"] is True and st.get(rid)["company"] == ""
        await d.close()
    run(go())


def test_company_is_trimmed_stored_per_message_and_journaled(env):
    async def go():
        d, pc_id = await rdaemon(env)
        a = await cmsg(d, "first", company="  ООО Ромашка  ")
        assert a["ok"] is True
        rid = a["request_id"]
        st = env.relay.requests.store
        assert st.get(rid)["company"] == COMPANY and st.get(rid)["conversation_id"] == cvid(pc_id, COMPANY, NAME)
        assert st.messages(rid)[0]["company"] == COMPANY
        line = journal_lines(env, "REQUEST_OPEN")[0].split(" | ", 4)[4]
        assert line == f'request_id={rid} sid={SID} login={LOGIN} full_name="{NAME}" company="{COMPANY}"'
        # the person types the company differently in the next message: the request follows the latest values
        b = await cmsg(d, "second", company="Другая компания")
        assert b["ok"] is True and b["request_id"] == rid
        row = st.get(rid)
        assert row["company"] == "Другая компания" and row["conversation_id"] == cvid(pc_id, "Другая компания", NAME)
        assert [m["company"] for m in st.messages(rid)] == [COMPANY, "Другая компания"]
        c = await cmsg(d, "third", full_name="Ольга Иванова", company="Другая компания")
        assert st.get(rid)["full_name"] == "Ольга Иванова" and st.get(rid)["conversation_id"] == cvid(pc_id, "Другая компания", "Ольга Иванова")
        await d.close()
    run(go())


def test_bad_company_is_bad_request_and_not_journaled(env):
    async def go():
        d, _ = await rdaemon(env)
        for bad in (5, ["a"], {"x": 1}, True, "я" * 101, "a\tb", "a\nb", "a\x00b", "a\x07b"):
            ack = await cmsg(d, "hi", company=bad)
            assert ack["ok"] is False and ack["error"] == "bad_request", (bad, ack)
        assert journal_lines(env, "REQUEST_OPEN") == [] and journal_lines(env, "REQUEST_MSG") == []
        assert env.relay.requests.store.select(state="all") == []
        ok_ack = await cmsg(d, "hi", company="я" * 100)  # the limit itself is fine
        assert ok_ack["ok"] is True
        await d.close()
    run(go())


# ================================================================== responsible operators: tools

def test_the_three_tools_are_in_the_catalogue():
    tools = {t["name"]: t for t in mcp_tools.TOOLS}
    assert mcp_tools.CAPABILITY == "support"
    spec = {"support_responsibles_list": (set(), [], "low", "read"), "support_responsible_add": ({"user_id", "name"}, ["user_id"], "medium", "write"),
            "support_responsible_remove": ({"user_id"}, ["user_id"], "medium", "write")}
    for n, (props, required, tier, rw) in spec.items():
        assert n in tools and n in mcp_tools.TOOL_NAMES and n in mcp_tools.HANDLERS, n
        t = tools[n]
        assert set(t["inputSchema"]["properties"]) == props and t["inputSchema"]["required"] == required and t["inputSchema"]["additionalProperties"] is False
        assert t["_meta"]["tier"] == tier and t["rw"] == rw
        if rw == "write":
            assert t["_meta"]["category"] == "admin"
    from it_support import app
    assert "support_responsible_add" in app.INSTRUCTIONS


def test_responsibles_list_add_upsert_remove(benv):
    env = benv

    async def go():
        r = await ok(env, "support_responsibles_list", {})
        assert r["mode"] == "agents" and r["responsibles"] == [] and r["held"] == 0 and r["failed"] == 0
        assert r["webhook_configured"] is True and r["bot_reply_endpoint"] is True
        a = await add_resp(env, UID, "  Мария   Петрова ")
        assert a["user_id"] == UID and unmarked(a["name"])[0] == "Мария Петрова" and a["added"] is True and a["mode"] == "bot" and a["backlog"] == 0
        assert [x["user_id"] for x in a["responsibles"]] == [UID]
        lst = await ok(env, "support_responsibles_list", {})
        assert lst["mode"] == "bot" and lst["responsibles"][0]["user_id"] == UID and unmarked(lst["responsibles"][0]["name"])[0] == "Мария Петрова"
        assert set(lst["responsibles"][0]) >= {"user_id", "name", "added_at", "added_by"} and lst["responsibles"][0]["added_at"]
        again = await add_resp(env, UID, "Мария П.")  # upsert: the name is updated
        assert again["added"] is False and unmarked(again["name"])[0] == "Мария П." and len(again["responsibles"]) == 1
        no_name = await ok(env, "support_responsible_add", {"user_id": UID2})
        assert no_name["name"] == "" and {x["user_id"] for x in no_name["responsibles"]} == {UID, UID2}
        # another operator sees the same list (it is per relay)
        assert {x["user_id"] for x in (await ok(env, "support_responsibles_list", {}, user=OP_BOB))["responsibles"]} == {UID, UID2}
        rm = await ok(env, "support_responsible_remove", {"user_id": UID})
        assert rm["removed"] is True and rm["mode"] == "bot" and [x["user_id"] for x in rm["responsibles"]] == [UID2]
        assert (await ok(env, "support_responsible_remove", {"user_id": UID}))["removed"] is False
        last = await ok(env, "support_responsible_remove", {"user_id": UID2})
        assert last["removed"] is True and last["mode"] == "agents" and last["responsibles"] == []
    run(go())


def unmarked(value: str) -> tuple[str, str]:
    """(name, marker id) of a value that is exactly one untrusted wrapper."""
    m = re.fullmatch(MARK, value, re.DOTALL)
    assert m and "untrusted" not in m["body"], repr(value)
    return m["body"], m["id"]


def names_of(answer: dict) -> tuple[dict[str, str], set[str]]:
    """The names of one answer by user_id, unwrapped ("" stays ""), and the marker ids they carry; the other fields are plain."""
    names, ids = {}, set()
    for x in answer["responsibles"]:
        assert "untrusted" not in x["user_id"] + x["added_by"]
        name = x["name"]
        if name:
            name, mid = unmarked(name)
            ids.add(mid)
        names[x["user_id"]] = name
    return names, ids


def test_every_responsible_name_in_an_answer_is_marked_as_untrusted(benv):
    env = benv
    both = {UID: RNAME, UID2: "Olya"}  # Cyrillic with a space, and a plain Latin name: every non-empty name is wrapped

    def top(answer):
        """The top-level name of an add answer, wrapped once, under the same marker id as the list."""
        name, mid = unmarked(answer["name"])
        names, ids = names_of(answer)
        assert names[answer["user_id"]] == name and ids == {mid} and answer["user_id"] in both
        return name

    async def go():
        assert top(await add_resp(env, UID, RNAME)) == RNAME
        added = await add_resp(env, UID2, "Olya")
        assert top(added) == "Olya" and added["user_id"] == UID2
        for answer in (added, await ok(env, "support_responsibles_list", {})):
            names, ids = names_of(answer)
            assert names == both and len(ids) == 1
            assert {x["added_by"] for x in answer["responsibles"]} == {OP_ALICE}
        assert {r["user_id"]: r["name"] for r in env.relay.requests.store.responsibles()} == both  # stored plain
        nameless = await ok(env, "support_responsible_add", {"user_id": "u3"})
        assert nameless["user_id"] == "u3" and nameless["name"] == ""
        for answer in (nameless, await ok(env, "support_responsibles_list", {})):
            names, ids = names_of(answer)
            assert names == {**both, "u3": ""} and len(ids) == 1
        removed = await ok(env, "support_responsible_remove", {"user_id": UID})
        names, ids = names_of(removed)
        assert names == {UID2: "Olya", "u3": ""} and len(ids) == 1
    run(go())


def test_responsible_arguments_are_validated(benv):
    env = benv

    async def go():
        for good in ("123456789", "tg:123", "u@example.com", "a.b_c-d", "11111111-1111-4111-8111-111111111111", "x" * 128):
            r = await tool(env, "support_responsible_add", {"user_id": good})
            assert not r["isError"], (good, r["text"])
            assert (await ok(env, "support_responsible_remove", {"user_id": good}))["removed"] is True
        for bad in ("", " ", "-x", ".x", "a b", "a\nb", "x" * 129, "я", "a/b"):
            r = await tool(env, "support_responsible_add", {"user_id": bad})
            assert r["isError"] and "invalid_argument" in r["text"], (bad, r["text"])
            r = await tool(env, "support_responsible_remove", {"user_id": bad})
            assert r["isError"] and "invalid_argument" in r["text"], (bad, r["text"])
        for bad in (123, None, ["1"], {"a": 1}, True):  # wrong types are refused too
            assert (await tool(env, "support_responsible_add", {"user_id": bad}))["isError"], bad
            assert (await tool(env, "support_responsible_remove", {"user_id": bad}))["isError"], bad
        for bad_name in ("x" * 101, "a\x00b", "a\x07b"):
            r = await tool(env, "support_responsible_add", {"user_id": UID, "name": bad_name})
            assert r["isError"] and "invalid_argument" in r["text"], (bad_name, r["text"])
        assert (await tool(env, "support_responsible_add", {"user_id": UID, "name": 5}))["isError"]
        assert (await ok(env, "support_responsibles_list", {}))["responsibles"] == []  # nothing was stored
    run(go())


def test_adding_is_refused_without_a_webhook_and_at_the_limit(benv):
    env = benv

    async def go():
        for i in range(50):
            assert not (await tool(env, "support_responsible_add", {"user_id": f"u{i}"}))["isError"]
        r = await tool(env, "support_responsible_add", {"user_id": "u50"})
        assert r["isError"] and "too_many_responsibles" in r["text"]
        assert len((await ok(env, "support_responsibles_list", {}))["responsibles"]) == 50
        for i in range(50):
            await ok(env, "support_responsible_remove", {"user_id": f"u{i}"})
        old = env.relay.notifier
        env.relay.notifier = Notifier("")  # no webhook URL: nothing could reach the bot
        object.__setattr__(env.relay.settings, "notify_webhook_url", "")
        try:
            r = await tool(env, "support_responsible_add", {"user_id": UID})
            assert r["isError"] and "not_configured" in r["text"]
            lst = await ok(env, "support_responsibles_list", {})
            assert lst["responsibles"] == [] and lst["webhook_configured"] is False and lst["mode"] == "agents"
        finally:
            env.relay.notifier = old
            object.__setattr__(env.relay.settings, "notify_webhook_url", HOOK_URL["notify_webhook_url"])
    run(go())


def test_responsible_changes_are_audited(benv, caplog):
    env = benv

    async def go():
        with caplog.at_level(logging.INFO, logger="support.audit"):
            await add_resp(env)
            await ok(env, "support_responsible_remove", {"user_id": UID})
    run(go())
    events = []
    for r in caplog.records:
        try:
            events.append(json.loads(r.getMessage()))
        except ValueError:
            pass
    added = [e for e in events if e.get("event") == "support_responsible_added"]
    removed = [e for e in events if e.get("event") == "support_responsible_removed"]
    assert len(added) == 1 and added[0]["responsible"] == UID and added[0]["user"] == OP_ALICE
    assert len(removed) == 1 and removed[0]["responsible"] == UID and removed[0]["user"] == OP_ALICE


# ================================================================== agents mode: nobody is responsible

def test_notice_text_company_forms_preview_cut_and_control_characters(env):
    async def go():
        notes = add_notify_route(env)
        d, pc_id = await rdaemon(env)
        a = await cmsg(d, "У меня не работает VPN", sid=sid_n(1))
        await until(lambda: len(ev(notes, "support_request")) == 1)
        b = ev(notes, "support_request")[0]
        assert b["text"] == f"New request from client {COMPANY} ({NAME}): У меня не работает VPN. {NOTICE_TAIL}"
        assert b["conversation_id"] == cvid(pc_id, COMPANY, NAME, sid=sid_n(1)) and b["full_name"] == NAME and b["company"] == COMPANY
        assert b["message_preview"] == "У меня не работает VPN" and b["responsibles_missing"] is True
        assert b["reason"] == "opened" and b["request_id"] == a["request_id"] and b["pc_id"] == pc_id and b["login"] == LOGIN and b["v"] == 1
        # an old daemon's empty company: just the name
        await cmsg(d, "нет сети", sid=sid_n(2), company="")
        await until(lambda: len(ev(notes, "support_request")) == 2)
        b = ev(notes, "support_request")[1]
        assert b["text"] == f"New request from client {NAME}: нет сети. {NOTICE_TAIL}" and b["company"] == "" and b["conversation_id"] == cvid(pc_id, "", NAME, sid=sid_n(2))
        # the preview is cut to 300 characters + an ellipsis
        await cmsg(d, "я" * 400, sid=sid_n(3))
        await until(lambda: len(ev(notes, "support_request")) == 3)
        b = ev(notes, "support_request")[2]
        assert b["message_preview"] == "я" * 300 + "…" and b["text"] == f"New request from client {COMPANY} ({NAME}): {'я' * 300}…. {NOTICE_TAIL}"
        exact = await cmsg(d, "я" * 300, sid=sid_n(4))
        await until(lambda: len(ev(notes, "support_request")) == 4)
        assert ev(notes, "support_request")[3]["message_preview"] == "я" * 300 and exact["ok"]
        # control characters become spaces, runs of white space collapse
        await cmsg(d, "line1\n\n  line2\t\tline3\r\nline4", sid=sid_n(5))
        await until(lambda: len(ev(notes, "support_request")) == 5)
        assert ev(notes, "support_request")[4]["message_preview"] == "line1 line2 line3 line4"
        # a later message of the request, when no MCP session got it: the notice (`waiting`) carries the LATEST message
        env.relay.requests._notified.clear()
        await cmsg(d, "а теперь ещё и принтер", sid=sid_n(5))
        await until(lambda: len(ev(notes, "support_request")) == 6)
        w = ev(notes, "support_request")[5]
        assert w["reason"] == "waiting" and w["message_preview"] == "а теперь ещё и принтер" and w["responsibles_missing"] is True
        assert w["text"] == f"New request from client {COMPANY} ({NAME}): а теперь ещё и принтер. {NOTICE_TAIL}"
        assert ev(notes, "support_message") == []
        await d.close()
    run(go())


def test_agents_mode_holds_messages_and_pushes_with_the_missing_flag(env):
    async def go():
        notes = add_notify_route(env)
        d, _ = await rdaemon(env)
        mcp = await initialize(env)
        stream = httpx.AsyncClient(timeout=15)
        resp = await stream.send(stream.build_request("GET", f"{env.base}/mcp", headers=sse_headers(env, mcp)), stream=True)
        a = await cmsg(d, "hello")
        evs = await read_events(resp, 1)  # `opened` goes to the list URI only (the session is not subscribed to the request yet)
        metas = [e["data"]["params"]["_meta"] for e in evs]
        assert {m["it-support/event"] for m in metas} == {"request_opened"} and all(m["it-support/responsibles_missing"] is True for m in metas)
        assert [m["bot_state"] for m in env.relay.requests.store.messages(a["request_id"])] == ["hold"]
        await stream.aclose()
        await asyncio.sleep(0.2)
        assert ev(notes, "support_message") == []
        await d.close()
    run(go())


def test_agents_mode_documents_carry_the_notice_and_conversation_fields(env):
    async def go():
        d, pc_id = await rdaemon(env)
        a = await cmsg(d, "не работает принтер")
        doc = await ok(env, "support_requests_list", {})
        assert doc["responsibles_missing"] is True and NOTICE_TAIL in doc["notice"]  # the top level may carry a general form of the notice
        e = doc["requests"][0]  # an entry carries the notice of its request, wrapped untrusted: it embeds the user's words
        assert e["responsibles_missing"] is True and NOTICE_TAIL in e["notice"] and "<untrusted" in e["notice"] and "не работает принтер" in e["notice"]
        assert e["conversation_id"] == cvid(pc_id, COMPANY, NAME) and COMPANY in e["company"] and e["company"].startswith("<untrusted")
        full = await ok(env, "support_request_read", {"request_id": a["request_id"]})
        assert full["responsibles_missing"] is True and NOTICE_TAIL in full["notice"] and full["conversation_id"] == cvid(pc_id, COMPANY, NAME)
        assert COMPANY in full["company"] and full["company"].startswith("<untrusted")
        await add_resp(env)  # somebody is responsible now: no notice any more
        doc = await ok(env, "support_requests_list", {})
        assert not doc.get("responsibles_missing") and "notice" not in doc and not doc["requests"][0].get("responsibles_missing") and "notice" not in doc["requests"][0]
        full = await ok(env, "support_request_read", {"request_id": a["request_id"]})
        assert not full.get("responsibles_missing") and "notice" not in full and full["conversation_id"] == cvid(pc_id, COMPANY, NAME)
        await d.close()
    run(go())


# ================================================================== bot mode: support_message

def test_every_message_becomes_one_support_message_with_all_fields(benv):
    env = benv

    async def go():
        await add_resp(env, UID, RNAME)
        await add_resp(env, UID2, "")
        d, pc_id = await rdaemon(env)
        a = await cmsg(d, SECRET)
        b = await cmsg(d, "second\nline", company="  ООО Ромашка ")
        await until(lambda: len(ev(env.notes, "support_message")) == 2)
        m1, m2 = ev(env.notes, "support_message")
        rid, pcname = a["request_id"], env.relay.store.pc(pc_id)["name"]
        assert m1["message_text"] == SECRET and m2["message_text"] == "second\nline"
        account = LOGIN.replace("\\", "\u00b7")  # the backslash is shown as a middle dot
        assert m1["text"] == f"PC {pcname}, Windows account {account}: message from {NAME} ({COMPANY})" and SECRET not in m1["text"]
        assert m1["event"] == "support_message" and m1["v"] == 1 and m1["operator"] == {"id": "-", "name": "-"} and isinstance(m1["ts"], int)
        assert m1["conversation_id"] == cvid(pc_id, COMPANY, NAME) and m1["full_name"] == NAME and m1["company"] == COMPANY
        assert m1["pc"] == pcname and m1["pc_id"] == pc_id and m1["login"] == LOGIN
        assert m1["request_id"] == rid and m1["request_opened"] is True and m2["request_opened"] is False
        assert (m1["msg_id"], m2["msg_id"]) == (1, 2) and (m1["message_id"], m2["message_id"]) == (f"{rid}/1", f"{rid}/2")
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z", m1["message_at"])
        assert m1["responsible_user_ids"] == [UID, UID2] or sorted(m1["responsible_user_ids"]) == sorted([UID, UID2])
        assert not m1.get("backlog") and not m2.get("backlog")
        assert m1["delivery_id"] != m2["delivery_id"]
        call = env.notes[[c["body"]["event"] for c in env.notes].index("support_message")]
        assert call["headers"][notify_mod.HEADER_DELIVERY.lower()] == m1["delivery_id"] and call["headers"][notify_mod.HEADER_EVENT.lower()] == "support_message"
        assert notify_mod.HEADER_SIGNATURE.lower() in call["headers"]
        # the new events replace the old notice and the MCP push: the old event is never sent in bot mode
        assert ev(env.notes, "support_request") == []
        st = env.relay.requests.store
        await until(lambda: [m["bot_state"] for m in st.messages(rid)] == ["sent", "sent"])
        assert b["ok"]
        await d.close()
    run(go())


def test_bot_mode_sends_no_mcp_push_for_new_messages_but_keeps_reply_pushes(benv):
    env = benv

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        mcp = await initialize(env)
        stream = httpx.AsyncClient(timeout=15)
        resp = await stream.send(stream.build_request("GET", f"{env.base}/mcp", headers=sse_headers(env, mcp)), stream=True)
        a = await cmsg(d, "first")
        await cmsg(d, "second")
        await until(lambda: len(ev(env.notes, "support_message")) == 2)
        # MCP reply is still pushed; it is the FIRST event this stream sees, so nothing was pushed for the two messages
        await tool_in(env, mcp, "support_request_reply", {"request_id": a["request_id"], "text": "done"})
        evs = await read_events(resp, 1)
        assert evs[0]["data"]["params"]["_meta"]["it-support/event"] == "request_reply"
        # an MCP agent can still read
        got = await ok(env, "support_request_read", {"request_id": a["request_id"]})
        assert [m["id"] for m in got["messages"]] == [1, 2, 3]
        await stream.aclose()
        await d.close()
    run(go())


def test_delivery_states_retry_until_the_receiver_answers_and_a_4xx_is_final_at_once(benv):
    env = benv

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        st = env.relay.requests.store
        a = await cmsg(d, "ok one")
        await until(lambda: [m["bot_state"] for m in st.messages(a["request_id"])] == ["sent"])
        env.hook.state.notify_status = 500
        n0 = len(env.notes)
        b = await cmsg(d, "will retry")
        # more than the three in-call attempts: the message is `retrying`, never `failed` by itself
        await until(lambda: len([c for c in env.notes[n0:] if c["body"]["event"] == "support_message"]) >= 5)
        assert st.messages(b["request_id"])[-1]["bot_state"] in ("retrying", "sending")
        tries = [c for c in env.notes[n0:] if c["body"]["event"] == "support_message"]
        assert len({c["body"]["delivery_id"] for c in tries}) == 1 and {c["body"]["message_text"] for c in tries} == {"will retry"}
        await until(lambda: st.messages(b["request_id"])[-1]["bot_state"] == "retrying")
        lst = await ok(env, "support_responsibles_list", {})
        assert lst["failed"] == 0 and lst["retrying"] == 1
        env.hook.state.notify_status = 200  # the receiver is back: the SAME delivery is made
        await until(lambda: st.messages(b["request_id"])[-1]["bot_state"] == "sent")
        last = [c for c in env.notes[n0:] if c["body"]["event"] == "support_message"][-1]["body"]
        assert last["delivery_id"] == tries[0]["body"]["delivery_id"] and last["message_id"] == f"{b['request_id']}/2"
        env.hook.state.notify_status = 400  # the receiver's final word: no retry
        n1 = len(env.notes)
        await cmsg(d, "refused")
        await until(lambda: st.messages(b["request_id"])[-1]["bot_state"] == "failed")
        await asyncio.sleep(0.3)
        assert len([c for c in env.notes[n1:] if c["body"]["event"] == "support_message"]) == 1
        assert [m["bot_state"] for m in st.messages(a["request_id"])] == ["sent", "sent", "failed"]
        lst = await ok(env, "support_responsibles_list", {})
        assert lst["failed"] == 1 and lst["held"] == 0 and lst["retrying"] == 0
        # a failed message is not resent by a flush (only support_delivery_resend re-queues it)
        env.hook.state.notify_status = 200
        await ok(env, "support_responsible_remove", {"user_id": UID})
        n2 = len(env.notes)
        r = await add_resp(env)
        assert r["backlog"] == 0
        await asyncio.sleep(0.4)
        assert len(env.notes) == n2
        await d.close()
    run(go())


def test_user_text_never_reaches_the_log_or_the_journal(benv, caplog, capsys):
    env = benv
    reply_secret = "reply-secret-zzz"

    async def go():
        with caplog.at_level(logging.DEBUG):
            d, pc_id, a, cv = await bot_ready(env, SECRET)
            r = await breply(env, rbody(cv, reply_secret))
            assert r.status_code == 200, r.text
            await until(lambda: [m["bot_state"] for m in env.relay.requests.store.messages(a["request_id"])] == ["sent", "sent"])  # the echo is delivered
            env.hook.state.notify_status = 500  # the failing attempts log too
            await cmsg(d, "second secret hunter3")
            await until(lambda: len([c for c in env.notes if c["body"]["event"] == "support_message"]) >= 4)
            await asyncio.sleep(0.2)
            j = env.journal()
            lines = [ln for ln in j.splitlines() if " | REQUEST_MSG | " in ln]
            rid = a["request_id"]
            assert [ln.split(" | ", 4)[4] for ln in lines] == [
                f"request_id={rid} msg_id=1 dir=from_user length={len(SECRET)}",
                f"request_id={rid} msg_id=2 dir=to_user kind=bot user_id={UID} length={len(reply_secret)}",
                f"request_id={rid} msg_id=3 dir=from_user length={len('second secret hunter3')}"]
            for secret in (SECRET, "hunter2", "hunter3", reply_secret):
                assert secret not in j and secret not in caplog.text, secret
            assert BOT_TOKEN not in caplog.text and BOT_TOKEN not in j
            await d.close()
    run(go())
    out = capsys.readouterr()
    for secret in (SECRET, "hunter3", reply_secret, BOT_TOKEN):
        assert secret not in out.out + out.err


# ================================================================== backlog flush and ordering

def test_flush_in_order_once_with_backlog_flag_and_a_later_message_behind_it(benv):
    env = benv

    async def go():
        d, pc_id = await rdaemon(env)
        a = await cmsg(d, "m1")
        await cmsg(d, "m2", sid=SID2)
        await cmsg(d, "m3")
        rid = a["request_id"]
        st = env.relay.requests.store
        assert [m["bot_state"] for m in st.messages(rid)] == ["hold", "hold"] and ev(env.notes, "support_message") == []
        lst = await ok(env, "support_responsibles_list", {})
        assert lst["held"] == 3 and lst["mode"] == "agents"
        r = await add_resp(env)
        assert r["backlog"] == 3 and r["mode"] == "bot"
        await cmsg(d, "m4")  # right after the add: it must queue behind the backlog
        await until(lambda: len(ev(env.notes, "support_message")) == 4)
        got = ev(env.notes, "support_message")
        assert [g["message_text"] for g in got] == ["m1", "m2", "m3", "m4"]
        assert [bool(g.get("backlog")) for g in got] == [True, True, True, False]
        assert len({g["message_id"] for g in got}) == 4
        await asyncio.sleep(0.4)  # exactly once
        assert len(ev(env.notes, "support_message")) == 4
        await until(lambda: all(m["bot_state"] == "sent" for m in st.messages(rid)))
        # a second add (non-empty -> non-empty) flushes nothing
        r2 = await add_resp(env, UID2, "")
        assert r2["backlog"] == 0
        await asyncio.sleep(0.3)
        assert len(ev(env.notes, "support_message")) == 4
        assert (await ok(env, "support_responsibles_list", {}))["held"] == 0
        await d.close()
    run(go())


def test_held_messages_of_closed_requests_are_not_sent(benv):
    env = benv

    async def go():
        d, _ = await rdaemon(env)
        a = await cmsg(d, "old, closed request")
        await ok(env, "support_request_close", {"request_id": a["request_id"]})
        b = await cmsg(d, "open request")
        assert b["request_id"] != a["request_id"]
        r = await add_resp(env)
        assert r["backlog"] == 1
        await until(lambda: len(ev(env.notes, "support_message")) == 1)
        await asyncio.sleep(0.3)
        got = ev(env.notes, "support_message")
        assert [g["message_text"] for g in got] == ["open request"] and got[0]["backlog"] is True
        assert env.relay.requests.store.messages(a["request_id"])[0]["bot_state"] == "hold"
        await d.close()
    run(go())


def test_remove_all_holds_new_messages_and_a_re_add_flushes_them(benv):
    env = benv

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "while the bot is on")
        await until(lambda: len(ev(env.notes, "support_message")) == 1)
        await ok(env, "support_responsible_remove", {"user_id": UID})
        n = len(ev(env.notes, "support_message"))
        b = await cmsg(d, "while nobody is responsible")
        assert b["ok"]
        st = env.relay.requests.store
        assert [m["bot_state"] for m in st.messages(a["request_id"])][-1] == "hold"
        await asyncio.sleep(0.3)
        assert len(ev(env.notes, "support_message")) == n
        r = await add_resp(env, UID2, "Новый")
        assert r["backlog"] == 1
        await until(lambda: len(ev(env.notes, "support_message")) == n + 1)
        last = ev(env.notes, "support_message")[-1]
        assert last["message_text"] == "while nobody is responsible" and last["backlog"] is True and last["responsible_user_ids"] == [UID2]
        await d.close()
    run(go())


def test_a_queued_message_goes_back_to_hold_when_the_list_is_emptied_before_it_is_sent(env):
    async def go():
        calls, gate = add_gated_route(env)
        await ok(env, "support_responsible_add", {"user_id": UID})
        d, _ = await rdaemon(env)
        a = await cmsg(d, "m1")
        await until(lambda: len(calls) == 1)  # the worker is busy sending m1
        await cmsg(d, "m2")
        await cmsg(d, "m3")
        st = env.relay.requests.store
        rid = a["request_id"]
        await ok(env, "support_responsible_remove", {"user_id": UID})
        gate.set()
        await until(lambda: [m["bot_state"] for m in st.messages(rid)] == ["sent", "hold", "hold"])
        await asyncio.sleep(0.3)
        msgs = lambda: [c for c in calls if "message_text" in c["body"]]  # noqa: E731  (the agents-mode `support_request` notice is not a message)
        assert [c["body"]["message_text"] for c in msgs()] == ["m1"]
        assert len(calls) == 2 and calls[1]["body"].get("reason") == "waiting"  # m2 went back to hold: agents are told (once per request)
        r = await ok(env, "support_responsible_add", {"user_id": UID2})
        assert r["backlog"] == 2
        await until(lambda: len(msgs()) == 3)
        assert [c["body"]["message_text"] for c in msgs()] == ["m1", "m2", "m3"] and [bool(c["body"].get("backlog")) for c in msgs()] == [False, True, True]
        await d.close()
    run(go())


def test_restart_recovery_sends_queued_once_and_resends_sending(env_factory, tmp_path):
    from conftest import Env
    env1 = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    env1.notes = add_notify_route(env1)

    async def first():
        await add_resp(env1)
        d, _ = await rdaemon(env1)
        a = await cmsg(d, "m1")
        await cmsg(d, "m2")
        await cmsg(d, "m3")
        st = env1.relay.requests.store
        rid = a["request_id"]
        await until(lambda: [m["bot_state"] for m in st.messages(rid)] == ["sent", "sent", "sent"])
        await env1.stop_bot_worker()
        now = time.time()
        st.set_bot_state(rid, 1, "queued", now)    # never attempted: sent
        st.set_bot_state(rid, 2, "sending", now)   # the outcome is unknown: resent (at least once)
        await d.close()
        return rid

    rid = run(first())
    env1.stop()  # the relay "restarts": a new one opens the same data directory
    env2 = Env(tmp_path / "restarted", settings={"bot_token": BOT_TOKEN, "data_dir": env1.settings.data_dir, "storage_dir": env1.settings.storage_dir, **HOOK_URL})
    (tmp_path / "restarted").mkdir(exist_ok=True)
    notes = add_notify_route(env2)  # the receiver is ready BEFORE the relay starts: the recovery sends at startup
    env2.start()
    try:
        async def second():
            await until(lambda: len(ev(notes, "support_message")) == 2)
            await asyncio.sleep(0.5)
            got = ev(notes, "support_message")
            assert [g["message_id"] for g in got] == [f"{rid}/1", f"{rid}/2"] and [g["message_text"] for g in got] == ["m1", "m2"]
            st = env2.relay.requests.store
            await until(lambda: [m["bot_state"] for m in st.messages(rid)] == ["sent", "sent", "sent"])
        run(second())
    finally:
        env2.stop()


# ================================================================== POST /bot/reply: gate

def test_the_endpoint_is_off_without_a_token(env):
    async def go():
        for tok in (None, BOT_TOKEN, "wrong"):
            r = await breply(env, rbody("cv_" + "0" * 20), tok)
            assert r.status_code == 404 and r.json() == {"error": "not_found"}, (tok, r.text)
    run(go())


def test_missing_wrong_and_other_credentials_are_401(benv):
    env = benv

    async def go():
        body = rbody("cv_" + "0" * 20)
        cases = [(None, {}), ("wrong", {}), (BOT_TOKEN + "x", {}), (BOT_TOKEN[:-1], {}), ("y" * 600, {}), (None, {"Authorization": f"Basic {BOT_TOKEN}"}),
                 (None, {"Authorization": BOT_TOKEN}), (env.token_for(OP_ALICE), {})]  # the last: an operator token is not the bot token
        for tok, h in cases:
            r = await breply(env, body, tok, headers=h)
            assert r.status_code == 401 and r.json() == {"error": "unauthorized"}, (tok, h, r.text)
            assert r.headers["www-authenticate"] == 'Bearer realm="it-support"' and r.headers["cache-control"] == "no-store"
        # the bot token is not an operator token
        async with httpx.AsyncClient() as c:
            r = await c.post(f"{env.base}/mcp", headers={"Authorization": f"Bearer {BOT_TOKEN}", "Content-Type": "application/json"},
                             json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert r.status_code == 401
            r = await c.get(f"{env.base}/admin/operators", headers={"Authorization": f"Bearer {BOT_TOKEN}"})
            assert r.status_code in (401, 403, 404)
    run(go())


def test_ten_failures_then_429_while_a_valid_token_is_still_served(benv):
    env = benv

    async def go():
        d, pc_id, a, cv = await bot_ready(env, "hello")
        for i in range(10):
            r = await breply(env, rbody(cv), None if i % 2 else f"bad{i}")
            assert r.status_code == 401, i
        r = await breply(env, rbody(cv), "bad-again")
        assert r.status_code == 429 and r.headers["retry-after"] == "60" and r.headers["cache-control"] == "no-store" and r.json()["error"] == "too_many_requests"
        assert (await breply(env, rbody(cv), None)).status_code == 429
        good = await breply(env, rbody(cv, reply_id="after-429"))  # the limiter counts failures only
        assert good.status_code == 200, good.text
        await d.close()
    run(go())


def test_body_validation(benv):
    env = benv

    async def go():
        d, pc_id, a, cv = await bot_ready(env, "hello")
        size = len(json.dumps(rbody(cv, "x" * 40000), ensure_ascii=False).encode())
        big = await send(env, "POST", "/bot/reply",  # the head only: the relay does not read the body
                         {"Authorization": f"Bearer {BOT_TOKEN}", "Content-Length": str(size)})
        assert big[0] == 413 and json.loads(big[2])["error"] == "payload_too_large", big
        assert (await breply(env, raw=b"{not json")).status_code == 400
        assert (await breply(env, raw=b"[1,2]")).status_code == 400
        assert (await breply(env, raw=b"")).status_code == 400

        def with_(**ch):
            b = rbody(cv)
            for k, v in ch.items():
                if v is ...:
                    b.pop(k, None)
                else:
                    b[k] = v
            return b
        invalid = [with_(reply_id=...), with_(reply_id=""), with_(reply_id="a b"), with_(reply_id="x" * 129), with_(reply_id=5), with_(reply_id="a/b"),
                   with_(conversation_id=...), with_(conversation_id="cv_xyz"), with_(conversation_id="cv_" + "A" * 20), with_(conversation_id="cv_" + "0" * 21), with_(conversation_id=7),
                   with_(operator=...), with_(operator="1001"), with_(operator={"name": "x"}), with_(operator={"user_id": "a b"}), with_(operator={"user_id": ""}),
                   with_(operator={"user_id": UID, "name": "x" * 101}), with_(operator={"user_id": UID, "name": 5})]
        for b in invalid:
            r = await breply(env, b)
            assert r.status_code == 400 and r.json()["error"] == "invalid_request", (b, r.status_code, r.text)
        for text, code in ((5, "text_invalid"), ("", "text_invalid"), ("  \n ", "text_invalid"), ("a\x00b", "text_invalid"), ("a\x07b", "text_invalid"), ("x" * 4001, "text_too_long")):
            r = await breply(env, rbody(cv, text))
            assert r.status_code == 400 and r.json()["error"] == code, (text[:8], r.status_code, r.text)
        assert len(env.relay.requests.store.messages(a["request_id"])) == 1  # nothing stored
        good = await breply(env, rbody(cv, "tabs\tand\nnewlines are fine " + "я" * 3900, reply_id="ok-long"))
        assert good.status_code == 200, good.text
        await d.close()
    run(go())


# ================================================================== POST /bot/reply: processing

def test_author_must_be_responsible_unknown_conversation_and_404(benv):
    env = benv

    async def go():
        d, pc_id, a, cv = await bot_ready(env, "hello")
        r = await breply(env, rbody(cv, uid="999"))
        assert r.status_code == 403 and r.json()["error"] == "not_responsible"
        r = await breply(env, rbody(cvid(pc_id, "Никто", "Не знаю"), reply_id="nobody"))
        assert r.status_code == 404 and r.json()["error"] == "unknown_conversation"
        assert len(env.relay.requests.store.messages(a["request_id"])) == 1 and d.replies == []
        await ok(env, "support_responsible_remove", {"user_id": UID})  # removed: refused from then on
        await add_resp(env, UID2, "Другой")
        r = await breply(env, rbody(cv, reply_id="after-removal"))
        assert r.status_code == 403 and r.json()["error"] == "not_responsible"
        assert (await breply(env, rbody(cv, uid=UID2, name="Другой", reply_id="by-second"))).status_code == 200
        await d.close()
    run(go())


def test_reply_is_delivered_to_the_tray_as_a_bot_message_and_marks_messages_seen(benv):
    env = benv

    async def go():
        d, pc_id, a, cv = await bot_ready(env, "hello")
        await cmsg(d, "second user message")
        await until(lambda: len(ev(env.notes, "support_message")) == 2)
        r = await breply(env, rbody(cv, "Перезагрузите компьютер", reply_id="tg-5512-889"))
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        body = r.json()
        rid = a["request_id"]
        assert body["ok"] is True and body["reply_id"] == "tg-5512-889" and body["conversation_id"] == cv and body["request_id"] == rid
        assert body["msg_id"] == 3 and body["delivery"] == "shown" and body["reopened"] is False and body["duplicate"] is False and body["at"].endswith("Z")
        assert len(d.replies) == 1
        frame = d.replies[0]
        assert frame["request_id"] == rid and frame["user"]["sid"] == SID
        assert frame["msg"]["kind"] == "bot" and frame["msg"]["operator"] == RNAME and frame["msg"]["text"] == "Перезагрузите компьютер" and frame["msg"]["id"] == 3
        st = env.relay.requests.store
        row = st.messages(rid)[-1]
        assert row["sender"] == "support" and row["kind"] == "bot" and row["operator"] == RNAME and row["author_id"] == UID and row["reply_id"] == "tg-5512-889"
        assert st.get(rid)["seen_upto"] == 2 and st.get(rid)["shown_upto"] == 3  # "Read by support" on both user messages
        t = await d.request_sync(SID)
        assert [m["status"] for m in t["messages"] if m["from"] == "user"] == ["seen", "seen"]
        assert t["messages"][-1]["kind"] == "bot" and t["messages"][-1]["operator"] == RNAME
        line = [ln for ln in journal_lines(env, "REQUEST_MSG") if "dir=to_user" in ln][0]
        assert f"kind=bot user_id={UID} length={len('Перезагрузите компьютер')}" in line and line.split(" | ", 4)[2].strip() == RNAME
        # the operator name falls back: empty -> the stored responsible name -> the user id
        r = await breply(env, {"reply_id": "n2", "conversation_id": cv, "operator": {"user_id": UID}, "text": "x"})
        assert r.status_code == 200 and d.replies[-1]["msg"]["operator"] == RNAME
        await add_resp(env, UID2, "")
        r = await breply(env, {"reply_id": "n3", "conversation_id": cv, "operator": {"user_id": UID2}, "text": "y"})
        assert r.status_code == 200 and d.replies[-1]["msg"]["operator"] == UID2
        await d.close()
    run(go())


def test_reply_to_an_offline_pc_is_queued(benv):
    env = benv

    async def go():
        d, pc_id, a, cv = await bot_ready(env, "hello")
        await d.close()
        await until(lambda: env.relay.registry.get(pc_id) is None)
        r = await breply(env, rbody(cv, reply_id="offline-1"))
        assert r.status_code == 200 and r.json()["delivery"] == "queued"
        row = env.relay.requests.store.messages(a["request_id"])[-1]
        assert row["kind"] == "bot" and row["shown"] == 0
    run(go())


def test_idempotent_reply_id(benv):
    env = benv

    async def go():
        d, pc_id, a, cv = await bot_ready(env, "hello")
        first = await breply(env, rbody(cv, "one", reply_id="dup-1"))
        assert first.status_code == 200 and first.json()["duplicate"] is False
        st = env.relay.requests.store
        await until(lambda: len(ev(env.notes, "support_reply")) == 1)
        n_msgs, n_journal, n_frames, n_notes = len(st.messages(a["request_id"])), len(env.journal().splitlines()), len(d.replies), len(env.notes)
        again = await breply(env, rbody(cv, "one", reply_id="dup-1"))
        assert again.status_code == 200 and again.json() == {**first.json(), "duplicate": True}
        await asyncio.sleep(0.3)
        assert (len(st.messages(a["request_id"])), len(env.journal().splitlines()), len(d.replies), len(env.notes)) == (n_msgs, n_journal, n_frames, n_notes)
        conflict = await breply(env, rbody(cv, "other text", reply_id="dup-1"))
        assert conflict.status_code == 409 and conflict.json()["error"] == "reply_id_conflict"
        await asyncio.sleep(0.2)
        assert len(st.messages(a["request_id"])) == n_msgs and len(env.notes) == n_notes
        # the same id from another operator is a different request
        await add_resp(env, UID2, "Другой")
        other = await breply(env, rbody(cv, "one", reply_id="dup-1", uid=UID2, name="Другой"))
        assert other.status_code == 409 and other.json()["error"] == "reply_id_conflict"
        await d.close()
    run(go())


def test_concurrent_duplicates_store_one_message(benv):
    env = benv

    async def go():
        d, pc_id, a, cv = await bot_ready(env, "hello")
        rs = await asyncio.gather(*[breply(env, rbody(cv, "race", reply_id="race-1")) for _ in range(4)])
        assert [r.status_code for r in rs] == [200] * 4
        assert sorted(r.json()["duplicate"] for r in rs) == [False, True, True, True]
        assert len({r.json()["msg_id"] for r in rs}) == 1
        assert len([m for m in env.relay.requests.store.messages(a["request_id"]) if m["sender"] == "support"]) == 1 and len(d.replies) == 1
        await until(lambda: len(ev(env.notes, "support_reply")) == 1)
        await asyncio.sleep(0.3)
        assert len(ev(env.notes, "support_reply")) == 1
        await d.close()
    run(go())


def test_journal_failure_is_503_and_the_same_reply_id_can_be_retried(benv):
    env = benv

    async def go():
        from it_support.journal import JournalError
        d, pc_id, a, cv = await bot_ready(env, "hello")
        jr = env.relay.journal

        def boom(*a, **k):
            raise JournalError("disk full")
        jr.append = boom
        try:
            r = await breply(env, rbody(cv, reply_id="retry-1"))
        finally:
            del jr.append
        assert r.status_code == 503 and r.json()["error"] == "journal_failed"
        st = env.relay.requests.store
        assert len(st.messages(a["request_id"])) == 1 and d.replies == []
        again = await breply(env, rbody(cv, reply_id="retry-1"))
        assert again.status_code == 200 and again.json()["duplicate"] is False
        assert len(st.messages(a["request_id"])) == 2 and len(d.replies) == 1
        await d.close()
    run(go())


def test_reply_rate_limit_per_author_and_request(env_factory):
    env = env_factory(settings={"bot_token": BOT_TOKEN, "request_reply_rate_per_min": 3, **HOOK_URL})
    env.notes = add_notify_route(env)

    async def go():
        d, pc_id, a, cv = await bot_ready(env, "hello")
        for i in range(3):
            assert (await breply(env, rbody(cv, f"r{i}", reply_id=f"rl-{i}"))).status_code == 200
        r = await breply(env, rbody(cv, "r3", reply_id="rl-3"))
        assert r.status_code == 429 and r.json()["error"] == "rate_limited" and 1 <= int(r.headers["retry-after"]) <= 60
        assert len(env.relay.requests.store.messages(a["request_id"])) == 4 and len(d.replies) == 3
        await add_resp(env, UID2, "Другой")  # another author has its own budget
        assert (await breply(env, rbody(cv, "x", reply_id="rl-b", uid=UID2, name="Другой"))).status_code == 200
        await d.close()
    run(go())


def test_the_same_name_on_two_pcs_is_two_conversations_and_each_reply_reaches_its_own_pc(benv):
    env = benv

    async def go():
        await add_resp(env)
        d1, pc1 = await rdaemon(env, hostname="PC-ONE")
        d2, pc2 = await rdaemon(env, hostname="PC-TWO")
        a1 = await cmsg(d1, "from pc one")
        a2 = await cmsg(d2, "from pc two")
        assert a1["request_id"] != a2["request_id"]
        cv1, cv2 = cvid(pc1, COMPANY, NAME), cvid(pc2, COMPANY, NAME)
        assert cv1 != cv2
        await until(lambda: len(ev(env.notes, "support_message")) == 2)
        assert {e["pc_id"]: e["conversation_id"] for e in ev(env.notes, "support_message")} == {pc1: cv1, pc2: cv2}
        r = await breply(env, rbody(cv1, "to pc one", reply_id="route-1"))  # though pc two wrote last
        assert r.status_code == 200 and r.json()["request_id"] == a1["request_id"]
        assert len(d1.replies) == 1 and d2.replies == []
        await cmsg(d1, "pc one writes again")
        r = await breply(env, rbody(cv2, "to pc two", reply_id="route-2"))
        assert r.json()["request_id"] == a2["request_id"] and len(d2.replies) == 1 and len(d1.replies) == 1
        # name/company are normalised: typed differently, the same PC keeps its conversation
        a3 = await cmsg(d2, "other spelling", full_name="  ОЛЬГА   ПЕТРОВА ", company="ооо ромашка")
        assert a3["request_id"] == a2["request_id"]
        await until(lambda: len(ev(env.notes, "support_message")) == 4)
        assert ev(env.notes, "support_message")[-1]["conversation_id"] == cv2
        r = await breply(env, rbody(cv2, "to pc two again", reply_id="route-3"))
        assert r.json()["request_id"] == a2["request_id"]
        await d1.close()
        await d2.close()
    run(go())


def test_reply_to_a_closed_request_reopens_it(benv):
    env = benv

    async def go():
        d, pc_id, a, cv = await bot_ready(env, "hello")
        rid = a["request_id"]
        await ok(env, "support_request_close", {"request_id": rid, "reason": "settled"})
        await until(lambda: any(s["state"] == "closed" for s in d.request_states))
        r = await breply(env, rbody(cv, "one more thing", reply_id="reopen-1"))
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["request_id"] == rid and body["reopened"] is True and body["msg_id"] == 2
        st = env.relay.requests.store
        row = st.get(rid)
        assert row["state"] == "open" and row["closed_at"] is None and row["close_reason"] is None and row["closed_by"] is None
        await until(lambda: any(s["state"] == "open" and s["request_id"] == rid for s in d.request_states))
        lines = journal_lines(env, "REQUEST_REOPEN")
        assert len(lines) == 1 and f"request_id={rid}" in lines[0] and f"by=bot user_id={UID}" in lines[0]
        assert len(d.replies) == 1 and d.replies[0]["msg"]["kind"] == "bot"
        await until(lambda: len(ev(env.notes, "support_reply")) == 1)
        assert ev(env.notes, "support_reply")[0]["reopened"] is True
        # the user's next message continues the reopened request
        b = await cmsg(d, "thanks, one more question")
        assert b["request_id"] == rid and b["opened"] is False
        await d.close()
    run(go())


def test_a_closed_request_that_cannot_be_reopened_is_409(benv):
    env = benv

    async def go():
        # the PC was removed
        d, pc_id, a, cv = await bot_ready(env, "hello")
        await ok(env, "support_pc_remove", {"pc": pc_id})
        r = await breply(env, rbody(cv, "anyone?", reply_id="gone-1"))
        assert r.status_code == 409 and r.json()["error"] == "conversation_closed"
        st = env.relay.requests.store
        assert st.get(a["request_id"])["state"] == "closed" and len(st.messages(a["request_id"])) == 1 and journal_lines(env, "REQUEST_REOPEN") == []
        await d.close()
        # the person changed the name on the same Windows user: another request is open there
        d2, pc2 = await rdaemon(env)
        b = await cmsg(d2, "first name", sid=sid_n(9), full_name="Анна Смирнова")
        cv2 = cvid(pc2, COMPANY, "Анна Смирнова", sid=sid_n(9))
        await ok(env, "support_request_close", {"request_id": b["request_id"]})
        c = await cmsg(d2, "new name", sid=sid_n(9), full_name="Анна Козлова")
        assert c["opened"] is True
        r = await breply(env, rbody(cv2, "to the old name", reply_id="gone-2"))
        assert r.status_code == 409 and r.json()["error"] == "conversation_closed"
        assert st.get(b["request_id"])["state"] == "closed"
        # an error is not remembered: the same reply_id works once the request can be reopened
        await ok(env, "support_request_close", {"request_id": c["request_id"]})
        r = await breply(env, rbody(cv2, "to the old name", reply_id="gone-2"))
        assert r.status_code == 200 and r.json()["duplicate"] is False
        assert r.json()["reopened"] is True and r.json()["request_id"] == b["request_id"]
        await d2.close()
    run(go())


# ================================================================== echo: support_reply

def test_bot_reply_is_echoed_once_with_the_author_and_the_responsible_list(benv):
    env = benv

    async def go():
        await add_resp(env, UID2, "Олег Смирнов")
        d, pc_id, a, cv = await bot_ready(env, "hello")
        r = await breply(env, rbody(cv, "Готово", reply_id="echo-1"))
        assert r.status_code == 200
        await until(lambda: len(ev(env.notes, "support_reply")) == 1)
        await asyncio.sleep(0.3)
        got = ev(env.notes, "support_reply")
        assert len(got) == 1
        e = got[0]
        pcname = env.relay.store.pc(pc_id)["name"]
        assert e["event"] == "support_reply" and e["v"] == 1
        assert e["text"] == f"{RNAME} (support) replied to {NAME} ({COMPANY})" and "Готово" not in e["text"]
        assert e["conversation_id"] == cv and e["full_name"] == NAME and e["company"] == COMPANY
        assert e["pc"] == pcname and e["pc_id"] == pc_id and e["request_id"] == a["request_id"] and e["msg_id"] == 2 and e["message_id"] == f"{a['request_id']}/2"
        assert e["reply_id"] == "echo-1" and e["reply_text"] == "Готово" and e["reply_at"].endswith("Z")
        assert e["author"] == {"kind": "bot", "user_id": UID, "name": RNAME}
        assert e["delivery"] == "shown" and e["reopened"] is False and e["closed"] is False
        assert sorted(e["responsible_user_ids"]) == sorted([UID, UID2])
        # ordered with the messages: the echo comes after the message it answers
        order = [c["body"]["event"] for c in env.notes if c["body"]["event"] in ("support_message", "support_reply")]
        assert order == ["support_message", "support_reply"]
        await d.close()
    run(go())


def test_mcp_reply_is_echoed_with_the_agent_as_author_and_close_is_reported(benv):
    env = benv

    async def go():
        d, pc_id, a, cv = await bot_ready(env, "hello")
        rid = a["request_id"]
        r = await ok(env, "support_request_reply", {"request_id": rid, "text": "Работаем", "kind": "ai"})
        assert r["delivery"] == "shown"
        r2 = await ok(env, "support_request_reply", {"request_id": rid, "text": "Всё, закрываю", "kind": "manual", "close": True}, user=OP_BOB)
        assert r2["state"] == "closed"
        await until(lambda: len(ev(env.notes, "support_reply")) == 2)
        await asyncio.sleep(0.3)
        e1, e2 = ev(env.notes, "support_reply")
        assert len(ev(env.notes, "support_reply")) == 2
        assert e1["author"] == {"kind": "ai", "user_id": OP_ALICE, "name": "Алиса Админова"} and e1["reply_id"] is None and e1["reply_text"] == "Работаем"
        assert e1["closed"] is False and e1["conversation_id"] == cv and e1["delivery"] == "shown" and e1["reopened"] is False
        assert e1["text"] == f"Алиса Админова (support) replied to {NAME} ({COMPANY})"
        assert e2["author"] == {"kind": "manual", "user_id": OP_BOB, "name": "Bob"} and e2["closed"] is True and e2["reply_text"] == "Всё, закрываю"
        assert e1["message_id"] == f"{rid}/2" and e2["message_id"] == f"{rid}/3" and e1["msg_id"] == 2
        assert sorted(e1["responsible_user_ids"]) == [UID]
        # closing alone is not a reply: no echo
        await d.close()
    run(go())


def test_closing_without_a_reply_and_agents_mode_send_no_echo(env):
    async def go():
        notes = add_notify_route(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "hello")
        await ok(env, "support_request_reply", {"request_id": a["request_id"], "text": "agents mode answer"})
        b = await cmsg(d, "again")  # the same request is still open
        await ok(env, "support_request_close", {"request_id": b["request_id"]})
        await asyncio.sleep(0.4)
        assert ev(notes, "support_reply") == [] and ev(notes, "support_message") == []
        # bot mode: a plain close is no echo either
        await add_resp(env)
        c = await cmsg(d, "third")
        await until(lambda: len(ev(notes, "support_message")) == 1)
        await ok(env, "support_request_close", {"request_id": c["request_id"]})
        await asyncio.sleep(0.4)
        assert ev(notes, "support_reply") == []
        await d.close()
    run(go())


def test_mcp_reply_is_still_pushed_to_agents_in_agents_mode(env):
    async def go():
        add_notify_route(env)
        d, _ = await rdaemon(env)
        mcp = await initialize(env)
        stream = httpx.AsyncClient(timeout=15)
        resp = await stream.send(stream.build_request("GET", f"{env.base}/mcp", headers=sse_headers(env, mcp)), stream=True)
        a = await cmsg(d, "hello")
        await read_events(resp, 1)  # request_opened on the list URI (agents mode)
        await tool_in(env, mcp, "support_request_reply", {"request_id": a["request_id"], "text": "one"})
        evs = await read_events(resp, 2)
        assert {e["data"]["params"]["_meta"]["it-support/event"] for e in evs} == {"request_reply"}
        await stream.aclose()
        await d.close()
    run(go())


# ================================================================== documents

def test_the_documents_describe_the_bot_topics():
    protocol = (ROOT / "PROTOCOL.md").read_text(encoding="utf-8")
    for needle in ("company", "conversation_id", "REQUEST_REOPEN", "support_responsible_add", "support_responsible_remove", "support_responsibles_list", "bot_state", "kind"):
        assert needle in protocol, needle
    readme = (ROOT / "server" / "README.md").read_text(encoding="utf-8")
    assert "conversation.py" in readme and "support_bot.py" in readme and "/bot/reply" in readme
    example = (ROOT / "deploy" / "config.example.toml").read_text(encoding="utf-8")
    assert re.search(r"^#?\s*bot_token = ", example, re.M)
    from docs_helpers import configuration_page
    assert "`IT_SUPPORT_BOT_TOKEN`" in configuration_page()
    daemon_readme = (ROOT / "daemon" / "README.md").read_text(encoding="utf-8")
    assert "Company" in daemon_readme and "company_required" in daemon_readme
