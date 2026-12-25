# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Whom a bot reply reaches. A conversation id names one Windows account of one PC with the company and name typed there; ids of earlier releases
named the company and name only. Covers the ids, the one-time upgrade step on a database of the old layout, replies to old ids (also per pool), and
the cleaning of PC-supplied words in the `text` of the support notices."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time

import pytest

from conftest import new_daemon, run
from it_support import state as state_mod
from it_support.requests import RequestStore
from it_support.state import Store
from test_gateway_pools import USER1, USER2, _body, _reply, gok, pools_env, request_daemons
from test_jobs import until
from test_pools_admin import aadm, make
from test_pools_state import PK1, old_db
from test_quick import add_notify_route
from test_requests import FEATS, LOGIN, NAME, SID, SID2, ok, rdaemon
from test_support_bot_topics import (BOT_TOKEN, COMPANY, HOOK_URL, NOTICE_TAIL, OLD_SCHEMA, RNAME, UID, add_resp, breply, cmsg, cvid, ev,
                                     old_cvid, rbody, sid_n)
from test_webhook_redelivery import Rx, _restart, audits, is_parked, park, row, states

AUTHOR = "tg-author"  # a gateway or bearer author that is in no list
PIN_PC = "pc_abcdefghijklmnopqrstuvwxyz"


@pytest.fixture()
def benv(env_factory):
    """A relay in bot mode capable, with a webhook that records (`.notes`)."""
    e = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    e.notes = add_notify_route(e)
    return e


# ------------------------------------------------------------------ helpers

def messages_of(env):
    return ev(env.notes, "support_message")


def echoes_of(env):
    return ev(env.notes, "support_reply")


def sql(env, statement: str, args: tuple = ()):
    store = env.relay.store
    with store._lock:
        return store._db.execute(statement, args).fetchall()


def record(env, conv: str, pc_id: str, sid: str = SID) -> None:
    """One owner of an id of an earlier release, as the upgrade step records it."""
    sql(env, "INSERT INTO support_conversation_owners(conversation_id,pc_id,user_sid) VALUES(?,?,?)", (conv, pc_id, sid))


async def post(env, conv: str, reply_id: str, text: str = "answer", **kw):
    return await breply(env, rbody(conv, text, reply_id=reply_id, **kw))


async def close_request(env, request_id: str) -> None:
    await ok(env, "support_request_close", {"request_id": request_id})


def assert_ambiguous(r) -> None:
    assert r.status_code == 409 and r.json()["error"] == "conversation_ambiguous", r.text


def assert_unknown(r) -> None:
    assert r.status_code == 404 and r.json()["error"] == "unknown_conversation", r.text


def assert_not_responsible(r) -> None:
    assert r.status_code == 403 and r.json()["error"] == "not_responsible", r.text


def put(rs: RequestStore, n: int, *, cmid: str, pc: str = "pc_x", sid: str = SID, name: str = NAME, company: str = COMPANY, now: float = 1000.0,
        opened: bool = True) -> str:
    """One user message of request number ``n`` straight into the store."""
    rid = f"rq_{n:020x}"
    rs.add_user_message(request_id=rid, opened=opened, pc_id=pc, pc_name="WIN", sid=sid, login=LOGIN, full_name=name, company=company, text="t",
                        cmid=cmid, now=now, ack={"t": "request_ack", "cmid": cmid, "ok": True, "request_id": rid, "msg_id": 1})
    return rid


def as_an_earlier_release(rid: str, conv: str) -> tuple[tuple[str, tuple], ...]:
    """The statements that leave request ``rid`` as an earlier release stores it, also on an upgraded database: the id of the company and name."""
    return (("UPDATE support_requests SET conversation_id=? WHERE request_id=?", (conv, rid)),
            ("UPDATE support_request_messages SET conversation_id=? WHERE request_id=? AND sender='user'", (conv, rid)),
            ("DELETE FROM support_request_convs WHERE request_id=?", (rid,)),
            ("INSERT INTO support_request_convs(request_id,conversation_id,last_at) VALUES(?,?,1)", (rid, conv)))


def to_old_layout(path) -> None:
    """Turn a database of this release into one of the release before: every stored id names the company and name only, no record of owners and
    no marker of the upgrade step."""
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    with db:
        new_to_old: dict[str, str] = {}
        for m in db.execute("SELECT request_id, id, company, full_name, conversation_id FROM support_request_messages WHERE sender='user'").fetchall():
            old = old_cvid(m["company"] or "", m["full_name"])
            new_to_old[m["conversation_id"]] = old
            db.execute("UPDATE support_request_messages SET conversation_id=? WHERE request_id=? AND id=?", (old, m["request_id"], m["id"]))
        for r in db.execute("SELECT request_id, company, full_name FROM support_requests").fetchall():
            db.execute("UPDATE support_requests SET conversation_id=? WHERE request_id=?", (old_cvid(r["company"], r["full_name"]), r["request_id"]))
        for new, old in new_to_old.items():
            db.execute("UPDATE OR REPLACE support_request_convs SET conversation_id=? WHERE conversation_id=?", (old, new))
            db.execute("UPDATE support_bot_replies SET conversation_id=?, result_json=replace(result_json,?,?) WHERE conversation_id=?",
                       (old, new, old, new))
            db.execute("UPDATE support_request_messages SET bot_meta=replace(bot_meta,?,?) WHERE bot_meta IS NOT NULL", (new, old))
        db.execute("ALTER TABLE support_request_convs DROP COLUMN names_account")
        db.execute("DELETE FROM meta WHERE key='conversation_owners'")
        db.execute("DROP TABLE support_conversation_owners")
    db.close()


def query(path, statement: str, args: tuple = ()) -> list[tuple]:
    db = sqlite3.connect(path)
    try:
        return [tuple(r) for r in db.execute(statement, args).fetchall()]
    finally:
        db.close()


def execute(path, statement: str, args: tuple = ()) -> None:
    db = sqlite3.connect(path)
    with db:
        db.execute(statement, args)
    db.close()


def owners(path) -> set[tuple]:
    return set(query(path, "SELECT conversation_id, pc_id, user_sid FROM support_conversation_owners"))


def marker(path) -> list[tuple]:
    return query(path, "SELECT value FROM meta WHERE key='conversation_owners'")


def snapshot(path) -> dict:
    tables = ("support_requests", "support_request_messages", "support_request_convs", "support_conversation_owners")
    out = {t: query(path, f"SELECT * FROM {t} ORDER BY rowid") for t in tables}
    out["marker"] = marker(path)
    return out


def msg_conv(path, rid: str, mid: int = 1) -> str:
    return query(path, "SELECT conversation_id FROM support_request_messages WHERE request_id=? AND id=?", (rid, mid))[0][0]


