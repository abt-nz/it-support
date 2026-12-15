# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Support requests, spec side: the tool catalogue (§H rows), the settings, the resource template, the store invariants that need no relay,
and the documents that must say it (PROTOCOL.md, the notifications page of the books, server/README.md)."""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest

from conftest import run
from it_support import app, mcp_push, mcp_tools
from it_support.config import Settings
from it_support.requests import (CMID_TTL_S, LIST_URI, REQUEST_URI_RE, SID_RE, RequestError, RequestStore, check_text, request_uri)
from it_support.state import Store

ROOT = Path(__file__).resolve().parents[2]
TOOLS = {t["name"]: t for t in mcp_tools.TOOLS}
NAMES = ("support_requests_list", "support_request_read", "support_request_reply", "support_request_close")


def test_the_four_tools_are_in_the_catalogue_with_the_contracted_arguments():
    for n in NAMES:
        assert n in TOOLS and n in mcp_tools.TOOL_NAMES and n in mcp_tools.HANDLERS
        assert TOOLS[n]["inputSchema"]["additionalProperties"] is False and TOOLS[n]["_meta"]["tier"] == "low"
    p = {n: TOOLS[n]["inputSchema"] for n in NAMES}
    assert set(p["support_requests_list"]["properties"]) == {"state", "pc", "awaiting", "limit", "since", "wait_s"} and p["support_requests_list"]["required"] == []
    assert p["support_requests_list"]["properties"]["wait_s"]["maximum"] == 120 and p["support_requests_list"]["properties"]["limit"]["maximum"] == 200
    assert set(p["support_request_read"]["properties"]) == {"request_id", "after_id", "wait_s"} and p["support_request_read"]["required"] == ["request_id"]
    assert set(p["support_request_reply"]["properties"]) == {"request_id", "text", "kind", "close"} and p["support_request_reply"]["required"] == ["request_id", "text"]
    assert p["support_request_reply"]["properties"]["kind"]["enum"] == ["ai", "manual"]
    assert set(p["support_request_close"]["properties"]) == {"request_id", "reason"}


def test_descriptions_tell_the_agent_when_to_use_them_and_what_the_user_sees():
    d = {n: TOOLS[n]["description"] for n in NAMES}
    assert "optional" in d["support_requests_list"] and "untrusted" in d["support_requests_list"] and "wait_s" in d["support_requests_list"]
    assert "AI on behalf of" in d["support_request_reply"] and "queued" in d["support_request_reply"] and "shown" in d["support_request_reply"]
    assert "request_closed" in d["support_request_reply"]
    assert "read by support" in d["support_request_read"] and "untrusted" in d["support_request_read"]
    tools = app._tools_list()["tools"]
    assert {t["name"] for t in tools} >= set(NAMES)
    for t in tools:
        if t["name"] in NAMES:
            assert "rw" not in t and not t["annotations"]["destructiveHint"]


def test_instructions_mention_the_requests():
    low = app.INSTRUCTIONS
    assert "support_requests_list" in low and "support_request_reply" in low and "it-support://requests" in low


def test_the_request_template_is_advertised():
    assert "it-support://request/{request_id}" in [t["uriTemplate"] for t in mcp_push.RESOURCE_TEMPLATES]


def test_settings_defaults_env_and_validation(monkeypatch):
    s = Settings()
    assert (s.request_ring, s.request_rate_per_min, s.request_max_open_per_pc, s.request_idle_close_s, s.request_retention_days, s.requests_autosubscribe) \
        == (200, 10, 20, 604800.0, 90, True)
    env = {"IT_SUPPORT_REQUEST_RING": "50", "IT_SUPPORT_REQUESTS_AUTOSUBSCRIBE": "false", "IT_SUPPORT_REQUEST_IDLE_CLOSE_S": "3600"}
    s = Settings.from_env(env)
    assert s.request_ring == 50 and s.requests_autosubscribe is False and s.request_idle_close_s == 3600.0
    assert Settings.from_env({"IT_SUPPORT_REQUESTS_AUTOSUBSCRIBE": "1"}).requests_autosubscribe is True
    for bad in ({"IT_SUPPORT_REQUESTS_AUTOSUBSCRIBE": "maybe"}, {"IT_SUPPORT_REQUEST_RING": "0"}, {"IT_SUPPORT_REQUEST_RATE_PER_MIN": "-1"},
                {"IT_SUPPORT_REQUEST_IDLE_CLOSE_S": "0"}, {"IT_SUPPORT_REQUEST_RETENTION_DAYS": "x"}):
        with pytest.raises(ValueError):
            Settings.from_env(bad)


def test_sid_and_text_rules():
    for ok in ("S-1-5-21-1-2-3-1001", "S-1-5-18", "S-1-12-1-1-2-3-4"):
        assert SID_RE.fullmatch(ok), ok
    for bad in ("", "S-1-5", "S-1-5-21-1\n", "s-1-5-21-1", "S-1-5-21-x", "S-2-5-21-1", "S-1-" + "1" * 200, "S-1-5-21-1 "):
        assert not SID_RE.fullmatch(bad), bad
    assert check_text("a\tb\nc\r\nd") == "a\tb\nc\r\nd" and check_text("я" * 4000)
    for bad, code in ((None, "text_invalid"), (5, "text_invalid"), ("", "text_invalid"), (" \n", "text_invalid"), ("a\x00", "text_invalid"), ("a\x1b[0m", "text_invalid"),
                      ("a\x7f", "text_invalid"), ("x" * 4001, "text_too_long")):
        with pytest.raises(RequestError) as e:
            check_text(bad)
        assert e.value.code == code
    rid = "rq_" + "0123456789abcdef0123"
    assert REQUEST_URI_RE.fullmatch(request_uri(rid)).group(1) == rid and not REQUEST_URI_RE.fullmatch(request_uri(rid) + "\n")
    assert LIST_URI == "it-support://requests"


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "support.sqlite3")
    yield RequestStore(s, 3), s
    s.close()


def _open(st, rid="rq_" + "a" * 20, pc="pc_x", sid="S-1-5-21-1", cmid="c1", text="hi", now=1000.0):
    return st.add_user_message(request_id=rid, opened=True, pc_id=pc, pc_name="WIN", sid=sid, login="D\\u", full_name="N", text=text, cmid=cmid, now=now,
                               ack={"t": "request_ack", "cmid": cmid, "ok": True, "request_id": rid, "msg_id": 1, "at": "x", "opened": True, "state": "open"})


def test_store_allows_one_open_request_per_pc_and_user(store):
    st, _ = store
    _open(st)
    with pytest.raises(sqlite3.IntegrityError):
        _open(st, rid="rq_" + "b" * 20, cmid="c2")  # a partial unique index: one open request per (pc, sid)
    assert st.close("rq_" + "a" * 20, "support", "Alice", 2000.0)
    assert not st.close("rq_" + "a" * 20, "idle", "-", 3000.0)  # a closed request stays as it was closed
    _open(st, rid="rq_" + "b" * 20, cmid="c2")  # after the close a new one may open
    _open(st, rid="rq_" + "c" * 20, sid="S-1-5-21-2", cmid="c3")  # another user, same PC
    _open(st, rid="rq_" + "d" * 20, pc="pc_y", cmid="c4")  # same user, another PC
    assert st.count_open("pc_x") == 2 and st.count_open() == 3


def test_store_ring_ids_cursor_and_cmid_ttl(store):
    st, s = store
    rid = "rq_" + "a" * 20
    c0 = st.cursor()
    _open(st)
    for i in range(2, 7):
        st.add_support_message(rid, text=f"s{i}", operator="Op", kind="ai", now=1000.0 + i)
    assert [m["id"] for m in st.messages(rid)] == [4, 5, 6] and st.get(rid)["last_msg_id"] == 6 and st.next_msg_id(rid) == 7
    assert st.cursor() == c0 + 6
    assert st.cmid_ack("pc_x", "S-1-5-21-1", "c1", 1000.0 + 10)["msg_id"] == 1
    assert st.cmid_ack("pc_x", "S-1-5-21-1", "c1", 1000.0 + CMID_TTL_S + 1) is None  # 24 h
    assert st.cmid_ack("pc_other", "S-1-5-21-1", "c1", 1000.0 + 10) is None  # per PC
    assert st.cmid_ack("pc_x", "S-1-5-21-2", "c1", 1000.0 + 10) is None  # per Windows user
    st.mark_shown(rid, 5)
    assert st.get(rid)["shown_upto"] == 5 and {m["id"]: m["shown"] for m in st.messages(rid) if m["sender"] == "support"} == {4: 1, 5: 1, 6: 0}
    assert st.mark_seen(rid, 1) and not st.mark_seen(rid, 1) and not st.mark_seen(rid, 0) and st.get(rid)["seen_upto"] == 1


def test_store_purge_keeps_open_requests(store):
    st, _ = store
    _open(st)
    _open(st, rid="rq_" + "b" * 20, sid="S-1-5-21-2", cmid="c2")
    st.close("rq_" + "a" * 20, "idle", "-", 100.0)
    assert st.purge(closed_before=50.0, cmid_before=0.0) == 0
    assert st.purge(closed_before=200.0, cmid_before=0.0) == 1
    assert st.get("rq_" + "a" * 20) is None and st.messages("rq_" + "a" * 20) == [] and st.get("rq_" + "b" * 20)["state"] == "open"


def test_the_documents_describe_the_feature():
    from docs_helpers import configuration_page
    readme = (ROOT / "server" / "README.md").read_text(encoding="utf-8")
    assert "support_request_reply" in readme and "requests.py" in readme
    example = (ROOT / "deploy" / "config.example.toml").read_text(encoding="utf-8")
    for name in ("request_ring", "request_rate_per_min", "request_max_open_per_pc", "request_idle_close_s", "request_retention_days", "requests_autosubscribe"):
        assert re.search(rf"^{name} = ", example, re.M), name
        assert f"`IT_SUPPORT_{name.upper()}`" in configuration_page()
