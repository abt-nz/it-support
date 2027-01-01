# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""WP-A written from the plan only: one operator holds a manual place and an AI place in one session."""
from __future__ import annotations

import asyncio
import re

import pytest

from conftest import IDLE_CLOCK, OP_ALICE, OP_BOB, new_daemon, run
from test_multi_operator import ALICE, OP_CAROL, more_members, open_as, sess, two, until  # noqa: F401  (more_members: autouse fixture)
from test_viewer import attach, ticket_of


def live_kinds(env, sid, name=None):
    return sorted(p.kind for p in sess(env, sid).live_participants() if name is None or p.name == name)


async def alice_both(env, *, ai_first=False, **dkw):
    d, pc_id = await new_daemon(env, **dkw)
    await d.connect()
    k1, k2 = ("ai", "manual") if ai_first else ("manual", "ai")
    a = await open_as(env, OP_ALICE, pc_id, kind=k1)
    assert not a["isError"], a["text"]
    b = await open_as(env, OP_ALICE, pc_id, kind=k2, mode="ask")
    return d, pc_id, a, b


def test_manual_then_ai_joins_with_two_places_and_exec_works(env):
    async def go():
        d, pc_id, a, b = await alice_both(env)
        assert not b["isError"], b["text"]
        sid = a["data"]["session_id"]
        assert b["data"]["joined"] is True and b["data"]["session_id"] == sid
        assert b["data"]["participant_kind"] == "ai"
        assert len(b["data"]["participants"]) == 2 and [p["name"] for p in b["data"]["participants"]] == [ALICE, ALICE]
        assert sorted(p["kind"] for p in b["data"]["participants"]) == ["ai", "manual"]
        assert len(d.joins) == 1 and d.joins[0]["mode"] == "ask" and d.joins[0]["kind"] == "ai"  # prompted again
        assert re.search(r"PARTICIPANT_JOIN \| pid=\S+ mode=ask kind=ai", env.journal())
        # the manual viewer attaches and stays attached while MCP acts
        va = await attach(env, ticket_of(a["data"]))
        await va.wait(lambda: va.of("attached"))
        r = await env.tool("support_exec", {"session_id": sid, "command": "whoami"})
        assert not r["isError"], r["text"]
        assert d.last_exec["command"] == "whoami"
        assert len(sess(env, sid).viewers) == 1 and sess(env, sid).state == "active"
        await va.ws.close()
        await d.close()
    run(go())


def test_ai_first_then_manual_joins_and_mcp_still_acts_as_ai(env):
    async def go():
        d, pc_id, a, b = await alice_both(env, ai_first=True)
        assert not b["isError"], b["text"]
        sid = a["data"]["session_id"]
        assert b["data"]["joined"] is True and live_kinds(env, sid) == ["ai", "manual"]
        r = await env.tool("support_exec", {"session_id": sid, "command": "hostname"})
        assert not r["isError"], r["text"]
        await d.close()
    run(go())


def test_quick_pc_issuer_second_place_needs_no_prompt(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id, kind="manual", mode="no_prompt")
        b = await open_as(env, OP_ALICE, pc_id, kind="ai", mode="no_prompt")
        assert not b["isError"], b["text"]
        assert b["data"]["consent"] == "not_required" and d.joins[0]["mode"] == "no_prompt"
        await d.close()
    run(go())


def test_reopening_same_kind_is_a_fresh_link_not_a_third_place(env):
    async def go():
        d, pc_id, a, b = await alice_both(env)
        sid = a["data"]["session_id"]
        for kind in ("manual", "ai"):
            r = await open_as(env, OP_ALICE, pc_id, kind=kind)
            assert not r["isError"], r["text"]
            assert r["data"]["joined"] is False and r["data"]["session_id"] == sid
        assert len(d.joins) == 1 and len(sess(env, sid).live_participants()) == 2
        await d.close()
    run(go())


def test_fourth_place_is_busy_with_bob_present(env):
    async def go():
        d, pc_id, a, b = await alice_both(env)
        sid = a["data"]["session_id"]
        bob = await open_as(env, OP_BOB, pc_id, kind="manual")
        assert not bob["isError"], bob["text"]
        assert bob["data"]["slots_free"] == 0
        # Bob's second place would be the 4th
        r = await open_as(env, OP_BOB, pc_id, kind="ai")
        assert r["isError"] and "busy" in r["text"]
        c = await open_as(env, OP_CAROL, pc_id)
        assert c["isError"] and "busy" in c["text"]
        assert len(sess(env, sid).live_participants()) == 3
        await d.close()
    run(go())