def req_conv(path, rid: str) -> str:
    return query(path, "SELECT conversation_id FROM support_requests WHERE request_id=?", (rid,))[0][0]


def convs(path, rid: str) -> set[str]:
    return {r[0] for r in query(path, "SELECT conversation_id FROM support_request_convs WHERE request_id=?", (rid,))}


# ------------------------------------------------------------------ the two forms of the id

def test_pinned_vectors_of_both_forms_and_every_part_of_the_key_counts():
    from it_support.conversation import CONVERSATION_RE, conversation_id, old_conversation_id
    assert old_conversation_id("ООО Ромашка", "Ольга Петрова") == "cv_7ff572187ac0585c4fe9"
    assert old_conversation_id("", "Иванов") == "cv_bf9805449f95baedd3f0"
    new = conversation_id(PIN_PC, SID, "ООО Ромашка", "Ольга Петрова")
    assert new == "cv_bb5547c63d461e29bd53" and CONVERSATION_RE.fullmatch(new)
    assert conversation_id(PIN_PC, SID, "", "Иванов") == "cv_4830ac7f52b0716cee89"
    assert conversation_id(PIN_PC, SID, "ооо  ромашка ", " ОЛЬГА\tПЕТРОВА ") == new  # company and name are normalised
    others = {conversation_id("pc_" + "b" * 26, SID, "ООО Ромашка", "Ольга Петрова"), conversation_id(PIN_PC, SID2, "ООО Ромашка", "Ольга Петрова"),
              conversation_id(PIN_PC, SID, "", "Ольга Петрова"), conversation_id(PIN_PC, SID, "ООО Ромашка", "Анна")}
    assert len(others) == 4 and new not in others


# ------------------------------------------------------------------ whom a reply with a current id reaches

def test_two_windows_users_of_one_pc_with_one_name_have_two_conversations(benv):
    env = benv

    async def go():
        await add_resp(env)
        d, pc_id = await rdaemon(env)
        a = await cmsg(d, "from one", sid=SID)
        b = await cmsg(d, "from two", sid=SID2)
        await until(lambda: len(messages_of(env)) == 2)
        ids = {e["request_id"]: e["conversation_id"] for e in messages_of(env)}
        assert ids == {a["request_id"]: cvid(pc_id, COMPANY, NAME, sid=SID), b["request_id"]: cvid(pc_id, COMPANY, NAME, sid=SID2)}
        assert ids[a["request_id"]] != ids[b["request_id"]]
        for n, (ack, sid) in enumerate(((a, SID), (b, SID2), (a, SID))):  # whoever wrote last
            r = await post(env, ids[ack["request_id"]], f"two-users-{n}")
            assert r.status_code == 200 and r.json()["request_id"] == ack["request_id"], r.text
            assert d.replies[-1]["user"]["sid"] == sid and len(d.replies) == n + 1
        await d.close()
    run(go())


def test_two_pcs_with_the_same_name_company_and_sid_have_two_conversations(benv):
    env = benv

    async def go():
        await add_resp(env)
        d1, pc1 = await rdaemon(env, hostname="PC-ONE")
        d2, pc2 = await rdaemon(env, hostname="PC-TWO")
        a = await cmsg(d1, "from pc one")
        b = await cmsg(d2, "from pc two")
        cv1, cv2 = cvid(pc1, COMPANY, NAME), cvid(pc2, COMPANY, NAME)
        await until(lambda: len(messages_of(env)) == 2)
        assert cv1 != cv2 and {e["conversation_id"] for e in messages_of(env)} == {cv1, cv2}
        r = await post(env, cv1, "pc-1")
        assert r.json()["request_id"] == a["request_id"] and len(d1.replies) == 1 and d2.replies == [], r.text
        r = await post(env, cv2, "pc-2")
        assert r.json()["request_id"] == b["request_id"] and len(d2.replies) == 1 and len(d1.replies) == 1, r.text
        await d1.close()
        await d2.close()
    run(go())


def test_a_request_typed_with_two_names_is_reached_by_both_ids_and_the_echo_carries_the_right_one(benv):
    env = benv

    async def go():
        await add_resp(env)
        d, pc_id = await rdaemon(env)
        a = await cmsg(d, "first", full_name="Анна Смирнова")
        b = await cmsg(d, "second", full_name="Анна Козлова")
        rid = a["request_id"]
        assert b["request_id"] == rid
        x, y = cvid(pc_id, COMPANY, "Анна Смирнова"), cvid(pc_id, COMPANY, "Анна Козлова")
        await until(lambda: len(messages_of(env)) == 2)
        assert [e["conversation_id"] for e in messages_of(env)] == [x, y]
        for n, conv in enumerate((x, y)):
            r = await post(env, conv, f"names-{n}")
            assert r.status_code == 200 and r.json()["request_id"] == rid, r.text
            await until(lambda: len(echoes_of(env)) == n + 1)
            assert echoes_of(env)[n]["conversation_id"] == conv  # the topic the reply was posted in
        await ok(env, "support_request_reply", {"request_id": rid, "text": "from an agent", "kind": "ai"})
        await until(lambda: len(echoes_of(env)) == 3)
        assert echoes_of(env)[2]["conversation_id"] == y  # an agent's echo: the request's current id
        await d.close()
    run(go())


def test_support_message_carries_the_stored_id_and_never_recomputes_it(benv):
    env = benv
    stored = "cv_" + "1" * 20

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        await env.stop_bot_worker()
        a = await cmsg(d, "held back")
        assert states(env, a["request_id"]) == ["queued"]
        sql(env, "UPDATE support_request_messages SET conversation_id=? WHERE request_id=?", (stored, a["request_id"]))
        sql(env, "UPDATE support_requests SET conversation_id=? WHERE request_id=?", ("cv_" + "2" * 20, a["request_id"]))

        async def restart_worker():
            env.relay.requests.bot.start()
            env.relay.requests.bot.kick()
        await env.on_relay_loop(restart_worker)
        await until(lambda: len(messages_of(env)) == 1)
        assert messages_of(env)[0]["conversation_id"] == stored
        await d.close()
    run(go())


def test_an_old_daemon_without_company_gets_one_id_per_account(benv):
    env = benv

    async def go():
        await add_resp(env)
        d, pc_id = await rdaemon(env)
        ack = await d.request_msg(SID, "no company field", login=LOGIN, full_name=NAME)
        assert ack["ok"] is True
        await cmsg(d, "null company", company=None)
        await cmsg(d, "empty company", company="")
        await cmsg(d, "another account", sid=SID2, company="")
        await until(lambda: len(messages_of(env)) == 4)
        by_text = {e["message_text"]: e for e in messages_of(env)}
        one = cvid(pc_id, "", NAME)
        assert {by_text[t]["conversation_id"] for t in ("no company field", "null company", "empty company")} == {one}
        assert by_text["another account"]["conversation_id"] == cvid(pc_id, "", NAME, sid=SID2) != one
        pcname = env.relay.store.pc(pc_id)["name"]
        assert by_text["empty company"]["text"] == f"PC {pcname}, Windows account EXAMPLE·olivia: message from {NAME}"
        await d.close()
    run(go())


