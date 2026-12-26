# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The relay's limits across PCs: who keeps a place when `max_tunnels` connections are registered (PROTOCOL.md "Handshake and tunnel"), and the
notices about that, about the limit on new PCs (`enroll_new_per_day`) and about disks that run short of space (disk_space.py): an audit line, a
webhook event and the `notice` of support_list_pcs.

A notice is made at most once in 24 hours (the limit on new PCs: per key and key version; the disks: per disk). The times are held in memory and
copied to the database, so that they hold while it cannot be written and, when it can, over a restart. A delivery that failed does not use up
the day, the next occurrence after a pause sends again. Nothing a PC says about itself is in a text or a field."""
from __future__ import annotations

import time
from typing import Any, Callable

from .disk_space import MB, Disk, DiskWatch, steps
from .notify import EVENT_DISK_FULL, EVENT_DISK_LOW, EVENT_ENROLL_LIMIT, EVENT_TUNNELS_FULL, EVENT_TUNNELS_HIGH, Event
from .recorder import reserve_mb
from .state import NEW_PC_WINDOW_S, POOL_ACTIVE, is_quick

NOTICE_EVERY_S = 86400.0
NOTICE_FAILED_PAUSE_S = 600.0
NOTICE_TEXT_MAX = 2000
NOTICE_POOLS_NAMED = 5  # agent ids named in the list notice; the rest are counted
DISK_ROLE_NAMES = {"data": "database and transfers", "journal": "journal", "recordings": "recordings", "storage": "storage"}
DISK_POOL_TEXT = "The relay is short of disk space: new sessions may fail."  # all that a pool's caller is told, and only of a full disk


def _inactive(row: dict[str, Any]) -> bool:
    """A PC of a pool that is not active, or one left over from a closed pool: it gives up its place first."""
    return row["former_agent_id"] is not None or (row["pool_id"] is not None and row["pool_state"] != POOL_ACTIVE)


def _role_names(roles: tuple[str, ...]) -> str:
    return ", ".join(DISK_ROLE_NAMES[r] for r in roles)


def _disk_text(disk: Disk, full: bool, step: int, min_free_mb: int) -> str:
    """The owner's text about a disk below ``step`` (bytes): what the relay keeps there and what stops."""
    roles = disk.roles
    recordings, storage, reserve = "recordings" in roles, "storage" in roles, reserve_mb(min_free_mb)
    said = [f"A disk of the relay is {'almost out of' if full else 'running short of'} space: {disk.free // MB} MB free of {disk.total // MB} MB, "
            f"below {step // MB} MB. It holds: {_role_names(roles)}."]
    stops = (["stall pictures are not saved"] if storage else []) + (["recordings over 1 GiB end"] if recordings else [])
    if stops:
        when = "Now" if full else f"Below {reserve} MB free"
        said.append(f"{when} {' and '.join(stops)}.")
    if recordings:
        said.append("New recorded sessions are refused." if full else f"New recorded sessions are refused below {min_free_mb} MB free.")
    if "journal" in roles:
        said.append("If the disk fills up, the journal cannot be written: sessions and support messages then stop.")
    if recordings or storage:
        said.append(f"These steps follow min_free_mb (IT_SUPPORT_MIN_FREE_MB, now {min_free_mb}): lowering it lowers them.")
    return " ".join(said)


