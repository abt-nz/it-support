# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Revocation is a state that later checks read, not only a sweep: a pool suspension and `principals/end` cannot be outlived through a reusable
viewer link held by a browser, a quick PC that came up afterwards, or a call verified before the suspension."""
from __future__ import annotations

import asyncio
import hashlib

import pytest

from conftest import PROJECT_NUM, read_journal, run
from fake_daemon import FakeDaemon, new_key, pub_b64
from it_support.auth import Operator
from it_support.sessions import SessionError
from test_gateway_pools import USER1, USER2, gok, pools_env
from test_jobs import until
from test_pools_admin import aadm, pool_daemon

IP = "203.0.113.7"


async def open_link(env, agent, pa, user=USER1):
    """A session of (user, agent) on PC ``pa`` and the reusable viewer link a browser claimed for it: (session, participant, link)."""
    s = await gok(env, agent, "support_session_open", {"pc": pa, "purpose": "fix the printer", "kind": "ai", "mode": "no_prompt"}, user=user)
    mgr = env.relay.sessions
    sess = mgr.get(s["session_id"])
    p = sess.participant_for(Operator(user, "n", None, agent))
    assert p is not None
    claimed = mgr.claim_ticket(mgr.mint_ticket(sess, p), IP)
    assert claimed is not None and claimed[2] is not None, "viewer links need link_reuse_window_s > 0"
    return sess, p, claimed[2]


def test_a_link_held_across_a_suspend_cannot_reopen(env_factory):
    env = pools_env(env_factory, link_reuse_window_s=600.0)
    mgr = env.relay.sessions

    async def go():
        da, pa = await pool_daemon(env, "a")
        sess, p, link = await open_link(env, "a", pa)
        r = await aadm(env, "POST", "/admin/pools/a/suspend", {"reason": "abuse"})
        assert r.status_code == 200 and r.json()["viewer_links"] == 1, r.text
        assert sess.state == "ended" and link.key not in mgr.links and link.revoked == "pool_suspended"
        # the object a browser already holds is dead: no reopen, no new place on the suspended pool's PC
        with pytest.raises(SessionError) as exc:
            mgr.start_reopen(link)
        assert exc.value.code == "pool_suspended"
        with pytest.raises(SessionError):
            await mgr.reopen_link(link)
        assert mgr.check_link(link, "secret", IP) == "link_secret_required"  # the secret is judged first, as always
        assert mgr.for_pc(pa) is None
        await da.close()
    run(go())


def test_the_suspended_pool_is_a_state_even_for_a_link_that_was_not_flagged(env_factory):
    """Whatever path left a link behind (a repeat of the sweep, a link made in the window), the checks read the pool state."""
    env = pools_env(env_factory, link_reuse_window_s=600.0)
    mgr = env.relay.sessions

    async def go():
        da, pa = await pool_daemon(env, "a")
        sess, p, link = await open_link(env, "a", pa)
        assert mgr.reopen_precheck(link) is None  # live pool: fine
        env.relay.store.pool_set_state("a", "suspended", "abuse")  # the state alone, no sweep
        err = mgr.reopen_precheck(link)
        assert err is not None and err.code == "operator_revoked" and link.key not in mgr.links
        mgr.links[link.key] = link
        assert mgr.check_link(link, "x", IP) == "link_secret_required"
        # a new place on a suspended pool's PC: refused for a gateway principal, whoever verified before the suspension
        pc = env.relay.store.pc(pa)
        await mgr.end(sess, "relay", "test")
        with pytest.raises(SessionError) as exc:
            await mgr.open_participant(Operator(USER1, "n", None, "a"), pc, "late call", "no_prompt", "ai")
        assert exc.value.code == "unknown_pc"
        assert mgr.for_pc(pa) is None
        # the bearer operator is global and not a pool principal: untouched by the pool's state
        assert env.relay.store.pc_open_allowed("", pa) is True and env.relay.store.pc_open_allowed("a", pa) is False
        env.relay.store.pool_set_state("a", "active")
        assert env.relay.store.pc_open_allowed("a", pa) is True and env.relay.store.pc_open_allowed("b", pa) is False
        await da.close()
    run(go())


def test_the_links_are_taken_before_the_slow_part_of_the_session_ends(env_factory):
    """The viewer is told `ended` synchronously and may re-attach while the daemon stop and the recording finalise run: the link must already
    be revoked by then (the old order popped it after the awaited ends)."""
    env = pools_env(env_factory, link_reuse_window_s=600.0)
    mgr = env.relay.sessions
    seen = {}

    async def go():
        da, pa = await pool_daemon(env, "a")
        sess, p, link = await open_link(env, "a", pa)
        real = mgr._end_slow

        async def slow(s, reason, notify_daemon, quick_pc):
            seen["revoked"], seen["in_table"] = link.revoked, link.key in mgr.links
            try:
                mgr.start_reopen(link)
            except SessionError as exc:
                seen["reopen"] = exc.code
            seen["state"] = s.state
            await asyncio.sleep(0.2)
            await real(s, reason, notify_daemon, quick_pc)

        mgr._end_slow = slow
        r = await aadm(env, "POST", "/admin/pools/a/suspend", {"reason": "abuse"})
        assert r.status_code == 200
        assert seen == {"revoked": "pool_suspended", "in_table": False, "reopen": "pool_suspended", "state": "ended"}
        await da.close()
    run(go())


def test_every_session_ends_synchronously_before_the_first_slow_step(env_factory):
    env = pools_env(env_factory)
    mgr = env.relay.sessions
    states = []

    async def go():
        da, pa = await pool_daemon(env, "a")
        db2, pa2 = await pool_daemon(env, "a")
        ss = [mgr.get((await gok(env, "a", "support_session_open", {"pc": pc, "purpose": "fix the printer", "kind": "ai", "mode": "no_prompt"}))["session_id"]) for pc in (pa, pa2)]
        real = mgr._end_slow

        async def slow(s, reason, notify_daemon, quick_pc):
            states.append([x.state for x in ss])  # when the first slow step starts, BOTH are already ended
            await real(s, reason, notify_daemon, quick_pc)

        mgr._end_slow = slow
        assert (await aadm(env, "POST", "/admin/pools/a/suspend", {"reason": "r"})).json()["sessions"] == 2
        assert states and all(st == ["ended", "ended"] for st in states)
        await da.close()
        await db2.close()
    run(go())


def test_a_repeated_suspend_runs_the_clean_up_again(env_factory):
    env = pools_env(env_factory, link_reuse_window_s=600.0)
    mgr = env.relay.sessions

    async def go():
        da, pa = await pool_daemon(env, "a")
        sess, p, link = await open_link(env, "a", pa)
        first = await aadm(env, "POST", "/admin/pools/a/suspend", {"reason": "abuse"})
        assert first.json()["changed"] is True
        # something slipped in after the first call (a link made while its ends were awaited): the repeat takes it
        link2 = type(link)(**{**link.__dict__, "key": "k" * 64, "revoked": "", "reopening": None})
        mgr.links[link2.key] = link2
        again = await aadm(env, "POST", "/admin/pools/a/suspend", {"reason": "abuse"})
        assert again.status_code == 200 and again.json()["changed"] is False and again.json()["viewer_links"] == 1
        assert link2.revoked == "pool_suspended" and link2.key not in mgr.links
        await da.close()
    run(go())


def test_a_link_held_across_principals_end_cannot_reopen(env_factory):
    env = pools_env(env_factory, link_reuse_window_s=600.0)
    mgr = env.relay.sessions

    async def go():
        da, pa = await pool_daemon(env, "a")
        sess, p, link = await open_link(env, "a", pa)
        other_sess, _p2, other = await open_link(env, "a", pa, user=USER2)  # another user of the pool: untouched
        r = await aadm(env, "POST", "/admin/principals/end", {"user_id": USER1, "agent_id": "a"})
        assert r.status_code == 200 and r.json()["viewer_links"] == 1, r.text
        assert link.revoked == "operator_revoked" and link.key not in mgr.links and other.revoked == "" and other.key in mgr.links
        with pytest.raises(SessionError) as exc:
            mgr.start_reopen(link)
        assert exc.value.code == "operator_revoked"
        with pytest.raises(SessionError):
            await mgr.reopen_link(link)
        # as a state: a link that outlived the sweep (flag cleared, put back) is still refused, and so is a participant place made before it
        link.revoked = ""
        mgr.links[link.key] = link
        assert mgr.reopen_precheck(link).code == "operator_revoked"
        assert env.relay.store.principal_ended_since(USER1, "a", link.issued_at) and not env.relay.store.principal_ended_since(USER1, "b", link.issued_at)
        assert not env.relay.store.principal_ended_since(USER2, "a", link.issued_at)
        assert mgr.participant_allowed(p) is False
        assert mgr.reopen_precheck(other) is None
        # access granted again later: a link or a place made AFTER the end counts
        await asyncio.sleep(1.01)  # a token's iat is whole seconds: the next session's must be of a later second than the end
        s2, p2, fresh = await open_link(env, "a", pa)
        assert mgr.participant_allowed(p2) is True and mgr.reopen_precheck(fresh) is None
        await da.close()
    run(go())


def test_principals_end_for_every_pool_marks_the_user_everywhere(env_factory):
    env = pools_env(env_factory)
    st = env.relay.store

    async def go():
        t0 = 1000.0
        st.principal_end_mark(USER1, None, at=t0 + 10)
        assert st.principal_ended_since(USER1, "a", t0) and st.principal_ended_since(USER1, "zzz", t0)
        assert not st.principal_ended_since(USER1, "a", t0 + 11) and not st.principal_ended_since(USER2, "a", t0)
        st.principal_end_mark(USER2, "a", at=t0 + 20)
        st.principal_end_mark(USER2, "a", at=t0 + 5)  # an older mark never lowers it
        assert st.principal_ended_since(USER2, "a", t0 + 20) and not st.principal_ended_since(USER2, "b", t0)
        st.principal_end_mark(USER1, "a", at=t0 + 10 + st.PRINCIPAL_END_KEEP_S + 1)  # old marks are pruned
        assert not st.principal_ended_since(USER1, "zzz", t0)
    run(go())


async def issue_enroll(env, agent):
    """A quick link of (USER1, agent), enrolled but with no tunnel yet: (store row id of the PC, its key)."""
    from test_quick import enroll_quick, ticket_of
    link = await gok(env, agent, "support_quick_link", {"purpose": "fix the printer", "kind": "ai"})
    sk = new_key()
    r = await enroll_quick(env, ticket_of(link["download_url"]), pubkey=pub_b64(sk))
    assert r.status_code == 200, r.text
    return r.json()["pc_id"], sk


def journal_of(env, pc_id) -> str:
    pc = env.relay.store.pc(pc_id)
    return "\n".join(read_journal(env.relay.journal, pc["name"], pc_id))


def test_a_quick_pc_that_comes_up_after_a_suspend_is_finished_as_issuer_revoked(env_factory):
    from test_quick import journal_has, publish
    env = pools_env(env_factory, idle_s=1200.0, link_reuse_window_s=600.0)
    publish(env)
    st = env.relay.store

    async def go():
        pc_id, sk = await issue_enroll(env, "a")
        assert (await aadm(env, "POST", "/admin/pools/a/suspend", {"reason": "abuse"})).status_code == 200
        d = FakeDaemon(f"{env.ws_base}/tunnel", pc_id, sk, PROJECT_NUM, hostname="WIN-CLIENT")
        try:
            await d.connect()
        except Exception:  # noqa: BLE001 — a tunnel refused outright is just as good: no session either way
            pass
        await until(lambda: st.pc(pc_id)["state"] == "revoked")
        assert env.relay.sessions.for_pc(pc_id) is None
        await journal_has(env, pc_id, "reason=issuer_revoked")
        await d.close()
    run(go())


def test_a_quick_pc_that_comes_up_after_principals_end_is_finished_as_issuer_revoked(env_factory):
    from test_quick import journal_has, publish
    env = pools_env(env_factory, idle_s=1200.0)
    publish(env)
    st = env.relay.store

    async def go():
        pc_id, sk = await issue_enroll(env, "a")
        r = await aadm(env, "POST", "/admin/principals/end", {"user_id": USER1, "agent_id": "a"})
        assert r.status_code == 200, r.text  # the ticket was spent at enroll: nothing left to void, only the mark remembers
        assert r.json()["quick_links"] == 0
        d = FakeDaemon(f"{env.ws_base}/tunnel", pc_id, sk, PROJECT_NUM, hostname="WIN-CLIENT")
        await d.connect()
        await until(lambda: st.pc(pc_id)["state"] == "revoked")
        assert env.relay.sessions.for_pc(pc_id) is None
        await journal_has(env, pc_id, "reason=issuer_revoked")
        await d.close()
    run(go())


def test_a_quick_pc_of_another_user_survives_principals_end_of_the_first(env_factory):
    from test_quick import publish
    env = pools_env(env_factory, idle_s=1200.0)
    publish(env)
    st = env.relay.store

    async def go():
        from test_quick import enroll_quick, ticket_of
        link = await gok(env, "a", "support_quick_link", {"purpose": "fix the printer", "kind": "ai"}, user=USER2)
        sk = new_key()
        pc_id = (await enroll_quick(env, ticket_of(link["download_url"]), pubkey=pub_b64(sk))).json()["pc_id"]
        assert (await aadm(env, "POST", "/admin/principals/end", {"user_id": USER1, "agent_id": "a"})).status_code == 200
        d = FakeDaemon(f"{env.ws_base}/tunnel", pc_id, sk, PROJECT_NUM, hostname="WIN-CLIENT")
        await d.connect()
        await until(lambda: env.relay.sessions.for_pc(pc_id) is not None and env.relay.sessions.for_pc(pc_id).state == "active")
        await d.close()
    run(go())