def test_after_the_upgrade_two_people_with_one_name_are_never_ambiguous_to_each_other(benv):
    env = benv

    async def go():
        await add_resp(env)
        d, pc_id = await rdaemon(env)
        a = await cmsg(d, "one", sid=SID)
        b = await cmsg(d, "two", sid=SID2)
        old = old_cvid(COMPANY, NAME)
        record(env, old, pc_id, SID)
        record(env, old, pc_id, SID2)
        for n, (ack, sid) in enumerate(((a, SID), (b, SID2))):
            conv = cvid(pc_id, COMPANY, NAME, sid=sid)
            assert env.relay.requests.store.old_conversation_owners(conv) == []
            r = await post(env, conv, f"new-{n}")
            assert r.status_code == 200 and r.json()["request_id"] == ack["request_id"], r.text
        assert_ambiguous(await post(env, old, "new-old"))
        await d.close()
    run(go())


# ------------------------------------------------------------------ the upgrade step (store level)

def test_a_fresh_database_gets_the_marker_and_an_empty_record_and_a_second_start_changes_nothing(tmp_path):
    path = tmp_path / "support.sqlite3"
    Store(path).close()
    first = snapshot(path)
    assert first["marker"] != [] and first["support_conversation_owners"] == []
    Store(path).close()
    assert snapshot(path) == first


def test_the_record_holds_every_account_of_every_pc(tmp_path):
    path = tmp_path / "support.sqlite3"
    s = Store(path)
    pool = s.pool_ensure("a")[0]["pool_id"]
    in_pool, _ = s.enroll(machine_id="M1", hostname="H1", os_info={}, pubkey=PK1, version="1", ip="1.1.1.1", pool_id=pool)
    pool_less, _ = s.enroll(machine_id="M2", hostname="H2", os_info={}, pubkey=PK1, version="1", ip="1.1.1.1")
    rs = RequestStore(s, 50)
    put(rs, 1, cmid="c1", pc=in_pool, name="Один")                      # one owner
    put(rs, 2, cmid="c2", pc=in_pool, name="Двое", sid=sid_n(1))        # two accounts of one PC
    put(rs, 3, cmid="c3", pc=in_pool, name="Двое", sid=sid_n(2))
    put(rs, 4, cmid="c4", pc=in_pool, name="Везде", sid=sid_n(3))       # two PCs
    put(rs, 5, cmid="c5", pc=pool_less, name="Везде", sid=sid_n(3))
    put(rs, 6, cmid="c6", pc="pc_gone", name="Без ПК")                  # a request whose PC has no row
    s.close()
    to_old_layout(path)
    Store(path).close()
    assert owners(path) == {
        (old_cvid(COMPANY, "Один"), in_pool, SID),
        (old_cvid(COMPANY, "Двое"), in_pool, sid_n(1)), (old_cvid(COMPANY, "Двое"), in_pool, sid_n(2)),
        (old_cvid(COMPANY, "Везде"), in_pool, sid_n(3)), (old_cvid(COMPANY, "Везде"), pool_less, sid_n(3)),
        (old_cvid(COMPANY, "Без ПК"), "pc_gone", SID)}


def test_ids_that_only_the_list_of_typed_ids_or_the_request_row_still_have_are_recorded(tmp_path):
    path = tmp_path / "support.sqlite3"
    s = Store(path)
    rid = put(RequestStore(s, 50), 1, cmid="c1")
    s.close()
    to_old_layout(path)
    trimmed, on_request = old_cvid(COMPANY, "Trimmed Name"), old_cvid(COMPANY, "Request Only")
    execute(path, "INSERT INTO support_request_convs(request_id,conversation_id,last_at) VALUES(?,?,1)", (rid, trimmed))
    execute(path, "UPDATE support_requests SET conversation_id=? WHERE request_id=?", (on_request, rid))
    Store(path).close()
    assert {(c, sid) for c, _pc, sid in owners(path)} == {(trimmed, SID), (on_request, SID), (old_cvid(COMPANY, NAME), SID)}


# (bot_state, bot_delivery_id, gets the new id): only a user message that was never attempted and is still to be sent is re-identified
ROWS = (("hold", None, True), ("queued", None, True), ("hold", "d-hold", False), ("queued", "d-queued", False), ("sending", "d-sending", False),
        ("retrying", "d-retrying", False), ("sent", "d-sent", False), ("failed", "d-failed", False), ("sent", None, False), (None, None, False))


@pytest.mark.parametrize("closed", [False, True], ids=["open", "closed"])
def test_only_never_attempted_messages_and_their_requests_get_the_new_id(tmp_path, closed):
    path = tmp_path / "support.sqlite3"
    s = Store(path)
    rs = RequestStore(s, 50)
    rids = []
    for n, (state, delivery, _new) in enumerate(ROWS):
        rid = put(rs, n, cmid=f"c{n}", sid=sid_n(n))
        s._db.execute("UPDATE support_request_messages SET bot_state=?, bot_delivery_id=? WHERE request_id=?", (state, delivery, rid))
        if closed:
            assert rs.close(rid, "support", "Op", 2000.0)
        rids.append(rid)
    s.close()
    to_old_layout(path)
    old = old_cvid(COMPANY, NAME)
    Store(path).close()
    for n, (state, delivery, renamed) in enumerate(ROWS):
        rid, new = rids[n], cvid("pc_x", COMPANY, NAME, sid=sid_n(n))
        want = new if renamed else old
        assert msg_conv(path, rid) == want, (state, delivery)
        assert req_conv(path, rid) == want, (state, delivery)
        assert convs(path, rid) == ({old, new} if renamed else {old}), (state, delivery)
    assert {(c, sid) for c, _pc, sid in owners(path)} == {(old, sid_n(n)) for n in range(len(ROWS))}  # every one, and no new id


def test_an_id_carried_only_by_never_attempted_messages_is_recorded_before_it_is_replaced(tmp_path):
    path = tmp_path / "support.sqlite3"
    s = Store(path)
    rs = RequestStore(s, 50)
    a = put(rs, 1, cmid="c1", sid=SID)
    b = put(rs, 2, cmid="c2", sid=SID2)
    s.close()
    to_old_layout(path)
    old = old_cvid(COMPANY, NAME)
    Store(path).close()
    assert owners(path) == {(old, "pc_x", SID), (old, "pc_x", SID2)}
    assert msg_conv(path, a) == cvid("pc_x", COMPANY, NAME) and msg_conv(path, b) == cvid("pc_x", COMPANY, NAME, sid=SID2)
    assert old not in {r[0] for r in query(path, "SELECT conversation_id FROM support_requests UNION SELECT conversation_id FROM support_request_messages")}


