# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The operator bot's side of support requests (https://abt.nz/it-support/en/docs/notifications/ "Support bot", PROTOCOL.md "Support requests").

Two halves:

* `BotLink`: the delivery of every bot-bound webhook event (`support_message`, `support_reply`). Per request ONE ordered queue holds its user
  messages and reply echoes in msg id order: while an event of a request is waiting (first attempt, retry), the later events of THAT request
  wait; other requests are not blocked: the heads of different requests are delivered concurrently (at most `BOT_MAX_CONCURRENT` attempts,
  one per request, `BOT_FIRST_RESERVED` of the slots kept for first attempts). The delivery state is kept in the message rows (`bot_state`: `hold` | `queued` | `sending` |
  `retrying` | `sent` | `failed`, and `dropped` for an echo; with `bot_delivery_id`, `bot_first_at`, `bot_next_at`, `bot_attempts`), so the
  schedule survives a restart. A retryable failure (transport error, timeout, 5xx, 408, 429, or `sending` at a relay restart) is retried
  with a growing backoff until 24 h after the first attempt, always with the SAME `delivery_id` and `message_id`; any other answer is final
  at once. The text is in the event body only, never in a log line or the journal.
* `POST /bot/reply`: the bot's reply of a responsible operator, with a bearer service token (`bot_token`); off (404) while it is empty."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import time
import uuid
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .auth import gate
from .auth.bearer import AuthError, bearer_token, challenge, log_text
from .auth.gateway_identity import USE_REPLY, USER_ID_RE, header_values, SIGNATURE_HEADER, DELEGATED_TOKEN_HEADER
from .bodies import CLOSE, BadContentLength, BodyTimeout, BodyTooLarge, json_object, read_limited
from .clientip import rate_key
from .conversation import CONVERSATION_RE
from .notify import EVENT_SUPPORT_MESSAGE, EVENT_SUPPORT_REPLY, Event
from .requests import BOT_PENDING, RequestError, check_text, display_text, normalize_user_id
from .surrogates import has_surrogate

MAX_RESPONSIBLES = 50
BOT_BODY_MAX = 32 * 1024
BOT_FAIL_LIMIT = 10  # wrong or missing bot bearers per client address ...
BOT_FAIL_WINDOW_S = 600  # ... per this many seconds
BOT_RETRY_AFTER_S = 60
# Redelivery of bot-bound events (https://abt.nz/it-support/en/docs/notifications/ "Delivery state and restarts"): after the Notifier's in-call schedule (0, 10, 30 s) the waits
# are BOT_RETRY_EXTRA_S, then BOT_RETRY_REPEAT_S, until BOT_HORIZON_S after the first attempt. Read at use (tests shrink them).
BOT_RETRY_EXTRA_S: tuple[float, ...] = (60, 120, 300, 900, 1800)
BOT_RETRY_REPEAT_S = 3600.0
BOT_HORIZON_S = 24 * 3600.0
BOT_ERROR_RETRY_S = 30.0  # an unexpected error in one attempt: the event is retried after this long
BOT_IDLE_MAX_S = 30.0  # the worker looks at the store at least this often
BOT_MAX_CONCURRENT = 8  # attempts in flight at once (heads of DIFFERENT requests; one per request). Read at use
BOT_FIRST_RESERVED = 2  # of those slots, this many are never taken by retries: a first attempt (`queued`) always finds one. Read at use
BOT_STORE_ERROR_S = 10.0  # the store refused a write in an attempt: that request is not tried again before this long (no hot loop on a broken store)
BOT_STALE_RETRY_S = 30.0  # a row left `sending` with no attempt in flight (a failed store write) is `retrying` again, due after this long
MAX_BOT_TOKEN_LEN = 512
REPLY_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_LOG = logging.getLogger("support")

router = APIRouter()
_NOSTORE = {"Cache-Control": "no-store"}


def _iso(ts: float | None) -> str | None:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)) if ts else None


def clean_name(raw: Any, what: str = "name") -> str:
    """A person's display name as stored: whitespace-normalised, at most 100 characters, no control characters or surrogate code points.
    Raises ValueError."""
    if raw is None:
        return ""
    if not isinstance(raw, str) or _CTRL.search(raw) or has_surrogate(raw):
        raise ValueError(f"{what} must be a string without control characters or surrogate code points")
    out = " ".join(raw.split())
    if len(out) > 100:
        raise ValueError(f"{what} is longer than 100 characters")
    return out


