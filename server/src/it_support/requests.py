# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Support requests (PROTOCOL.md "Support requests (PC user <-> support)", section A "Support requests", section H `support_request*`).

The PC user of an installed PC writes to support from the tray at any time; the first message opens a request that every agent can see
(MCP tools and the resources `it-support://requests`, `it-support://request/<id>`) and answer. Nothing here reaches a viewer.

Store: `support.sqlite3` (tables `support_requests`, `support_request_messages`, `support_request_cmids`, `support_conversation_owners`
(written by `state.py` only); a global change cursor in `meta`).
The user's text may hold a password: it lives in the store only. The journal (fail closed, written BEFORE anything is stored or delivered,
session field `-`) keeps its length only; the log and the webhook never carry it."""
from __future__ import annotations

import asyncio
import collections
import hashlib
import json
import logging
import math
import re
import secrets
import sqlite3
import time
import uuid
from typing import Any

from . import mcp_push
from .auth import Operator
from .conversation import conversation_id as make_conversation_id
from .journal import JournalError, quote_value
from .notify import EVENT_SUPPORT_REQUEST, Event
from .state import ANY_POOL, is_quick
from .pcnames import shown_name
from .surrogates import has_surrogate
from .targets import MAX_LOGIN, SID_RE  # defined there: targets.py imports nothing, so tunnel.py can use it too
from .tunnel import TunnelClosed
from ._vendor.untrusted import new_marker_id, wrap_untrusted

LIST_URI = "it-support://requests"
URI_PREFIX = "it-support://request/"
PROVIDER_PREFIX = "it-support://request"  # covers both URIs; can_read accepts only the two exact forms
REQUEST_URI_RE = re.compile(r"it-support://request/(rq_[0-9a-f]{20})")
_CTRL_ANY = re.compile(r"[\x00-\x1f\x7f]")
_UUID_SHAPE = re.compile(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")


def normalize_user_id(user_id: str) -> str:
    """An operator-bot user id as it is stored and compared: a uuid in lower case (uuids compare case-insensitively, the contract's canonical form
    is lower case), anything else (a Telegram id, tg:123) exactly as typed."""
    return user_id.lower() if _UUID_SHAPE.fullmatch(user_id) else user_id
_CTRL_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")  # every control character except \t \n \r
CAPABILITY = "support"
MAX_TEXT = 4000
MAX_NAME = 100
MAX_COMPANY = 100
NOTICE_PREVIEW_CHARS = 300
# start or end formatting in Markdown and in the Markdown and HTML modes of Telegram; `\` escapes there
_TEXT_MARKUP = frozenset("\\`*_~[]()<>|")
TEXT_SUBSTITUTE = "\u00b7"  # a middle dot: visible, and no format gives it a meaning
BOT_REPLY_TTL_S = 7 * 86400.0
CMID_TTL_S = 24 * 3600.0
THREAD_MESSAGES = 50
THREAD_CLOSED_WINDOW_S = 24 * 3600.0
LIST_MAX = 200
# the long-run limit of one user's messages, next to `request_rate_per_min`: an allowance per (PC, SID), refilled continuously
LONG_RUN_MESSAGES = 200
LONG_RUN_REFILL_S = 60.0  # seconds that give one message back
REPLY_TIMEOUT_S = 10.0
WAITING_NOTICE_EVERY_S = 3600.0
SWEEP_EVERY_S = 30.0
PREVIEW_CHARS = 120
RESPONSIBLES_NOTICE = "Set the responsible operators for support requests (support_responsible_add): until then requests only accumulate"
BOT_PENDING = ("queued", "sending", "retrying")  # delivery states of an event that still has to reach the operator bot
RESPONSIBLES_MISSING_META = "it-support/responsibles_missing"
EVENTS = {"opened": "request_opened", "message": "request_message", "reply": "request_reply", "closed": "request_closed"}
_LOG = logging.getLogger("support")


class RequestError(Exception):
    """A refusal with a stable code: `unknown_request`, `request_closed`, `text_invalid`, `text_too_long`, `journal_failed`, ..."""

    def __init__(self, code: str, message: str = "", retry_after: int | None = None) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.retry_after = retry_after


def _iso(ts: float | None) -> str | None:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)) if ts else None


def _plain(text: Any, limit: int) -> str:
    return _CTRL_ANY.sub(" ", str(text or ""))[:limit].strip()


def sha16(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def preview_text(text: str, limit: int = NOTICE_PREVIEW_CHARS) -> str:
    """A user's text as one plain line: control characters become spaces, whitespace is collapsed, cut to ``limit`` characters + an ellipsis."""
    t = " ".join(_CTRL_ANY.sub(" ", str(text or "")).split())
    return t[:limit] + "…" if len(t) > limit else t


def display_text(value: Any, limit: int) -> str:
    """A value that comes from a PC (a typed name, the PC name, the Windows account, a quoted message) as it stands in the `text` of a support notice: one
    line, at most ``limit`` characters. A markup or non-printable character is shown as `·`, never removed; white space is a space. The exact value is in
    the event's fields."""
    return "".join(" " if ch.isspace() else TEXT_SUBSTITUTE if ch in _TEXT_MARKUP or not ch.isprintable() else ch for ch in str(value or "")[:limit])


def client_label(company: str, full_name: str) -> str:
    """`<company> (<full name>)`, or the full name alone when the company is empty, both as `display_text` shows them."""
    name, comp = display_text(full_name, MAX_NAME), display_text(company, MAX_COMPANY)
    return f"{comp} ({name})" if comp else name


def notice_text(company: str, full_name: str, preview: str) -> str:
    """The notice of agents mode (no responsible operators set), https://abt.nz/it-support/en/docs/notifications/ "Support bot"."""
    quoted = display_text(preview, NOTICE_PREVIEW_CHARS + 1)  # + 1: the ellipsis of `preview_text`
    return f"New request from client {client_label(company, full_name)}: {quoted}. Set the responsible operators for support requests"


def request_uri(request_id: str) -> str:
    return f"{URI_PREFIX}{request_id}"


def check_text(raw: Any) -> str:
    """The message text as stored: 1..4000 characters with something printable in it, no NUL, no control characters but \\t \\n \\r,
    no surrogate code points (they cannot be encoded to UTF-8)."""
    if not isinstance(raw, str) or not raw.strip() or _CTRL_TEXT.search(raw) or has_surrogate(raw):
        raise RequestError("text_invalid", "text must be 1..4000 characters without control characters or surrogate code points")
    if len(raw) > MAX_TEXT:
        raise RequestError("text_too_long", f"text is longer than {MAX_TEXT} characters")
    return raw


