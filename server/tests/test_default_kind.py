# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The default `kind`: support_session_open without it opens an ai place (the caller takes the place itself), support_quick_link
without it stays manual (a human operator gets the viewer link). And the close hint for a caller whose only live place is the
one its viewer link made."""
from __future__ import annotations

import json
import re

import pytest

from conftest import OP_ALICE, OP_BOB, new_daemon, run
from it_support import app as srv
from test_multi_operator import sess
from test_quick import launch, live_session, qenv  # noqa: F401  (qenv is a fixture)
from test_viewer import attach, ticket_of

# "default ai", "ai (default)", "ai = ... (default ...)"
AI_IS_DEFAULT = re.compile(r"default[^a-z]{0,8}(is\s+)?ai\b|\bai\b[^.;()]{0,60}\([^)]*\bdefault\b|\bai\b[^.;]{0,60}\bdefault\b", re.I)
# "default manual", "manual (default)", "manual = ... (default)"
MANUAL_IS_DEFAULT = re.compile(r"default[^a-z]{0,8}(is\s+)?manual\b|\bmanual\b\s*\(\s*default\b|\bmanual\b[^.;()]{0,60}\(default\)", re.I)
# the same, loosely: only for the quick link, whose text also has to say why
QUICK_MANUAL_IS_DEFAULT = re.compile(r"default[^a-z]{0,8}(is\s+)?manual\b|\bmanual\b[^.;]{0,60}\bdefault\b", re.I)


async def opened(env, pc_id, user=OP_ALICE, **args) -> dict:
    """support_session_open as an agent calls it: `kind` is sent only when the test names it."""
    r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "default kind", **args}, user=user)
    assert not r["isError"], r["text"]
    return r["data"]


def starts(d):
    return [m for m in d.received if m["t"] == "session_start"]


def tool_of(require_consent: bool, name: str) -> dict:
    return next(t for t in srv._tools_list(require_consent)["tools"] if t["name"] == name)


# ------------------------------------------------------------------ support_session_open

def test_session_open_without_kind_is_an_ai_place(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        data = await opened(env, pc_id)
        assert data["participant_kind"] == "ai"
        assert [p["kind"] for p in data["participants"]] == ["ai"]
        assert [(m["kind"], m["mode"]) for m in starts(d)] == [("ai", "ask")]
        assert "mode=ask kind=ai" in env.journal()
        r = await env.tool("support_exec", {"session_id": data["session_id"], "command": "whoami"})
        assert not r["isError"], r["text"]
        await d.close()
    run(go())


def test_session_open_with_kind_manual_is_still_a_manual_place(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        data = await opened(env, pc_id, kind="manual")
        assert data["participant_kind"] == "manual"
        assert [p["kind"] for p in data["participants"]] == ["manual"]
        assert [m["kind"] for m in starts(d)] == ["manual"]
        assert "mode=ask kind=manual" in env.journal()
        r = await env.tool("support_exec", {"session_id": data["session_id"], "command": "whoami"})
        assert r["isError"] and "manual_session" in r["text"], r["text"]
        await d.close()
    run(go())


def test_opening_again_without_kind_next_to_a_manual_place_adds_an_ai_place_and_asks_the_user(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        first = await opened(env, pc_id, kind="manual")
        second = await opened(env, pc_id)
        assert second["session_id"] == first["session_id"]
        assert second["joined"] is True and second["participant_kind"] == "ai"
        assert sorted(p["kind"] for p in second["participants"]) == ["ai", "manual"]
        assert [(j["kind"], j["mode"]) for j in d.joins] == [("ai", "ask")]
        again = await opened(env, pc_id)  # the same kind again: the same place
        assert again["joined"] is False and again["participant_kind"] == "ai" and len(d.joins) == 1
        await d.close()
    run(go())


def test_another_operator_joining_without_kind_takes_an_ai_place(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        first = await opened(env, pc_id, kind="manual")
        bob = await opened(env, pc_id, user=OP_BOB)
        assert bob["session_id"] == first["session_id"] and bob["joined"] is True
        assert bob["participant_kind"] == "ai" and [j["kind"] for j in d.joins] == ["ai"]
        await d.close()
    run(go())


# ------------------------------------------------------------------ support_quick_link

def test_quick_link_without_kind_is_manual(qenv):
    async def go():
        d, pc_id, _ = await launch(qenv)
        with qenv.relay.store._lock:
            ticket = dict(qenv.relay.store._db.execute("SELECT * FROM quick_tickets").fetchone())
        assert ticket["kind"] == "manual"
        s = await live_session(qenv, pc_id)
        assert [p.kind for p in s.live_participants()] == ["manual"]
        assert [m["kind"] for m in starts(d)] == ["manual"]
        await d.close()
    run(go())


# ------------------------------------------------------------------ what the tool list says

@pytest.mark.parametrize("require_consent", [False, True])
def test_session_open_schema_says_the_default_is_ai_and_when_to_pass_manual(require_consent):
    opener = tool_of(require_consent, "support_session_open")
    kind = opener["inputSchema"]["properties"]["kind"]
    assert kind["enum"] == ["manual", "ai"]
    text = kind["description"]
    assert AI_IS_DEFAULT.search(text), text
    assert not MANUAL_IS_DEFAULT.search(text), text
    for word in ("manual", "operator", "link"):
        assert word in text, (word, text)
    assert "kind" not in opener["inputSchema"]["required"]
    if require_consent:  # the variant still builds, and keeps to what this relay allows
        said = json.dumps(opener)
        assert "own manual place" not in said and "only when the operator says so" not in said


@pytest.mark.parametrize("require_consent", [False, True])
def test_quick_link_description_says_the_default_is_manual_and_why(require_consent):
    quick = tool_of(require_consent, "support_quick_link")
    kind = quick["inputSchema"]["properties"]["kind"]
    assert kind["enum"] == ["manual", "ai"]
    text = f'{quick["description"].rstrip(". ")}. {kind["description"]}'
    assert QUICK_MANUAL_IS_DEFAULT.search(text), text
    # why: the viewer link goes to a person
    assert re.search(r"\blink\b[^.;]{0,150}\b(operator|human|person)\b|\b(operator|human|person)\b[^.;]{0,150}\blink\b", text, re.I), text


# ------------------------------------------------------------------ close hint: only the viewer's manual place is left

NOT_JOINED = "not_a_participant: you are not connected to this session (open it with support_session_open to join)"
NO_AI_PLACE = ("not_a_participant: you are not connected to this session with a place of kind=ai "
               "(open it with support_session_open to join)")


async def viewer_place_only(env):
    """An ai place, a human on its viewer link (their own manual place), then the AI leaves."""
    d, pc_id = await new_daemon(env)
    await d.connect()
    data = await opened(env, pc_id)
    v = await attach(env, ticket_of(data))
    await v.wait(lambda: v.of("attached"))
    assert v.of("attached")[0]["kind"] == "manual"
    sid = data["session_id"]
    r = await env.tool("support_session_close", {"session_id": sid})
    assert not r["isError"], r["text"]
    assert r["data"]["ended"] is False and [p.kind for p in sess(env, sid).live_participants()] == ["manual"]
    return d, v, sid


@pytest.mark.parametrize("tool", ["support_session_close", "support_session_link"])
def test_without_kind_the_error_names_the_close_of_the_viewer_place(env, tool):
    async def go():
        d, v, sid = await viewer_place_only(env)
        r = await env.tool(tool, {"session_id": sid})
        assert r["isError"] and "not_a_participant" in r["text"], r["text"]
        assert "support_session_close" in r["text"] and "kind=manual" in r["text"], r["text"]
        assert "support_session_open" not in r["text"], r["text"]
        s = sess(env, sid)  # the human's place is untouched
        assert s.state == "active" and [p.kind for p in s.live_participants()] == ["manual"]
        r = await env.tool("support_session_close", {"session_id": sid, "kind": "manual"})  # the named call works
        assert not r["isError"], r["text"]
        assert r["data"]["ended"] is True
        await v.ws.close()
        await d.close()
    run(go())


def test_the_other_not_a_participant_texts_are_unchanged(env):
    async def go():
        d, v, sid = await viewer_place_only(env)
        for tool in ("support_session_close", "support_session_link"):
            r = await env.tool(tool, {"session_id": sid}, user=OP_BOB)  # no place at all
            assert r["isError"] and NOT_JOINED in r["text"], (tool, r["text"])
            r = await env.tool(tool, {"session_id": sid, "kind": "ai"})  # a kind the caller named and does not hold
            assert r["isError"] and NO_AI_PLACE in r["text"], (tool, r["text"])
        await v.ws.close()
        await d.close()
    run(go())