class BotLink:
    """The delivery of bot-bound events (see the module docstring). Owned by the RequestManager (``relay.requests.bot``).

    The state lives in the store (`bot_state`, `bot_delivery_id`, `bot_first_at`, `bot_next_at`, `bot_attempts` of the message rows); the
    worker only reads it: it takes the head of every request's queue (the pending event with the lowest msg id), starts an attempt task for
    every one that is due (one per request, at most `BOT_MAX_CONCURRENT` together, retries at most `BOT_MAX_CONCURRENT - BOT_FIRST_RESERVED`),
    and sleeps until the next one is due or it is woken (`kick`, or a finished attempt)."""

    def __init__(self, relay: Any) -> None:
        self.relay = relay
        self._task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._reserved: set[tuple[str, int]] = set()  # reply echoes stored but not yet complete: their request's queue waits
        self._active: dict[str, tuple[asyncio.Task[None], bool]] = {}  # request id -> (its attempt task, True for a retry): the attempts really in flight
        self._not_before: dict[str, float] = {}  # request id -> time before which no attempt is started (in memory: set when an attempt's store writes failed)
        self._stopped = False  # set by `stop()`: no worker is started any more (a late `kick` of a cancelled task must not resurrect one); `start()` clears it

    # -- life cycle
    def _ensure(self) -> None:
        """A running worker (started on first use in a running loop, or by `start()`)."""
        if self._stopped:
            return
        if self._task is None or self._task.done():
            try:
                self._task = asyncio.get_running_loop().create_task(self._run())
            except RuntimeError:  # no running loop (a synchronous caller): the state is in the store, `start()` picks it up
                pass

    def start(self) -> None:
        self._stopped = False
        self._ensure()

    def kick(self) -> None:
        """Something changed in the store (a queued event, a re-queue, the mode, PCs that moved into a pool): the worker looks again at once."""
        self._ensure()
        self._wake.set()

    async def stop(self) -> None:
        self._stopped = True
        self._not_before.clear()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    @property
    def store(self) -> Any:
        return self.relay.requests.store

    @staticmethod
    def _now() -> float:
        return time.time()

    # -- queueing (synchronous: no await between a store transaction and its kick)
    def enqueue_message(self, request_id: str, msg_id: int, backlog: bool = False) -> None:
        """A user message is stored `queued` (``backlog`` is stored with it): the worker takes it in its request's queue."""
        self.kick()

    def reserve_echo(self, request_id: str, msg_id: int) -> None:
        """A reply echo was stored `queued` in the reply's own transaction: its request's queue waits for `complete_echo`."""
        self._reserved.add((request_id, msg_id))

    def complete_echo(self, request_id: str, msg_id: int, *, conversation_id: str | None, delivery: str, reopened: bool, closed: bool | None) -> None:
        """``closed`` None: the reply was interrupted before it was known (a cancel or a store failure after `close()` may have committed): nothing is
        written, the stored close intent plus the request's state at send time decide (`_echo_event`)."""
        try:
            # the reply's transaction already stored conversation_id and reopened (`add_support_message`): this adds the outcome (and merges, so a
            # value that is only known now, `closed`, is not lost)
            self.store.set_echo_meta(request_id, msg_id, {"conversation_id": conversation_id, "delivery": delivery, "reopened": reopened, "closed": closed})
        finally:  # a failed store write must never leave the request's queue waiting for an echo that will not be completed
            self._reserved.discard((request_id, msg_id))
            self.kick()

    def recover(self) -> None:
        """Relay start. An event that was `sending` (the outcome is unknown) is resent (same delivery id: at least once); `retrying` keeps its
        persisted schedule (due ones go out at once); `queued` is sent in order (a flushed message keeps `backlog: true`; a user message accepted
        in bot mode is sent also when its request has been closed since). With no bot mode (no webhook, or no responsible operator) waiting user
        messages go to `hold` and waiting echoes are dropped. In bot mode the parked ones come back (`flush_hold`): every user message that was
        accepted in bot mode (closed requests included) and every `hold` message of an open request is queued again, oldest first, `backlog: true`."""
        st, now = self.store, self._now()
        resent = st.recover_bot_states(now)
        if resent:
            self.relay.audit("support_bot_recovered", resent=resent)
        self._park(now)  # the requests in agents mode (their pool has no responsible operator): nobody told them of these, so they hear of them now
        flushed = st.flush_hold(now, self.relay.notifier.enabled)  # the requests in bot mode get their parked messages back
        if flushed:
            self.relay.audit("support_bot_flushed", backlog=len(flushed))
        self.kick()

    # -- the schedule
    def retry_delay(self, attempts: int) -> float:
        """Seconds to wait after ``attempts`` attempts have returned (>= 1) before the next one: the in-call schedule of the Notifier
        (`RETRY_DELAYS_S`: 0, 10, 30 s), then `BOT_RETRY_EXTRA_S` (1, 2, 5, 15, 30 min), then `BOT_RETRY_REPEAT_S` (hourly)."""
        base = self.relay.notifier.retry_delays()
        if attempts < len(base):
            return float(base[attempts])
        k = attempts - len(base)
        return float(BOT_RETRY_EXTRA_S[k] if k < len(BOT_RETRY_EXTRA_S) else BOT_RETRY_REPEAT_S)

    # -- worker
    async def _run(self) -> None:
        try:
            while True:
                self._wake.clear()
                try:
                    wait = await self._step()
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 — the worker must survive
                    _LOG.exception("support bot worker failed")
                    wait = 5.0
                if wait > 0:
                    try:
                        await asyncio.wait_for(self._wake.wait(), wait)
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(0)  # always yield: a head that settles without awaiting must not freeze the relay's event loop
        finally:  # a clean shutdown: the attempts in flight are cancelled (their rows stay `sending`: resent at the next start)
            mine = dict(self._active)
            for t, _retry in mine.values():
                t.cancel()
            if mine:
                await asyncio.gather(*(t for t, _retry in mine.values()), return_exceptions=True)
            for rid, entry in mine.items():  # only our own entries: never a newer worker's
                if self._active.get(rid) is entry:
                    del self._active[rid]

    async def _step(self) -> float:
        """Start an attempt task for every due head that has a slot (heads of different requests run together; a request with an attempt in
        flight waits for it), recover rows left `sending` with no attempt in flight, and return the seconds until the next head is due."""
        st, now = self.store, self._now()
        self._park(now)  # requests whose pool is in agents mode: their waiting events go back to hold (a cheap check when there are none)
        wait = BOT_IDLE_MAX_S
        busy = len(self._active)
        busy_retries = sum(1 for _t, retry in self._active.values() if retry)
        retry_limit = max(1, BOT_MAX_CONCURRENT - BOT_FIRST_RESERVED)
        for row in st.bot_heads():
            rid = row["request_id"]
            if rid in self._active or (rid, row["id"]) in self._reserved:
                continue  # an attempt of this request is awaited, or an echo that is not complete yet: this request waits
            if row["bot_state"] == "sending":  # no attempt of ours is in flight: a store write failed after the attempt (see `_recover_stale`)
                wait = min(wait, self._recover_stale(row, now))
                continue
            hold_off = self._not_before.get(rid)
            if hold_off is not None:  # the store refused this request's last attempt: not before this time (never a hot loop)
                if hold_off > now:
                    wait = min(wait, hold_off - now)
                    continue
                del self._not_before[rid]
            # a row that was attempted before (a delivery id: a retry, a re-queued failed event, a parked message that comes back) is a retry for the
            # slot accounting: only a never-attempted event is a first attempt, and the slots kept for those are never taken by retries
            retry = row["bot_state"] == "retrying" or bool(row["bot_delivery_id"])
            due = row["bot_next_at"] if row["bot_state"] == "retrying" else None
            if due is not None and due > now:
                wait = min(wait, due - now)
                continue
            if busy >= BOT_MAX_CONCURRENT or (retry and busy_retries >= retry_limit):
                continue  # no slot for it (retries never take the slots kept for first attempts): a finished attempt wakes the worker
            task = asyncio.get_running_loop().create_task(self._attempt_task(row))
            self._active[rid] = (task, retry)
            task.add_done_callback(lambda t, r=rid: self._attempt_done(r, t))
            busy += 1
            busy_retries += retry
        return wait

    def _attempt_done(self, request_id: str, task: asyncio.Task[None]) -> None:
        if self._active.get(request_id, (None, False))[0] is task:
            del self._active[request_id]
        self._wake.set()

    async def _attempt_task(self, row: dict[str, Any]) -> None:
        try:
            await self._deliver(row)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — even the fallback store write failed: the row may be left `sending`, the worker recovers it
            _LOG.exception("support bot delivery state not stored for %s/%s", row["request_id"], row["id"])
            self._not_before[row["request_id"]] = self._now() + BOT_STORE_ERROR_S  # the row is still due: without this the worker would retry at once

    def _recover_stale(self, row: dict[str, Any], now: float) -> float:
        """A head that is `sending` while no attempt of this worker is in flight for its request: its attempt returned but the store refused
        both the result and the fallback (a double store failure). It is `retrying` again, with the SAME delivery id (one is made for a row that
        has none) and its first-attempt time (the 24 h horizon still counts), due after `BOT_STALE_RETRY_S`: a store that stays broken makes at most
        one write try per worker turn (5 s) and never an attempt per turn. Returns the seconds the worker may sleep."""
        try:
            done = self.store.update_delivery(row["request_id"], row["id"], "retrying", now, expect=("sending",),
                                              bot_delivery_id=row["bot_delivery_id"] or str(uuid.uuid4()), bot_first_at=row["bot_first_at"] or now,
                                              bot_next_at=now + BOT_STALE_RETRY_S)
        except Exception:  # noqa: BLE001 — the store is still broken: look again soon, not at once
            _LOG.exception("support bot could not recover %s/%s", row["request_id"], row["id"])
            return 5.0
        self._not_before.pop(row["request_id"], None)  # the store takes writes again: the recovered row is due by its own schedule
        if done:
            self.relay.audit("support_bot_recovered", resent=1, request_id=row["request_id"], msg_id=row["id"], stale=True)
        return BOT_STALE_RETRY_S

    def _park(self, now: float) -> None:
        """Agents mode (see `pending_to_hold`): waiting user messages are announced to the agents as in agents mode (those of open requests, and
        those of closed requests that were accepted in bot mode: nobody was told of them, they are not hidden)."""
        rows, dropped = self.store.pending_to_hold(now, self.relay.notifier.enabled)
        if dropped:
            self.relay.audit("support_reply_notice", result="dropped", count=dropped)
        for row in rows:
            self._tell_agents({"request_id": row["request_id"]}, row["id"])

    def _responsible_ids(self, req: dict[str, Any]) -> list[str]:
        """The responsible operators of the request's pool (those its events are for); empty for an orphan."""
        return self.relay.requests.responsible_ids_of_pc(req["pc_id"])

    async def _deliver(self, row: dict[str, Any]) -> None:
        """One attempt of the head event ``row`` (state `queued` or a `retrying` that is due), and the new state in the store. An unexpected
        error leaves a `retrying` event (due in 30 s), never one stuck in `sending`."""
        try:
            await self._attempt(row)
        except asyncio.CancelledError:
            raise  # stays `sending`: resent at the next start
        except Exception:  # noqa: BLE001 — one bad event must not stop the queue
            _LOG.exception("support bot delivery failed for %s/%s", row["request_id"], row["id"])
            now = self._now()
            cur = self.store.message(row["request_id"], row["id"]) or row  # the stored state: `_attempt` may have got as far as `sending`
            self.store.update_delivery(row["request_id"], row["id"], "retrying", now, expect=BOT_PENDING, bot_next_at=now + BOT_ERROR_RETRY_S,
                                       bot_first_at=cur.get("bot_first_at") or now)  # the 24 h horizon always exists, so a bad event cannot block its queue for good

    async def _attempt(self, row: dict[str, Any]) -> None:
        st, relay = self.store, self.relay
        rid, mid, user = row["request_id"], row["id"], row["sender"] == "user"
        now = self._now()
        req = st.get(rid)
        if req is None:  # purged under the event
            st.update_delivery(rid, mid, "failed", now, expect=BOT_PENDING, bot_next_at=None)
            return
        attempts = int(row["bot_attempts"] or 0)
        if row["bot_first_at"] and now > row["bot_first_at"] + BOT_HORIZON_S:  # the horizon ended while the relay was down
            self._finish(row, "failed", attempts, now)
            return
        ids = self._responsible_ids(req)
        if not relay.notifier.enabled or not ids:  # (the mode changed since `_step` looked: it parks everything at the next turn)
            self._park(now)
            return
        event = self._message_event(row, req, ids) if user else self._echo_event(row, req, ids)
        delivery_id = row["bot_delivery_id"] or str(uuid.uuid4())
        first = row["bot_first_at"] or now
        st.update_delivery(rid, mid, "sending", now, expect=BOT_PENDING, bot_delivery_id=delivery_id, bot_first_at=first, bot_next_at=None)
        outcome = await relay.notifier.attempt(event, delivery_id, attempts + 1)
        attempts += 1
        now = self._now()
        if outcome == "ok":
            self._finish(row, "sent", attempts, now)
        elif outcome == "final":  # a 4xx / 3xx answer: the receiver's final word; the request's queue moves on
            self._finish(row, "failed", attempts, now)
        else:
            delay = self.retry_delay(attempts)
            if now + delay > first + BOT_HORIZON_S:  # the next attempt would fall beyond 24 h from the first one
                self._finish(row, "failed", attempts, now)
            else:
                st.update_delivery(rid, mid, "retrying", now, expect=("sending",), bot_attempts=attempts, bot_next_at=now + delay)

    def _finish(self, row: dict[str, Any], state: str, attempts: int, now: float) -> None:
        self.store.update_delivery(row["request_id"], row["id"], state, now, expect=BOT_PENDING, bot_attempts=attempts, bot_next_at=None)
        self.relay.audit("support_message_notice" if row["sender"] == "user" else "support_reply_notice", request_id=row["request_id"], msg_id=row["id"],
                         result="ok" if state == "sent" else "failed", attempts=attempts)

    @staticmethod
    def _message_event(row: dict[str, Any], req: dict[str, Any], ids: list[str]) -> Event:
        request_id, msg_id = req["request_id"], row["id"]
        company = row.get("company") or ""
        full_name = row.get("full_name") or req["full_name"]
        pc, login = req["pc_name"], _plain(req["windows_login"], 80)
        who = display_text(full_name, 100) + (f" ({display_text(company, 100)})" if company else "")
        account = f", Windows account {display_text(login, 80)}" if login else ""
        text = f"PC {display_text(pc, 100)}{account}: message from {who}"  # typed words last: they cannot pass for the PC or the account
        return Event(EVENT_SUPPORT_MESSAGE, "-", "-", text[:2000], {
            "conversation_id": row["conversation_id"], "full_name": full_name, "company": company,  # the id stored with the message, never recomputed
            "pc": pc, "pc_id": req["pc_id"], "login": login, "request_id": request_id, "request_opened": msg_id == 1,
            "msg_id": msg_id, "message_id": f"{request_id}/{msg_id}", "message_text": row["text"], "message_at": _iso(row["at"]),
            "backlog": bool(row.get("bot_backlog")), "responsible_user_ids": ids})

    @staticmethod
    def _echo_event(row: dict[str, Any], req: dict[str, Any], ids: list[str]) -> Event:
        meta = json.loads(row.get("bot_meta") or "{}")
        author = {"kind": row["kind"], "user_id": row["author_id"], "name": row["operator"]}
        company = req.get("company") or ""
        who = display_text(req["full_name"], 100) + (f" ({display_text(company, 100)})" if company else "")
        # `closed` is final once `complete_echo` stored it; before that (a stop between the reply row and `complete_echo`) it is the close intent
        # stored with the row, true when the request IS closed now
        closed = bool(meta["closed"]) if "closed" in meta else bool(meta.get("close")) and req.get("state") == "closed"
        return Event(EVENT_SUPPORT_REPLY, "-", "-", f"{_plain(author['name'], 100)} (support) replied to {who}"[:2000], {
            "conversation_id": meta.get("conversation_id") or req.get("conversation_id"), "full_name": req["full_name"], "company": company,
            "pc": req["pc_name"], "pc_id": req["pc_id"], "request_id": req["request_id"], "msg_id": row["id"],
            "message_id": f"{req['request_id']}/{row['id']}", "reply_id": row.get("reply_id"), "reply_text": row["text"],
            "reply_at": _iso(row["at"]), "author": author, "delivery": meta.get("delivery") or "queued", "reopened": bool(meta.get("reopened")),
            "closed": closed, "responsible_user_ids": ids})

    def _tell_agents(self, req: dict[str, Any], msg_id: int) -> None:
        mgr = self.relay.requests
        req = self.store.get(req["request_id"]) or req
        pushed = 0
        try:
            pushed = mgr.publish("opened" if msg_id == 1 else "message", req, msg_id)
        except Exception:  # noqa: BLE001
            _LOG.exception("support request publish failed for %s", req["request_id"])
        try:
            mgr._notice(req, msg_id == 1, pushed)
        except Exception:  # noqa: BLE001
            _LOG.exception("support request notice failed for %s", req["request_id"])
        try:
            mgr._changed()
        except Exception:  # noqa: BLE001
            _LOG.exception("support request change signal failed")


