# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Pool life cycle on the live relay: what suspending, resuming and closing a pool, assigning an orphan and ending a principal do beyond
the rows (state.py keeps those): live sessions end, MCP push sessions drop, reusable viewer links die, the journal and the webhook are told.

Called by the admin API (auth/admin.py: /admin/pools*, /admin/orphans, /admin/pcs/{id}/assign, /admin/migrate-legacy,
/admin/principals/end); the gateway call path (``Store.pool_for_call``) only creates pools and refuses suspended / closed ones."""
from __future__ import annotations

import logging
import os
import time
from typing import Any

from .journal import JournalError
from .msi import msi_pool
from .notify import EVENT_PC_ORPHANED, EVENT_POOL_CLOSED, Event
from .state import POOL_ACTIVE, POOL_CLOSED, POOL_SUSPENDED, PoolError

_LOG = logging.getLogger("support.pools")
LEAVE_REASON = "access_revoked"


def _participant_matches(p: Any, user_id: str, agent_id: str | None) -> bool:
    """The principal (user, agent) of a participant equals the one that was revoked. A bearer participant (agent "") is never one: only a
    gateway principal is ended by `principals/end` (``agent_id`` None: that user in every pool)."""
    op = p.operator
    if op.user_id != user_id or not op.agent_id:
        return False
    return agent_id is None or op.agent_id == agent_id


class PoolManager:
    def __init__(self, relay: Any) -> None:
        self.relay = relay

    @property
    def store(self) -> Any:
        return self.relay.store

    # -- helpers
    def _journal(self, pc: dict[str, Any], event: str, detail: str, who: str = "admin") -> None:
        try:
            self.relay.journal.append(pc["name"], pc["pc_id"], "-", who, event, detail)
        except JournalError:
            pass  # the admin act is audited anyway; a PC's journal that is not writable is reported when a session opens

    def _requests_moved(self, pool_ids: list[str]) -> None:
        """PCs (and so their requests) joined these pools: their request lists changed, the long polls of the pool wake."""
        self.store.request_cursor_bump(pool_ids)
        try:
            self.relay.requests._changed()
        except RuntimeError:  # no running loop (a synchronous caller): the cursor moved, the next poll sees it
            pass

    def _flush_moved(self, pool_id: str) -> int:
        """PCs joined this pool: when it is in bot mode its parked user messages are queued for the operator bot (`RequestStore.flush_hold`).
        The bot worker is woken in any case: the messages of a moved PC may now be for another list, or for the agents. Returns how many were
        queued. A store failure does not fail the move, which is committed: the next relay start queues them (`BotLink.recover`)."""
        requests, queued = self.relay.requests, 0
        try:
            queued = len(requests.store.flush_hold(time.time(), self.relay.notifier.enabled, pool_id))
        except Exception:  # noqa: BLE001
            _LOG.exception("parked support messages of pool %s not queued", pool_id)
        requests.bot.kick()  # no await since the move
        return queued

    def _pool_sessions(self, pool_id: str) -> list[Any]:
        r = self.relay
        out = []
        for pc in self.store.pool_pcs(pool_id, include_revoked=True):
            out.extend(r.sessions.live_for_pc(pc["pc_id"]))
        return out

    async def _end_live(self, pool: dict[str, Any], reason: str) -> dict[str, int]:
        """Everything live in the pool ends: sessions (their jobs, viewer tickets, resume tokens and downloads go with them), the reusable
        viewer links of its PCs, and the MCP push sessions of its principals. Quick links were voided with the state change.

        Revocation is applied before anything is awaited: the links leave the table and are flagged (a browser that already holds one cannot
        reopen it), the push sessions drop, and every session's synchronous end runs; only the slow steps (daemon stop, recorder finalisation)
        are awaited afterwards. Runs on a repeated suspend too (it finds nothing left, or whatever slipped in meanwhile)."""
        r = self.relay
        sessions = self._pool_sessions(pool["pool_id"])
        pc_ids = {s.pc_id for s in sessions} | {pc["pc_id"] for pc in self.store.pool_pcs(pool["pool_id"], include_revoked=True)}
        tickets = sum(1 for sid, _pid, _exp in list(r.sessions.tickets.values()) if any(sid == s.id for s in sessions))
        links = r.sessions.revoke_links_where(lambda link: link.pc_id in pc_ids, reason)
        pushed = r.mcp_push.drop_where(lambda s: s.agent_id == pool["agent_id"])
        await r.sessions.end_many(sessions, "relay", reason)
        return {"sessions": len(sessions), "viewer_tickets": tickets, "viewer_links": links, "mcp_sessions": pushed}

    # -- life cycle
    async def suspend(self, agent_id: str, reason: str) -> dict[str, Any]:
        pool, changed = self.store.pool_set_state(agent_id, POOL_SUSPENDED, reason)
        ended = await self._end_live(pool, "pool_suspended")  # also when nothing changed: a repeat finishes what a cut-off first call left
        self.relay.audit("pool_suspended", agent_id=agent_id, reason=reason, changed=changed, **ended)
        return {"agent_id": agent_id, "state": pool["state"], "changed": changed, **ended}

    async def resume(self, agent_id: str) -> dict[str, Any]:
        pool, changed = self.store.pool_set_state(agent_id, POOL_ACTIVE, None)
        self.relay.audit("pool_resumed", agent_id=agent_id, changed=changed)
        return {"agent_id": agent_id, "state": pool["state"], "changed": changed}

    async def close(self, agent_id: str, reason: str) -> dict[str, Any]:
        """Tombstone the agent id: key revoked, tickets void, responsibles dropped (one transaction), live things end, every PC becomes an
        orphan (its journal, recordings and request history stay with it). The webhook hears `pool_closed` and one `pc_orphaned` per PC.
        Events still queued for the operator bot are NOT changed here: its worker is woken and, the pool having no responsibles, announces the waiting
        user messages to the agents with ``agent_id: null`` (stamped at send time) and drops the waiting reply echoes."""
        pool, _changed = self.store.pool_set_state(agent_id, POOL_CLOSED, reason)
        # the responsibles are gone with the state change: the events that wait for a retry go to the agents now, not at the worker's next tick,
        # and do not wait for the sessions to end
        self.relay.requests.bot.kick()
        ended = await self._end_live(pool, "pool_closed")
        orphaned = self._finish_close(pool["pool_id"], agent_id)
        for f in list(self.relay.msi.dir.glob("*.msi")):  # the cached installers carry the revoked key
            if msi_pool(f.name) == pool["pool_id"]:
                try:
                    os.unlink(f)
                except OSError:
                    pass
        self.relay.audit("pool_closed", agent_id=agent_id, reason=reason, pcs_orphaned=len(orphaned), **ended)
        return {"agent_id": agent_id, "state": POOL_CLOSED, "pcs_orphaned": len(orphaned), **ended}

    def _finish_close(self, pool_id: str, agent_id: str) -> list[dict[str, Any]]:
        orphaned = self.store.pool_orphan_pcs(pool_id)
        for pc in orphaned:
            self._journal(pc, "PC_ORPHANED", f"former_agent_id={agent_id}")
        self._announce(agent_id, orphaned)
        return orphaned

    def _announce(self, agent_id: str, orphaned: list[dict[str, Any]]) -> None:
        """`pool_closed` and `pc_orphaned` events (https://abt.nz/it-support/en/docs/notifications/), sent by background tasks: the admin answer never waits for the receiver."""
        r = self.relay
        if not r.notifier.enabled:
            return
        events = [Event(EVENT_POOL_CLOSED, "-", "-", f"Support pool of agent {agent_id} was closed: {len(orphaned)} PC(s) are orphans now"[:2000],
                        {"pcs_orphaned": len(orphaned)}, agent_id=agent_id)]
        events += [Event(EVENT_PC_ORPHANED, "-", "-", f"PC {pc['name']} lost its pool (agent {agent_id} was closed)"[:2000],
                         {"pc_id": pc["pc_id"], "pc": pc["name"], "former_agent_id": agent_id}, pc_id=pc["pc_id"]) for pc in orphaned]

        async def send() -> None:
            for ev in events:
                await r.notifier.notify(ev)

        try:
            r.sessions.spawn(send())
        except RuntimeError:  # no running loop (a synchronous caller): nothing to send with
            _LOG.warning("pool events not sent: no running loop")

    def recover(self) -> None:
        """Relay start: a close that was cut between the state change and the orphaning is finished (the pool is closed, its PCs still point at it)."""
        for pool in self.store.pools():
            if pool["state"] != POOL_CLOSED:
                continue
            moved = self.store.pool_orphan_pcs(pool["pool_id"])
            if moved:
                for pc in moved:
                    self._journal(pc, "PC_ORPHANED", f"former_agent_id={pool['agent_id']}")
                self.relay.audit("pool_close_finished", agent_id=pool["agent_id"], pcs_orphaned=len(moved))
                self._announce(pool["agent_id"], moved)

    # -- orphans
    def assign(self, pc_id: str, agent_id: str) -> dict[str, Any]:
        out = self.store.pool_assign(pc_id, agent_id)
        pc = out["pc"]
        backlog = self._flush_moved(out["pool"]["pool_id"])  # before the cursor bump: a woken long poll sees the final state
        self._requests_moved([out["pool"]["pool_id"]])
        self._journal(pc, "PC_ASSIGNED", f"agent_id={agent_id} former_agent_id={out['former_agent_id'] or '-'}")
        self.relay.audit("pc_assigned", pc_id=pc_id, agent_id=agent_id, former_agent_id=out["former_agent_id"], backlog=backlog)
        return {"pc_id": pc_id, "agent_id": agent_id, "revoked": pc["state"] == "revoked"}

    def migrate_legacy(self, agent_id: str, dry_run: bool) -> tuple[dict[str, Any], bool]:
        """`Store.migrate_legacy` plus the parked messages (`_flush_moved`), the PC journals and the audit line. Returns (result, repeat)."""
        result, did = self.store.migrate_legacy(agent_id, dry_run)
        if did:
            pool_id = self.store.pool_by_agent(agent_id)["pool_id"]
            backlog = self._flush_moved(pool_id)
            self._requests_moved([pool_id])
            for pc in self.store.pool_pcs(pool_id, include_revoked=True):
                self._journal(pc, "PC_ASSIGNED", f"agent_id={agent_id} via=migrate_legacy")
            self.relay.audit("legacy_migrated", agent_id=agent_id, pcs=result["pcs"], responsibles=result["responsibles"], backlog=backlog)
        else:
            self.relay.audit("legacy_migrate_checked", agent_id=agent_id, dry_run=dry_run, repeat=bool(result.get("migrated")))
        return result, (not did) and bool(result.get("migrated"))

    # -- principals
    async def end_principal(self, user_id: str, agent_id: str | None) -> dict[str, int]:
        """Access of the gateway principal (user, agent) ended: ``agent_id`` None = that user in every pool. Its participants leave (journal
        PARTICIPANT_LEAVE reason=access_revoked; the last one of a session ends it), their viewer tickets, resume tokens and reusable links die, its
        unspent quick links are void and its MCP push sessions drop. A bearer operator is never touched. Returns the counts."""
        r = self.relay
        self.store.principal_end_mark(user_id, agent_id)  # the state first: every later check (a link's reopen, a quick PC's auto-open) reads it
        links = r.sessions.revoke_links_where(lambda link: _participant_like(link.operator, user_id, agent_id), "operator_revoked")  # before the first await
        pool = self.store.pool_by_agent(agent_id) if agent_id is not None else None
        quick = 0
        if agent_id is None:
            quick = self.store.quick_void(issuer_id=user_id, any_pool=True)
        elif pool is not None:
            quick = self.store.quick_void(issuer_id=user_id, pool_id=pool["pool_id"])
        pushed = r.mcp_push.drop_where(lambda m: m.user_id == user_id and bool(m.agent_id) and (agent_id is None or m.agent_id == agent_id))
        tickets = resumes = participants = 0
        for s in list(r.sessions._all_live()):
            for p in [p for p in s.live_participants() if _participant_matches(p, user_id, agent_id)]:
                tickets += sum(1 for sid, pid, _exp in list(r.sessions.tickets.values()) if sid == s.id and pid == p.pid)
                resumes += 1 if r.sessions.resume.get(p.resume_token) else 0
                participants += 1
                await r.sessions.leave(s, p, "relay", LEAVE_REASON)
                if s.state == "ended":
                    break
        out = {"participants": participants, "viewer_tickets": tickets, "resume_tokens": resumes, "viewer_links": links, "quick_links": quick,
               "mcp_sessions": pushed}
        r.audit("principal_ended", user=user_id, agent_id=agent_id, **out)
        return out


def _participant_like(op: Any, user_id: str, agent_id: str | None) -> bool:
    return op.user_id == user_id and bool(op.agent_id) and (agent_id is None or op.agent_id == agent_id)
