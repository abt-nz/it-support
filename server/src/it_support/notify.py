# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Event notices to an operator-side system through one generic webhook (https://abt.nz/it-support/en/docs/notifications/).

`POST <notify_webhook_url>` with a JSON body `{v, event, ts, operator:{id,name}, text, delivery_id, ...fields}`; with a secret the
request carries `X-It-Support-Signature: sha256=<hex HMAC-SHA256 over "<timestamp>.<raw body>">`. Each attempt takes 5 s at most and
redirects are not followed. The first attempt is inline; a transport error, a timeout, a 5xx, a 408 or a 429 is retried by a task of
the Notifier on the schedule `RETRY_DELAYS_S` (kept in memory: a restart drops pending retries). Every attempt of one notice carries
the same `delivery_id` (body and `X-It-Support-Delivery`), so a receiver can drop a repeat. Nothing is raised. The bot-mode events
(`support_message`, `support_reply`) do NOT use this retry task: support_bot.py keeps a persisted schedule (up to 24 h) and calls `attempt()`."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

from .config import normalize_webhook_url

WEBHOOK_VERSION = 1
TIMEOUT_S = 5.0
HEADER_EVENT = "X-It-Support-Event"
HEADER_TIMESTAMP = "X-It-Support-Timestamp"
HEADER_SIGNATURE = "X-It-Support-Signature"
EVENT_SUPPORT_REQUEST = "support_request"  # a PC user wrote to support (requests.py): fields pc, pc_id, login, request_id, reason opened|waiting
EVENT_SUPPORT_MESSAGE = "support_message"  # a PC user's message for the operator bot (support_bot.py): the full text, the conversation, the responsible operators
EVENT_SUPPORT_REPLY = "support_reply"  # a support reply that was stored, echoed to the other responsible operators (support_bot.py)
EVENT_POOL_CLOSED = "pool_closed"  # an agent's pool was closed (pools.py): fields agent_id, pcs_orphaned
EVENT_PC_ORPHANED = "pc_orphaned"  # a PC lost its pool because the pool was closed (pools.py): fields pc_id, former_agent_id
# About the relay's limits (capacity.py): `agent_id` null is for the relay's owner, set is for that pool, with its own numbers only
EVENT_ENROLL_LIMIT = "enroll_limit_reached"  # a key reached its daily limit of new PCs: fields key_version, new_pcs_24h, limit
EVENT_TUNNELS_HIGH = "tunnels_high"  # 80 % of max_tunnels in use: fields tunnels, max_tunnels, new_pcs_24h
EVENT_TUNNELS_FULL = "tunnels_full"  # no free place, a PC refused or pushed off: fields reason, tunnels, max_tunnels (a pool: pcs_online, pcs), new_pcs_24h
# About the relay's disks (capacity.py), for the relay's owner alone: fields roles, free_mb, total_mb, threshold_mb (the step reached), min_free_mb
EVENT_DISK_LOW = "disk_low"  # a disk is running short of space
EVENT_DISK_FULL = "disk_full"  # a disk is almost out of space
HEADER_DELIVERY = "X-It-Support-Delivery"
# Wait before attempt 1, 2, 3...: the first attempt is inline (its entry is never slept), so this is three attempts, the retries
# after 10 s and 30 s. A one-entry schedule means no retries.
RETRY_DELAYS_S: tuple[float, ...] = (0, 10, 30)
_RESERVED = frozenset({"v", "event", "ts", "operator", "text", "delivery_id", "agent_id"})
_UNSET: Any = object()
_OK, _FINAL, _RETRY = "ok", "final", "retry"
_LOG = logging.getLogger("support.notify")


@dataclass(frozen=True)
class Event:
    """One notice: its name, the operator it is for, the human text and the event's structured fields.

    Every payload carries ``agent_id``, stamped when the notice is SENT (each attempt), never when it was made: the agent id of the pool the
    PC ``pc_id`` (or else ``fields["pc_id"]``) is in at that moment, null for an orphan (or an event of no PC), so an event that waited in a queue while
    its pool was closed goes out as an orphan event. ``agent_id`` set explicitly (an agent id or None) overrides that (pool_closed)."""
    name: str
    operator_id: str
    operator_name: str
    text: str
    fields: dict[str, Any] = field(default_factory=dict)
    pc_id: str | None = None
    agent_id: Any = _UNSET