def _plain(text: Any, limit: int) -> str:
    return _CTRL.sub(" ", str(text or ""))[:limit].strip()


# -- POST /bot/reply -----------------------------------------------------------------------------------------------------------

def _json(body: Any, status: int = 200, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers={**_NOSTORE, **(headers or {})})


def _err(code: str, status: int, detail: str = "", headers: dict[str, str] | None = None) -> JSONResponse:
    return _json({"error": code, **({"error_description": detail} if detail else {})}, status, headers)


def _gateway_gate(request: Request) -> JSONResponse | None:
    """A reply under a gateway identity: only an operator identity token (no signature, no delegated token), single-use, at most 60 s long, never one that
    was seen on push. None when it verified (``request.state.principal`` is the (user, agent) of the token), else the refusal."""
    r = request.app.state.relay
    if header_values(request.headers, SIGNATURE_HEADER) or header_values(request.headers, DELEGATED_TOKEN_HEADER):
        failed: JSONResponse = gate.refusal("token_not_allowed")  # /bot/reply takes an operator token and nothing else
    else:
        auth = gate.verify(request, b"", use=USE_REPLY)
        if not isinstance(auth, JSONResponse):  # verified: served at once, never touches the failure limiter
            pool = r.store.pool_by_agent(auth.token.agent_id)
            if pool is not None and pool["state"] != "active":  # a closed or suspended pool does not take the bot's replies
                code = "pool_closed" if pool["state"] == "closed" else "pool_suspended"
                r.audit("gateway_refused", reason=code, ip=r.client_ip(request), agent_id=auth.token.agent_id)
                return gate.refusal(code, error=code)
            return gate.ended_principal_refusal(request, auth.token)  # like the pool's refusal, not a failed attempt
        failed = auth
    if failed.status_code >= 500:  # the relay's own trouble (a full replay store), not a failed attempt of the caller's address
        return failed
    ip, key, limiter = r.client_ip(request), rate_key(r.client_ip(request)), r.bot_fail_limiter
    if limiter.blocked(key):
        r.audit("bot_auth_refused", ip=ip, reason="rate_limited")
        return _err("too_many_requests", 429, "too many failed attempts", {"Retry-After": str(BOT_RETRY_AFTER_S)})
    limiter.hit(key)
    return failed