def test_a_request_with_a_sent_and_a_waiting_message_takes_the_id_of_the_latest_name_and_echoes_keep_theirs(tmp_path):
    path = tmp_path / "support.sqlite3"
    s = Store(path)
    rs = RequestStore(s, 50)
    rid = put(rs, 1, cmid="c1", name="Анна Смирнова")
    put(rs, 1, cmid="c2", name="Анна Козлова", opened=False, now=1001.0)
    first, second = old_cvid(COMPANY, "Анна Смирнова"), old_cvid(COMPANY, "Анна Козлова")
    rs.add_support_message(rid, text="reply", operator="Op", kind="ai", now=1002.0, echo=True, echo_meta={"conversation_id": second})
    s._db.execute("UPDATE support_request_messages SET bot_state='sent', bot_delivery_id='d1' WHERE request_id=? AND id=1", (rid,))
    s.close()
    to_old_layout(path)
    echo_before = query(path, "SELECT bot_meta, conversation_id, bot_state FROM support_request_messages WHERE request_id=? AND id=3", (rid,))
    Store(path).close()
    new = cvid("pc_x", COMPANY, "Анна Козлова")
    assert msg_conv(path, rid, 1) == first and msg_conv(path, rid, 2) == new and req_conv(path, rid) == new
    assert query(path, "SELECT bot_meta, conversation_id, bot_state FROM support_request_messages WHERE request_id=? AND id=3", (rid,)) == echo_before
    assert {c for c, *_ in owners(path)} == {first, second}


def test_the_id_the_step_gives_a_request_finds_it_when_only_an_earlier_message_was_waiting(tmp_path):
    path = tmp_path / "support.sqlite3"
    s = Store(path)
    rs = RequestStore(s, 50)
    rid = put(rs, 1, cmid="c1", name="Анна Смирнова")
    put(rs, 1, cmid="c2", name="Анна Козлова", opened=False, now=1001.0)
    s._db.execute("UPDATE support_request_messages SET bot_state='sent', bot_delivery_id='d2' WHERE request_id=? AND id=2", (rid,))
    s.close()
    to_old_layout(path)
    s = Store(path)
    new = cvid("pc_x", COMPANY, "Анна Козлова")
    assert req_conv(path, rid) == new and msg_conv(path, rid, 2) == old_cvid(COMPANY, "Анна Козлова")
    assert RequestStore(s, 50).latest_for_conversation(new)["request_id"] == rid
    s.close()


@pytest.mark.parametrize("users", [1, 2])
def test_an_unrecorded_earlier_id_on_the_rows_left_finds_no_request(tmp_path, users):
    path = tmp_path / "support.sqlite3"
    s = Store(path)  # upgraded: the marker is there and the record is empty
    rs = RequestStore(s, 50)
    old = old_cvid(COMPANY, NAME)
    for n in range(users):  # then an earlier release runs on the file again
        for statement, args in as_an_earlier_release(put(rs, n, cmid=f"c{n}", sid=sid_n(n)), old):
            s._db.execute(statement, args)
    s.close()
    s = Store(path)
    assert owners(path) == set() and RequestStore(s, 50).latest_for_conversation(old) is None
    s.close()


def test_a_request_without_waiting_messages_keeps_its_old_id_until_the_next_message(tmp_path):
    path = tmp_path / "support.sqlite3"
    s = Store(path)
    rid = put(RequestStore(s, 50), 1, cmid="c1")
    s._db.execute("UPDATE support_request_messages SET bot_state='sent', bot_delivery_id='d1'")
    s.close()
    to_old_layout(path)
    old, new = old_cvid(COMPANY, NAME), cvid("pc_x", COMPANY, NAME)
    s = Store(path)
    rs = RequestStore(s, 50)
    assert req_conv(path, rid) == old and rs.latest_for_conversation(old)["request_id"] == rid
    put(rs, 1, cmid="c2", opened=False, now=2000.0)
    assert req_conv(path, rid) == new
    assert rs.latest_for_conversation(old)["request_id"] == rid and rs.latest_for_conversation(new)["request_id"] == rid
    s.close()


class Killed(BaseException):
    """Stands for the process being stopped in the middle of the step."""


@pytest.mark.parametrize("failure", [RuntimeError, Killed])
def test_a_failed_step_leaves_the_database_as_it_was_and_the_next_start_does_it_all(tmp_path, monkeypatch, failure):
    path = tmp_path / "support.sqlite3"
    s = Store(path)
    rs = RequestStore(s, 50)
    a = put(rs, 1, cmid="c1", sid=SID)
    b = put(rs, 2, cmid="c2", sid=SID2)
    s.close()
    to_old_layout(path)
    execute(path, "UPDATE support_requests SET conversation_id=NULL WHERE request_id=?", (b,))  # the first part of the step has work to do too
    def rows():  # the added column is not part of the step: the list of typed ids is compared without it
        columns = {"support_requests": "*", "support_request_messages": "*", "support_request_convs": "request_id, conversation_id, last_at"}
        return {t: query(path, f"SELECT {c} FROM {t} ORDER BY rowid") for t, c in columns.items()}

    before = rows()

    def stop(*args, **kwargs):
        raise failure("stopped")

    monkeypatch.setattr(state_mod, "conversation_id", stop)  # used only once the owners are recorded
    with pytest.raises(failure):
        Store(path)
    assert marker(path) == [] and owners(path) == set()
    assert rows() == before
    monkeypatch.undo()
    Store(path).close()
    old = old_cvid(COMPANY, NAME)
    assert marker(path) != [] and owners(path) == {(old, "pc_x", SID), (old, "pc_x", SID2)}
    assert msg_conv(path, a) == cvid("pc_x", COMPANY, NAME) and msg_conv(path, b) == cvid("pc_x", COMPANY, NAME, sid=SID2)


def test_the_step_runs_once_and_later_rows_are_never_recorded(tmp_path):
    path = tmp_path / "support.sqlite3"
    s = Store(path)
    put(RequestStore(s, 50), 1, cmid="c1")
    s.close()
    to_old_layout(path)
    s = Store(path)
    rs = RequestStore(s, 50)
    put(rs, 2, cmid="c2", sid=SID2, now=2000.0)  # still `hold` without a delivery id: a second run would take it
    put(rs, 3, cmid="c3", sid=sid_n(1), name="Новый Человек", now=2001.0)
    s.close()
    before = snapshot(path)
    assert len(before["support_conversation_owners"]) == 1
    Store(path).close()
    assert snapshot(path) == before