def test_alice_two_plus_bob_one_when_bob_came_first_alice_second_place_fits_only_once(env):
    async def go():
        d, pc_id, a, b = await two(env)  # Alice manual, Bob manual
        sid = a["session_id"]
        r = await open_as(env, OP_ALICE, pc_id, kind="ai")
        assert not r["isError"], r["text"]
        assert len(sess(env, sid).live_participants()) == 3 and r["data"]["slots_free"] == 0
        x = await open_as(env, OP_BOB, pc_id, kind="ai")
        assert x["isError"] and "busy" in x["text"]
        await d.close()
    run(go())


def test_concurrent_opens_of_both_kinds_reserve_places_and_never_exceed_the_cap(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        res = await asyncio.gather(*(open_as(env, u, pc_id, kind=k) for u in (OP_ALICE, OP_BOB, OP_CAROL) for k in ("manual", "ai")))
        assert len([m for m in d.received if m["t"] == "session_start"]) == 1
        ids = {r["data"]["session_id"] for r in res if not r["isError"]}
        assert len(ids) == 1
        sid = ids.pop()
        live = sess(env, sid).live_participants()
        assert len(live) <= 3
        # never two places of one kind for one operator
        assert len({(p.name, p.kind) for p in live}) == len(live)
        assert all("busy" in r["text"] for r in res if r["isError"])
        await d.close()
    run(go())


def test_concurrent_opens_of_both_kinds_by_one_operator_make_one_place_per_kind(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        res = await asyncio.gather(open_as(env, OP_ALICE, pc_id, kind="manual"), open_as(env, OP_ALICE, pc_id, kind="ai"),
                                   open_as(env, OP_ALICE, pc_id, kind="ai"))
        assert len([m for m in d.received if m["t"] == "session_start"]) == 1
        ok = [r for r in res if not r["isError"]]
        assert ok
        sid = ok[0]["data"]["session_id"]
        assert live_kinds(env, sid) in (["manual"], ["ai"], ["ai", "manual"])
        assert len(live_kinds(env, sid)) == len(set(live_kinds(env, sid)))
        await d.close()
    run(go())


def test_link_and_close_without_kind_are_ambiguous_when_both_held(env):
    async def go():
        d, pc_id, a, b = await alice_both(env)
        sid = a["data"]["session_id"]
        for tool in ("support_session_link", "support_session_close"):
            r = await env.tool(tool, {"session_id": sid})
            assert r["isError"] and "ambiguous_place" in r["text"], (tool, r["text"])
            assert "pass kind" in r["text"]
        assert d.leaves == [] and live_kinds(env, sid) == ["ai", "manual"] and sess(env, sid).state == "active"
        # with kind it works, and the two links differ
        lm = await env.tool("support_session_link", {"session_id": sid, "kind": "manual"})
        la = await env.tool("support_session_link", {"session_id": sid, "kind": "ai"})
        assert not lm["isError"], lm["text"]
        assert not la["isError"], la["text"]
        assert lm["data"]["viewer_url"] != la["data"]["viewer_url"]
        await d.close()
    run(go())


def test_link_and_close_without_kind_work_when_only_one_place_is_held(env):
    async def go():
        d, pc_id, a, b = await two(env)
        sid = a["session_id"]
        r = await env.tool("support_session_link", {"session_id": sid})
        assert not r["isError"], r["text"]
        c = await env.tool("support_session_close", {"session_id": sid}, user=OP_BOB)
        assert not c["isError"] and c["data"]["ended"] is False
        await d.close()
    run(go())


def test_status_reports_you_per_kind(env):
    async def go():
        d, pc_id, a, b = await alice_both(env)
        sid = a["data"]["session_id"]
        pids = {p.kind: p.pid for p in sess(env, sid).live_participants() if p.name == ALICE}
        st = await env.tool("support_session_status", {"session_id": sid})
        assert not st["isError"], st["text"]
        assert st["data"]["you"] == {"manual": pids["manual"], "ai": pids["ai"]}
        await d.close()
    run(go())


def test_status_you_has_only_the_held_kind(env):
    async def go():
        d, pc_id, a, b = await two(env)
        st = await env.tool("support_session_status", {"session_id": a["session_id"]}, user=OP_BOB)
        assert list(st["data"]["you"].keys()) == ["manual"]
        await d.close()
    run(go())


def test_close_ai_keeps_manual_place_and_session(env):
    async def go():
        d, pc_id, a, b = await alice_both(env)
        sid = a["data"]["session_id"]
        c = await env.tool("support_session_close", {"session_id": sid, "kind": "ai"})
        assert not c["isError"], c["text"]
        assert c["data"]["ended"] is False and sess(env, sid).state == "active"
        assert live_kinds(env, sid) == ["manual"]
        assert len(d.leaves) == 1 and not d.stopped_by_relay
        # now only the manual place is left: AI tools refuse with the manual_session message
        x = await env.tool("support_exec", {"session_id": sid, "command": "x"})
        assert x["isError"] and "manual_session" in x["text"]
        # and a no-kind close is unambiguous and ends the session
        e = await env.tool("support_session_close", {"session_id": sid})
        assert not e["isError"] and e["data"]["ended"] is True and sess(env, sid).state == "ended"
        await d.close()
    run(go())


def test_close_manual_keeps_ai_place_acting(env):
    async def go():
        d, pc_id, a, b = await alice_both(env)
        sid = a["data"]["session_id"]
        c = await env.tool("support_session_close", {"session_id": sid, "kind": "manual"})
        assert not c["isError"] and c["data"]["ended"] is False
        assert live_kinds(env, sid) == ["ai"]
        r = await env.tool("support_exec", {"session_id": sid, "command": "whoami"})
        assert not r["isError"], r["text"]
        # no kind needed now
        e = await env.tool("support_session_close", {"session_id": sid})
        assert e["data"]["ended"] is True
        await d.close()
    run(go())


def test_closing_both_places_one_after_the_other_ends_the_session(env):
    async def go():
        d, pc_id, a, b = await alice_both(env)
        sid = a["data"]["session_id"]
        c1 = await env.tool("support_session_close", {"session_id": sid, "kind": "manual"})
        assert c1["data"]["ended"] is False
        c2 = await env.tool("support_session_close", {"session_id": sid, "kind": "ai"})
        assert not c2["isError"] and c2["data"]["ended"] is True
        assert sess(env, sid).state == "ended"
        await d.close()
    run(go())


def test_close_kind_not_held_is_an_error_and_changes_nothing(env):
    async def go():
        d, pc_id, a, b = await two(env)
        sid = a["session_id"]
        r = await env.tool("support_session_close", {"session_id": sid, "kind": "ai"}, user=OP_BOB)
        assert r["isError"]
        assert live_kinds(env, sid) == ["manual", "manual"]
        await d.close()
    run(go())


def test_invalid_kind_argument_is_refused(env):
    async def go():
        d, pc_id, a, b = await alice_both(env)
        r = await env.tool("support_session_close", {"session_id": a["data"]["session_id"], "kind": "robot"})
        assert r["isError"] and live_kinds(env, a["data"]["session_id"]) == ["ai", "manual"]
        await d.close()
    run(go())


def test_old_daemon_without_multi_operator_second_kind_is_busy(env):
    async def go():
        d, pc_id = await new_daemon(env, features=["exec", "screen", "input", "files", "clipboard"])
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id, kind="manual")
        assert not a["isError"]
        r = await open_as(env, OP_ALICE, pc_id, kind="ai")
        assert r["isError"] and "busy" in r["text"]
        assert d.joins == [] and live_kinds(env, a["data"]["session_id"]) == ["manual"]
        await d.close()
    run(go())


def test_denied_second_place_leaves_the_first_one_alone(env):
    async def go():
        d, pc_id = await new_daemon(env, join_consent="denied")
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id, kind="manual")
        sid = a["data"]["session_id"]
        r = await open_as(env, OP_ALICE, pc_id, kind="ai")
        assert r["isError"]
        assert sess(env, sid).state == "active" and live_kinds(env, sid) == ["manual"]
        st = await env.tool("support_session_status", {"session_id": sid})
        assert not st["isError"] and list(st["data"]["you"].keys()) == ["manual"]
        await d.close()
    run(go())