class Capacity:
    def __init__(self, relay: Any) -> None:
        self.relay = relay
        self._sending: set[str] = set()  # notice keys with a delivery under way
        self._not_before: dict[str, float] = {}  # notice key -> monotonic time before which a failed delivery is not tried again
        self._notices: dict[str, dict[str, Any]] = {}  # notice key -> {"v", "audit_at", "sent_at"}; the database is read only when it is not here
        self._store_failed: set[str] = set()  # notice keys whose database error is in the log already
        st = relay.settings
        self.disks = DiskWatch({"data": st.data_dir, "journal": st.journal_root, "recordings": st.recordings_root, "storage": st.storage_dir},
                               relay.log)

    # -- the order when full
    def choose(self, row: dict[str, Any]) -> Any:
        """The registered tunnel that gives up its place to the PC ``row``, or None: nobody does. Synchronous, changes nothing.

        A PC with a live session is never chosen. A dead connection, or one of a removed PC, goes at once. Else it is, of the installed PCs, one of
        an inactive pool before the others and then the one enrolled last, and only if that ranks behind the newcomer; a quick-support newcomer
        skips that comparison. The strict order lets the set of connected PCs settle: no two PCs push each other off in turns."""
        relay = self.relay
        tunnels = relay.registry.all()
        rows = relay.store.tunnel_rows([*(t.pc_id for t in tunnels), row["pc_id"]])
        candidates = []
        for t in tunnels:
            if t.pc_id == row["pc_id"] or relay.sessions.live_for_pc(t.pc_id):
                continue
            other = rows.get(t.pc_id)
            if t.closed or other is None or other["state"] == "revoked":
                return t
            if not is_quick(other):
                candidates.append(((_inactive(other), other["created_at"]), t.pc_id, t))
        if not candidates:
            return None
        rank, _, best = max(candidates, key=lambda c: c[:2])
        me = rows[row["pc_id"]]
        if is_quick(me) and not _inactive(me):
            return best
        return best if rank > (_inactive(me), me["created_at"]) else None

    # -- notices (synchronous: nothing waits for a delivery, and a failure here never reaches the enrolment or the login)
    def on_enroll(self, pool: dict[str, Any] | None) -> None:
        """After an enrolment, or a refusal by the limit: a notice when the key has no room for a new PC. ``pool``: the key's pool (None: the
        relay-wide key)."""
        try:
            relay = self.relay
            limit = relay.settings.enroll_new_per_day
            if limit <= 0:
                return
            pool_id, agent_id = (pool["pool_id"], pool["agent_id"]) if pool else (None, None)
            n = relay.store.new_on_key(pool_id)
            if n < limit:
                return
            version = relay.store.key_version(pool_id)

            def make() -> tuple[str, dict[str, Any]]:
                whose = f" of pool {agent_id}" if agent_id else ""
                text = (f"The install key{whose} (version {version}) has enrolled {n} new PCs in 24 hours; the limit is {limit}. More new PCs wait and "
                        f"try again by themselves; PCs already enrolled are not affected. A first rollout of more than {limit} PCs a day also causes "
                        "this: raise enroll_new_per_day (IT_SUPPORT_ENROLL_NEW_PER_DAY) for it. If you did not expect new PCs, rotate the install key.")
                return text, {"key_version": version, "new_pcs_24h": n, "limit": limit}

            self._raise(f"enroll_limit:{pool_id or ''}", EVENT_ENROLL_LIMIT, agent_id, make, version=version)
        except Exception:  # noqa: BLE001
            self.relay.log.exception("the notice about the limit on new PCs failed")

    def on_full(self, pc_id: str, reason: str) -> None:
        """The relay is full and the PC ``pc_id`` was refused (``reason`` "refused") or lost its place ("pushed_off"). The owner is told the relay's
        numbers; the PC's pool, if it is active, its own numbers alone."""
        try:
            relay = self.relay
            did = "was refused" if reason == "refused" else "lost its place to another PC"
            since = time.time() - NEW_PC_WINDOW_S

            def for_owner() -> tuple[str, dict[str, Any]]:
                tunnels, most, new = relay.registry.count(), relay.settings.max_tunnels, relay.store.new_pcs(since)
                text = (f"The relay is full ({tunnels} of {most} places in use): a PC {did}. {new} PCs were enrolled in the last 24 hours. "
                        "Raise max_tunnels (IT_SUPPORT_MAX_TUNNELS) or remove PCs that are not needed.")
                return text, {"reason": reason, "tunnels": tunnels, "max_tunnels": most, "new_pcs_24h": new}

            self._raise("tunnels_full", EVENT_TUNNELS_FULL, None, for_owner)
            agent_id = relay.store.agent_id_of_active_pool(pc_id)
            if agent_id is None:
                return
            pool_id = relay.store.pc_pool_id(pc_id)

            def for_pool() -> tuple[str, dict[str, Any]]:
                connected = relay.store.tunnel_rows(t.pc_id for t in relay.registry.all())
                online = sum(r["pool_id"] == pool_id for r in connected.values())
                pcs = len(relay.store.pcs(pool_id=pool_id))
                new = relay.store.new_pcs(since, pool_id=pool_id)
                text = (f"The relay has no free place: a PC of pool {agent_id} {did}. {online} of the pool's {pcs} PCs are online; {new} were "
                        "enrolled in the last 24 hours. PCs of this pool that are offline may have to wait.")
                return text, {"reason": reason, "pcs_online": online, "pcs": pcs, "new_pcs_24h": new}

            self._raise(f"tunnels_full:{pool_id}", EVENT_TUNNELS_FULL, agent_id, for_pool)
        except Exception:  # noqa: BLE001
            self.relay.log.exception("the notice about a full relay failed")

    def check(self) -> None:
        """The watchdog's look at the number of connections: a notice to the owner from 80 % of `max_tunnels` on."""
        try:
            relay = self.relay
            tunnels, most = relay.registry.count(), relay.settings.max_tunnels
            if tunnels * 5 < most * 4:
                return

            def make() -> tuple[str, dict[str, Any]]:
                new = relay.store.new_pcs(time.time() - NEW_PC_WINDOW_S)
                text = (f"{tunnels} of {most} relay places are in use (80 % or more). {new} PCs were enrolled in the last 24 hours. When all are in "
                        "use, some PCs cannot connect; raise max_tunnels (IT_SUPPORT_MAX_TUNNELS) if more are expected.")
                return text, {"tunnels": tunnels, "max_tunnels": most, "new_pcs_24h": new}

            self._raise("tunnels_high", EVENT_TUNNELS_HIGH, None, make)
        except Exception:  # noqa: BLE001
            self.relay.log.exception("the notice about the number of connections failed")

    def check_disks(self) -> None:
        """The watchdog's look at the disks: the next measurement is started when it is due, and the last one gives notices to the owner."""
        try:
            if self.relay.settings.min_free_mb <= 0:
                return
            self.disks.poll()
            for disk, full, step in self._short_disks():
                self._disk_notice(disk, full, step)
        except Exception:  # noqa: BLE001
            self.relay.log.exception("the notice about disk space failed")

    def _short_disks(self) -> list[tuple[Disk, bool, int]]:
        """The disks of the last measurement that are below a step: (the disk, whether it is the full step, the step reached in bytes)."""
        found = []
        for disk in self.disks.latest():
            low, full = steps(disk.roles, disk.total, self.relay.settings.min_free_mb)
            if disk.free < low:
                found.append((disk, disk.free < full, full if disk.free < full else low))
        return found

    def _disk_notice(self, disk: Disk, full: bool, step: int) -> None:
        names = "+".join(disk.roles)
        low_key = f"disk_low:{names}"
        min_free_mb = self.relay.settings.min_free_mb

        def make() -> tuple[str, dict[str, Any]]:
            fields = {"roles": list(disk.roles), "free_mb": disk.free // MB, "total_mb": disk.total // MB, "threshold_mb": step // MB,
                      "min_free_mb": min_free_mb}
            return _disk_text(disk, full, step, min_free_mb), fields

        if full:
            self._raise(f"disk_full:{names}", EVENT_DISK_FULL, None, make, covers=low_key)
        else:
            self._raise(low_key, EVENT_DISK_LOW, None, make)

    def list_notice(self, pool_id: str | None, agent_id: str) -> str | None:
        """The `notice` of support_list_pcs, from the counts of this moment and the last measurement of the disks; None: nothing to say. A gateway
        caller (``agent_id``) is told its pool's numbers alone, and of the relay only that it has no free place or is short of disk space."""
        try:
            relay, store = self.relay, self.relay.store
            limit = relay.settings.enroll_new_per_day
            tunnels, most = relay.registry.count(), relay.settings.max_tunnels
            out = []
            short = self._short_disks()
            if agent_id:
                n = store.new_on_key(pool_id) if limit > 0 else 0
                if limit > 0 and n >= limit:
                    out.append(f"The install key of this pool has enrolled {n} new PCs in 24 hours; the limit is {limit}. "
                               "More new PCs wait and try again by themselves.")
                if tunnels >= most:
                    out.append("The relay has no free place: PCs of this pool that are offline may have to wait.")
                if any(full for _, full, _ in short):
                    out.append(DISK_POOL_TEXT)
            else:
                if tunnels >= most:
                    out.append(f"The relay is full: {tunnels} of {most} places are in use.")
                elif tunnels * 5 >= most * 4:
                    out.append(f"The relay is nearly full: {tunnels} of {most} places are in use.")
                if limit > 0:
                    if store.new_on_key(None) >= limit:
                        out.append(f"The relay-wide install key has reached its limit of {limit} new PCs in 24 hours.")
                    at_limit = [p["agent_id"] for p in store.pools() if p["state"] == POOL_ACTIVE and store.new_on_key(p["pool_id"]) >= limit]
                    if at_limit:
                        rest = len(at_limit) - NOTICE_POOLS_NAMED
                        out.append(f"The install keys of these pools have reached their limit of {limit} new PCs in 24 hours: "
                                   f"{', '.join(at_limit[:NOTICE_POOLS_NAMED])}{f' and {rest} more' if rest > 0 else ''}.")
                for disk, full, step in short:
                    out.append(f"A disk of the relay is {'almost out of' if full else 'running short of'} space ({_role_names(disk.roles)}): "
                               f"{disk.free // MB} MB free of {disk.total // MB} MB, below {step // MB} MB.")
            return " ".join(out) or None
        except Exception:  # noqa: BLE001 — the list of PCs is answered without it
            self.relay.log.exception("the notice of the PC list failed")
            return None

    def _raise(self, key: str, event: str, agent_id: str | None, make: Callable[[], tuple[str, dict[str, Any]]], version: int | None = None,
               covers: str | None = None) -> None:
        """Audit and send the notice ``key`` when it is due; ``make`` -> (text, fields) is called only then. Another ``version`` than the stored
        one is a new notice. ``agent_id`` None: the notice is the owner's. ``covers``: the key of a lesser notice of the same matter, whose day
        starts whenever this one is raised, delivered or not, without a line or a call of its own."""
        relay = self.relay
        now = time.time()
        state = self._notice_state(key)
        if state.get("v") != version:
            state = {}
        state["v"] = version
        audit = now - state.get("audit_at", 0) >= NOTICE_EVERY_S
        send = (relay.notifier.enabled and now - state.get("sent_at", 0) >= NOTICE_EVERY_S and key not in self._sending
                and time.monotonic() >= self._not_before.get(key, 0))
        if not (audit or send):
            return
        text, fields = make()
        if audit:
            relay.audit(event, **fields, **({"agent_id": agent_id} if agent_id else {}))
            state["audit_at"] = now
            self._keep(key, state)
        if covers:
            self._keep(covers, {"v": version, "audit_at": now, "sent_at": now})
        if send:
            self._sending.add(key)
            notice = Event(event, "-", "-", text[:NOTICE_TEXT_MAX], fields, agent_id=agent_id)  # agent_id given: no PC decides it
            relay.sessions.spawn(self._send(key, version, notice))

    def _notice_state(self, key: str) -> dict[str, Any]:
        """A copy of the times of the notice ``key``: from memory, else from the database; {} when neither has them or it cannot be read."""
        state = self._notices.get(key)
        if state is None:
            try:
                state = self._notices[key] = self.relay.store.notice_state(key)
            except Exception as exc:  # noqa: BLE001 — a full disk, a closed store: the notice goes on without it
                self._store_error(key, exc)
                return {}
        return dict(state)

    def _keep(self, key: str, state: dict[str, Any]) -> None:
        """The times of the notice ``key``, into memory first and then into the database."""
        self._notices[key] = state
        try:
            self.relay.store.notice_mark(key, state)
        except Exception as exc:  # noqa: BLE001 — memory holds them; a restart may repeat the notice
            self._store_error(key, exc)
        else:
            self._store_failed.discard(key)

    def _store_error(self, key: str, exc: Exception) -> None:
        """One line per notice key, not one at every check, until a write of it succeeds again."""
        if key not in self._store_failed:
            self._store_failed.add(key)
            self.relay.log.warning("notice %s: the database cannot be used, its times are kept in memory: %r", key, exc)

    async def _send(self, key: str, version: int | None, notice: Event) -> None:
        def done(result: str, attempts: int = 0) -> None:
            self._sending.discard(key)
            if result != "ok":
                self._not_before[key] = time.monotonic() + NOTICE_FAILED_PAUSE_S
                return
            state = self._notice_state(key)
            if state.get("v") == version:
                state["sent_at"] = time.time()
                self._keep(key, state)

        result = await self.relay.notifier.notify(notice, on_done=done)
        if result not in ("retrying", "dropped"):  # those two are reported by `done` itself
            done(result)