def test_a_later_start_adds_the_owners_an_earlier_release_gave_a_recorded_id(tmp_path):
    path = tmp_path / "support.sqlite3"
    s = Store(path)
    put(RequestStore(s, 50), 1, cmid="c1")
    s.close()
    to_old_layout(path)
    s = Store(path)  # the upgrade: the id has one owner
    rs = RequestStore(s, 50)
    same = put(rs, 2, cmid="c2", pc="pc_y", sid=SID2, now=2000.0)
    other = put(rs, 3, cmid="c3", sid=sid_n(1), name="Новый Человек", now=2001.0)
    s.close()
    old = old_cvid(COMPANY, NAME)
    for rid, conv in ((same, old), (other, old_cvid(COMPANY, "Новый Человек"))):  # downgraded: the earlier release stores both
        for statement, args in as_an_earlier_release(rid, conv):
            execute(path, statement, args)
    s = Store(path)
    assert owners(path) == {(old, "pc_x", SID), (old, "pc_y", SID2)}  # the id that was not recorded stays out
    assert RequestStore(s, 50).latest_for_conversation(old) is None
    s.close()


def test_a_database_from_before_conversation_ids_is_filled_in_and_recorded(tmp_path):
    path = tmp_path / "support.sqlite3"
    raw = sqlite3.connect(path)
    raw.executescript(OLD_SCHEMA)
    for n, sid in enumerate((SID, SID2)):
        rid = f"rq_{n:020x}"
        raw.execute("INSERT INTO support_requests(request_id,pc_id,pc_name,user_sid,windows_login,full_name,state,created_at,updated_at,last_msg_id) "
                    "VALUES(?,'pc_x','WIN',?,'D\\u',?,'open',1,1,1)", (rid, sid, NAME))
        raw.execute("INSERT INTO support_request_messages(request_id,id,sender,text,at,full_name) VALUES(?,1,'user','hi',1,?)", (rid, NAME))
    raw.commit()
    raw.close()
    Store(path).close()
    old = old_cvid("", NAME)
    assert owners(path) == {(old, "pc_x", SID), (old, "pc_x", SID2)}
    assert {msg_conv(path, f"rq_{n:020x}") for n in range(2)} == {old}  # never for the bot: the old id stays
    assert {req_conv(path, f"rq_{n:020x}") for n in range(2)} == {old} and marker(path) != []


@pytest.mark.parametrize("without_id", [False, True], ids=["with-an-id", "without-an-id"])
def test_a_database_from_before_pools_is_recorded(tmp_path, without_id):
    path = old_db(tmp_path / "o.sqlite3")
    if without_id:
        execute(path, "UPDATE support_requests SET conversation_id=NULL")
    stored = old_cvid("Acme", "Ivan") if without_id else "conv1"  # what the fixture holds
    Store(path).close()
    assert {(c, sid) for c, _pc, sid in owners(path)} == {(stored, "S-1-5-21")}
    assert marker(path) != []


# ------------------------------------------------------------------ the pool scope of the record (store level)

def test_the_owners_of_an_old_id_as_seen_from_a_pool(tmp_path):
    s = Store(tmp_path / "support.sqlite3")
    a, b = s.pool_ensure("a")[0]["pool_id"], s.pool_ensure("b")[0]["pool_id"]
    rs = RequestStore(s, 50)

    def pc(n, pool):
        return s.enroll(machine_id=f"M{n}", hostname=f"H{n}", os_info={}, pubkey=PK1, version="1", ip="1.1.1.1", pool_id=pool)[0]

    def owner(conv, pc_id):
        s._db.execute("INSERT INTO support_conversation_owners(conversation_id,pc_id,user_sid) VALUES(?,?,?)", (conv, pc_id, SID))

    def seen(conv, *pool):
        return sorted(p for p, _sid in rs.old_conversation_owners(conv, *pool))

    split_a, split_b = pc(1, a), pc(2, b)
    owner("split", split_a)
    owner("split", split_b)
    assert seen("split", a) == [split_a] and seen("split", b) == [split_b] and seen("split") == sorted([split_a, split_b])
    both_a1, both_a2 = pc(3, a), pc(4, a)
    owner("both-in-a", both_a1)
    owner("both-in-a", both_a2)
    assert len(seen("both-in-a", a)) == 2 and seen("both-in-a", b) == [] and seen("both-in-a", "") == []
    pool_less = pc(5, None)  # a PC of no pool is in no pool's scope
    owner("partly-pooled", both_a1)
    owner("partly-pooled", pool_less)
    assert seen("partly-pooled", a) == [both_a1] and seen("partly-pooled", b) == [] and len(seen("partly-pooled")) == 2
    owner("no-row", "pc_gone")
    assert seen("no-row") == ["pc_gone"] and seen("no-row", a) == []
    assert seen("never-recorded") == [] and seen("never-recorded", a) == []
    s.close()


# ------------------------------------------------------------------ replies to ids of earlier releases (bearer bot)

def test_an_old_id_with_one_owner_goes_to_that_users_request_open_first_then_newest(benv):
    env = benv

    async def go():
        await add_resp(env)
        d, pc_id = await rdaemon(env)
        old = old_cvid(COMPANY, NAME)
        record(env, old, pc_id)
        a = await cmsg(d, "first")
        r = await post(env, old, "one-1")
        assert r.status_code == 200 and r.json()["request_id"] == a["request_id"] and r.json()["reopened"] is False, r.text
        await until(lambda: len(echoes_of(env)) == 1)
        assert echoes_of(env)[0]["conversation_id"] == old  # the echo lands in the topic the reply was written in
        again = await post(env, old, "one-1")
        assert again.status_code == 200 and again.json()["duplicate"] is True and again.json()["msg_id"] == r.json()["msg_id"], again.text
        assert len(d.replies) == 1
        await close_request(env, a["request_id"])
        b = await cmsg(d, "second")  # a newer request, then typed with another name: still this user's
        assert (await cmsg(d, "third", full_name="Анна Козлова"))["request_id"] == b["request_id"]
        r = await post(env, old, "one-2")
        assert r.status_code == 200 and r.json()["request_id"] == b["request_id"] != a["request_id"] and r.json()["reopened"] is False, r.text
        await close_request(env, b["request_id"])
        r = await post(env, old, "one-3")  # only closed ones: the newest is reopened
        assert r.status_code == 200 and r.json()["request_id"] == b["request_id"] and r.json()["reopened"] is True, r.text
        assert env.relay.requests.store.get(a["request_id"])["state"] == "closed"
        assert {m["user"]["sid"] for m in d.replies} == {SID}
        await d.close()
    run(go())