def test_ai_place_waiting_for_consent_is_not_acted_as_and_a_repeat_open_is_pending(env):
    async def go():
        d, pc_id = await new_daemon(env, join_consent="timeout")
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id, kind="manual")
        sid = a["data"]["session_id"]
        pending = asyncio.create_task(open_as(env, OP_ALICE, pc_id, kind="ai"))
        await until(lambda: d.joins)
        # the waiting AI place must not be used: the caller still acts as the manual one
        x = await env.tool("support_exec", {"session_id": sid, "command": "x"})
        assert x["isError"] and "manual_session" in x["text"], x["text"]
        assert not any(m["t"] == "exec" for m in d.received)
        # a repeat open of the waiting kind is not a second reservation
        again = await open_as(env, OP_ALICE, pc_id, kind="ai")
        assert not again["isError"] and again["data"]["state"] == "pending" and again["data"]["session_id"] == sid, again["text"]
        assert len(d.joins) == 1
        # closing the pending AI place by kind cancels only it
        c = await env.tool("support_session_close", {"session_id": sid, "kind": "ai"})
        assert not c["isError"] and c["data"]["ended"] is False
        assert (await pending)["isError"]
        assert live_kinds(env, sid) == ["manual"]
        await d.close()
    run(go())


def test_ended_session_answers_for_any_place_the_operator_had(env):
    async def go():
        d, pc_id, a, b = await alice_both(env)
        sid = a["data"]["session_id"]
        await env.tool("support_session_close", {"session_id": sid, "kind": "manual"})
        await env.tool("support_session_close", {"session_id": sid, "kind": "ai"})
        assert sess(env, sid).state == "ended"
        st = await env.tool("support_session_status", {"session_id": sid})
        assert not st["isError"], st["text"]
        assert st["data"]["state"] == "ended"
        await d.close()
    run(go())