class RequestStore:
    """The sqlite side (on the relay's own `support.sqlite3` connection and lock). Synchronous."""

    def __init__(self, store: Any, ring: int) -> None:
        self._s = store
        self._db = store._db
        self._lock = store._lock
        self.ring = max(1, ring)

    # -- cursor
    def cursor(self, pool_id: Any = ANY_POOL) -> int:
        """The change cursor: global (the bearer operator's, default) or one pool's (``pool_id``, a gateway principal's)."""
        return self._s.request_cursor(pool_id)

    def pool_of_request(self, request_id: str) -> str | None:
        """The pool of the request's PC now (None: an orphan, a PC without a pool, an unknown request)."""
        with self._lock:
            row = self._db.execute("SELECT c.pool_id FROM support_requests r JOIN pcs c ON c.pc_id=r.pc_id WHERE r.request_id=?", (request_id,)).fetchone()
        return row["pool_id"] if row else None

    def bump(self, request_id: str | None = None) -> None:
        """The queue changed (``request_id``'s pool, when known, sees its own cursor move too)."""
        with self._lock:
            self._s.request_cursor_bump([self.pool_of_request(request_id)] if request_id else [])

    # -- reads
    def get(self, request_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM support_requests WHERE request_id=?", (request_id,)).fetchone()
        return dict(row) if row else None

    def open_for(self, pc_id: str, sid: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM support_requests WHERE pc_id=? AND user_sid=? AND state='open'", (pc_id, sid)).fetchone()
        return dict(row) if row else None

    def latest_closed(self, pc_id: str, sid: str, since: float) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM support_requests WHERE pc_id=? AND user_sid=? AND state='closed' AND closed_at>=? "
                                   "ORDER BY closed_at DESC, created_at DESC LIMIT 1", (pc_id, sid, since)).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _in_pool(pool_id: Any, column: str = "pc_id") -> tuple[str, list[Any]]:
        """A WHERE fragment (and its arguments) that limits requests to the PCs of ``pool_id`` (ANY_POOL: no limit; None: PCs without a pool)."""
        if pool_id is ANY_POOL:
            return "1", []
        return f"{column} IN (SELECT pc_id FROM pcs WHERE pool_id IS ?)", [pool_id]

    def count_open(self, pc_id: str | None = None, pool_id: Any = ANY_POOL) -> int:
        frag, args = self._in_pool(pool_id)
        with self._lock:
            if pc_id is None:
                return self._db.execute(f"SELECT COUNT(*) FROM support_requests WHERE state='open' AND {frag}", args).fetchone()[0]
            return self._db.execute("SELECT COUNT(*) FROM support_requests WHERE state='open' AND pc_id=?", (pc_id,)).fetchone()[0]

    def count_awaiting(self, pool_id: Any = ANY_POOL) -> int:
        frag, args = self._in_pool(pool_id)
        with self._lock:
            return self._db.execute(f"SELECT COUNT(*) FROM support_requests WHERE state='open' AND last_from='user' AND {frag}", args).fetchone()[0]

    _PARKED_SQL = ("SELECT 1 FROM support_request_messages m WHERE m.request_id={rid} AND m.sender='user' AND m.bot_state='hold' AND m.bot_accepted=1")

    def has_parked(self, request_id: str) -> bool:
        """A parked bot-mode user message (`hold`, `bot_accepted=1`) waits in the request: it comes back with bot mode, closed request or not."""
        with self._lock:
            return self._db.execute(self._PARKED_SQL.format(rid="?") + " LIMIT 1", (request_id,)).fetchone() is not None

    def select(self, *, state: str = "open", pc_id: str | None = None, awaiting: bool | None = None, limit: int = 50,
               include_parked: bool = False, pool_id: Any = ANY_POOL) -> list[dict[str, Any]]:
        """``include_parked`` (agents mode): with ``state='open'`` also the CLOSED requests that hold a parked bot-mode message (`has_parked`).
        ``pool_id`` limits the list to the requests of one pool's PCs (ANY_POOL: all, the bearer's global view; None: PCs without a pool)."""
        where, args = [], []
        if pool_id is not ANY_POOL:
            frag, pargs = self._in_pool(pool_id)
            where.append(frag); args += pargs
        if state == "open" and include_parked:
            where.append("(state='open' OR EXISTS(" + self._PARKED_SQL.format(rid="support_requests.request_id") + "))")
        elif state != "all":
            where.append("state=?"); args.append(state)
        if pc_id:
            where.append("pc_id=?"); args.append(pc_id)
        if awaiting is True:
            where.append("state='open' AND last_from='user'")
        elif awaiting is False:
            where.append("NOT (state='open' AND last_from='user')")
        sql = "SELECT * FROM support_requests" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY updated_at DESC, created_at DESC LIMIT ?"
        with self._lock:
            rows = self._db.execute(sql, (*args, max(1, limit))).fetchall()
        return [dict(r) for r in rows]

    def open_requests(self, pc_id: str | None = None) -> list[dict[str, Any]]:
        return self.select(state="open", pc_id=pc_id, limit=1_000_000)

    def messages(self, request_id: str, after_id: int = 0, last: int | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if last is not None:
                rows = self._db.execute("SELECT * FROM (SELECT * FROM support_request_messages WHERE request_id=? AND id>? ORDER BY id DESC LIMIT ?) ORDER BY id",
                                        (request_id, after_id, last)).fetchall()
            else:
                rows = self._db.execute("SELECT * FROM support_request_messages WHERE request_id=? AND id>? ORDER BY id", (request_id, after_id)).fetchall()
        return [dict(r) for r in rows]

    def unread(self, req: dict[str, Any]) -> int:
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM support_request_messages WHERE request_id=? AND sender='user' AND id>?",
                                    (req["request_id"], req["seen_upto"])).fetchone()[0]

    def last_text(self, request_id: str) -> str:
        with self._lock:
            row = self._db.execute("SELECT text FROM support_request_messages WHERE request_id=? ORDER BY id DESC LIMIT 1", (request_id,)).fetchone()
        return row["text"] if row else ""

    def last_user_text(self, request_id: str) -> str:
        with self._lock:
            row = self._db.execute("SELECT text FROM support_request_messages WHERE request_id=? AND sender='user' ORDER BY id DESC LIMIT 1", (request_id,)).fetchone()
        return row["text"] if row else ""

    def last_user_id(self, request_id: str) -> int:
        with self._lock:
            row = self._db.execute("SELECT MAX(id) AS m FROM support_request_messages WHERE request_id=? AND sender='user'", (request_id,)).fetchone()
        return int(row["m"] or 0)

    def message(self, request_id: str, msg_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM support_request_messages WHERE request_id=? AND id=?", (request_id, msg_id)).fetchone()
        return dict(row) if row else None

    def old_conversation_owners(self, conversation_id: str, pool_id: Any = ANY_POOL) -> list[tuple[str, str]]:
        """Who had this conversation id of the time before ids named the PC and the Windows account: (pc_id, SID) of each. Empty: not a recorded
        id of that time. More than one: the id does not say who is meant. ``pool_id``: only the owners whose PC is in the pool now."""
        frag, pargs = self._in_pool(pool_id)
        with self._lock:
            rows = self._db.execute(f"SELECT pc_id, user_sid FROM support_conversation_owners WHERE conversation_id=? AND {frag} ORDER BY pc_id, user_sid",
                                    (conversation_id, *pargs)).fetchall()
        return [(r["pc_id"], r["user_sid"]) for r in rows]

    def latest_for_conversation(self, conversation_id: str, pool_id: Any = ANY_POOL) -> dict[str, Any] | None:
        """The request a bot reply in the topic ``conversation_id`` belongs to. An id from before the upgrade is resolved by the record of its owners,
        never by the requests that are left: one owner = that account's open request, else its latest; several = None.
        A current id names one Windows account of one PC: among the requests that were ever typed with it (`support_request_convs`, which the ring
        never trims: after a rename X -> Y the old topic X still finds its request), an open one first, then the one whose such message is newest.
        Only rows marked `names_account` count, so an earlier id that is not recorded (stored after a downgrade) finds nothing.
        ``pool_id`` limits the search to the requests of one pool's PCs (ANY_POOL: the bearer bot's global search)."""
        owners = self.old_conversation_owners(conversation_id, pool_id)
        if len(owners) > 1:
            return None  # the caller tells this refusal apart with `old_conversation_owners`
        if owners:  # an id from before the upgrade: that user's request, whatever id it carries now
            with self._lock:
                row = self._db.execute("SELECT * FROM support_requests WHERE pc_id=? AND user_sid=? "
                                       "ORDER BY (state='open') DESC, updated_at DESC, created_at DESC LIMIT 1", owners[0]).fetchone()
            return dict(row) if row else None
        frag, pargs = self._in_pool(pool_id, "r.pc_id")
        with self._lock:
            row = self._db.execute(
                "SELECT r.* FROM support_requests r JOIN support_request_convs v ON v.request_id=r.request_id "
                f"WHERE v.conversation_id=? AND v.names_account=1 AND {frag} "
                "ORDER BY (r.state='open') DESC, v.last_at DESC, r.created_at DESC LIMIT 1", (conversation_id, *pargs)).fetchone()
        return dict(row) if row else None

    def bot_reply(self, reply_id: str, pool_id: str | None = None) -> dict[str, Any] | None:
        """The stored idempotency record of a bot reply, keyed by (pool, reply_id); ``pool_id`` None = the bearer's global key space."""
        with self._lock:
            row = self._db.execute("SELECT * FROM support_bot_replies WHERE reply_id=? AND pool_id IS ?", (reply_id, pool_id)).fetchone()
        return dict(row) if row else None

    def responsibles(self, pool_id: str | None = None) -> list[dict[str, Any]]:
        """The responsible operators of a pool; ``pool_id`` None = the global list (the bearer's, and of PCs without a pool)."""
        with self._lock:
            rows = self._db.execute("SELECT user_id, name, added_at, added_by FROM support_responsibles WHERE pool_id IS ? ORDER BY added_at, user_id",
                                    (pool_id,)).fetchall()
        return [dict(r) for r in rows]

    def bot_pool_of_pc(self, pc_id: str) -> tuple[bool, str | None]:
        """``(bot_possible, pool_id)`` for a PC: its pool's responsibles decide its bot mode; a PC without a pool uses the global list, except an
        ORPHAN (a closed pool's PC), which is always agents mode."""
        with self._lock:
            row = self._db.execute("SELECT pool_id, former_agent_id FROM pcs WHERE pc_id=?", (pc_id,)).fetchone()
        if row is None:
            return True, None
        return not (row["pool_id"] is None and row["former_agent_id"] is not None), row["pool_id"]

    def bot_messages(self, states: tuple[str, ...], open_only: bool = False) -> list[dict[str, Any]]:
        """User messages in one of the bot states, ordered by (at, request_id, id)."""
        marks = ",".join("?" * len(states))
        sql = (f"SELECT m.* FROM support_request_messages m JOIN support_requests r ON r.request_id=m.request_id WHERE m.sender='user' AND m.bot_state IN ({marks})"
               + (" AND r.state='open'" if open_only else "") + " ORDER BY m.at, m.request_id, m.id")
        with self._lock:
            rows = self._db.execute(sql, states).fetchall()
        return [dict(r) for r in rows]

    def bot_count(self, state: str, pool_id: Any = ANY_POOL) -> int:
        """Events (user messages and reply echoes) of OPEN requests in the bot state ``state``; for `hold` also the parked messages of closed
        requests (`bot_accepted`: accepted in bot mode, they come back with bot mode, so they are not hidden). ``pool_id``: see `select`."""
        frag, args = self._in_pool(pool_id, "r.pc_id")
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM support_request_messages m JOIN support_requests r ON r.request_id=m.request_id "
                                    f"WHERE m.bot_state=? AND (r.state='open' OR (m.bot_state='hold' AND m.bot_accepted=1)) AND {frag}", (state, *args)).fetchone()[0]

    def bot_heads(self) -> list[dict[str, Any]]:
        """The head of every request's delivery queue: its pending event (`queued`, `sending`, `retrying`; user messages and reply echoes in ONE
        queue) with the lowest msg id. Ordered by when it is due (`bot_next_at` of a retry, else when it was queued), then (at, request_id, id)."""
        marks = ",".join("?" * len(BOT_PENDING))
        sql = (f"SELECT m.* FROM support_request_messages m WHERE m.bot_state IN ({marks}) AND m.id=(SELECT MIN(x.id) FROM support_request_messages x "
               f"WHERE x.request_id=m.request_id AND x.bot_state IN ({marks})) ORDER BY COALESCE(m.bot_next_at, m.bot_at), m.at, m.request_id, m.id")
        with self._lock:
            rows = self._db.execute(sql, BOT_PENDING + BOT_PENDING).fetchall()
        return [dict(r) for r in rows]

    def cmid_ack(self, pc_id: str, sid: str, cmid: str, now: float) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT ack_json FROM support_request_cmids WHERE pc_id=? AND user_sid=? AND cmid=? AND at>?", (pc_id, sid, cmid, now - CMID_TTL_S)).fetchone()
        return json.loads(row["ack_json"]) if row else None

    # -- writes (each is one transaction)
    def _tx(self, fn):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                out = fn()
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")
            return out

    def _trim(self, request_id: str, last_id: int) -> None:
        self._db.execute("DELETE FROM support_request_messages WHERE request_id=? AND id<=?", (request_id, last_id - self.ring))

    def add_user_message(self, *, request_id: str, opened: bool, pc_id: str, pc_name: str, sid: str, login: str, full_name: str,
                         text: str, cmid: str, now: float, ack: dict[str, Any], company: str = "", bot_enabled: bool = False) -> dict[str, Any]:
        """Open the request (when ``opened``) and store one user message with its cmid row; returns ``{id, bot_state}``.
        ``bot_state`` is decided in this transaction: `queued` when ``bot_enabled`` and a responsible operator is set (the caller must
        enqueue it for the bot; the row also gets `bot_accepted=1`: accepted in bot mode, and so always sent, even after its request closed),
        else `hold` (`bot_accepted` NULL: accepted in agents mode)."""
        conv = make_conversation_id(pc_id, sid, company, full_name)

        def go() -> dict[str, Any]:
            if opened:
                self._db.execute("INSERT INTO support_requests(request_id,pc_id,pc_name,user_sid,windows_login,full_name,state,created_at,updated_at,"
                                 "last_msg_id,last_from,company,conversation_id) VALUES(?,?,?,?,?,?,'open',?,?,0,NULL,?,?)",
                                 (request_id, pc_id, pc_name, sid, login, full_name, now, now, company, conv))
            last = self._db.execute("SELECT last_msg_id FROM support_requests WHERE request_id=?", (request_id,)).fetchone()["last_msg_id"] + 1
            pcrow = self._db.execute("SELECT pool_id, former_agent_id FROM pcs WHERE pc_id=?", (pc_id,)).fetchone()
            pool_id = pcrow["pool_id"] if pcrow else None
            orphan = pcrow is not None and pcrow["pool_id"] is None and pcrow["former_agent_id"] is not None  # a closed pool's PC: agents mode
            queued = bot_enabled and not orphan and self._db.execute("SELECT 1 FROM support_responsibles WHERE pool_id IS ? LIMIT 1", (pool_id,)).fetchone() is not None
            state = "queued" if queued else "hold"
            self._db.execute("INSERT INTO support_request_messages(request_id,id,sender,text,at,full_name,cmid,company,bot_state,bot_at,conversation_id,bot_accepted) "
                             "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (request_id, last, "user", text, now, full_name, cmid, company, state, now, conv, 1 if queued else None))
            self._db.execute("UPDATE support_requests SET last_msg_id=?, last_from='user', updated_at=?, full_name=?, windows_login=?, company=?, conversation_id=? WHERE request_id=?",
                             (last, now, full_name, login, company, conv, request_id))
            self._trim(request_id, last)
            self._db.execute("INSERT INTO support_request_convs(request_id,conversation_id,last_at,names_account) VALUES(?,?,?,1) "  # every id the request was typed with: the ring never trims it
                             "ON CONFLICT(request_id,conversation_id) DO UPDATE SET last_at=excluded.last_at", (request_id, conv, now))
            self._db.execute("INSERT OR REPLACE INTO support_request_cmids(pc_id,user_sid,cmid,at,ack_json) VALUES(?,?,?,?,?)",
                             (pc_id, sid, cmid, now, json.dumps({**ack, "msg_id": last})))
            self._db.execute("DELETE FROM support_request_cmids WHERE at<?", (now - CMID_TTL_S,))
            self._s.request_cursor_bump([pool_id])
            return {"id": last, "bot_state": state}
        return self._tx(go)

    def add_support_message(self, request_id: str, *, text: str, operator: str, kind: str, now: float, author_id: str | None = None,
                            reply_id: str | None = None, reply_record: dict[str, Any] | None = None, reopen: bool = False,
                            echo: bool = False, echo_meta: dict[str, Any] | None = None) -> dict[str, Any]:
        """Store one support message. ``echo``: it is also queued for the operator bot (`bot_state` `queued`, in the same transaction, so it
        takes its place in the request's delivery queue by msg id); ``echo_meta`` (`conversation_id`, `reopened`, `close` (the reply's close intent): what is known when the reply is
        stored) is written to `bot_meta` in that transaction, so a failed `set_echo_meta` afterwards still leaves an echo with the right topic. ``reply_record`` (the bot endpoint's idempotency row: reply_id, conversation_id, user_id, text_sha,
        result) is written in the SAME transaction; its stored result gets request_id, msg_id, at and ``delivery: queued``. ``reopen``: the
        request is reopened in that transaction too (a closed one only; ``ValueError`` and nothing written when it is not closed any more); with ``echo``
        the request's `hold` user messages (accepted in agents mode while it was open, then it was closed) are queued in that transaction, ahead of the echo."""
        def go() -> dict[str, Any]:
            if reopen:
                if self._db.execute("UPDATE support_requests SET state='open', closed_at=NULL, close_reason=NULL, closed_by=NULL WHERE request_id=? AND state='closed'",
                                    (request_id,)).rowcount == 0:
                    raise ValueError("not closed")
                if echo:  # bot mode and the request is open again: its parked user messages (older msg ids) go out BEFORE this echo, never after a later one
                    self._flush_hold(now, request_id)
            last = self._db.execute("SELECT last_msg_id FROM support_requests WHERE request_id=?", (request_id,)).fetchone()["last_msg_id"] + 1
            self._db.execute("INSERT INTO support_request_messages(request_id,id,sender,text,at,operator,kind,shown,author_id,reply_id,bot_state,bot_at,bot_meta) VALUES(?,?,?,?,?,?,?,0,?,?,?,?,?)",
                             (request_id, last, "support", text, now, operator, kind, author_id, reply_id, "queued" if echo else None, now if echo else None,
                              json.dumps(echo_meta or {}) if echo else None))
            self._db.execute("UPDATE support_requests SET last_msg_id=?, last_from='support', updated_at=? WHERE request_id=?", (last, now, request_id))
            self._trim(request_id, last)
            if reply_record is not None:
                result = {**reply_record["result"], "request_id": request_id, "msg_id": last, "at": _iso(now), "delivery": "queued"}
                self._db.execute("INSERT INTO support_bot_replies(reply_id,conversation_id,user_id,text_sha,request_id,msg_id,result_json,at,pool_id) VALUES(?,?,?,?,?,?,?,?,?)",
                                 (reply_record["reply_id"], reply_record["conversation_id"], reply_record["user_id"], reply_record["text_sha"], request_id, last,
                                  json.dumps(result), now, reply_record.get("pool_id")))
            self.bump(request_id)
            return {"id": last, "at": now}
        return self._tx(go)

    def set_bot_reply_delivery(self, reply_id: str, delivery: str, pool_id: str | None = None) -> None:
        with self._lock:
            row = self._db.execute("SELECT result_json FROM support_bot_replies WHERE reply_id=? AND pool_id IS ?", (reply_id, pool_id)).fetchone()
            if row is not None:
                self._db.execute("UPDATE support_bot_replies SET result_json=? WHERE reply_id=? AND pool_id IS ?",
                                 (json.dumps({**json.loads(row["result_json"]), "delivery": delivery}), reply_id, pool_id))

    def set_bot_state(self, request_id: str, msg_id: int, state: str, now: float, *, expect: tuple[str, ...] | None = None) -> bool:
        """Move a user message to a bot state (only from one of ``expect`` when given). True when a row changed."""
        sql, args = "UPDATE support_request_messages SET bot_state=?, bot_at=? WHERE request_id=? AND id=? AND sender='user'", [state, now, request_id, msg_id]
        if expect:
            sql += f" AND bot_state IN ({','.join('?' * len(expect))})"
            args += list(expect)
        with self._lock:
            return self._db.execute(sql, args).rowcount > 0

    def update_delivery(self, request_id: str, msg_id: int, state: str, now: float, *, expect: tuple[str, ...] | None = None, **cols: Any) -> bool:
        """Move an event (a user message or a reply echo) to a delivery state and set the given delivery columns (`bot_delivery_id`,
        `bot_first_at`, `bot_next_at`, `bot_attempts`). Only from one of ``expect`` when given. True when a row changed."""
        assert set(cols) <= {"bot_delivery_id", "bot_first_at", "bot_next_at", "bot_attempts"}
        sets = ["bot_state=?", "bot_at=?"] + [f"{k}=?" for k in cols]
        sql, args = f"UPDATE support_request_messages SET {', '.join(sets)} WHERE request_id=? AND id=?", [state, now, *cols.values(), request_id, msg_id]
        if expect:
            sql += f" AND bot_state IN ({','.join('?' * len(expect))})"
            args += list(expect)
        with self._lock:
            return self._db.execute(sql, args).rowcount > 0

    def set_echo_meta(self, request_id: str, msg_id: int, meta: dict[str, Any]) -> None:
        """Merge ``meta`` into the echo's `bot_meta` (a None value never replaces what is stored: `complete_echo` may know less than the reply did)."""
        with self._lock:
            row = self._db.execute("SELECT bot_meta FROM support_request_messages WHERE request_id=? AND id=? AND sender='support'", (request_id, msg_id)).fetchone()
            if row is None:
                return
            try:
                cur = json.loads(row["bot_meta"] or "{}")
            except ValueError:
                cur = {}
            cur.update({k: v for k, v in meta.items() if v is not None})
            self._db.execute("UPDATE support_request_messages SET bot_meta=? WHERE request_id=? AND id=? AND sender='support'", (json.dumps(cur), request_id, msg_id))

    def recover_bot_states(self, now: float) -> int:
        """Relay start: an event that was `sending` (the outcome is unknown) is `retrying`, due now, and is resent with the same delivery id
        (at least once). One from before the redelivery feature gets a delivery id here. Returns how many."""
        def go() -> int:
            rows = [dict(r) for r in self._db.execute("SELECT request_id, id, bot_delivery_id, bot_first_at FROM support_request_messages WHERE bot_state='sending'")]
            for r in rows:
                self._db.execute("UPDATE support_request_messages SET bot_state='retrying', bot_at=?, bot_next_at=?, bot_delivery_id=?, bot_first_at=? WHERE request_id=? AND id=?",
                                 (now, now, r["bot_delivery_id"] or str(uuid.uuid4()), r["bot_first_at"] or now, r["request_id"], r["id"]))
            return len(rows)
        return self._tx(go)

    # A request is in bot mode when the webhook is set and the pool of its PC has a responsible operator; the PC of no pool uses the global list
    # and an ORPHAN (a closed pool's PC) is always in agents mode. `c` is the request's PC row (LEFT JOIN: a request whose PC row is gone counts as no pool).
    _BOT_ELIGIBLE = ("(EXISTS(SELECT 1 FROM support_responsibles sr WHERE sr.pool_id IS c.pool_id) "
                     "AND NOT (c.pool_id IS NULL AND c.former_agent_id IS NOT NULL))")

    def pending_to_hold(self, now: float, enabled: bool | None = None) -> tuple[list[dict[str, Any]], int]:
        """Agents mode (no webhook, or no responsible operator in the request's pool): every waiting user message (`queued` or `retrying`) of such a
        request goes to `hold` and every waiting reply echo is `dropped` (the echo is for bot mode only); requests in bot mode are left alone.
        ``enabled`` is whether the webhook is set; None parks every waiting event whatever the mode (the caller knows it is agents mode everywhere). A `sending` one is left: its attempt settles it first. `bot_accepted`
        stays, so the message comes back with bot mode (`flush_hold`), a closed request's included. Returns the user messages that moved and
        that the agents have not been told of (those of OPEN requests, and the parked bot-mode ones of closed requests; ordered), which the caller
        tells the agents about, and the number of echoes dropped. The request cursor is bumped when there are such messages."""
        agents = "1" if enabled is None or not enabled else f"NOT ({self._BOT_ELIGIBLE})"
        parked_requests = ("request_id IN (SELECT r.request_id FROM support_requests r LEFT JOIN pcs c ON c.pc_id=r.pc_id WHERE " + agents + ")")
        with self._lock:  # nothing waits in an agents-mode request: no transaction (the worker asks at every turn)
            if self._db.execute("SELECT 1 FROM support_request_messages WHERE bot_state IN ('queued','retrying') AND " + parked_requests + " LIMIT 1").fetchone() is None:
                return [], 0

        def go() -> tuple[list[dict[str, Any]], int]:
            rows = [dict(r) for r in self._db.execute(
                "SELECT m.* FROM support_request_messages m JOIN support_requests r ON r.request_id=m.request_id LEFT JOIN pcs c ON c.pc_id=r.pc_id "
                "WHERE m.sender='user' AND m.bot_state IN ('queued','retrying') "
                f"AND (r.state='open' OR m.bot_accepted=1) AND {agents} ORDER BY m.at, m.request_id, m.id")]
            self._db.execute("UPDATE support_request_messages SET bot_state='hold', bot_at=?, bot_next_at=NULL, bot_first_at=NULL, bot_attempts=0 "
                             f"WHERE sender='user' AND bot_state IN ('queued','retrying') AND {parked_requests}", (now,))  # the delivery id stays: a later send is the same delivery
            if rows:  # the agents' documents changed (a notice, a closed request in the list): the long polls wake
                self._s.request_cursor_bump([self.pool_of_request(r["request_id"]) for r in rows])
            dropped = self._db.execute("UPDATE support_request_messages SET bot_state='dropped', bot_at=?, bot_next_at=NULL "
                                       f"WHERE sender='support' AND bot_state IN ('queued','retrying') AND {parked_requests}", (now,)).rowcount
            return rows, dropped
        return self._tx(go)

    def requeue_failed(self, now: float, request_id: str | None = None, pool_id: Any = ANY_POOL) -> list[dict[str, Any]]:
        """Manual redelivery: every `failed` event (user message or reply echo) of the OPEN requests, or of ``request_id`` (open or closed), goes
        back to `queued` with a fresh horizon (`bot_first_at`, `bot_attempts` reset) and KEEPS its delivery id (one is made for an old row
        that has none, which also marks it as attempted). Returns the re-queued rows, ordered (request_id, id)."""
        def go() -> list[dict[str, Any]]:
            frag, args = self._in_pool(pool_id, "r.pc_id")  # of one pool's requests only (ANY_POOL: the bearer's global resend)
            sql = f"SELECT m.* FROM support_request_messages m JOIN support_requests r ON r.request_id=m.request_id WHERE m.bot_state='failed' AND {frag} "
            if request_id is not None:
                sql, args = sql + "AND m.request_id=? ", [*args, request_id]
            else:
                sql += "AND r.state='open' "
            rows = [dict(r) for r in self._db.execute(sql + "ORDER BY m.request_id, m.id", args)]
            for r in rows:
                self._db.execute("UPDATE support_request_messages SET bot_state='queued', bot_at=?, bot_next_at=NULL, bot_first_at=NULL, bot_attempts=0, bot_delivery_id=? "
                                 "WHERE request_id=? AND id=?", (now, r["bot_delivery_id"] or str(uuid.uuid4()), r["request_id"], r["id"]))
            return rows
        return self._tx(go)

    def _flush_hold(self, now: float, request_id: str | None = None, pool_id: Any = ANY_POOL, eligible_only: bool = False) -> list[dict[str, Any]]:
        """Inside a transaction: bot mode is (back) on, so the parked user messages are `queued` again with `bot_backlog=1`, `bot_accepted=1` and a
        fresh schedule (a delivery id they have stays): every `hold` message of an OPEN request, and every `hold` message that was accepted in bot
        mode (`bot_accepted`) of a CLOSED one. A row that enters the bot queue by this flush is from then on accepted in bot mode, whatever mode
        it was written in: when bot mode ends again it is parked like any bot-mode message, and the next flush takes it, closed request or not, in
        its place before the later messages. Messages accepted in agents mode on a closed request that never was flushed stay `hold` and NULL
        (until it is reopened by a bot reply: ``request_id`` limits the flush to that request, which `add_support_message` reopens first;
        ``pool_id`` limits it to the PCs of one pool, None = those without a pool and not orphaned, ANY_POOL = no limit).
        Returns them ordered (at, request_id, id)."""
        # a request whose PC row is missing counts as a PC without a pool (the LEFT JOIN gives NULLs)
        pool_sql = "" if pool_id is ANY_POOL else (" AND c.pool_id IS ?" + (" AND c.former_agent_id IS NULL" if pool_id is None else ""))
        if eligible_only:  # only the requests that are in bot mode now (their pool has a responsible operator)
            pool_sql += " AND " + self._BOT_ELIGIBLE
        rows = [dict(r) for r in self._db.execute(
            "SELECT m.* FROM support_request_messages m JOIN support_requests r ON r.request_id=m.request_id LEFT JOIN pcs c ON c.pc_id=r.pc_id "
            "WHERE m.sender='user' AND m.bot_state='hold' "
            "AND (r.state='open' OR m.bot_accepted=1)" + (" AND m.request_id=?" if request_id else "") + pool_sql + " ORDER BY m.at, m.request_id, m.id",
            ((request_id,) if request_id else ()) + (() if pool_id is ANY_POOL else (pool_id,)))]
        for r in rows:
            self._db.execute("UPDATE support_request_messages SET bot_state='queued', bot_at=?, bot_backlog=1, bot_accepted=1, bot_next_at=NULL, bot_first_at=NULL, "
                             "bot_attempts=0 WHERE request_id=? AND id=?", (now, r["request_id"], r["id"]))
        return rows

    def flush_hold(self, now: float, enabled: bool = True, pool_id: Any = ANY_POOL) -> list[dict[str, Any]]:
        """Relay start, and PCs that moved into ``pool_id`` (pools.py; also see `responsible_add`): `_flush_hold` of the requests that are in
        bot mode, in its own transaction. ``enabled`` is whether the webhook is set."""
        if not enabled:
            return []
        return self._tx(lambda: self._flush_hold(now, pool_id=pool_id, eligible_only=True))

    def responsible_add(self, user_id: str, name: str | None, by: str, now: float, pool_id: str | None = None) -> tuple[bool, bool, list[dict[str, Any]]]:
        """Upsert one responsible operator. Returns (added, list_was_empty, flushed): when the list WAS empty, the parked user messages
        (`_flush_hold`: `hold` ones of open requests, and bot-mode ones of closed requests) are set `queued` in the same transaction and
        returned in order (the caller enqueues them for the bot)."""
        user_id = normalize_user_id(user_id)
        def go() -> tuple[bool, bool, list[dict[str, Any]]]:
            was_empty = self._db.execute("SELECT 1 FROM support_responsibles WHERE pool_id IS ? LIMIT 1", (pool_id,)).fetchone() is None
            exists = self._db.execute("SELECT 1 FROM support_responsibles WHERE pool_id IS ? AND user_id=?", (pool_id, user_id)).fetchone() is not None
            if exists:
                if name is not None:  # no name given: the stored one stays
                    self._db.execute("UPDATE support_responsibles SET name=? WHERE pool_id IS ? AND user_id=?", (name, pool_id, user_id))
            else:
                self._db.execute("INSERT INTO support_responsibles(pool_id,user_id,name,added_at,added_by) VALUES(?,?,?,?,?)", (pool_id, user_id, name or "", now, by))
            rows = self._flush_hold(now, pool_id=pool_id) if was_empty else []
            return not exists, was_empty, rows
        return self._tx(go)

    def responsible_remove(self, user_id: str, pool_id: str | None = None) -> bool:
        with self._lock:  # a uuid stored in upper case before ids were normalised is found too
            return self._db.execute("DELETE FROM support_responsibles WHERE pool_id IS ? AND (user_id=? OR (?=1 AND lower(user_id)=?))",
                                    (pool_id, user_id, 1 if _UUID_SHAPE.fullmatch(user_id) else 0, user_id.lower())).rowcount > 0

    def next_msg_id(self, request_id: str) -> int:
        req = self.get(request_id)
        return (req["last_msg_id"] if req else 0) + 1

    def mark_shown(self, request_id: str, upto: int) -> None:
        with self._lock:
            self._db.execute("UPDATE support_request_messages SET shown=1 WHERE request_id=? AND sender='support' AND id<=?", (request_id, upto))
            self._db.execute("UPDATE support_requests SET shown_upto=MAX(shown_upto,?) WHERE request_id=?", (upto, request_id))

    def mark_seen(self, request_id: str, upto: int) -> bool:
        with self._lock:
            cur = self._db.execute("UPDATE support_requests SET seen_upto=? WHERE request_id=? AND seen_upto<?", (upto, request_id, upto))
            if cur.rowcount:
                self.bump(request_id)
            return cur.rowcount > 0

    def close(self, request_id: str, reason: str, by: str, now: float) -> bool:
        with self._lock:
            cur = self._db.execute("UPDATE support_requests SET state='closed', closed_at=?, close_reason=?, closed_by=? WHERE request_id=? AND state='open'",
                                   (now, reason, by, request_id))
            if cur.rowcount:
                self.bump(request_id)
            return cur.rowcount > 0

    def purge(self, closed_before: float, cmid_before: float, bot_reply_before: float | None = None) -> int:
        def go() -> int:
            ids = [r["request_id"] for r in self._db.execute("SELECT request_id FROM support_requests WHERE state='closed' AND closed_at<?", (closed_before,))]
            for rid in ids:
                self._db.execute("DELETE FROM support_request_messages WHERE request_id=?", (rid,))
                self._db.execute("DELETE FROM support_request_convs WHERE request_id=?", (rid,))
                self._db.execute("DELETE FROM support_requests WHERE request_id=?", (rid,))
            self._db.execute("DELETE FROM support_request_cmids WHERE at<?", (cmid_before,))
            if bot_reply_before is not None:
                self._db.execute("DELETE FROM support_bot_replies WHERE at<?", (bot_reply_before,))
            return len(ids)
        return self._tx(go)


class RequestManager:
    """The relay's support requests, the frames of the daemon side and the `it-support://request` resource provider."""

    prefix = PROVIDER_PREFIX

    def __init__(self, relay: Any) -> None:
        self.relay = relay
        s = relay.settings
        self.store = RequestStore(relay.store, s.request_ring)
        self.cursor = self.store.cursor()
        self._ev = asyncio.Event()
        self._hits: dict[tuple[str, str], collections.deque] = {}
        self._long_run: dict[str, dict[str, float]] = {}  # pc_id -> sid -> monotonic time at which that user's allowance is full again
        self._notified: dict[str, float] = {}
        self._pool_notices: dict[str, collections.deque] = {}  # agent id of the pool ("" = none) -> times of the agents-mode notices of the last hour
        self._replies: dict[tuple[str, ...], collections.deque] = {}
        self._reply_locks: dict[str, list[Any]] = {}  # reply_id -> [lock, users]: two concurrent repeats of one reply are serialised
        self._last_sweep = 0.0
        from .support_bot import BotLink  # imported here: support_bot needs this module's helpers
        self.bot = BotLink(relay)

    # -- bot mode (per pool)
    def bot_mode(self, pool_id: str | None = None) -> bool:
        """Bot mode of a pool: a responsible operator is set in ITS list AND the webhook is configured. Anything else is agents mode.
        ``pool_id`` None is the global list (the bearer operator's, and of the PCs that have no pool)."""
        return bool(self.relay.notifier.enabled and self.store.responsibles(pool_id))

    def bot_mode_of_pc(self, pc_id: str) -> bool:
        """The mode a PC's requests are in: its pool's list decides; a PC without a pool uses the global list; an orphan is always agents mode."""
        possible, pool_id = self.store.bot_pool_of_pc(pc_id)
        return possible and self.bot_mode(pool_id)

    def responsible_ids_of_pc(self, pc_id: str) -> list[str]:
        """The responsible operators of the PC's pool (empty for an orphan): what a bot event of its requests carries."""
        possible, pool_id = self.store.bot_pool_of_pc(pc_id)
        return [r["user_id"] for r in self.store.responsibles(pool_id)] if possible else []

    def visible(self, op: Operator, req: dict[str, Any] | None) -> bool:
        """May ``op`` see the request: a bearer operator any, a gateway principal only a request of a PC in its own pool (a foreign one is a missing one)."""
        return req is not None and self.relay.store.pc_in_scope(op.agent_id, req["pc_id"])

    # -- change signalling (the long polls)
    def _changed(self) -> None:
        self.cursor = self.store.cursor()
        old, self._ev = self._ev, asyncio.Event()
        old.set()

    async def _wait(self, timeout: float) -> None:
        try:
            await asyncio.wait_for(self._ev.wait(), timeout)
        except asyncio.TimeoutError:
            pass

    async def wait_cursor(self, since: int, timeout: float, pool_id: Any = ANY_POOL) -> int:
        """Long poll of the list: return as soon as the queue changed after ``since`` (or after the timeout). Returns the cursor.
        ``pool_id`` (a gateway principal's pool) waits on that pool's cursor: another pool's change wakes the loop but ends nothing, so what a
        caller learns (when it returns, what the cursor says) never depends on another pool's traffic."""
        end = time.monotonic() + max(0.0, timeout)
        while self.store.cursor(pool_id) <= since:
            left = end - time.monotonic()
            if left <= 0:
                break
            await self._wait(left)
        return self.store.cursor(pool_id)

    async def wait_message(self, request_id: str, after_id: int, timeout: float) -> None:
        """Long poll of one request: return when it holds a message after ``after_id`` (or closed, or the timeout)."""
        end = time.monotonic() + max(0.0, timeout)
        while True:
            req = self.store.get(request_id)
            if req is None or req["state"] == "closed" or req["last_msg_id"] > after_id:
                return
            left = end - time.monotonic()
            if left <= 0:
                return
            await self._wait(left)

    # -- helpers
    def tunnel(self, pc_id: str) -> Any | None:
        t = self.relay.registry.get(pc_id)
        return t if t is not None and getattr(t, "support_requests", False) else None

    def _journal(self, pc_name: str, pc_id: str, operator: str, event: str, detail: str) -> None:
        self.relay.journal.append(pc_name, pc_id, "-", operator or "-", event, detail)

    def publish(self, event: str, req: dict[str, Any], msg_id: int | None = None) -> int:
        """Both URIs; the meta holds the event, the request id, the PC id and the message id: no PC text."""
        meta = {mcp_push.EVENT_META: EVENTS[event], "it-support/request_id": req["request_id"], "it-support/pc_id": req["pc_id"]}
        if msg_id is not None:
            meta["it-support/msg_id"] = msg_id
        if event in ("opened", "message") and not self.bot_mode_of_pc(req["pc_id"]):
            meta[RESPONSIBLES_MISSING_META] = True  # agents mode: nobody is set to handle requests (https://abt.nz/it-support/en/docs/notifications/, "Support bot")
        push = self.relay.mcp_push
        agent = self.relay.store.agent_id_of_pc(req["pc_id"])  # only the principals of the request's pool hear of it (and the bearer operators: global)
        return push.publish(LIST_URI, meta, agent_id=agent) + push.publish(request_uri(req["request_id"]), meta, agent_id=agent)

    def _user_ref(self, req: dict[str, Any]) -> dict[str, str]:
        return {"sid": req["user_sid"], "login": req["windows_login"]}

    @staticmethod
    def _valid_user(raw: Any) -> tuple[str, str] | None:
        if not isinstance(raw, dict):
            return None
        sid, login = raw.get("sid"), raw.get("login", "")
        if not isinstance(sid, str) or not SID_RE.fullmatch(sid) or not isinstance(login, str) or len(login) > MAX_LOGIN or _CTRL_ANY.search(login) or has_surrogate(login):
            return None
        return sid, login

    def msg_out(self, m: dict[str, Any], *, mid: str | None = None, wrap: bool = False, for_daemon: bool = False, seen_upto: int = 0) -> dict[str, Any]:
        """One message as the agents (``wrap``: its text, the user's name and a bot's author name marked untrusted) or the daemon see it."""
        text, fn = m["text"], m.get("full_name")
        operator = m.get("operator")
        if wrap:
            text = wrap_untrusted(CAPABILITY, text, marker_id=mid)
            fn = wrap_untrusted(CAPABILITY, fn, marker_id=mid) if fn else fn
            if operator and m.get("kind") == "bot":
                operator = wrap_untrusted(CAPABILITY, operator, marker_id=mid)
        out: dict[str, Any] = {"id": m["id"], "from": m["sender"], "text": text, "at": _iso(m["at"])}
        if wrap and m.get("bot_state"):  # agents only (never the daemon): the delivery state towards the operator bot
            out["bot_state"] = m["bot_state"]
            if m["bot_state"] == "retrying" and m.get("bot_next_at"):
                out["next_attempt_at"] = _iso(m["bot_next_at"])
        if m["sender"] == "user":
            if fn:
                out["full_name"] = fn
            if for_daemon:
                out["status"] = "seen" if m["id"] <= seen_upto else "stored"
                if m.get("cmid"):
                    out["cmid"] = m["cmid"]
        else:
            out["operator"], out["kind"] = operator, m.get("kind")
            out["shown"] = bool(m.get("shown"))
        return out

    # ------------------------------------------------------------------ daemon -> relay
    async def on_request_msg(self, t: Any, m: dict[str, Any]) -> None:
        ack, after = self._accept(t.pc_id, m)
        if after is not None and after[3] == "queued":
            try:  # bot mode: no await between the store and the enqueue, so the bot sees the messages in the order they were stored
                self.bot.enqueue_message(after[0]["request_id"], after[1])
            except Exception:  # noqa: BLE001
                _LOG.exception("support message enqueue failed for %s", after[0]["request_id"])
        try:  # the ack goes first: nothing after it may keep it from a live tunnel
            await t.send_json(ack)
        except (TunnelClosed, Exception):  # noqa: BLE001 — the daemon resends with the same cmid
            pass
        if after is None:
            return
        req, msg_id, opened, bot_state = after
        stored = self.store.message(req["request_id"], msg_id)
        if bot_state == "queued" or (stored is not None and stored["bot_state"] != "hold"):
            # bot mode (or a flush of `hold` rows took it while the ack was going out): the operator bot has the message, agents get no push
            try:
                self._changed()
            except Exception:  # noqa: BLE001
                _LOG.exception("support request change signal failed")
            return
        pushed = 0
        try:
            pushed = self.publish("opened" if opened else "message", req, msg_id)
        except Exception:  # noqa: BLE001
            _LOG.exception("support request publish failed for %s", req["request_id"])
        try:
            self._notice(req, opened, pushed)
        except Exception:  # noqa: BLE001
            _LOG.exception("support request notice failed for %s", req["request_id"])
        try:
            self._changed()
        except Exception:  # noqa: BLE001
            _LOG.exception("support request change signal failed")

    def _accept(self, pc_id: str, m: dict[str, Any]) -> tuple[dict[str, Any], tuple[dict[str, Any], int, bool, str] | None]:
        try:
            return self._accept_inner(pc_id, m)
        except Exception:  # noqa: BLE001  (sqlite3.Error and anything else: an ack must never be missing)
            self.relay.failure_log.exception(pc_id, "support request store failed for %s", pc_id)  # never the text or the name
            raw = m.get("cmid")
            cmid = raw if isinstance(raw, str) and 1 <= len(raw) <= 64 and not _CTRL_ANY.search(raw) and not has_surrogate(raw) else None
            return {"t": "request_ack", "cmid": cmid, "ok": False, "error": "store_failed"}, None

    def _accept_inner(self, pc_id: str, m: dict[str, Any]) -> tuple[dict[str, Any], tuple[dict[str, Any], int, bool, str] | None]:
        raw_cmid = m.get("cmid")
        cmid = raw_cmid if isinstance(raw_cmid, str) and 1 <= len(raw_cmid) <= 64 and not _CTRL_ANY.search(raw_cmid) and not has_surrogate(raw_cmid) else None

        def fail(code: str, **extra: Any) -> tuple[dict[str, Any], None]:
            return {"t": "request_ack", "cmid": cmid, "ok": False, "error": code, **extra}, None

        pc = self.relay.store.pc(pc_id)
        if pc is None or pc["state"] != "active" or is_quick(pc):  # a removed PC may still be connected for a moment
            return fail("unavailable")
        user = self._valid_user(m.get("user"))
        if cmid is None or user is None:
            return fail("bad_request")
        sid, login = user
        name = m.get("full_name")
        if name is None or (isinstance(name, str) and not name.strip()):
            return fail("name_required")
        if not isinstance(name, str):
            return fail("bad_request")
        name = name.strip()
        if len(name) > MAX_NAME or _CTRL_ANY.search(name) or has_surrogate(name):
            return fail("bad_request")
        company = m.get("company")  # absent or null: an older daemon (= unknown company)
        if company is None:
            company = ""
        if not isinstance(company, str):
            return fail("bad_request")
        company = company.strip()
        if len(company) > MAX_COMPANY or _CTRL_ANY.search(company) or has_surrogate(company):
            return fail("bad_request")
        try:
            text = check_text(m.get("text"))
        except RequestError as exc:
            return fail(exc.code)
        now = time.time()
        stored = self.store.cmid_ack(pc_id, sid, cmid, now)
        if stored is not None:
            return stored, None  # a retry after a lost ack: the same ack, nothing stored, nothing journaled
        mono = time.monotonic()
        q = self._hits.get((pc_id, sid), collections.deque())  # stored only when the message is accepted
        while q and q[0] + 60 <= mono:
            q.popleft()
        wait = self._long_run_wait(pc_id, sid, mono)
        if len(q) >= self.relay.settings.request_rate_per_min:
            wait = max(wait, q[0] + 60 - mono)
        if wait > 0:
            return fail("rate_limited", retry_after_s=math.ceil(wait))
        req = self.store.open_for(pc_id, sid)
        opened = req is None
        if opened and self.store.count_open(pc_id) >= self.relay.settings.request_max_open_per_pc:
            return fail("too_many_requests")
        request_id = "rq_" + secrets.token_hex(10) if opened else req["request_id"]
        msg_id = 1 if opened else req["last_msg_id"] + 1
        open_detail = f"request_id={request_id} sid={sid} login={quote_value(login)} full_name={quote_value(name)} company={quote_value(company)}"
        msg_detail = f"request_id={request_id} msg_id={msg_id} dir=from_user length={len(text)}"
        # before the journal: the message counts also when the journal or the store then fails
        q.append(mono)
        self._hits[(pc_id, sid)] = q
        self._long_run_count(pc_id, sid, mono)
        try:
            if opened:
                self._journal(pc["name"], pc_id, "-", "REQUEST_OPEN", open_detail)
            self._journal(pc["name"], pc_id, "-", "REQUEST_MSG", msg_detail)
        except JournalError:
            return fail("journal_failed")
        ack = {"t": "request_ack", "cmid": cmid, "ok": True, "request_id": request_id, "msg_id": msg_id, "at": _iso(now), "opened": opened, "state": "open"}
        try:
            stored = self.store.add_user_message(request_id=request_id, opened=opened, pc_id=pc_id, pc_name=pc["name"], sid=sid, login=login, full_name=name,
                                                 text=text, cmid=cmid, now=now, ack=ack, company=company, bot_enabled=self.relay.notifier.enabled)
        except Exception:  # noqa: BLE001  (sqlite3.Error and anything else: an ack must never be missing)
            self.relay.failure_log.exception(pc_id, "support request store failed for %s", pc_id)
            try:  # best effort: the journal already holds the message, say that the store does not
                self._journal(pc["name"], pc_id, "-", "REQUEST_MSG", f"request_id={request_id} msg_id={msg_id} dir=from_user result=store_failed")
            except Exception:  # noqa: BLE001 — the ack stays store_failed
                pass
            return fail("store_failed")
        return ack, (self.store.get(request_id), msg_id, opened, stored["bot_state"])

    def _long_run_wait(self, pc_id: str, sid: str, mono: float) -> float:
        """Seconds until the long-run limit lets a message of this user pass; 0 or less: it may pass now. A PC has at most
        `request_max_open_per_pc` counters: a user without one waits until one of them is free."""
        counters = self._long_run.get(pc_id, {})
        full_at = counters.get(sid)
        if full_at is not None:
            return full_at - (LONG_RUN_MESSAGES - 1) * LONG_RUN_REFILL_S - mono
        if len(counters) < self.relay.settings.request_max_open_per_pc:
            return 0.0
        return min(counters.values()) - mono

    def _long_run_count(self, pc_id: str, sid: str, mono: float) -> None:
        """Count one accepted message (`_long_run_wait` let it pass)."""
        counters = self._long_run.setdefault(pc_id, {})
        if sid not in counters and len(counters) >= self.relay.settings.request_max_open_per_pc:
            for other in [k for k, full_at in counters.items() if full_at <= mono]:
                del counters[other]
        counters[sid] = max(counters.get(sid, mono), mono) + LONG_RUN_REFILL_S

    def _notice(self, req: dict[str, Any], opened: bool, pushed: int) -> None:
        """The webhook: always when a request opens; for a later message only when no MCP session got the push (once per request per hour)."""
        now = time.time()
        if not opened:
            if pushed > 0 or now - self._notified.get(req["request_id"], 0.0) < WAITING_NOTICE_EVERY_S:
                return
        if not self._pool_notice_allowed(req["pc_id"], now):
            self.relay.audit("support_request_notice", request_id=req["request_id"], reason="opened" if opened else "waiting", result="pool_capped")
            return
        self._notified[req["request_id"]] = now
        try:
            self.relay.sessions.spawn(self._webhook(req, "opened" if opened else "waiting"))
        except Exception:  # noqa: BLE001 — a notice never breaks a message
            _LOG.warning("support request notice not started")

    def _pool_notice_allowed(self, pc_id: str, now: float) -> bool:
        """The per-pool cap (setting pool_notice_max_per_hour, 0 = none) on the agents-mode notices: at most that many per rolling hour for the
        PCs of one pool (those of no pool and the orphans count as one pool of their own). Counts the notices that are let through."""
        cap = self.relay.settings.pool_notice_max_per_hour
        if cap <= 0:
            return True
        key = self.relay.store.agent_id_of_pc(pc_id) or ""
        q = self._pool_notices.setdefault(key, collections.deque())
        while q and q[0] <= now - 3600.0:
            q.popleft()
        if len(q) >= cap:
            return False
        q.append(now)
        return True

    async def _webhook(self, req: dict[str, Any], reason: str) -> None:
        """Agents mode only (never sent in bot mode): the `support_request` event whose text is the notice."""
        pc, login = req["pc_name"], _plain(req["windows_login"], 80)
        try:
            cur = self.store.get(req["request_id"]) or req
            preview = preview_text(self.store.last_user_text(req["request_id"]))
        except sqlite3.Error:
            self.relay.failure_log.exception(req["pc_id"], "support request notice failed for %s", req["pc_id"])
            self.relay.audit("support_request_notice", request_id=req["request_id"], reason=reason, result="store_failed")
            return
        full_name, company = _plain(cur["full_name"], MAX_NAME), _plain(cur.get("company") or "", MAX_COMPANY)
        text = notice_text(company, full_name, preview)
        result = await self.relay.notifier.notify(Event(EVENT_SUPPORT_REQUEST, "-", "-", text, {
            "pc": pc, "pc_id": req["pc_id"], "login": login, "request_id": req["request_id"], "reason": reason,
            "conversation_id": cur.get("conversation_id"), "full_name": full_name, "company": company, "message_preview": preview,
            "responsibles_missing": True}))
        self.relay.audit("support_request_notice", request_id=req["request_id"], reason=reason, result=result)

    def thread(self, pc_id: str, sid: str) -> dict[str, Any]:
        req = self.store.open_for(pc_id, sid) or self.store.latest_closed(pc_id, sid, time.time() - THREAD_CLOSED_WINDOW_S)
        if req is None:
            return {"t": "request_thread", "user": {"sid": sid}, "request_id": None, "state": None, "messages": [], "last_id": 0, "seen_upto": 0}
        msgs = self.store.messages(req["request_id"], last=THREAD_MESSAGES)
        out: dict[str, Any] = {"t": "request_thread", "user": {"sid": sid}, "request_id": req["request_id"], "state": req["state"]}
        if req["state"] == "closed":
            out["close_reason"] = req["close_reason"]
        out.update(messages=[self.msg_out(x, for_daemon=True, seen_upto=req["seen_upto"]) for x in msgs], last_id=req["last_msg_id"], seen_upto=req["seen_upto"])
        return out

    async def on_request_sync(self, t: Any, m: dict[str, Any]) -> None:
        user = self._valid_user(m.get("user"))
        if user is None:
            return
        try:
            doc = self.thread(t.pc_id, user[0])
        except sqlite3.Error:
            self.relay.failure_log.exception(t.pc_id, "support request sync failed for %s", t.pc_id)
            return
        await t.send_json(doc)

    async def on_request_shown(self, t: Any, m: dict[str, Any]) -> None:
        user = self._valid_user(m.get("user"))
        upto, rid = m.get("upto_msg_id"), m.get("request_id")
        if user is None or isinstance(upto, bool) or not isinstance(upto, int) or upto < 0 or not isinstance(rid, str):
            return
        try:
            req = self.store.get(rid)
            if req is None or req["pc_id"] != t.pc_id or req["user_sid"] != user[0]:
                return
            self.store.mark_shown(rid, min(upto, req["last_msg_id"]))
        except sqlite3.Error:
            self.relay.failure_log.exception(t.pc_id, "support request shown failed for %s", t.pc_id)

    # ------------------------------------------------------------------ agent -> user
    async def _send_state(self, req: dict[str, Any], **fields: Any) -> None:
        t = self.tunnel(req["pc_id"])
        if t is None:
            return
        try:
            await t.send_json({"t": "request_state", "user": {"sid": req["user_sid"]}, "request_id": req["request_id"], **fields})
        except Exception:  # noqa: BLE001 — informational
            pass

    def _reply_rate(self, key: tuple[str, ...]) -> collections.deque:
        """The recent reply times under ``key``; raises rate_limited when the per-minute limit is used up. Does not count a reply."""
        mono = time.monotonic()
        rq = self._replies.setdefault(key, collections.deque())
        while rq and rq[0] <= mono - 60:
            rq.popleft()
        if len(rq) >= self.relay.settings.request_reply_rate_per_min:
            n = max(1, math.ceil(rq[0] + 60 - mono))
            raise RequestError("rate_limited", f"too many replies to this request; retry after {n} s", retry_after=n)
        return rq

    async def reply(self, op: Operator, request_id: str, text: Any, kind: str = "ai", close: bool = False) -> dict[str, Any]:
        text = check_text(text)
        req = self.store.get(request_id)
        if req is None or not self.visible(op, req):
            raise RequestError("unknown_request", "no such request (it may have been purged); call support_requests_list")
        if req["state"] != "open":
            raise RequestError("request_closed", "the request is closed; the user's next message opens a new one")
        name = _plain(op.name, 100) or "operator"
        return await self._reply_core(req, text, name=name, kind=kind, author_id=op.user_id, rate_key=(op.user_id, op.agent_id, request_id), close=close)

    async def _reply_core(self, req: dict[str, Any], text: str, *, name: str, kind: str, author_id: str, rate_key: tuple[str, ...],
                          close: bool = False, reply_record: dict[str, Any] | None = None, reopen: bool = False,
                          conversation_id: str | None = None, journal_extra: str = "") -> dict[str, Any]:
        """Journal, store, push, deliver and echo one support reply (an agent's `support_request_reply` and the bot endpoint share it).
        ``conversation_id``: the topic of a bot reply, echoed as is (the request may have been renamed since); None: the request's current id.
        ``reopen``: ``req`` is a closed request of the bot endpoint's topic; it is reopened IN THE SAME transaction as the reply is stored."""
        request_id = req["request_id"]
        rq = self._reply_rate(rate_key)
        mono = time.monotonic()
        # no await from here to the store: the row is read again (it may have changed since the caller looked), and two agents replying at
        # once are stored in order
        req = self.store.get(request_id)
        if req is None:
            raise RequestError("unknown_request", "no such request (it may have been purged); call support_requests_list")
        if reopen:
            self._check_reopen(req)
        elif req["state"] != "open":
            raise RequestError("request_closed", "the request is closed; the user's next message opens a new one")
        msg_id = req["last_msg_id"] + 1
        who = f" user_id={author_id}" if kind == "bot" else ""
        try:
            if reopen:
                self._journal(req["pc_name"], req["pc_id"], name, "REQUEST_REOPEN", f"request_id={request_id} by=bot user_id={author_id}")
            self._journal(req["pc_name"], req["pc_id"], name, "REQUEST_MSG",
                          f"request_id={request_id} msg_id={msg_id} dir=to_user kind={kind}{who} length={len(text)}{journal_extra}")
        except JournalError:
            raise RequestError("journal_failed", "the journal is not writable; nothing was stored or sent") from None
        echo = self.bot_mode_of_pc(req["pc_id"])  # bot mode of the request's pool: the reply is queued for the operator bot IN the transaction that stores it (strict order by msg id)
        echo_conv = conversation_id or req.get("conversation_id")
        try:
            stored = self.store.add_support_message(request_id, text=text, operator=name, kind=kind, now=time.time(), author_id=author_id,
                                                    reply_id=reply_record["reply_id"] if reply_record else None, reply_record=reply_record, reopen=reopen, echo=echo,
                                                    echo_meta={"conversation_id": echo_conv, "reopened": bool(reopen), "close": bool(close)})
        except UnicodeError:  # a ValueError too, but a failed store and not the reopen race below
            _LOG.exception("support request store failed for %s", request_id)
            raise RequestError("store_failed", "the relay could not store the message") from None
        except ValueError:  # reopened by someone else since the check (cannot happen without an await): nothing was written
            raise RequestError("conversation_closed", "the request is not closed any more; retry") from None
        except Exception:  # noqa: BLE001  (sqlite3.Error and anything else: an ack must never be missing)
            _LOG.exception("support request store failed for %s", request_id)
            raise RequestError("store_failed", "the relay could not store the message") from None
        rq.append(mono)
        msg_id = stored["id"]
        if echo:  # no await since the store: the delivery queue of the request waits for `complete_echo` below (always reached)
            self.bot.reserve_echo(request_id, msg_id)
        delivery, closed = "queued", None  # closed: None until the reply is finished (see `finally`)
        try:
            req = self.store.get(request_id)
            self.publish("reply", req, msg_id)
            self._changed()
            if reopen:  # the tray learns the request is open again before the reply reaches it
                await self._send_state(req, state="open")
                req = self.store.get(request_id) or req
            if kind == "bot":  # the operator has read what the user wrote: the tray shows "read by support"
                try:
                    await self.mark_seen(req, self.store.last_user_id(request_id))
                except Exception:  # noqa: BLE001 — informational
                    _LOG.warning("marking request %s seen failed", request_id)
            delivery = await self._deliver(req, {"id": msg_id, "from": "support", "text": text, "at": _iso(stored["at"]), "operator": name, "kind": kind})
            if reply_record is not None:
                self.store.set_bot_reply_delivery(reply_record["reply_id"], delivery, reply_record.get("pool_id"))
            if close:
                try:
                    await self.close(request_id, kind="support", operator=name, reason="reply with close")
                except RequestError as exc:  # the reply is out; the answer's `state` says the request is still open
                    _LOG.warning("closing request %s after the reply failed: %s", request_id, exc.code)
            req = self.store.get(request_id)
            closed = req["state"] == "closed" and close
        finally:
            if echo:  # the echo event is complete (or the reply failed half way: it is still echoed, with what is known)
                try:
                    self.bot.complete_echo(request_id, msg_id, conversation_id=echo_conv, delivery=delivery, reopened=bool(reopen), closed=closed)
                except Exception:  # noqa: BLE001 — the echo never breaks a reply
                    _LOG.exception("support reply echo failed for %s", request_id)
        return {"msg_id": msg_id, "at": _iso(stored["at"]), "delivery": delivery, "state": req["state"]}

    # -- the operator bot's reply endpoint (support_bot.py): POST /bot/reply
    async def bot_reply(self, *, reply_id: str, conversation_id: str, user_id: str, op_name: str, text: str, agent_id: str = "",
                        user_aliases: tuple[str, ...] = ()) -> dict[str, Any]:
        """One reply of a responsible operator, at most once per (pool, ``reply_id``). Returns the 200 body; raises RequestError with the code of the refusal.

        ``agent_id`` "" is the bearer bot (POST /bot/reply with the bot token): it finds the conversation among ALL requests (global, as before) and the
        user must be a responsible operator of the pool that request lives in (the one its events went to). A gateway reply (operator identity token) passes the
        token's agent id: the conversation is looked up only among the requests of that agent's pool and the user must be a responsible of THAT pool; its
        reply ids are a key space of their own.
        An id from before the upgrade that several users have is refused with `conversation_ambiguous`, after the check of the author.
        ``user_aliases`` (gateway only) are other ids of the token's user: a responsible matches by ``user_id`` or any alias; nothing else uses them."""
        pool_id = self.relay.store.scope_pool(agent_id) if agent_id else None
        lock_key = f"{pool_id or ''}/{reply_id}"
        entry = self._reply_locks.setdefault(lock_key, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                return await self._bot_reply(reply_id, conversation_id, user_id, op_name, text, agent_id, pool_id, user_aliases)
        finally:
            entry[1] -= 1
            if entry[1] <= 0 and self._reply_locks.get(lock_key) is entry:
                del self._reply_locks[lock_key]

    async def _bot_reply(self, reply_id: str, conversation_id: str, user_id: str, op_name: str, text: str, agent_id: str = "",
                         pool_id: str | None = None, user_aliases: tuple[str, ...] = ()) -> dict[str, Any]:
        sha = sha16(text)
        rec = self.store.bot_reply(reply_id, pool_id)  # keyed by (pool, reply_id): the bearer bot's key space is pool None
        if rec is not None:
            if rec["conversation_id"] == conversation_id and rec["user_id"] == user_id and rec["text_sha"] == sha:
                return {**json.loads(rec["result_json"]), "duplicate": True}
            raise RequestError("reply_id_conflict", "this reply_id was used for another reply")
        not_responsible = RequestError("not_responsible", "the operator is not in the list of responsible operators")
        ambiguous = RequestError("conversation_ambiguous", "this conversation_id is from before an upgrade of the relay and several users have it; "
                                                           "reply in the conversation of the user's next message")
        matched_alias = ""
        if agent_id:  # a gateway reply: the user is a responsible of THIS pool, and the conversation is one of its requests (no other pool's)
            by_id = {}
            for r in self.store.responsibles(pool_id):
                by_id.setdefault(normalize_user_id(r["user_id"]), r)
            resp, matched_alias = by_id.get(user_id), ""  # the token user's own entry first, then the aliases in claim order
            for a in user_aliases if resp is None else ():
                resp = by_id.get(normalize_user_id(a))
                if resp is not None:
                    matched_alias = normalize_user_id(a)
                    break
            if resp is None:
                raise not_responsible
            if len(self.store.old_conversation_owners(conversation_id, pool_id)) > 1:
                raise ambiguous
            req = self.store.latest_for_conversation(conversation_id, pool_id)
            if req is None:
                raise RequestError("unknown_conversation", "no request carries this conversation_id")
        else:  # the bearer bot: every request (global); the user is a responsible of the pool the request lives in (its events went to that list)
            owners = self.store.old_conversation_owners(conversation_id)
            if len(owners) > 1:  # no one request to check the author against: a responsible of at least one owner's PC
                if not any(self._responsible_of_pc(pc_id, user_id) for pc_id, _sid in owners):
                    raise not_responsible
                raise ambiguous
            req = self.store.latest_for_conversation(conversation_id)
            if req is None:  # (not told apart from the global list: an operator of no list learns nothing about conversations)
                if all(normalize_user_id(r["user_id"]) != user_id for r in self.store.responsibles(None)):
                    raise not_responsible
                raise RequestError("unknown_conversation", "no request carries this conversation_id")
            resp = self._responsible_of_pc(req["pc_id"], user_id)
            if resp is None:
                raise not_responsible
        name = _plain(op_name, 100) or _plain(resp["name"], 100) or user_id
        key = ("bot:" + user_id, req["request_id"])
        self._reply_rate(key)
        reopened = req["state"] != "open"
        if reopened:
            self._check_reopen(req)  # a refusal here is final; _reply_core checks again right before it stores (no await in between)
        record = {"reply_id": reply_id, "conversation_id": conversation_id, "user_id": user_id, "text_sha": sha, "pool_id": pool_id,
                  "result": {"ok": True, "reply_id": reply_id, "conversation_id": conversation_id, "reopened": reopened, "duplicate": False}}
        out = await self._reply_core(req, text, name=name, kind="bot", author_id=user_id, rate_key=key, reply_record=record, reopen=reopened,
                                      conversation_id=conversation_id, journal_extra=f" matched_alias={matched_alias}" if matched_alias else "")
        return {"ok": True, "reply_id": reply_id, "conversation_id": conversation_id, "request_id": req["request_id"], "msg_id": out["msg_id"],
                "at": out["at"], "delivery": out["delivery"], "reopened": reopened, "duplicate": False}

    def _responsible_of_pc(self, pc_id: str, user_id: str) -> dict[str, Any] | None:
        """The entry of ``user_id`` in the list the PC's bot events go to; None when there is none, or the PC is an orphan (a closed pool's PC is
        agents mode only: its events went to no bot list, so nobody replies into it)."""
        possible, pool_id = self.store.bot_pool_of_pc(pc_id)
        return next((r for r in self.store.responsibles(pool_id) if normalize_user_id(r["user_id"]) == user_id), None) if possible else None

    def _check_reopen(self, req: dict[str, Any]) -> None:
        """Raise 409 conversation_closed when a closed request cannot be reopened for a bot reply: the PC was removed or its row is revoked, the
        user already has another open request on this PC (they changed their name or company there), or the PC is at `request_max_open_per_pc`."""
        pc = self.relay.store.pc(req["pc_id"])
        if req["state"] != "closed":
            raise RequestError("conversation_closed", "the request is not closed any more; retry")
        if req["close_reason"] == "pc_removed" or pc is None or pc["state"] == "revoked" or self.store.open_for(req["pc_id"], req["user_sid"]) is not None:
            raise RequestError("conversation_closed", "the request of this conversation is closed and cannot be reopened")
        if self.store.count_open(req["pc_id"]) >= self.relay.settings.request_max_open_per_pc:
            raise RequestError("conversation_closed", "the request is closed and its PC already has the maximum number of open requests")

    async def _deliver(self, req: dict[str, Any], msg: dict[str, Any]) -> str:
        t = self.tunnel(req["pc_id"])
        if t is None:
            return "queued"
        try:
            res = await t.request("request_reply", REPLY_TIMEOUT_S, user=self._user_ref(req), request_id=req["request_id"], msg=msg)
        except (TunnelClosed, asyncio.TimeoutError, Exception):  # noqa: BLE001
            return "queued"
        shown = res.get("shown") if res.get("ok") else 0
        if isinstance(shown, int) and not isinstance(shown, bool) and shown >= 1:
            self.store.mark_shown(req["request_id"], msg["id"])
            return "shown"
        return "queued"

    async def close(self, request_id: str, *, kind: str, operator: str | None = None, reason: str = "") -> dict[str, Any]:
        """Close a request (idempotent). ``kind`` is `support` (needs ``operator``), `idle` or `pc_removed`; it is kept apart from the operator's name.
        Raises RequestError(journal_failed) fail closed, except for `pc_removed`: removing a PC is never blocked by the journal."""
        if kind not in ("support", "idle", "pc_removed") or (kind == "support" and not operator):
            raise ValueError("close: kind must be support (with an operator), idle or pc_removed")
        req = self.store.get(request_id)
        if req is None:
            raise RequestError("unknown_request", "no such request")
        if req["state"] == "closed":
            return req
        who = operator if kind == "support" else "-"
        why = _plain(reason, 200) or kind
        try:
            self._journal(req["pc_name"], req["pc_id"], who, "REQUEST_CLOSE", f"request_id={request_id} by={kind} reason={quote_value(why)}")
        except JournalError:
            if kind != "pc_removed":
                raise RequestError("journal_failed", "the journal is not writable; the request stays open") from None
            _LOG.warning("closing request %s of a removed PC without its journal line: the journal is not writable", request_id)
        if self.store.close(request_id, kind, who, time.time()):
            req = self.store.get(request_id)
            self.publish("closed", req)
            self._changed()
            await self._send_state(req, state="closed", reason=kind)
        return self.store.get(request_id)

    async def close_pc(self, pc_id: str, kind: str = "pc_removed") -> int:
        n = 0
        for req in self.store.open_requests(pc_id):
            try:
                await self.close(req["request_id"], kind=kind)
                n += 1
            except RequestError as exc:
                _LOG.warning("closing request %s failed: %s", req["request_id"], exc.code)
        return n

    async def mark_seen(self, req: dict[str, Any], upto: int) -> None:
        if self._store_seen(req, upto):
            await self._send_seen(req, upto)

    def mark_seen_soon(self, req: dict[str, Any], upto: int) -> None:
        """`mark_seen` for a caller that must not wait between its access check and its answer: stored now, the PC is told by a task of its own."""
        if self._store_seen(req, upto):
            self.relay.sessions.spawn(self._send_seen_quietly(req, upto))

    def _store_seen(self, req: dict[str, Any], upto: int) -> bool:
        if upto > req["seen_upto"] and self.store.mark_seen(req["request_id"], upto):
            self._changed()
            return True
        return False

    async def _send_seen(self, req: dict[str, Any], upto: int) -> None:
        """"Read by support" to the PC, with the request as it is NOW. No await between this read and the tunnel's send queue, so a later
        close or reopen reaches the PC after this frame."""
        cur = self.store.get(req["request_id"]) or req
        extra = {"reason": cur["close_reason"]} if cur["state"] == "closed" else {}
        await self._send_state(req, state=cur["state"], seen_upto=max(upto, cur["seen_upto"]), **extra)

    async def _send_seen_quietly(self, req: dict[str, Any], upto: int) -> None:
        try:
            await self._send_seen(req, upto)
        except Exception:  # noqa: BLE001 — informational, and nobody awaits this task
            pass

    # ------------------------------------------------------------------ housekeeping
    async def tick(self, now: float | None = None) -> None:
        """Idle close (`request_idle_close_s`) and purge (`request_retention_days`); called from the relay's periodic tick. A given ``now`` runs now."""
        if now is None:
            mono = time.monotonic()
            if mono - self._last_sweep < SWEEP_EVERY_S:
                return
            self._last_sweep = mono
        wall = time.time() if now is None else now
        s = self.relay.settings
        for req in self.store.select(state="open", limit=1_000_000):
            if req["updated_at"] < wall - s.request_idle_close_s:
                try:
                    await self.close(req["request_id"], kind="idle")
                except RequestError as exc:
                    _LOG.warning("idle close of %s failed: %s", req["request_id"], exc.code)
        self.store.purge(wall - s.request_retention_days * 86400.0, wall - CMID_TTL_S, wall - BOT_REPLY_TTL_S)
        for rid in [k for k, v in self._notified.items() if v < wall - WAITING_NOTICE_EVERY_S]:
            self._notified.pop(rid, None)
        for key in [k for k, q in self._replies.items() if not q or q[-1] <= time.monotonic() - 60]:
            self._replies.pop(key, None)
        for key in [k for k, q in self._hits.items() if not q or q[-1] <= time.monotonic() - 60]:
            self._hits.pop(key, None)
        mono = time.monotonic()
        for pc_id, counters in list(self._long_run.items()):
            for sid in [k for k, full_at in counters.items() if full_at <= mono]:
                del counters[sid]
            if not counters:
                del self._long_run[pc_id]

    # ------------------------------------------------------------------ documents (tools and resources)
    def _notice_for(self, req: dict[str, Any], mid: str) -> str:
        """The agents-mode notice of one request, wrapped as untrusted (it embeds the user's words)."""
        text = notice_text(req.get("company") or "", req["full_name"], preview_text(self.store.last_user_text(req["request_id"])))
        return wrap_untrusted(CAPABILITY, text, marker_id=mid)

    def _notice_due(self, req: dict[str, Any]) -> bool:
        """Agents mode: an open request, and a closed one that holds a parked bot-mode message (nobody was told of it: it must not be hidden)."""
        return req["state"] == "open" or self.store.has_parked(req["request_id"])

    def entry(self, req: dict[str, Any], mid: str, agents: bool | None = None) -> dict[str, Any]:
        t = self.relay.registry.get(req["pc_id"])
        preview = _plain(self.store.last_text(req["request_id"]), PREVIEW_CHARS)
        out = {"request_id": req["request_id"], "uri": request_uri(req["request_id"]), "pc_id": req["pc_id"], "pc_name": req["pc_name"],
               "pc_online": t is not None, "windows_login": shown_name(req["windows_login"], mid, MAX_LOGIN),
               "full_name": wrap_untrusted(CAPABILITY, req["full_name"], marker_id=mid),
               "company": wrap_untrusted(CAPABILITY, req["company"], marker_id=mid) if req.get("company") else "",
               "conversation_id": req.get("conversation_id"), "state": req["state"],
               "created_at": _iso(req["created_at"]), "updated_at": _iso(req["updated_at"])}
        if req["closed_at"]:
            out["closed_at"], out["close_reason"] = _iso(req["closed_at"]), req["close_reason"]
        out.update(last_msg_id=req["last_msg_id"], last_from=req["last_from"], unread=self.store.unread(req),
                   awaiting_reply=req["state"] == "open" and req["last_from"] == "user",
                   preview=wrap_untrusted(CAPABILITY, preview, marker_id=mid) if preview else "")
        if (not self.bot_mode_of_pc(req["pc_id"]) if agents is None else agents) and self._notice_due(req):
            out["responsibles_missing"], out["notice"] = True, self._notice_for(req, mid)
        return out

    def list_doc(self, *, state: str = "open", pc_id: str | None = None, awaiting: bool | None = None, limit: int = 50, mid: str,
                 agent_id: str = "") -> dict[str, Any]:
        """The queue as the caller sees it: a gateway principal (``agent_id``) only its pool's requests and its pool's mode; a bearer operator
        (agent "") every request (global); each entry has its own pool's mode and the document-level flag is set when any listed entry is in agents mode."""
        scope = self.relay.store.scope_pool(agent_id)  # ANY_POOL for a bearer
        if agent_id:
            agents = not self.bot_mode(scope)
            rows = self.store.select(state=state, pc_id=pc_id, awaiting=awaiting, limit=limit, include_parked=agents, pool_id=scope)
        else:  # a bearer sees every pool: there is no one mode for the document, each entry carries its own PC's (agents mode: responsibles_missing + notice)
            agents = None
            rows = self.store.select(state=state, pc_id=pc_id, awaiting=awaiting, limit=limit, include_parked=True, pool_id=scope)
            if state == "open":  # a closed request that holds a parked message is listed only where its PC is in agents mode
                rows = [r for r in rows if r["state"] == "open" or not self.bot_mode_of_pc(r["pc_id"])]
        out: dict[str, Any] = {"cursor": self.store.cursor(scope), "open": self.store.count_open(pool_id=scope), "awaiting_reply": self.store.count_awaiting(scope)}
        entries = [self.entry(r, mid, agents) for r in rows]
        if agents is None:  # a bearer: the document-level flag is the agents mode of what it lists, never one pool's list standing for all
            if entries:
                agents = any(e.get("responsibles_missing") for e in entries)
            else:  # nothing listed: nobody anywhere is set to handle requests (the relay-wide list and every pool's are empty)
                agents = not (self.bot_mode(None) or any(self.bot_mode(p["pool_id"]) for p in self.relay.store.pools() if p["state"] != "closed"))
        if agents:
            out["responsibles_missing"], out["notice"] = True, RESPONSIBLES_NOTICE
        out["requests"] = entries
        return out

    def request_doc(self, req: dict[str, Any], mid: str, after_id: int = 0) -> dict[str, Any]:
        t = self.relay.registry.get(req["pc_id"])
        sess = self.relay.sessions.for_user(req["pc_id"], req["user_sid"])  # the running session of this request's Windows user
        out: dict[str, Any] = {"request_id": req["request_id"], "uri": request_uri(req["request_id"]), "pc_id": req["pc_id"], "pc_name": req["pc_name"],
                               "pc_online": t is not None}
        if sess is not None:
            out["active_session"] = sess.id
        out.update(windows_login=shown_name(req["windows_login"], mid, MAX_LOGIN), full_name=wrap_untrusted(CAPABILITY, req["full_name"], marker_id=mid),
                   company=wrap_untrusted(CAPABILITY, req["company"], marker_id=mid) if req.get("company") else "",
                   conversation_id=req.get("conversation_id"), state=req["state"], created_at=_iso(req["created_at"]))
        if not self.bot_mode_of_pc(req["pc_id"]) and self._notice_due(req):
            out["responsibles_missing"], out["notice"] = True, self._notice_for(req, mid)
        if req["closed_at"]:
            out["closed_at"], out["close_reason"] = _iso(req["closed_at"]), req["close_reason"]
        out.update(messages=[self.msg_out(m, mid=mid, wrap=True) for m in self.store.messages(req["request_id"], after_id)],
                   last_id=req["last_msg_id"], seen_upto=req["seen_upto"])
        return out

    # ------------------------------------------------------------------ resource provider
    def _live(self, op: Operator) -> bool:
        if op.agent_id:  # a gateway principal is no row of the operators table: its access ends with `principals/end` (it drops the push sessions)
            return True
        try:
            return bool(self.relay.auth.credential_live(op.user_id, op.credential))
        except Exception:  # noqa: BLE001 — no answer from the auth store is no access
            return False

    def can_read(self, op: Operator, uri: str) -> bool:
        if not self._live(op):
            return False
        if uri == LIST_URI:
            return True
        m = REQUEST_URI_RE.fullmatch(uri) if isinstance(uri, str) else None
        return m is not None and self.visible(op, self.store.get(m.group(1)))

    def list(self, op: Operator) -> list[dict[str, Any]]:
        if not self._live(op):
            return []
        out = [{"uri": LIST_URI, "name": "support requests", "mimeType": "application/json",
                "description": "Messages PC users wrote to support: the open requests, newest activity first; updates are pushed"}]
        for r in self.store.select(state="open", limit=LIST_MAX, pool_id=self.relay.store.scope_pool(op.agent_id)):
            out.append({"uri": request_uri(r["request_id"]), "name": f"request {r['request_id']}", "mimeType": "application/json",
                        "description": f"Support request from a user of PC {r['pc_name']}"})
        return out

    def read(self, op: Operator, uri: str) -> list[dict[str, Any]]:
        if not self.can_read(op, uri):
            raise mcp_push.ResourceNotFound(uri)
        mid = new_marker_id()
        if uri == LIST_URI:
            doc = self.list_doc(limit=LIST_MAX, mid=mid, agent_id=op.agent_id)
        else:
            req = self.store.get(REQUEST_URI_RE.fullmatch(uri).group(1))
            if req is None or not self.visible(op, req):
                raise mcp_push.ResourceNotFound(uri)
            doc = self.request_doc(req, mid)
        return [{"uri": uri, "mimeType": "application/json", "text": json.dumps(doc, ensure_ascii=False)}]