def _gate(request: Request) -> JSONResponse | None:
    """None when the caller may reply, else the refusal. Two ways in, never mixed: the bot token (mode `bearer`; in mode `gateway` it is a 401) or an operator
    identity token (mode `gateway`); a request with any gateway header is never checked as a bot-token one. Off (404) while `bot_token` is empty
    and gateway mode is off. Only a missing or wrong credential counts against the client address (10 per 10 minutes, then 429); a valid
    one is served at once and never touches the limiter."""
    r = request.app.state.relay
    routed = gate.route(request)
    if isinstance(routed, JSONResponse):
        return routed
    if routed == gate.ROUTE_GATEWAY:
        return _gateway_gate(request)
    expected = r.settings.bot_token
    if not expected:
        return _json({"error": "not_found"}, 404)
    ip = r.client_ip(request)
    reason = "missing"
    try:
        token = bearer_token(request)
        reason = "invalid"
        # fixed-length digests: the comparison does not depend on how much of the token matched
        if len(token) <= MAX_BOT_TOKEN_LEN and hmac.compare_digest(hashlib.sha256(token.encode("utf-8", "replace")).digest(),
                                                                    hashlib.sha256(expected.encode("utf-8")).digest()):
            return None
    except AuthError:
        pass
    key, limiter = rate_key(ip), r.bot_fail_limiter
    if limiter.blocked(key):
        r.audit("bot_auth_refused", ip=ip, reason="rate_limited")
        return _err("too_many_requests", 429, "too many failed attempts", {"Retry-After": str(BOT_RETRY_AFTER_S)})
    limiter.hit(key)
    r.audit("bot_auth_refused", ip=ip, reason=reason)
    return _json({"error": "unauthorized"}, 401, {"WWW-Authenticate": challenge()})