def test_each_place_has_its_own_ticket_and_resume_identity(env):
    async def go():
        d, pc_id, a, b = await alice_both(env)
        sid = a["data"]["session_id"]
        places = {p.kind: p for p in sess(env, sid).live_participants() if p.name == ALICE}
        assert places["manual"].pid != places["ai"].pid
        v = await attach(env, ticket_of(a["data"]))
        await v.wait(lambda: v.of("attached"))
        att = v.of("attached")[0]
        assert att["participant_id"] == places["manual"].pid and att["kind"] == "manual"
        assert sorted(p["kind"] for p in att["participants"]) == ["ai", "manual"]
        await v.ws.close()
        await d.close()
    run(go())


def test_idle_clock_is_per_place(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, pc_id, a, b = await alice_both(env)
        sid = a["data"]["session_id"]
        places = {p.kind: p for p in sess(env, sid).live_participants()}
        manual, ai = places["manual"], places["ai"]
        for _ in range(3):  # one 400 s step is under idle_s, two with no call between them are over it
            await env.rewind_activity(400, manual, ai)
            await asyncio.sleep(0.4)  # a few watchdog ticks
            assert sess(env, sid).state == "active" and ai.live
            assert not (await env.tool("support_clipboard_get", {"session_id": sid}))["isError"]  # acts as the AI place
        await d.wait_for(lambda: d.leaves, 30)
        assert sess(env, sid).state == "active"
        assert live_kinds(env, sid) == ["ai"]  # the idle manual place left, the busy AI place stayed
        assert d.leaves[0]["reason"] == "idle"
        await env.rewind_activity(700, ai)  # the control: the AI place idles out too, and it was the last
        await until(lambda: sess(env, sid).ended.is_set(), 30)
        assert sess(env, sid).end_reason == "idle"
        await d.close()
    run(go())


def test_no_kind_mismatch_anywhere(env):
    async def go():
        d, pc_id, a, b = await alice_both(env)
        assert "kind_mismatch" not in (b["text"] or "")
        await d.close()
    run(go())
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[2]
    hits = []
    for pat in ("server/src/**/*.py", "server/src/**/*.js", "daemon/**/*.go"):
        for f in root.glob(pat):
            if "kind_mismatch" in f.read_text(errors="ignore"):
                hits.append(str(f.relative_to(root)))
    assert hits == []
    proto = (root / "PROTOCOL.md").read_text()
    assert "ambiguous_place" in proto
    assert not re.search(r"kind_mismatch(?!`)", proto.replace("There is no `kind_mismatch`", ""))


def test_instructions_mention_both_places():
    from it_support import app
    txt = app.INSTRUCTIONS
    low = txt.lower()
    assert re.search(r"manual\b.{0,30}\bai\b.{0,10}place|manual place.{0,60}ai place", low) and "kind" in low