def sign(secret: str, timestamp: str, body: bytes) -> str:
    """`sha256=<hex>` of HMAC-SHA256(secret, "<timestamp>.<body>")."""
    mac = hmac.new(secret.encode("utf-8"), timestamp.encode("ascii") + b"." + body, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


def retryable_status(code: int) -> bool:
    """5xx, 408 and 429 may pass on their own; any other non-2xx answer (4xx, 3xx) is the receiver's final word."""
    return code >= 500 or code in (408, 429)


class _StampFailed(Exception):
    """The pc -> pool lookup of an event failed: its agent_id is unknown, which is not the same as "no pool"."""


class _Pending:
    """One notice under way: its key, its retry task, its report callback, the attempts that have RETURNED so far (an attempt
    cancelled while in flight is not counted) and whether it was settled (reported, or abandoned by `aclose()`)."""
    __slots__ = ("key", "task", "on_done", "attempts", "settled")

    def __init__(self, key: str | None, on_done: Callable[[str, int], None] | None) -> None:
        self.key = key
        self.task: asyncio.Task[None] | None = None
        self.on_done = on_done
        self.attempts = 0
        self.settled = False


class Notifier:
    def __init__(self, url: str = "", secret: str = "", transport: httpx.AsyncBaseTransport | None = None, timeout: float = TIMEOUT_S,
                 retry_delays_s: tuple[float, ...] | None = None, agent_of: Callable[[str | None], str | None] | None = None) -> None:
        self._url = normalize_webhook_url(url)  # empty: notices are disabled
        self._secret = secret
        self._timeout = timeout
        self._delays = tuple(retry_delays_s) if retry_delays_s is not None else None  # None: the module's schedule, read at use
        self.agent_of = agent_of  # pc_id -> the agent id of its pool now (None: an orphan); set by the Relay (`Store.agent_id_of_pc`)
        self._client = httpx.AsyncClient(transport=transport, timeout=timeout, follow_redirects=False) if self._url else None
        self._tasks: set[asyncio.Task[None]] = set()
        self._pending: dict[str, _Pending] = {}  # key -> the notice that was given a key, from before its first attempt until settled
        self._closed = False
        self.stamp_failures = 0  # attempts not made because the pc -> pool lookup failed (never sent unstamped)

    @property
    def enabled(self) -> bool:
        return self._client is not None

    async def aclose(self) -> None:
        """Cancel the pending retries (they send nothing and report nothing), then close the HTTP client."""
        self._closed = True
        for entry in self._pending.values():
            entry.settled = True  # a later drop() reports nothing either
        self._pending.clear()
        tasks = list(self._tasks)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._client is not None:
            await self._client.aclose()

    def retry_delays(self) -> tuple[float, ...]:
        """The in-call schedule in force (the Notifier's own, else the module's `RETRY_DELAYS_S`, read now)."""
        return tuple(self._delays if self._delays is not None else RETRY_DELAYS_S)

    async def attempt(self, event: Event, delivery_id: str, n: int = 1) -> str:
        """ONE POST of the event under the given `delivery_id`, no retry of its own: `ok` | `final` (a 4xx/3xx answer: do not retry) | `retry`
        (a transport error, a timeout, a 5xx, a 408 or a 429). The caller keeps the schedule and the delivery id: the support bot's
        persisted redelivery (support_bot.py) uses it, so a resend after a restart is the same delivery. Never raises (cancellation aside)."""
        if self._client is None:
            return _RETRY
        return await self._attempt(event, delivery_id, n)

    async def notify(self, event: Event, *, still_relevant: Callable[[], bool] | None = None,
                     on_done: Callable[[str, int], None] | None = None, key: str | None = None) -> str:
        """POST the event. Never raises. Returns ``ok`` (a 2xx answer) | ``failed`` (final, no retry follows) | ``disabled`` (no URL)
        | ``dropped`` | ``retrying``: the first attempt failed in a way that may pass, a task of the Notifier tries again on the
        schedule.

        `on_done(result, attempts)` runs exactly once for a notice that is ``retrying`` (later, with the final ``ok`` | ``failed`` |
        ``dropped``; not when `aclose()` cancels the retries) and for one that is ``dropped`` (before notify returns); never for
        ``ok`` | ``failed`` | ``disabled``, which the return value reports. ``dropped`` is returned when the notice was settled as
        dropped before notify could return anything else: `drop(key)` landed DURING the first attempt (the attempt's own answer is
        then ignored and no retry starts), or `still_relevant()` was false when the first attempt failed retryably. `attempts` counts
        the attempts that have returned, never one still in flight. `still_relevant()` is asked once before the retry task starts and again before every retry. A `key` is
        registered BEFORE the first attempt, so `drop(key)` settles the notice at once, whether the first attempt or a retry is under
        way. A callback that raises is logged by type and ignored (a failing `still_relevant` counts as true)."""
        if self._client is None:
            return "disabled"
        delivery_id = str(uuid.uuid4())
        entry = _Pending(key, on_done)
        if key is not None:
            self._pending[key] = entry
        spawned = False
        try:
            outcome = await self._attempt(event, delivery_id, 1)
            entry.attempts = 1
            if entry.settled and not self._closed:
                return "dropped"  # drop(key) settled it (and reported) while the first attempt was in flight
            if outcome == _OK:
                return "ok"
            delays = self._delays if self._delays is not None else RETRY_DELAYS_S
            if outcome == _FINAL or len(delays) < 2 or self._closed:
                return "failed"
            if not self._relevant(event, still_relevant):
                self._settle(entry, "dropped", entry.attempts, event.name)
                return "dropped"
            task = asyncio.get_running_loop().create_task(self._retry(event, delivery_id, tuple(delays[1:]), still_relevant, entry))
            entry.task = task
            spawned = True
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            task.add_done_callback(lambda _t, e=entry: self._forget(e))
            return "retrying"
        finally:
            if not spawned:  # reported by the return value (or abandoned): nothing is pending any more
                entry.settled = True
                self._forget(entry)

    def _forget(self, entry: _Pending) -> None:
        if entry.key is not None and self._pending.get(entry.key) is entry:
            del self._pending[entry.key]

    def drop(self, key: str) -> bool:
        """Settle the notice given `key` at once, whether its first attempt or a retry is in flight or a retry is waiting: its retry
        task, if any, is cancelled and `on_done("dropped", attempts that have returned)` runs here, synchronously (notify then
        returns ``dropped`` instead of starting a retry). True when this call settled it; False (nothing happens) when there is none,
        or it is already settled (finished, or dropped before). A notice is reported exactly once, by the retry task, by notify
        itself or by this call."""
        entry = self._pending.pop(key, None)
        if entry is None or entry.settled:
            return False
        if entry.task is not None:
            entry.task.cancel()
        self._settle(entry, "dropped", entry.attempts, key)
        return True

    def _settle(self, entry: _Pending, result: str, attempts: int, name: str) -> None:
        if entry.settled:
            return
        entry.settled = True
        if entry.on_done is not None:
            try:
                entry.on_done(result, attempts)
            except Exception as exc:  # noqa: BLE001 — a callback must not break the notifier
                _LOG.warning("notice %s: on_done failed: %s", name, type(exc).__name__)

    async def _retry(self, event: Event, delivery_id: str, delays: tuple[float, ...], still_relevant: Callable[[], bool] | None,
                     entry: _Pending) -> None:
        result = "failed"
        for delay in delays:
            await asyncio.sleep(delay)
            if not self._relevant(event, still_relevant):
                result = "dropped"
                break
            outcome = await self._attempt(event, delivery_id, entry.attempts + 1)
            entry.attempts += 1  # counted once it has returned: a cancelled attempt never gets here
            if outcome == _OK:
                result = "ok"
                break
            if outcome == _FINAL:
                break
        self._settle(entry, result, entry.attempts, event.name)

    @staticmethod
    def _relevant(event: Event, still_relevant: Callable[[], bool] | None) -> bool:
        if still_relevant is None:
            return True
        try:
            return bool(still_relevant())
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("notice %s: still_relevant failed: %s", event.name, type(exc).__name__)
            return True

    def _agent_id(self, event: Event) -> str | None:
        """The agent id to stamp on the event. ``None`` only when the lookup SUCCEEDED and found no active pool (an orphan), which is what a
        receiver reads as "nobody's pool". A lookup that FAILED (a store error, the store already closed at shutdown) raises ``_StampFailed``:
        an unstamped event would be routed as an orphan's, a PC's message text going to the wrong place."""
        if event.agent_id is not _UNSET:
            return event.agent_id
        pc_id = event.pc_id or event.fields.get("pc_id")
        if not pc_id or self.agent_of is None:
            return None
        try:
            return self.agent_of(str(pc_id))
        except Exception as exc:  # noqa: BLE001
            raise _StampFailed(type(exc).__name__) from None

    async def _attempt(self, event: Event, delivery_id: str, n: int) -> str:
        """One POST with a fresh timestamp and signature. `ok` | `final` (do not retry) | `retry`. Logs the event name, the attempt
        number and the status or the exception type only. An event whose pool could not be looked up is not sent: `retry` (the lookup is
        repeated at the next attempt, stamped then); when the retries run out the notice is `failed` and was never sent."""
        try:
            ts = str(int(time.time()))
            payload = {**{k: v for k, v in event.fields.items() if k not in _RESERVED}, "v": WEBHOOK_VERSION, "event": event.name,
                       "ts": int(ts), "operator": {"id": event.operator_id, "name": event.operator_name}, "text": event.text,
                       "delivery_id": delivery_id, "agent_id": self._agent_id(event)}
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
            headers = {"Content-Type": "application/json", HEADER_EVENT: event.name, HEADER_TIMESTAMP: ts, HEADER_DELIVERY: delivery_id}
            if self._secret:
                headers[HEADER_SIGNATURE] = sign(self._secret, ts, body)
        except _StampFailed as exc:
            self.stamp_failures += 1
            _LOG.warning("notice %s attempt %d not sent: the pool lookup failed (%s); it is not sent unstamped", event.name, n, exc)
            return _RETRY
        except Exception as exc:  # noqa: BLE001 — a body that cannot be built will not build next time either
            _LOG.warning("notice %s failed: %s", event.name, type(exc).__name__)
            return _FINAL
        try:
            resp = await asyncio.wait_for(self._client.post(self._url, content=body, headers=headers), self._timeout)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — a notice must never break its caller
            _LOG.warning("notice %s attempt %d failed: %s", event.name, n, type(exc).__name__)
            return _RETRY
        if 200 <= resp.status_code < 300:
            return _OK
        _LOG.warning("notice %s attempt %d failed: HTTP %s", event.name, n, resp.status_code)
        return _RETRY if retryable_status(resp.status_code) else _FINAL
