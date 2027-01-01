# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""MCP push: stateful-optional MCP sessions, the SSE stream of `GET /mcp`, resource providers and subscriptions.

An MCP session is created by `initialize` (its id goes out in `Mcp-Session-Id`). It is optional: a POST without the header, or with an
id the relay does not know (a relay restart, an expired session, another operator's id), is served statelessly as before. Only
`GET /mcp` (the SSE stream), `DELETE /mcp`, `resources/subscribe` and `resources/unsubscribe` need a known id.

A session holds its subscriptions (resource URIs) and an outbox, a ring of the last N events (at most `max_age_s` old). Every event
gets an id that grows per session; a stream that reconnects with `Last-Event-ID` gets the events after it, a stream that connects
without it gets the events no stream has written yet (so a client that was offline sees what happened meanwhile).

Resource providers (WP-C jobs, requests) register by URI prefix and give `list`, `read` and `can_read`; the relay publishes
`notifications/resources/updated` to the sessions that subscribed to a URI AND may still read it (re-checked at every publish). The
notification carries no PC data; the client calls `resources/read` for it. A provider may also say (`current`) what update a new
subscriber is owed, so a subscription made after the change does not wait for an event that is already past."""
from __future__ import annotations

import asyncio
import inspect
import json
import time
import uuid
import weakref
from collections import deque
from typing import Any, Awaitable, Callable, Protocol

from .auth import Operator
from .auth.store import Credential

EVENT_META = "it-support/event"
MAX_SUBS_PER_SESSION = 256
RESOURCE_NOT_FOUND = -32002  # MCP: "resource not found"
ALL_POOLS: Any = object()  # McpPush.publish(agent_id=ALL_POOLS): not limited to one pool

# Advertised by resources/templates/list. The providers behind them are registered by the work packages that own them
# (jobs, requests); until one is registered the URI is "resource not found".
RESOURCE_TEMPLATES: tuple[dict[str, str], ...] = (
    {"uriTemplate": "it-support://job/{job_id}", "name": "job",
     "description": "A background exec job: state, exit code, the head of its output and, once it stalls, its windows and pictures (also readable alone as it-support://job/{job_id}/stall/{stall_seq}/shot/{index}.png); updates are pushed.", "mimeType": "application/json"},
    {"uriTemplate": "it-support://request/{request_id}", "name": "support request",
     "description": "One support request of a PC user (the whole message ring); updates are pushed. The shared queue is it-support://requests.", "mimeType": "application/json"},
)


class ResourceNotFound(Exception):
    """Unknown URI, or one the caller may not read (the same answer for both: nothing is revealed)."""


def _updated(uri: str, meta: dict[str, Any] | None) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "method": "notifications/resources/updated", "params": {"uri": uri, "_meta": dict(meta or {})}}


class ResourceProvider(Protocol):
    """Optional, not part of the protocol so that a provider may leave it out: ``current(op, uri) -> dict | None``, the `_meta` of the
    update a new subscriber of ``uri`` is owed right now (None: none)."""

    prefix: str  # e.g. "it-support://job/"

    def list(self, op: Operator) -> list[dict[str, Any]]: ...

    def read(self, op: Operator, uri: str) -> list[dict[str, Any]] | Awaitable[list[dict[str, Any]]]: ...

    def can_read(self, op: Operator, uri: str) -> bool: ...


class McpSession:
    """One MCP connection of one operator."""

    def __init__(self, user_id: str, name: str, credential: Credential | None, *, buffer: int = 256, max_age_s: float = 3600.0,
                 clock: Callable[[], float] = time.monotonic, agent_id: str = "") -> None:
        self.id = uuid.uuid4().hex
        self.user_id = user_id
        self.agent_id = agent_id  # "" = a bearer operator
        self.name = name
        self.credential = credential
        self._clock = clock
        self.created = self.last_seen = clock()
        self.subs: set[str] = set()
        self.max_age_s = max_age_s
        self.outbox: deque[tuple[int, float, dict[str, Any]]] = deque(maxlen=max(1, buffer))  # (event_id, at, message)
        self.seq = 0
        self.sent = 0  # the highest event id a stream has written
        self.stream: asyncio.Queue | None = None  # the live GET; items are (event_id, message), None = end of stream
        self.closed = False

    @property
    def operator(self) -> Operator:
        return Operator(self.user_id, self.name, self.credential, self.agent_id)

    def touch(self) -> None:
        self.last_seen = self._clock()

    def idle_for(self) -> float:
        return self._clock() - self.last_seen

    # -- subscriptions
    def subscribe(self, uri: str) -> bool:
        """False when the cap is reached (the URI is not added)."""
        if uri in self.subs:
            return True
        if len(self.subs) >= MAX_SUBS_PER_SESSION:
            return False
        self.subs.add(uri)
        return True

    def unsubscribe(self, uri: str) -> None:
        self.subs.discard(uri)

    # -- events
    def _trim(self) -> None:
        cutoff = self._clock() - self.max_age_s
        while self.outbox and self.outbox[0][1] < cutoff:
            self.outbox.popleft()

    def push(self, message: dict[str, Any]) -> int:
        """Append one message; it goes to the live stream too. Returns its event id."""
        self.seq += 1
        self._trim()
        self.outbox.append((self.seq, self._clock(), message))
        if self.stream is not None:
            self.stream.put_nowait((self.seq, message))
        return self.seq

    def missed(self, last_event_id: int | None) -> list[tuple[int, dict[str, Any]]]:
        """Events a connecting stream must replay: after ``last_event_id`` when the client gave one, else every event no stream wrote."""
        self._trim()
        after = self.sent if last_event_id is None else last_event_id
        return [(i, m) for i, _, m in self.outbox if i > after]

    def attach(self, last_event_id: int | None) -> tuple[asyncio.Queue, list[tuple[int, dict[str, Any]]]]:
        """Open the one live stream. A previous stream is ended. Synchronous on purpose: no event can slip in between the replay
        snapshot and the live queue."""
        self.end_stream()
        self.touch()
        replay = self.missed(last_event_id)
        q: asyncio.Queue = asyncio.Queue()
        self.stream = q
        return q, replay

    def detach(self, q: asyncio.Queue) -> None:
        if self.stream is q:
            self.stream = None
        self.touch()  # the idle clock of an unconnected session starts when its stream ends

    def end_stream(self) -> None:
        if self.stream is not None:
            self.stream.put_nowait(None)
            self.stream = None

    def mark_sent(self, event_id: int) -> None:
        self.sent = max(self.sent, event_id)

    def close(self) -> None:
        self.closed = True
        self.end_stream()


_INSTANCES: "weakref.WeakSet[McpPush]" = weakref.WeakSet()


def stop_all() -> None:
    """First SIGTERM: every relay's streams finish at their next wake-up (cli.RelayServer.handle_exit)."""
    for push in list(_INSTANCES):
        push.stop()


class McpPush:
    """The relay's MCP sessions and resource providers (one per Relay)."""

    def __init__(self, *, ttl_s: float = 3600.0, per_operator: int = 16, buffer: int = 256, ping_s: float = 15.0,
                 credential_live: Callable[[str, Credential | None], bool] | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.ttl_s, self.per_operator, self.buffer, self.ping_s = ttl_s, max(1, per_operator), buffer, ping_s
        self._credential_live = credential_live
        self._clock = clock
        self.by_id: dict[str, McpSession] = {}
        self.providers: list[ResourceProvider] = []
        self.stopping = False
        _INSTANCES.add(self)

    # -- sessions
    def create(self, op: Operator) -> McpSession:
        mine = [s for s in self.by_id.values() if s.user_id == op.user_id and s.agent_id == op.agent_id]
        while len(mine) >= self.per_operator:  # the oldest goes (dict order = creation order)
            self.drop(mine.pop(0).id)
        s = McpSession(op.user_id, op.name, op.credential, buffer=self.buffer, max_age_s=self.ttl_s, clock=self._clock, agent_id=op.agent_id)
        self.by_id[s.id] = s
        return s

    def get(self, session_id: str | None, op: Operator) -> McpSession | None:
        """The caller's own session; None for an unknown id AND for another operator's (a foreign id is not revealed)."""
        s = self.by_id.get(session_id or "")
        return s if s is not None and s.user_id == op.user_id and s.agent_id == op.agent_id and not s.closed else None

    def drop(self, session_id: str) -> bool:
        s = self.by_id.pop(session_id, None)
        if s is None:
            return False
        s.close()
        return True

    def drop_where(self, pred: Callable[[McpSession], bool]) -> int:
        """Drop every session ``pred`` accepts (a pool suspended or closed, a principal's access ended). Returns how many."""
        return sum(1 for s in list(self.by_id.values()) if pred(s) and self.drop(s.id))

    def stop(self) -> None:
        """Relay is stopping: streams end at their next wake-up and no new one starts."""
        self.stopping = True

    def close_all(self) -> None:
        self.stop()
        for sid in list(self.by_id):
            self.drop(sid)

    def expire(self) -> list[str]:
        """Called from the sessions watchdog. Drops sessions whose credential was revoked (or operator disabled), and sessions idle
        for longer than ``ttl_s`` with no open stream. Returns the dropped ids."""
        gone: list[str] = []
        for s in list(self.by_id.values()):
            dead = s.stream is None and s.idle_for() > self.ttl_s
            if not dead and self._credential_live is not None and not s.agent_id:  # a gateway principal is no row of the operators table: `principals/end` revokes it
                try:
                    dead = not self._credential_live(s.user_id, s.credential)
                except Exception:  # noqa: BLE001 — an auth store hiccup must not drop everybody's session
                    dead = False
            if dead and self.drop(s.id):
                gone.append(s.id)
        return gone

    # -- providers
    def register(self, provider: ResourceProvider) -> None:
        self.providers = [p for p in self.providers if p.prefix != provider.prefix] + [provider]

    def provider_for(self, uri: str) -> ResourceProvider | None:
        if not isinstance(uri, str):
            return None
        for p in self.providers:
            if uri.startswith(p.prefix):
                return p
        return None

    def can_read(self, op: Operator, uri: str) -> bool:
        p = self.provider_for(uri)
        if p is None:
            return False
        try:
            return bool(p.can_read(op, uri))
        except Exception:  # noqa: BLE001 — a provider bug is "no access", never an open door
            return False

    def list_resources(self, op: Operator) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p in self.providers:
            out.extend(p.list(op))
        return out

    async def read(self, op: Operator, uri: str) -> list[dict[str, Any]]:
        """The contents of one resource, or ResourceNotFound (unknown, or the caller may not read it)."""
        p = self.provider_for(uri)
        if p is None or not self.can_read(op, uri):
            raise ResourceNotFound(uri)
        res = p.read(op, uri)
        if inspect.isawaitable(res):
            res = await res
        return res

    # -- publish
    def publish(self, uri: str, meta: dict[str, Any] | None = None, agent_id: Any = ALL_POOLS) -> int:
        """Tell every session that subscribed to ``uri`` (and may still read it) that it changed. Returns how many sessions got it.
        ``agent_id``: the pool the change belongs to (None: a PC without a pool or an orphan). Only the principals of THAT pool hear of it, and the
        bearer operators (global); a gateway principal of another pool never does, whatever it subscribed to. Default: no pool filter (jobs: the
        provider's `can_read` decides).
        ``meta`` is merged into `params._meta`; it must hold no PC text (job output, window titles): the client reads those with
        `resources/read`, where they are wrapped as untrusted."""
        n = 0
        for s in list(self.by_id.values()):
            if uri not in s.subs or s.closed:
                continue
            if agent_id is not ALL_POOLS and s.agent_id and s.agent_id != agent_id:
                continue
            if not self.can_read(s.operator, uri):
                s.unsubscribe(uri)
                continue
            s.push(_updated(uri, meta))
            n += 1
        return n

    def push_current(self, session: McpSession, uri: str) -> None:
        """After ``session`` subscribed to ``uri``: the update it is owed already, to that session only. The caller checked `can_read`."""
        current = getattr(self.provider_for(uri), "current", None)
        if current is None:
            return
        meta = current(session.operator, uri)
        if meta is not None:
            session.push(_updated(uri, meta))

    def subscribers(self, uri: str) -> list[McpSession]:
        return [s for s in self.by_id.values() if uri in s.subs]


def sse_event(event_id: int, message: dict[str, Any]) -> str:
    return f"id: {event_id}\nevent: message\ndata: {json.dumps(message, ensure_ascii=False, separators=(',', ':'))}\n\n"


def sse_comment(text: str) -> str:
    return f": {text}\n\n"


async def stream(push: McpPush, session: McpSession, last_event_id: int | None, *, wake_s: float = 1.0, deadline: float | None = None):
    """The body of one `GET /mcp`: replay, then live events and a comment ping every ``push.ping_s``. Ends on a replacing GET, DELETE,
    revoke, expiry and relay stop (checked every ``wake_s``), and at ``deadline`` (a ``time.monotonic()`` value: the end of an identity token's
    stream; the session stays, the client reconnects with a fresh token and catches up with Last-Event-ID)."""
    q, replay = session.attach(last_event_id)
    try:
        yield sse_comment("stream open")
        for eid, msg in replay:
            yield sse_event(eid, msg)
            session.mark_sent(eid)
        last_write = time.monotonic()
        while not push.stopping and not session.closed:
            if deadline is not None and time.monotonic() >= deadline:
                return
            try:
                item = await asyncio.wait_for(q.get(), timeout=max(0.01, min(wake_s, push.ping_s, (deadline - time.monotonic()) if deadline is not None else wake_s)))
            except asyncio.TimeoutError:
                if time.monotonic() - last_write >= push.ping_s:
                    yield sse_comment("ping")
                    last_write = time.monotonic()
                continue
            if item is None:
                return
            eid, msg = item
            yield sse_event(eid, msg)
            session.mark_sent(eid)
            last_write = time.monotonic()
    finally:
        session.detach(q)


def parse_last_event_id(raw: str | None) -> int | None:
    try:
        v = int((raw or "").strip())
    except ValueError:
        return None
    return v if v >= 0 else None