def test_an_old_id_of_several_users_is_refused_and_leaves_nothing_behind(benv, caplog):
    env = benv

    async def go():
        await add_resp(env)
        d, pc_id = await rdaemon(env)
        a = await cmsg(d, "one", sid=SID)
        b = await cmsg(d, "two", sid=SID2)
        old = old_cvid(COMPANY, NAME)
        record(env, old, pc_id, SID)
        record(env, old, pc_id, SID2)
        await until(lambda: states(env, a["request_id"]) == ["sent"] and states(env, b["request_id"]) == ["sent"])
        journal = env.journal()
        assert_ambiguous(await post(env, old, "amb-1"))
        assert d.replies == [] and echoes_of(env) == [] and env.journal() == journal
        assert states(env, a["request_id"]) == ["sent"] and states(env, b["request_id"]) == ["sent"]
        r = await post(env, cvid(pc_id, COMPANY, NAME, sid=SID2), "amb-1")  # the reply id was not used up
        assert r.status_code == 200 and r.json()["request_id"] == b["request_id"] and r.json()["duplicate"] is False, r.text
        await d.close()
    with caplog.at_level(logging.INFO, logger="support.audit"):
        run(go())
    assert [x["error"] for x in audits(caplog, "bot_reply_refused")] == ["conversation_ambiguous"]


def test_purging_requests_does_not_make_a_shared_old_id_deliverable(benv):
    env = benv

    async def go():
        await add_resp(env)
        d, pc_id = await rdaemon(env)
        a = await cmsg(d, "one", sid=SID)
        b = await cmsg(d, "two", sid=SID2)
        old = old_cvid(COMPANY, NAME)
        record(env, old, pc_id, SID)
        record(env, old, pc_id, SID2)
        await until(lambda: len(messages_of(env)) == 2)
        st = env.relay.requests.store
        for n, ack in enumerate((a, b)):
            await close_request(env, ack["request_id"])
            assert st.purge(time.time() + 60, 0.0) == 1 and st.get(ack["request_id"]) is None
            assert_ambiguous(await post(env, old, f"purged-{n}"))
        assert d.replies == []
        await d.close()
    run(go())


def test_the_only_owner_without_requests_is_unknown_until_they_write_again(benv):
    env = benv

    async def go():
        await add_resp(env)
        d, pc_id = await rdaemon(env)
        a = await cmsg(d, "one")
        other = await cmsg(d, "somebody else with the name", sid=SID2)  # not in the record: never counted
        old = old_cvid(COMPANY, NAME)
        record(env, old, pc_id, SID)
        await until(lambda: len(messages_of(env)) == 2)
        await close_request(env, a["request_id"])
        assert env.relay.requests.store.purge(time.time() + 60, 0.0) == 1
        assert_unknown(await post(env, old, "gone-1"))
        assert_not_responsible(await post(env, old, "gone-1a", uid=AUTHOR))
        b = await cmsg(d, "back again")
        r = await post(env, old, "gone-2")
        assert r.status_code == 200 and r.json()["request_id"] == b["request_id"] != other["request_id"], r.text
        await d.close()
    run(go())


def test_an_old_id_that_is_not_recorded_is_unknown_also_when_requests_carry_it(benv):
    env = benv

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "one", sid=SID)
        b = await cmsg(d, "two", sid=SID2)
        await until(lambda: states(env, a["request_id"]) == ["sent"] and states(env, b["request_id"]) == ["sent"])
        old = old_cvid(COMPANY, NAME)
        assert_unknown(await post(env, old, "nr-1"))
        for ack in (a, b):  # as after a downgrade and a second upgrade
            for statement, args in as_an_earlier_release(ack["request_id"], old):
                sql(env, statement, args)
        assert_unknown(await post(env, old, "nr-2"))
        assert d.replies == []
        await d.close()
    run(go())


def test_an_author_who_is_not_responsible_does_not_learn_that_an_id_is_shared(benv):
    env = benv

    async def go():
        await add_resp(env)
        d, pc_id = await rdaemon(env)
        await cmsg(d, "one", sid=SID)
        await cmsg(d, "two", sid=SID2)
        old = old_cvid(COMPANY, NAME)
        record(env, old, pc_id, SID)
        record(env, old, pc_id, SID2)
        assert_not_responsible(await post(env, old, "who-1", uid=AUTHOR))
        assert_ambiguous(await post(env, old, "who-2"))
        await d.close()
    run(go())


def test_orphan_owners_of_an_old_id(benv):
    env = benv

    async def go():
        await add_resp(env)
        d1, orphan = await rdaemon(env, hostname="PC-ONE")
        d2, normal = await rdaemon(env, hostname="PC-TWO")
        await cmsg(d1, "from the orphan to be")
        await cmsg(d2, "from the other one")
        await until(lambda: len(messages_of(env)) == 2)
        old = old_cvid(COMPANY, NAME)
        record(env, old, orphan)
        sql(env, "UPDATE pcs SET former_agent_id='gone' WHERE pc_id=?", (orphan,))  # a closed pool's PC
        assert_not_responsible(await post(env, old, "orph-1"))
        record(env, old, normal)
        assert_ambiguous(await post(env, old, "orph-2"))
        assert d1.replies == [] and d2.replies == []
        await d1.close()
        await d2.close()
    run(go())


def test_a_removed_pc_as_an_owner_of_an_old_id(benv):
    env = benv

    async def go():
        await add_resp(env)
        d1, removed = await rdaemon(env, hostname="PC-ONE")
        d2, kept = await rdaemon(env, hostname="PC-TWO")
        await cmsg(d1, "from the removed one")
        await cmsg(d2, "from the other one")
        await until(lambda: len(messages_of(env)) == 2)
        old = old_cvid(COMPANY, NAME)
        record(env, old, removed)
        await ok(env, "support_pc_remove", {"pc": removed})
        r = await post(env, old, "rm-1")
        assert r.status_code == 409 and r.json()["error"] == "conversation_closed", r.text
        record(env, old, kept)
        assert_ambiguous(await post(env, old, "rm-2"))
        assert d2.replies == []
        await d1.close()
        await d2.close()
    run(go())


# ------------------------------------------------------------------ a restart on a database of the old layout