_STATUS = {"text_invalid": 400, "text_too_long": 400, "not_responsible": 403, "unknown_conversation": 404, "reply_id_conflict": 409,
           "conversation_ambiguous": 409, "conversation_closed": 409, "rate_limited": 429, "journal_failed": 503, "store_failed": 503}


@router.post("/bot/reply")
async def bot_reply(request: Request) -> JSONResponse:
    if (refusal := _gate(request)) is not None:
        return refusal
    r = request.app.state.relay
    try:
        raw = await read_limited(request, BOT_BODY_MAX)
    except BodyTooLarge:
        return _err("payload_too_large", 413, headers=CLOSE)
    except BodyTimeout:
        return _err("request_timeout", 408, headers=CLOSE)
    except BadContentLength:
        return _err("invalid_request", 400, "bad Content-Length")
    data = json_object(raw)
    if data is None:
        return _err("invalid_request", 400, "expected a JSON object")
    reply_id, conv, op = data.get("reply_id"), data.get("conversation_id"), data.get("operator")
    if not isinstance(reply_id, str) or not REPLY_ID_RE.fullmatch(reply_id):
        return _err("invalid_request", 400, "reply_id must be 1..128 characters of [A-Za-z0-9._:-]")
    if not isinstance(conv, str) or not CONVERSATION_RE.fullmatch(conv):
        return _err("invalid_request", 400, "conversation_id is not a conversation id (cv_ + 20 hex characters)")
    if not isinstance(op, dict) or not isinstance(op.get("user_id"), str) or not USER_ID_RE.fullmatch(op["user_id"]):
        return _err("invalid_request", 400, "operator.user_id is required (letters, digits, . _ : @ -, at most 128)")
    op = {**op, "user_id": normalize_user_id(op["user_id"])}  # a uuid compares in lower case (the identity token's canonical form, the stored list)
    try:
        name = clean_name(op.get("name"), "operator.name")
    except ValueError as exc:
        return _err("invalid_request", 400, str(exc))
    try:
        text = check_text(data.get("text"))
    except RequestError as exc:
        return _err(exc.code, 400, exc.message)
    principal = getattr(request.state, "principal", None)
    agent_id = ""
    aliases: tuple[str, ...] = ()
    if principal is not None and principal.is_gateway:  # a gateway reply: the operator is the token's user, the pool the token's agent
        if op["user_id"] != principal.user:
            r.audit("bot_reply_refused", reply_id=reply_id, conversation_id=conv, user=op["user_id"], error="operator_mismatch")
            return _err("operator_mismatch", 403, "operator.user_id is not the user of the identity token")
        agent_id = principal.agent_id
        aliases = tuple(getattr(request.state, "user_aliases", ()))
    try:
        body = await r.requests.bot_reply(reply_id=reply_id, conversation_id=conv, user_id=op["user_id"], op_name=name, text=text, agent_id=agent_id,
                                          user_aliases=aliases)
    except RequestError as exc:
        status = _STATUS.get(exc.code, 400)
        if exc.code in ("journal_failed", "store_failed"):
            r.log.error("bot reply failed: %s", exc.code)
        r.audit("bot_reply_refused", reply_id=reply_id, conversation_id=conv, user=op["user_id"], error=exc.code)
        return _err(exc.code, status, exc.message, {"Retry-After": str(exc.retry_after)} if exc.code == "rate_limited" and exc.retry_after else None)
    except Exception:  # noqa: BLE001 — never a stack trace to the caller
        r.log.exception("bot reply failed for %r", log_text(reply_id))
        return _err("store_failed", 503, "the relay failed; retry with the same reply_id")
    r.audit("bot_reply", reply_id=reply_id, conversation_id=conv, user=op["user_id"], request_id=body["request_id"], msg_id=body["msg_id"],
            delivery=body["delivery"], reopened=body["reopened"], duplicate=body["duplicate"], **({"agent_id": agent_id} if agent_id else {}))
    return _json(body)