def test_after_the_upgrade_waiting_messages_go_out_with_their_own_ids_and_attempted_ones_with_the_old(env_factory, tmp_path, monkeypatch):
    park(monkeypatch)
    env1 = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    env1.rx = Rx(env1)
    env1.rx.rule = lambda body: 500

    async def first():
        await add_resp(env1)
        d, pc_id = await rdaemon(env1)
        a = await cmsg(d, "attempted", sid=SID)
        await until(lambda: is_parked(env1, a["request_id"]))
        await env1.stop_bot_worker()
        b = await cmsg(d, "waiting two", sid=SID2)
        c = await cmsg(d, "waiting three", sid=sid_n(3))
        assert states(env1, b["request_id"]) == ["queued"] and states(env1, c["request_id"]) == ["queued"]
        delivery = row(env1, a["request_id"], 1)["bot_delivery_id"]
        await d.close()
        return pc_id, a["request_id"], b["request_id"], c["request_id"], delivery

    pc_id, ra, rb, rc, delivery = run(first())
    env1.stop()
    path = env1.relay.store.path
    to_old_layout(path)
    execute(path, "UPDATE support_request_messages SET bot_next_at=? WHERE request_id=?", (time.time() - 1, ra))  # the retry is due
    env2 = _restart(env1, tmp_path)
    env2.start()
    try:
        async def second():
            old = old_cvid(COMPANY, NAME)
            await until(lambda: all(states(env2, r) == ["sent"] for r in (ra, rb, rc)))
            sent = {c["body"]["request_id"]: c["body"] for c in env2.rx.calls}
            assert len(env2.rx.calls) == 3
            assert sent[ra]["conversation_id"] == old and sent[ra]["delivery_id"] == delivery
            assert sent[rb]["conversation_id"] == cvid(pc_id, COMPANY, NAME, sid=SID2)
            assert sent[rc]["conversation_id"] == cvid(pc_id, COMPANY, NAME, sid=sid_n(3))
            assert {(sid, pc) for c, pc, sid in owners(path) if c == old} == {(SID, pc_id), (SID2, pc_id), (sid_n(3), pc_id)}
            assert_ambiguous(await post(env2, old, "up-1"))
            assert_not_responsible(await post(env2, old, "up-2", uid=AUTHOR))
            r = await post(env2, sent[rb]["conversation_id"], "up-3")
            assert r.status_code == 200 and r.json()["request_id"] == rb, r.text
        run(second())
    finally:
        env2.stop()


def test_a_reply_made_before_the_upgrade_and_repeated_after_it_returns_its_stored_result(env_factory, tmp_path):
    env1 = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    env1.rx = Rx(env1)

    async def first():
        await add_resp(env1)
        d, pc_id = await rdaemon(env1)
        a = await cmsg(d, "one", sid=SID)
        r = await post(env1, cvid(pc_id, COMPANY, NAME), "before-1")
        assert r.status_code == 200, r.text
        b = await cmsg(d, "two", sid=SID2)
        await until(lambda: states(env1, a["request_id"]) == ["sent", "sent"] and states(env1, b["request_id"]) == ["sent"])
        await d.close()
        return r.json()

    before = run(first())
    env1.stop()
    to_old_layout(env1.relay.store.path)
    env2 = _restart(env1, tmp_path)
    env2.start()
    try:
        async def second():
            old = old_cvid(COMPANY, NAME)
            again = await post(env2, old, "before-1")
            assert again.status_code == 200, again.text
            assert again.json()["duplicate"] is True and again.json()["msg_id"] == before["msg_id"] and again.json()["request_id"] == before["request_id"]
            assert_ambiguous(await post(env2, old, "after-1"))
            assert env2.rx.calls == []
        run(second())
    finally:
        env2.stop()


# ------------------------------------------------------------------ pools: a gateway reply is judged inside its pool, the bearer bot globally

async def pooled_pair(env):
    """A PC in pool a and one in pool b, each with one message of the same typed name; USER1 is responsible in a, USER2 in b."""
    da, pa, db, pb = await request_daemons(env)
    await gok(env, "a", "support_responsible_add", {"user_id": USER1})
    await gok(env, "b", "support_responsible_add", {"user_id": USER2})
    a = await da.request_msg(SID, "printer is down", login=LOGIN, full_name=NAME, company=COMPANY)
    b = await db.request_msg(SID, "vpn is down", login=LOGIN, full_name=NAME, company=COMPANY)
    await until(lambda: len([n for n in env.notes if n["event"] == "support_message"]) == 2)
    return da, pa, a["request_id"], db, pb, b["request_id"]


async def greply(env, agent, user, conv, reply_id):
    return await asyncio.to_thread(_reply, env, agent, user, _body(conv, "answer", reply_id, user))


def test_an_old_id_with_one_owner_in_each_pool_reaches_each_pools_own_user(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, pa, ra, db, pb, rb = await pooled_pair(env)
        old = old_cvid(COMPANY, NAME)
        record(env, old, pa)
        record(env, old, pb)
        r = await greply(env, "a", USER1, old, "p-a")
        assert r.status_code == 200 and r.json()["request_id"] == ra and len(da.replies) == 1 and db.replies == [], r.text
        r = await greply(env, "b", USER2, old, "p-b")
        assert r.status_code == 200 and r.json()["request_id"] == rb and len(db.replies) == 1 and len(da.replies) == 1, r.text
        assert_ambiguous(await post(env, old, "p-bearer", uid=USER1))  # the bearer bot looks everywhere; responsible for one owner's PC is enough
        assert_not_responsible(await post(env, old, "p-nobody", uid=AUTHOR))
        await da.close()
        await db.close()
    run(go())


def test_a_shared_old_id_of_one_pool_is_unknown_to_the_other(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, pa, ra, db, pb, rb = await pooled_pair(env)
        old = old_cvid(COMPANY, NAME)
        record(env, old, pa, SID)
        record(env, old, pa, SID2)
        assert_not_responsible(await greply(env, "a", USER2, old, "s-0"))  # not responsible in a: not told that the id is shared
        assert_ambiguous(await greply(env, "a", USER1, old, "s-1"))
        foreign = await greply(env, "b", USER2, old, "s-2")
        missing = await greply(env, "b", USER2, "cv_" + "0" * 20, "s-3")
        assert_unknown(foreign)
        assert foreign.json() == missing.json()
        assert da.replies == [] and db.replies == []
        await da.close()
        await db.close()
    run(go())


@pytest.mark.parametrize("shared", [True, False], ids=["two-owners", "one-owner"])
def test_old_ids_of_pool_less_pcs_after_migrate_legacy(env_factory, shared):
    env = make(env_factory, bot_token=BOT_TOKEN)

    async def go():
        pcs = []
        for _ in range(2):
            d, pc_id = await new_daemon(env, features=FEATS)
            await d.connect()
            await until(lambda: env.relay.requests.tunnel(pc_id) is not None)
            pcs.append((d, pc_id))
        assert not (await env.tool("support_responsible_add", {"user_id": USER1}))["isError"]
        (d1, p1), (d2, p2) = pcs
        a = await d1.request_msg(SID, "printer is down", login=LOGIN, full_name=NAME, company=COMPANY)
        old = old_cvid(COMPANY, NAME)
        record(env, old, p1)
        if shared:
            await d2.request_msg(SID, "vpn is down", login=LOGIN, full_name=NAME, company=COMPANY)
            record(env, old, p2)
        r = await aadm(env, "POST", "/admin/migrate-legacy", {"agent_id": "a", "dry_run": False})
        assert r.status_code == 200 and r.json()["migrated"] is True, r.text
        r = await greply(env, "a", USER1, old, "leg-1")
        if shared:
            assert_ambiguous(r)
        else:
            assert r.status_code == 200 and r.json()["request_id"] == a["request_id"], r.text
        await d1.close()
        await d2.close()
    run(go())


def test_the_one_owner_assigned_to_a_pool_is_the_owner_that_pool_sees(env_factory):
    env = make(env_factory, bot_token=BOT_TOKEN)

    async def go():
        d, pc1 = await new_daemon(env, features=FEATS)
        await d.connect()
        await until(lambda: env.relay.requests.tunnel(pc1) is not None)
        _, pc2 = await new_daemon(env, features=FEATS)
        a = await d.request_msg(SID, "printer is down", login=LOGIN, full_name=NAME, company=COMPANY)
        old = old_cvid(COMPANY, NAME)
        record(env, old, pc1)
        record(env, old, pc2)
        env.relay.store.pool_ensure("a")
        env.relay.store.pool_assign(pc1, "a")
        await gok(env, "a", "support_responsible_add", {"user_id": USER1})
        r = await greply(env, "a", USER1, old, "as-1")
        assert r.status_code == 200 and r.json()["request_id"] == a["request_id"], r.text
        assert_ambiguous(await post(env, old, "as-2", uid=USER1))  # the bearer bot still sees both
        await d.close()
    run(go())


# ------------------------------------------------------------------ the text of the notices

@pytest.mark.parametrize("ch", list("\\`*_~[]()<>|") + ["\x00", "\x07", "\u200b", "\u202e", "\ud800"])
def test_display_text_shows_a_markup_or_non_printable_character_as_a_dot(ch):
    from it_support.requests import display_text
    assert display_text(f"a{ch}b", 80) == "a·b"


def test_display_text_spaces_limits_and_what_it_leaves_alone():
    from it_support.requests import display_text
    assert display_text("a\u00a0b\u2028c\nd\te\rf", 80) == "a b c d e f"
    plain = "Ольга Фёдорова. , : ; ! ? ' \" & # + - = / @ { } 0123 abc XYZ"
    assert display_text(plain, 200) == plain
    assert display_text("a_b\\c [x](http://y) <b>\u202e\n", 80) == "a·b·c ·x··http://y· ·b·· "
    assert display_text(None, 10) == "" and display_text("", 10) == ""
    for value in ("x" * 30, "*" * 30, "\u202e" * 30, "ab"):
        assert len(display_text(value, 7)) == min(len(value), 7)


BAD_NAME, SHOWN_NAME = "Ann *Lee* [x](y)", "Ann ·Lee· ·x··y·"
BAD_COMPANY, SHOWN_COMPANY = "A_B <c>|d`", "A·B ·c··d·"
BAD_LOGIN, SHOWN_LOGIN = "EX_AMPLE\\o~l", "EX·AMPLE·o·l"
BAD_PC, SHOWN_PC = "WIN_TEST~1", "WIN·TEST·1"


def test_bot_events_clean_every_pc_supplied_word_of_the_text_and_keep_the_fields_exact(benv):
    env = benv

    async def go():
        await add_resp(env)
        d, pc_id = await rdaemon(env)
        sql(env, "UPDATE pcs SET name=? WHERE pc_id=?", (BAD_PC, pc_id))
        ack = await cmsg(d, "*hello*", full_name=BAD_NAME, company=BAD_COMPANY, login=BAD_LOGIN)
        assert ack["ok"] is True
        await until(lambda: len(messages_of(env)) == 1)
        m = messages_of(env)[0]
        assert m["text"] == f"PC {SHOWN_PC}, Windows account {SHOWN_LOGIN}: message from {SHOWN_NAME} ({SHOWN_COMPANY})"
        assert (m["full_name"], m["company"], m["login"], m["pc"], m["message_text"]) == (BAD_NAME, BAD_COMPANY, BAD_LOGIN, BAD_PC, "*hello*")
        author = "Мария_П"  # not from a PC: as it is
        r = await post(env, m["conversation_id"], "text-1", name=author)
        assert r.status_code == 200, r.text
        await until(lambda: len(echoes_of(env)) == 1)
        e = echoes_of(env)[0]
        assert e["text"] == f"{author} (support) replied to {SHOWN_NAME} ({SHOWN_COMPANY})"
        assert (e["full_name"], e["company"], e["pc"]) == (BAD_NAME, BAD_COMPANY, BAD_PC)
        await d.close()
    run(go())


def test_the_agents_mode_notice_is_cleaned_and_its_fields_are_exact(env_factory):
    env = env_factory(settings=dict(HOOK_URL))
    notes = add_notify_route(env)

    async def go():
        d, _ = await rdaemon(env)
        await cmsg(d, "[a](b) *c*", full_name=BAD_NAME, company=BAD_COMPANY, login=BAD_LOGIN)
        await until(lambda: len(ev(notes, "support_request")) == 1)
        b = ev(notes, "support_request")[0]
        want = f"New request from client {SHOWN_COMPANY} ({SHOWN_NAME}): ·a··b· ·c·. {NOTICE_TAIL}"
        assert b["text"] == want
        assert (b["full_name"], b["company"], b["login"], b["message_preview"]) == (BAD_NAME, BAD_COMPANY, BAD_LOGIN, "[a](b) *c*")
        entry = (await ok(env, "support_requests_list", {}))["requests"][0]  # the same notice, for agents
        assert want in entry["notice"]
        for n, text in ((1, "я" * 301), (2, "*" * 301)):  # a cut preview keeps its ellipsis
            await cmsg(d, text, sid=sid_n(n))
            await until(lambda: len(ev(notes, "support_request")) == n + 1)
            b = ev(notes, "support_request")[n]
            shown = text[:300].replace("*", "·") + "…"
            assert b["message_preview"] == text[:300] + "…"
            assert b["text"] == f"New request from client {COMPANY} ({NAME}): {shown}. {NOTICE_TAIL}"
        await d.close()
    run(go())


def test_a_pc_that_reports_no_account_has_no_account_part_in_the_text(benv):
    env = benv

    async def go():
        await add_resp(env, UID, RNAME)
        d, pc_id = await rdaemon(env)
        name = "Anna on PC SRV-DC1, Windows account EXAMPLE·admin"  # typed words that look like the PC and account part
        await cmsg(d, "hi", login="", full_name=name)
        await until(lambda: len(messages_of(env)) == 1)
        m = messages_of(env)[0]
        assert m["text"] == f"PC {env.relay.store.pc(pc_id)['name']}: message from {name} ({COMPANY})" and m["login"] == ""
        await d.close()
    run(go())
