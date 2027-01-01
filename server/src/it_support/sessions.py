# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Session state machine: open (consent) -> active (stream + forced recording + journal) -> ended.

One session per PC (per Windows user on a multi-user PC with feature multi_session: up to MAX_PC_SESSIONS in parallel, PROTOCOL.md
"Parallel sessions") with up to MAX_OPERATORS participants each (operators connected at once; PROTOCOL.md "Several operators").
Everything that must not be skippable lives here, not in a skill: the journal line before
an action, the recorder, the idle/8h caps, and fail-closed on journal/recorder failure."""
from __future__ import annotations

import asyncio
import collections
import contextlib
import datetime as dt
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import shutil
import time
import uuid
import weakref
from dataclasses import dataclass, field
from typing import Any, Callable, Coroutine

from . import frames
from . import input_failed
from . import input_guard
from . import picture_late
from . import quick
from . import screen_errors
from . import targets
from .clientip import normalise_ip, parse_ip_ok, same_ip
from .config import MAX_OPERATORS, MAX_PC_SESSIONS, Brand
from .journal import MAX_DETAIL, JournalError, now_iso, quote_value
from .auth import Operator
from .pcnames import marked, shown_name
from .recorder import (MONITOR_MAX_PIXELS, MPIXEL, QUICK_MONITOR_MAX_PIXELS, CanvasBudget, Recorder, RecorderError,
                       ffmpeg_available, reserve_mb)
from .state import is_quick, pcid8, safe_name
from .surrogates import replace_surrogates
from .targets import Target, TargetError
from .tunnel import BAD_ANSWER, Tunnel, TunnelClosed, drop_revoked
from ._vendor.untrusted import new_marker_id

ERROR_TEXTS = {"denied": "the user on the PC denied access", "timeout": "the user on the PC did not answer in time",
               "no_user": "nobody is logged on to the PC", "busy": "the PC reports a session already running",
               "helper_failed": "the helper on the PC failed to start",
               "helper_blocked": "the helper process was blocked by antivirus/application control or a Windows policy on the PC; "
                                 "ask the PC user (or their IT) to allow \"{exe}\" "
                                 "(trusted application / exclusion) and retry",
               "user_not_active": "the target user is not logged on, or is disconnected, on the PC",
               "target_ambiguous": "the target matches several Windows sessions on the PC",
               "busy_other_user": "a session for another user is running on the PC"}


def error_text(code: str, brand: Brand) -> str:
    """The agent-facing text of a daemon error code; helper_blocked names the installed exe (the brand's product folder)."""
    text = ERROR_TEXTS[code]
    if code == "helper_blocked":
        text = text.format(exe=f"C:\\Program Files\\{brand.product}\\{brand.exe}")
    return text


def daemon_error_text(code: str, detail: str, brand: Brand) -> str:
    """error_text, except for a refusal the PC made because it requires its user's consent, or because that user locked the screen
    (`detail` itself is never shown to the agent)."""
    if code in ("no_user", "denied") and detail.startswith(targets.CONSENT_REQUIRED):
        return ("this PC requires its user's consent (set by the PC's administrator), and no user allowed this request: a user must be signed in "
                "and unlocked at the PC; then call support_session_open again with mode=ask, and that user must press Allow")
    if code == "no_user" and detail.startswith(targets.USER_LOCKED):
        return ("the user at the PC locked the screen, so nobody can answer the consent prompt: the user must unlock it first, then call "
                "support_session_open again with mode=ask")
    return error_text(code, brand)


def sessions_info(sessions: "list[Session]", mark: Callable[[Any], Any] | None = None) -> str:
    """` sessions=[...]` for a refusal text: the PC's running sessions (id, state, user, Windows session, operators)."""
    return " sessions=" + targets.sessions_json([
        {**(s.target or {}), "session_id": s.id, "state": s.state, "operators": [p.operator.name for p in s.live_participants()]}
        for s in sessions], mark)


def refusal_text(code: str, reason: str | None, label: str, pc_name: str, users: list[dict[str, Any]] | None, *,
                 session: "Session | None" = None, version: str = "", sessions: "list[Session] | None" = None, same_win: bool = False,
                 consent_only: bool = False, pc_consent: bool = False, mark: Callable[[Any], Any] | None = None) -> str:
    """The message of a target refusal. Every one but the plain daemon_outdated ends with ` users=[...]`: the PC's Windows users,
    so the agent can pick (the agent renders `code: message`). `mark` is for the agents' text: it marks the logins (the caller marks `label`)."""
    ul = " users=" + targets.users_json(users, mark)
    if sessions and code == "target_required":
        return (f"PC {pc_name} has {len(sessions)} support sessions running; pass user (DOMAIN\\name or SID) or request_id to join that user's "
                f"session or to open one for another user." + sessions_info(sessions, mark) + ul)
    if sessions and code == "target_ambiguous":
        return f"{label} matches several running sessions on PC {pc_name}; pass win_session." + sessions_info(sessions, mark) + ul
    if code == "target_required":
        return (f"PC {pc_name} has several users logged on; pass user (DOMAIN\\name or SID) or request_id "
                f"(win_session only to break a tie)." + ul)
    if code == "target_ambiguous":
        return f"{label} matches several Windows sessions on PC {pc_name}; pass win_session." + ul
    if code == "user_not_active":
        why = ("its Windows session is disconnected: it has no screen to show and nobody to ask, the user must reconnect"
               if reason == "disconnected" else "nobody with that name is logged on")
        if reason == "locked":
            why = "this user locked the screen, so nobody can answer the consent prompt: the user must unlock it first, then use mode=ask"
        return f"{label} is not usable on PC {pc_name} (reason={reason or 'not_logged_on'}; {why})." + ul
    if code == "nobody_logged_in":
        head = (f"nobody is logged in on PC {pc_name}: no Windows user is signed in and unlocked, so the PC shows the logon or lock screen "
                f"and nobody could answer a confirmation. ")
        if consent_only:
            return head + ("This relay opens sessions only with the PC user's consent, so the Windows logon screen cannot be opened: "
                           "a user must sign in or unlock the PC first, then use mode=ask.") + ul
        if pc_consent:
            return head + ("This PC itself requires its user's consent (set by the PC's administrator), so the Windows logon screen cannot be "
                           "opened: a user must sign in or unlock the PC first, then use mode=ask.") + ul
        return head + "Only a mode=no_prompt session can open the Windows logon screen: ask the operator whether to use it." + ul
    if code == "someone_present":
        return (f"a user is signed in and unlocked at PC {pc_name} (the PC's own list is newer than the relay's): the Windows logon screen is only for a PC "
                f"where nobody is at it. Use mode=ask (that user confirms), or pass user=<that user> to open a session for them." + ul)
    if code == "busy_other_user":
        t = session.target if session is not None else None
        who = (t or {}).get("login") or "nobody"
        if mark is not None and (t or {}).get("login"):
            who = mark(t.get("raw_login", t["login"]))
        win = (t or {}).get("win_session")
        ops = ", ".join(f"{p.operator.name} ({p.kind})" for p in session.live_participants()) if session is not None else ""
        head = f"PC {pc_name}: a session for {who} (Windows session {win if win is not None else 'unknown'}) is running, operators: {ops or 'none'}; "
        if same_win:
            return head + "that Windows session already has a support session: wait for it to end or ask them to close it." + ul
        return head + "this PC's program runs one session per PC: wait, or update it" + ul
    if code == "daemon_outdated" and reason == "logon_screen":
        return (f"nobody is logged in on PC {pc_name} and the program on it (version {version or 'unknown'}) cannot show the Windows "
                f"logon screen; it must be updated" + ul)
    if code == "daemon_outdated":
        return f"the program on PC {pc_name} (version {version or 'unknown'}) cannot choose the Windows user; it must be updated"
    return code


def refusal(code: str, reason: str | None, who: str, pc_name: str, users: list[dict[str, Any]] | None, *, note: str = "",
            **kw: Any) -> "SessionError":
    """The SessionError of a target refusal, with both texts: for people and for agents. `who` is the login or SID the refusal names, as
    received; `note` the relay's own words after it."""
    mid = new_marker_id()

    def mark(login: Any) -> Any:
        return shown_name(login, mid, targets.MAX_LOGIN)

    def text(head: str, **extra: Any) -> str:
        return refusal_text(code, reason, (head + note) or "the user", pc_name, users, **kw, **extra)

    return SessionError(code, text(targets.clean_login(who)), text(mark(who) or "", mark=mark))


def consent_required_text(pc_name: str) -> str:
    """The refusal of a session or place that would not ask the user of an installed PC (setting require_consent)."""
    return (f"this relay opens a session on PC {pc_name} only with the consent of the user at the PC: mode=no_prompt is switched off by the relay's "
            f"administrator. Call support_session_open again with mode=ask; the user at the PC must press Allow. Do not retry mode=no_prompt.")


def _target_from_res(raw: Any) -> dict[str, Any] | None:
    """The daemon's `res.target` ({win_session, sid|null, login|null}) as the session's target; None when it is not usable."""
    if not isinstance(raw, dict) or not targets.valid_win_session(raw.get("win_session")):
        return None
    login = raw.get("login")
    if not isinstance(login, str) or len(login) > targets.MAX_LOGIN:
        login = None
    out = {"win_session": raw["win_session"], "sid": targets.norm_sid(raw.get("sid")),
           "login": None if login is None else targets.clean_login(login)}
    if out["login"] != login:
        out["raw_login"] = login  # for agents: a name is judged as received (pcnames)
    return out


DAEMON_ERRORS = {"denied", "timeout", "no_user", "busy", "helper_failed", "helper_blocked", "user_not_active", "target_ambiguous", "busy_other_user",
                 "target_required", "someone_present"}
TARGET_ERRORS = ("target_required", "user_not_active", "target_ambiguous", "someone_present")  # a session_start refusal that names the Windows user
REASONS = ("not_logged_on", "disconnected")
# Per-viewer backlog is bounded in BYTES (a tile's size varies by two orders of magnitude: a 64x64 delta vs a keyframe strip).
# Past the soft limit, which counts tiles only, delta tiles are dropped (never keyframe tiles). The hard limit is for tiles and control
# messages together: a viewer whose backlog passes it (a stalled link piling up requested keyframes) is disconnected with 1013 and resumes.
VIEWER_BACKLOG_BYTES = 8 * 1024 * 1024
VIEWER_BACKLOG_HARD_BYTES = 64 * 1024 * 1024
VIEWER_MESSAGE_OVERHEAD = 512  # a queued control message counts as its bytes plus this
CURSOR_MAX = 1_000_000
PC_END_REASONS = ("client_abort", "helper_lost", "user_logoff", "service_stop")  # what a PC may end a session with; else pc_other
END_REASON_MAX = 64  # of an unknown end reason from the PC (pc_reason in the journal)
_LOG = logging.getLogger("support")
KEYFRAME_MIN_INTERVAL = 1.0
KEYFRAME_WAIT_S = 3.0
RESUME_GRACE_S = 0.0
LINK_REOPEN_COOLDOWN_S = 10.0  # after a FAILED reopen, per link (protects the PC user from prompt spam)
OPEN_PAUSE_S = 10.0  # after a refused, unanswered or withdrawn request of support_session_open: per caller and PC, before the next prompt
OPEN_CLAIM_S = 120.0  # an allowed place whose opener makes no call on the session leaves after this
OPEN_RESULT_KEEP_S = 600.0  # support_session_status tells how a request ended for this long
REQUEST_STATES = {"denied": "refused", "timeout": "timed_out", "withdrawn": "withdrawn"}  # error code -> state told; else "failed"
LINK_SECRET_MAX = 128  # longer link_secret values are refused without hashing
LINK_MAX_AGE_S = 86400.0  # hard cap on a link's total life since its first open, whatever the sliding window says
MAX_LINKS = 10000  # above this no secret is issued (single-use behaviour) + one warning
ACK_HOLD_BYTES = 8 * 1024 * 1024  # a recorder with more than this queued holds back the screen_ack of its tunnel
ACK_HOLD_MAX_S = 5.0  # the agent's own timeout is 15 s from sending
ACK_POLL_S = 0.05
ACK_HELD_MAX = 64  # at most this many screen_ack of a tunnel wait; the oldest is dropped
THIN_MAX_S = 10.0  # a long recording keeps at least one frame per this many seconds
VIEWER_CONTROL_PAUSE_S = 300.0  # without control input from the web viewer, this long ends a place's control period
VIEWERS_PER_PLACE = 8  # viewer connections of one place, and of one link, waiting and attached together
# recorder failure code -> end reason; every other code is recorder_failed
RECORDER_REASONS = {"screen_too_large": "screen_too_large", "relay_busy": "relay_busy",
                    "recording_limit": "recording_limit", "disk_reserve": "recording_limit"}


def link_key(ticket: str) -> str:
    """The identity of a viewer link in memory and logs: the raw ticket is never stored in `links`."""
    return hashlib.sha256(ticket.encode("utf-8", "replace")).hexdigest()


def _secret_digest(secret: str) -> bytes:
    return hashlib.sha256(secret.encode("utf-8", "replace")).digest()


class ViewerSeat:
    """What one viewer connection counts toward: its link and the place it is attached to, or waits at. Given back when the connection
    is gone. All of it is synchronous, so a check and its take are one step. After ``release`` a take counts nothing and succeeds: the
    connection was lost while it waited, and its caller finds that out by itself."""

    def __init__(self) -> None:
        self.link: ViewerLink | None = None
        self.place: Participant | None = None
        self.gone = False

    def take_link(self, link: ViewerLink) -> bool:
        """False, and nothing changed, when the link has VIEWERS_PER_PLACE connections already."""
        if self.gone or link is self.link:
            return True
        if len(link.seats) >= VIEWERS_PER_PLACE:
            return False
        if self.link is not None:
            self.link.seats.discard(self)
        link.seats.add(self)
        self.link = link
        return True

    def take_place(self, p: Participant) -> bool:
        """Count at ``p`` instead of the former place; False, and nothing changed, when ``p`` is full."""
        if self.gone or p is self.place:
            return True
        if p.full:
            return False
        self.leave_place()
        p.seats.add(self)
        self.place = p
        return True

    def leave_place(self) -> None:
        if self.place is not None:
            self.place.seats.discard(self)
            self.place = None

    def release(self) -> None:
        """The connection is gone; it may be called again."""
        self.gone = True
        self.leave_place()
        if self.link is not None:
            self.link.seats.discard(self)
            self.link = None


@dataclass(eq=False)
class ViewerLink:
    """A viewer link after its first open (PROTOCOL.md "Reusable viewer links"). In memory only; the browser secret is kept
    as a digest and neither it nor the ticket is ever logged (logs carry key[:12])."""
    key: str
    pc_id: str
    pc_name: str
    session_id: str  # the place it currently names (rebound after a reopen into a new session)
    pid: str
    operator: Operator
    kind: str
    purpose: str
    ip: str  # normalised client IP of the FIRST open
    secret_hash: bytes
    idle_since: float  # monotonic; set at creation and whenever viewers drops to 0
    viewers: int = 0  # sockets connected through this link (incl. ones waiting in link_ended / reopening)
    reopening: "asyncio.Task | None" = None
    reopen_waiters: int = 0
    making: tuple[str, str] | None = None  # (session id, pid) of the place the reopen under way has reserved: it is named above only on success
    reopen_failed_at: float = -1e9
    target_sid: str | None = None  # the Windows user the session was pinned to: a reopen is for the same user
    target_login: str | None = None  # for messages only
    created: float = field(default_factory=time.monotonic)
    issued_at: float = field(default_factory=time.time)  # wall clock: compared with the principals/end marks
    revoked: str = ""  # an explicit close, a pool suspension / close or principals/end took the link: why. Set before anything is awaited; no reopen after it
    seats: set[ViewerSeat] = field(default_factory=set)  # connections through this link that are not gone yet (VIEWERS_PER_PLACE)

    @property
    def asking(self) -> bool:
        """A reopen of the link is under way."""
        return self.reopening is not None and not self.reopening.done()

    def too_old(self, now: float) -> bool:
        return now - self.created > LINK_MAX_AGE_S

    def expired(self, now: float, window: float) -> bool:
        if self.too_old(now):
            return True  # absolute lifetime, even while connected or parked in link_ended
        return self.viewers == 0 and now - self.idle_since > window

    def secret_ok(self, secret: str) -> bool:
        return hmac.compare_digest(_secret_digest(secret), self.secret_hash)


class SessionError(Exception):
    """code: busy | pc_offline | denied | timeout | no_user | helper_failed | helper_blocked | journal_unavailable | recorder_unavailable |
    withdrawn | session_ended | rate_limited ..."""

    def __init__(self, code: str, message: str | None = None, agent_message: str | None = None) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code  # for people (the viewer)
        self.agent_message = agent_message or self.message  # for agents: what the PC supplied is marked (pcnames)


def _plain_value(v: Any) -> str:
    return "".join(c if c.isalnum() or c in "_-" else "?" for c in str(v))[:24] or "none"


DETAIL_MAX = 300


def _clean_detail(v: Any) -> str:
    """Daemon-supplied free text for the journal/log only: control chars (newlines would forge journal lines) stripped, capped."""
    if not isinstance(v, str):
        return ""
    return "".join(c if c.isprintable() else " " for c in v).strip()[:DETAIL_MAX]


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def seconds(v: float) -> int | float | None:
    """A setting in seconds as it is told: 1800, not 1800.0; None for inf or nan, which set no limit."""
    if not math.isfinite(v):
        return None
    return int(v) if v == int(v) else v


class ControlPeriod:
    """One period of a place's control through the web viewer, open between its VIEWER_CONTROL start and end lines (PROTOCOL.md §I).

    Every forwarded control event lies between the two lines: the period is found, its start line written and the send put into
    ``sending`` with no await in between; the send may wait (the tunnel's send lock, a slow socket: the server waits BEFORE it writes
    the frame), so it is a task of its own, and ``Session.end_control`` cancels it in the same step that writes the end line. A
    cancelled send never reaches the socket; one that did is counted in the step that handed it over."""

    def __init__(self) -> None:
        self.first = self.last = self.seen = time.monotonic()  # first and last forwarded input; the pause runs from `seen` (arrival)
        self.last_wall = time.time()
        self.clicks = self.wheel = self.keys = self.sas = 0
        self.sending: set[asyncio.Task] = set()

    def expired(self) -> bool:
        return time.monotonic() - self.seen >= VIEWER_CONTROL_PAUSE_S

    async def forward(self, events: list[dict[str, Any]], send: Callable[[], Coroutine[Any, Any, None]]) -> None:
        """``send`` these control events; they count only when they went out. Returns without an error when the period ended first."""
        arrived, wall = time.monotonic(), time.time()
        self.seen = arrived

        async def deliver() -> None:
            await send()
            # no await from here on: the end line cannot come between the send and its count
            self.last, self.last_wall = max(self.last, arrived), max(self.last_wall, wall)
            self._count(events)

        task = asyncio.get_running_loop().create_task(deliver())
        self.sending.add(task)
        try:
            await asyncio.wait([task])
        except asyncio.CancelledError:
            task.cancel()
            raise
        finally:
            self.sending.discard(task)
        if not task.cancelled():
            task.result()

    def _count(self, events: list[dict[str, Any]]) -> None:
        """Numbers only: what was pressed or typed is never kept."""
        for e in events:
            k = e["k"]
            if k == "down":
                self.clicks += 1
            elif k == "wheel":
                self.wheel += 1
            elif k == "key":
                self.keys += 1 if e["down"] else 0
            elif k == "text":
                self.keys += len(e["s"])
            elif k == "sas":
                self.sas += 1

    def end_detail(self, pid: str) -> str:
        return (f"phase=end pid={pid} duration_s={int(self.last - self.first)} last_input={_iso(self.last_wall)} "
                f"clicks={self.clicks} wheel={self.wheel} keys={self.keys} sas={self.sas}")


LINE_PC_OFFLINE = "PC went offline"
LINE_PLACE_LEFT = "the operator left the session"
LINE_SESSION_ENDED = "session ended"
LINE_CANCELLED = "cancelled"
LINE_UNEXPECTED = "unexpected relay error"  # never the exception's own text: it can hold paths


class TransferLine:
    """The result line that a file transfer (``event``: FILE_PUT or FILE_GET) owes the journal. Made in the step that writes its start line
    and kept in ``Participant.lines`` until it is written: whatever ends the transfer first writes it, and nothing writes a second one."""

    def __init__(self, s: "Session", who: "Participant", event: str, path: str) -> None:
        self.s, self.who, self.event, self.path = s, who, event, path  # the path of the start line
        self.failure: str | None = None  # the error the transfer was settled with as a failure, whether or not the line could be written
        self.error: str | None = None  # the same, only when that line is in the journal
        # set from when the PC can answer: (path it named, error if it is one) when its answer settles the transfer, else None
        self.answered: Callable[[], tuple[str | None, Any] | None] | None = None
        self.tail: Callable[[str | None], str] = lambda path: ""  # more fields of an ok line, from the path the PC named
        who.lines[self] = None

    def ok(self, path: str | None, before: str = "") -> None:
        self._write(f"path={quote_value(path or self.path)}{before} result=ok{self.tail(path)}")

    def failed(self, error: str, real_path: str = "") -> None:
        if self not in self.who.lines:
            return
        self.failure = error
        if self._write(f"path={quote_value(self.path)} result=error error={quote_value(error)}"
                       + (f" real_path={quote_value(real_path)}" if real_path else "")):
            self.error = error

    def cut(self, error: str) -> None:
        """The transfer ends with no wait for the PC: its answer when that is here already, else the relay's ``error``."""
        answer = self.answered() if self.answered is not None else None
        if answer is None:
            self.failed(error)
        elif answer[1] is None:
            self.ok(answer[0])
        else:
            self.failed(str(answer[1]), answer[1].real_path)

    def broken(self, exc: BaseException) -> None:
        """The transfer ends by a cancelled call or by an exception that nothing expects."""
        self.cut(LINE_CANCELLED if isinstance(exc, asyncio.CancelledError) else LINE_UNEXPECTED)

    def _write(self, detail: str) -> bool:
        """Tried once: a line that cannot be written ends the session (Session.log) and stops nothing else. True when this call
        put the line in the journal."""
        if self not in self.who.lines:
            return False
        del self.who.lines[self]
        try:
            self.s.log(self.event, detail, who=self.who)
        except JournalError:
            return False
        return True


class Participant:
    """One operator (a person at the viewer, or an AI agent) connected to a session. A session has up to MAX_OPERATORS.
    Everything that must not leak between operators is per participant: the resume token, the downloads, the idle clock."""

    def __init__(self, op: Operator, kind: str, mode: str, purpose: str = "") -> None:
        self.purpose = purpose
        self.pid = "p_" + uuid.uuid4().hex[:10]
        self.operator, self.kind, self.mode = op, kind, mode
        self.credential = op.credential  # the static token / OAuth grant that opened this place; its revocation drops the participant
        self.state = "joining"  # joining | active | left
        self.left_at: float | None = None  # wall clock, with left_reason: when and why the place left
        self.left_reason: str | None = None
        self.consent: str | None = None
        self.asking = False  # the PC user is being asked whether this place may join
        self.joined_at = time.time()
        self.viewers: set["Viewer"] = set()
        self.resume_token = secrets.token_urlsafe(16)
        self.downloads: dict[str, dict[str, Any]] = {}
        self.last_activity = time.monotonic()
        self.calls = 0  # tool calls under way that hold the idle clock (mcp_tools.Ctx)
        self.hold_until = 0.0  # wall clock, like Session.expires_at: the place does not leave as idle before it (support_session_hold)
        self.control: ControlPeriod | None = None  # the running period of control through the web viewer
        self.control_lost = False  # an end line of this place could not be written: no more control input from it
        self.via_ai_link = False  # a manual place made for the viewer of the operator's AI link: MCP calls without `kind` never act as it
        self.leaving = False  # about to go in the same action as another place: it does not keep the session going
        self.seats: set[ViewerSeat] = set()  # viewer connections of this place that are not gone yet, waiting ones included
        self.cut_offs = 0  # attachments in a row that the relay had to end
        self.watched = False  # a viewer has been attached to it
        self.pulling = 0  # downloads under way
        self.uploads = 0  # uploads not finished: sending, or waiting for the PC's confirmation
        self.lines: dict[TransferLine, None] = {}  # file transfers whose result line is not written yet, in the order of their start
        self.request: tuple | None = None  # (purpose, mode, target) as support_session_open got them; None: not made by that tool
        self.error: SessionError | None = None  # why the request ended before the place was admitted; the first reason stands
        self.settled = asyncio.Event()  # the request is over: admitted and ready, or left
        self.answer_due = False  # the answer of support_session_open has not been given yet (support_session_status gives it)
        self.unclaimed = False  # its opener has made no call on the session since Allow

    @property
    def name(self) -> str:
        return self.operator.name

    @property
    def live(self) -> bool:
        return self.state != "left"

    @property
    def full(self) -> bool:
        return len(self.seats) >= VIEWERS_PER_PLACE

    def touch(self) -> None:
        self.last_activity = time.monotonic()

    async def wait_settled(self, timeout: float) -> None:
        """Until the request is over, at most ``timeout`` seconds."""
        if timeout > 0 and not self.settled.is_set():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.settled.wait(), timeout)

    def public(self) -> dict[str, Any]:
        return {"pid": self.pid, "name": self.operator.name, "kind": self.kind}

    def info(self) -> dict[str, Any]:
        return {"pid": self.pid, "name": self.operator.name, "kind": self.kind, "mode": self.mode, "state": self.state,
                "joined_at": _iso(self.joined_at), "viewers": len(self.viewers), "idle_s": int(time.monotonic() - self.last_activity)}


def _plain(v: Any, depth: int = 0) -> Any:
    """``v`` in values JSON has a form for: NaN, infinity and anything nested deeper than 16 become null."""
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    if isinstance(v, (dict, list, tuple)):
        if depth >= 16:
            return None
        return {str(k): _plain(x, depth + 1) for k, x in v.items()} if isinstance(v, dict) else [_plain(x, depth + 1) for x in v]
    return v


def encode_message(obj: dict[str, Any]) -> bytes:
    """A message to a viewer as UTF-8 JSON. Characters UTF-8 cannot carry become U+FFFD; NaN and infinity become null (a browser
    refuses a message that holds them)."""
    try:
        text = json.dumps(obj, ensure_ascii=False, allow_nan=False)
    except (ValueError, RecursionError):
        text = json.dumps(_plain(obj), ensure_ascii=False, allow_nan=False)
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:  # only surrogates have no UTF-8 form
        return replace_surrogates(text).encode("utf-8")


class Viewer:
    """The outgoing side of one viewer connection: a bounded queue and the latest cursor position, drained by one sender. Queueing
    and closing never raise: a viewer that cannot be served is closed, and only that one."""

    def __init__(self, session: "Session", ip: str, participant: Participant | None = None,
                 on_close: Callable[[], None] | None = None) -> None:
        self.session, self.ip = session, ip
        self.participant = participant if participant is not None else getattr(session, "opener", None)
        self.on_close = on_close  # called once, by the close that decides
        # items: ("j", bytes) encoded control message, ("b", raw) delta tile, ("k", raw) keyframe tile (never dropped)
        self.out: collections.deque = collections.deque()
        self.ntiles = 0
        self.qbytes = 0  # bytes of queued tiles (the soft backlog bound)
        self.ctlbytes = 0  # of queued control messages, VIEWER_MESSAGE_OVERHEAD each included
        self.cursor: bytes | None = None  # the latest cursor position not sent yet, outside the queue
        self._cursor_turn = False
        self.wake = asyncio.Event()
        # A new viewer starts at a keyframe: until one arrives, delta tiles are skipped (the daemon is asked for one).
        self.need_key = True
        self.need_key_since = time.monotonic()
        # A keyframe was requested after the last drop and none has arrived since (re-requested after KEYFRAME_WAIT_S).
        self.key_pending = False
        self.key_requested_at = 0.0
        self.closed = False
        self.close_code = 1000
        self.clip_turn = asyncio.Lock()  # the clipboard actions of this viewer run one after another
        self.clips = 0  # of them: under way or waiting for their turn
        # trace (PROTOCOL.md-independent; logged and exposed by stats())
        self.attached_at = time.monotonic()
        self.first_tile_ms: int | None = None
        self.first_key_ms: int | None = None
        self.sent_tiles = self.sent_bytes = 0
        self.key_tiles_sent = self.key_bytes_sent = 0
        self.drop_events = self.dropped_tiles = self.dropped_bytes = 0
        self.key_requests = 0

    def send_json(self, obj: dict[str, Any]) -> None:
        """Queue a control message. Never raises: a message that cannot be queued closes this viewer."""
        if self.closed:
            return
        try:
            self.send_encoded(encode_message(obj))
        except Exception as exc:  # noqa: BLE001
            self._fail(exc)

    def send_encoded(self, data: bytes) -> None:
        if not self.closed:
            self._put("j", data)

    def set_cursor(self, data: bytes) -> None:
        """The latest cursor position; it replaces one that was not sent yet and is not part of the queue."""
        if not self.closed:
            self.cursor = data
            self.wake.set()

    def _put(self, kind: str, data: bytes) -> None:
        cost = len(data) + (VIEWER_MESSAGE_OVERHEAD if kind == "j" else 0)
        queued = self.qbytes + self.ctlbytes + cost
        if queued > VIEWER_BACKLOG_HARD_BYTES:
            _LOG.warning("viewer backlog over hard limit, disconnecting: session=%s queued_bytes=%d", getattr(self.session, "id", "?"), queued)
            self.close(1013, {"t": "error", "reason": "viewer_too_slow"})
            return
        if kind == "j":
            self.ctlbytes += cost
        else:
            self.ntiles += 1
            self.qbytes += cost
        self.out.append((kind, data))
        self.wake.set()

    def _log_error(self, exc: Exception) -> None:
        _LOG.warning("viewer closed after an error: session=%s error=%s", getattr(self.session, "id", "?"), type(exc).__name__)

    def _fail(self, exc: Exception) -> None:
        self._log_error(exc)
        self.close(1011)

    def _request_key(self) -> None:
        now = time.monotonic()
        if self.key_pending and now - self.key_requested_at < KEYFRAME_WAIT_S:
            return  # a keyframe is already on its way: do not pile up requests
        self.key_pending = True
        self.key_requested_at = now
        self.key_requests += 1
        self.session.request_keyframe()

    def offer_tile(self, raw: bytes, keyframe: bool) -> None:
        """Queue a screen tile. Never raises, like ``send_json``."""
        if self.closed:
            return
        try:
            self._offer_tile(raw, keyframe)
        except Exception as exc:  # noqa: BLE001
            self._fail(exc)

    def _offer_tile(self, raw: bytes, keyframe: bool) -> None:
        if self.need_key and not keyframe:
            # a daemon that never flags a keyframe must not leave the viewer blank forever
            if time.monotonic() - self.need_key_since < KEYFRAME_WAIT_S:
                return
            self.need_key = False
        if not keyframe and self.qbytes + len(raw) > VIEWER_BACKLOG_BYTES:
            # slow viewer: drop only the queued DELTA tiles (keyframe tiles and control messages stay), skip deltas until
            # a keyframe arrives, and ask for one unless one is already in flight
            kept: collections.deque = collections.deque()
            for x in self.out:
                if x[0] == "b":
                    self.ntiles -= 1
                    self.qbytes -= len(x[1])
                    self.dropped_tiles += 1
                    self.dropped_bytes += len(x[1])
                else:
                    kept.append(x)
            self.out = kept
            self.dropped_tiles += 1
            self.dropped_bytes += len(raw)
            self.drop_events += 1
            self.need_key = True
            self.need_key_since = time.monotonic()
            _LOG.info("viewer backlog: session=%s dropped delta tiles total=%d bytes=%d events=%d queued_bytes=%d",
                      getattr(self.session, "id", "?"), self.dropped_tiles, self.dropped_bytes, self.drop_events, self.qbytes)
            self._request_key()
            return
        if keyframe:
            self.need_key = False
            self.key_pending = False
        self._put("k" if keyframe else "b", raw)

    def take(self) -> tuple[str, Any] | None:
        """Writer side: pop the next item to send and do the byte accounting and the attach->first-tile trace; None when there is
        nothing. A queued item goes before a new cursor position, and a long queue does not hold the cursor back."""
        if self.cursor is not None and (self._cursor_turn or not self.out):
            data, self.cursor, self._cursor_turn = self.cursor, None, False
            return "j", data
        if not self.out:
            return None
        kind, data = self.out.popleft()
        self._cursor_turn = True
        if kind == "j":
            self.ctlbytes = max(0, self.ctlbytes - len(data) - VIEWER_MESSAGE_OVERHEAD)  # the final message of a close was never counted
        else:
            self.ntiles = max(0, self.ntiles - 1)
            self.qbytes = max(0, self.qbytes - len(data))
            self._traced(kind == "k", data)
        return kind, data

    def _traced(self, keyframe: bool, raw: bytes) -> None:
        ms = int((time.monotonic() - self.attached_at) * 1000)
        self.sent_tiles += 1
        self.sent_bytes += len(raw)
        if keyframe:
            self.key_tiles_sent += 1
            self.key_bytes_sent += len(raw)
        sid = getattr(self.session, "id", "?")
        if self.first_tile_ms is None:
            self.first_tile_ms = ms
            _LOG.info("viewer first tile: session=%s first_tile_ms=%d keyframe=%s bytes=%d", sid, ms, keyframe, len(raw))
        if keyframe and self.first_key_ms is None and len(raw) > 1 and raw[1] & 0x02:  # end-of-frame flag of the keyframe
            self.first_key_ms = ms
            _LOG.info("viewer first keyframe complete: session=%s ms=%d keyframe_tiles=%d keyframe_bytes=%d",
                      sid, ms, self.key_tiles_sent, self.key_bytes_sent)

    def stats(self) -> dict[str, Any]:
        return {
            "age_s": round(time.monotonic() - self.attached_at, 1), "first_tile_ms": self.first_tile_ms, "first_keyframe_ms": self.first_key_ms,
            "sent_tiles": self.sent_tiles, "sent_bytes": self.sent_bytes,
            "keyframe_tiles_sent": self.key_tiles_sent, "keyframe_bytes_sent": self.key_bytes_sent,
            "queued_tiles": self.ntiles, "queued_bytes": self.qbytes,
            "drop_events": self.drop_events, "dropped_tiles": self.dropped_tiles, "dropped_bytes": self.dropped_bytes,
            "keyframe_requests": self.key_requests,
        }

    def close(self, code: int = 1000, final: dict[str, Any] | None = None) -> None:
        """Close this viewer: the queue is dropped, ``final`` is the one message still sent. The first call decides; later ones do
        nothing. Never raises."""
        if self.closed:
            return
        self.closed, self.close_code = True, code
        self.out.clear()
        self.cursor = None
        self.ntiles = self.qbytes = self.ctlbytes = 0
        if final is not None:
            try:
                self.out.append(("j", encode_message(final)))
            except Exception as exc:  # noqa: BLE001 — the close goes on without the message
                self._log_error(exc)
        self.wake.set()
        if self.on_close is not None:
            try:
                self.on_close()
            except Exception as exc:  # noqa: BLE001
                self._log_error(exc)


PC_EVENT_BURST = 20  # journal lines of one PC event kind of a session in a row ...
PC_EVENT_EVERY_S = 30.0  # ... then one per this many seconds (PROTOCOL.md §I)
pc_event_clock = time.monotonic  # the clock of this limit
late_clock = time.monotonic  # the clock of a late picture: its duration and its expiry


@dataclass
class PCEventLimit:
    """The limit on the journal lines of one PC event kind of a session."""

    full_at: float = 0.0  # when all PC_EVENT_BURST lines are free again
    timer: asyncio.TimerHandle | None = None

    def wait_s(self, now: float) -> float:
        """How long until the next line is allowed (0: now)."""
        return max(0.0, self.full_at - (PC_EVENT_BURST - 1) * PC_EVENT_EVERY_S - now)

    def take(self, now: float) -> None:
        self.full_at = max(self.full_at, now) + PC_EVENT_EVERY_S


@dataclass(frozen=True)
class WaitingEvent:
    """A PC event over the limit that has no journal line yet."""

    detail: str
    at: str  # journal.now_iso() at its arrival
    skipped: int  # events of this kind before it, since the previous line, that get no line


def _late_detail(w: WaitingEvent) -> str:
    """The detail of a line that is written late or stands for several events: the relay's own keys first."""
    return f"event_at={w.at} skipped={w.skipped}" + (f" {w.detail}" if w.detail else "")


def _sum_rows(rows: list[dict[str, Any]] | None, keys: tuple[str, ...], report: dict[str, Any]) -> list[dict[str, Any]]:
    """The rows of input reports with `report` added: one row for each value of `keys`, the newest first; its `count` is the sum,
    the other fields and `at` are those of this report."""
    rows = rows or []
    same = [r for r in rows if all(r[k] == report[k] for k in keys)]
    row = {**report, "count": report["count"] + sum(r["count"] for r in same), "at": _iso(time.time())}
    return [row, *(r for r in rows if r not in same)]


class Session:
    def __init__(self, mgr: "SessionManager", pc: dict[str, Any], tunnel: Tunnel, op: Operator, mode: str, kind: str, purpose: str,
                 target: dict[str, Any] | None = None) -> None:
        self.mgr = mgr
        # The Windows session this session is pinned to: {win_session, sid|None, login|None}. Provisional (the relay's pick)
        # until the daemon's answer says where the helper really runs. None = not pinned (old daemon, quick PC).
        self.target = target
        # What the session shows: "desktop" (a signed-in user's desktop), "logon" (nobody signed in) or "locked" (the lock screen). Set from the
        # daemon's `res.screen` and `session_target` (feature logon_screen); always "desktop" for a daemon without it.
        self.screen = "desktop"
        self.pending_target: tuple[dict[str, Any] | None, str] | None = None  # a session_target that arrived before the open was answered
        # The last asynchronous error the PC reported for this session (D->R `error`, today only `sas_failed`): {error, detail, at}. The agent reads it
        # in support_session_status (and in the support_keys answer); cleared when a new Ctrl+Alt+Del is sent.
        self.last_error: dict[str, str] | None = None
        # Why the PC sends no picture now (D->R `screen_error`): {code, step, errno, at}, of the relay's fixed lists. A field of its own, not
        # last_error: the first accepted picture clears it, a Ctrl+Alt+Del does not.
        self.screen_error: dict[str, Any] | None = None
        self.reports_refused = 0  # screen_error, picture_late, input_refused and input_failed reports not valid
        # Remote input the PC dropped on its own windows (D->R `input_refused`): [{window, by, count, at}], one row for each pair of
        # window and by, newest first; None = none.
        self.input_refused: list[dict[str, Any]] | None = None
        # Remote input that Windows did not take (D->R `input_failed`): [{kind, by, count, errno, at}], one row for each pair of kind
        # and by, newest first; None = none. agent_failures counts the reports with by agent: support_steps stops on a new one.
        self.input_failed: list[dict[str, Any]] | None = None
        self.agent_failures = 0
        self._prompt_told = False  # the viewers were told pc_prompt open:true
        # The screen picture waits on the PC (D->R `picture_late`): {since, at, age_s, dropped}, numbers and our own times; None = not late.
        # A tile does not clear it: late tiles keep arriving.
        self.picture_late: dict[str, Any] | None = None
        self._late_from = 0.0  # late_clock() at the first report of the period
        self._late_seen = 0.0  # late_clock() at its newest report
        self._late_max_ms = 0  # the largest age of the period
        self._late_dropped_base = 0  # the PC's count of dropped frames at the end of the period before
        self._late_timer: asyncio.TimerHandle | None = None  # the expiry, one per session
        self._late_told = False  # a viewer was told of this period, so the viewers are told its end
        self.cursor_seen = False  # the PC sent a cursor position: its helper's stream loop ran
        self.unrouted_before = 0  # tunnel.tiles_unrouted when this session became active
        self.end_cause: str | None = None  # of an end no_screen_stream: reported | none_reported | agent_too_old
        # The journal lines of PC events (pc_event): the limit of each kind, and the newest event of a kind that waits for it, in
        # the order of those events' arrival, oldest first.
        self.event_limits: dict[str, PCEventLimit] = {}
        self.events_waiting: dict[str, WaitingEvent] = {}
        self.id = "s_" + uuid.uuid4().hex[:20]
        self.pc_id, self.pc_name = pc["pc_id"], pc["name"]
        self.tunnel, self.operator = tunnel, op  # operator = the opener (the first participant)
        self.mode, self.kind, self.purpose = mode, kind, purpose
        # Every participant the session has had, by pid (a left one stays for lookups; the live ones have state != "left").
        self.opener = Participant(op, kind, mode, purpose)
        self.participants: dict[str, Participant] = {self.opener.pid: self.opener}
        self.state = "pending_consent"
        self.consent: str | None = None
        self.created_at = time.time()
        self.started_at: float | None = None
        self.ended_at: float | None = None
        self.end_reason: str | None = None
        self.last_activity = time.monotonic()
        self.expires_at = self.created_at + mgr.settings.max_session_s
        self.viewers: set[Viewer] = set()
        self.recorder: Recorder | None = None
        self.recording_rel: str | None = None
        self.quick = is_quick(pc)
        self.max_pixels = QUICK_MONITOR_MAX_PIXELS if self.quick else MONITOR_MAX_PIXELS  # of one monitor or screenshot
        self.recording_max_bytes = (mgr.settings.quick_recording_max_mb if self.quick else mgr.settings.recording_max_mb) << 20
        self.recording_thinned = False
        self.recorder_code: str | None = None  # the recorder's failure that ended the session
        self.tiles_refused = 0  # tiles that were not a JPEG
        self.cursors_refused = 0  # cursor positions that were not two whole numbers within CURSOR_MAX
        # The monitor stays unset (index 0 as a placeholder) while no monitors list is known: the Windows service hello sends
        # `monitors: []` and the helper's list arrives later. `on_monitors_list` then picks the primary one, once.
        # This session's own monitor list: on RDS every Windows session has its own monitors (a copy of the hello list until the daemon's
        # `monitors {session_id, list}` replaces it). `stream` is the tile header byte 3 (0 on a legacy tunnel; set by _open_new).
        self.monitors: list[dict[str, Any]] = list(tunnel.monitors)
        self.stream = 0
        self.monitor = self.primary_monitor
        self.monitor_set = bool(self.monitors)
        self.quality = 60
        self.first_tile_at: float | None = None
        self.active_since: float | None = None
        self.tiles = 0
        self.grids: dict[int, dict[str, Any]] = {}
        self.desktop_dir: str | None = None
        # The last left click each AI place sent (participant id -> monitor, x, y): the field check looks for the field there. A right or
        # middle click removes it; clicks in the viewer do not count.
        self.last_click: dict[str, tuple[int, int, int]] = {}
        # The protected folder of support_file_push without dest_path: its path once the relay prepared and checked it in this session, and its name
        # from the moment its preparation starts (another session's cleaning on the same PC leaves it alone).
        self.protected_dir: str | None = None
        self.protected_name: str | None = None
        self.uploads: dict[str, dict[str, Any]] = {}
        self.picture_lock = asyncio.Lock()  # the pictures of stall reports are fetched one at a time (jobs.py)
        self._last_keyframe_req = 0.0
        self.ended = asyncio.Event()

    # -- helpers
    @property
    def primary_monitor(self) -> int:
        for m in self.monitors:
            if m.get("primary"):
                return int(m.get("i", 0))
        return int(self.monitors[0].get("i", 0)) if self.monitors else 0

    def monitor_info(self, index: int) -> dict[str, Any] | None:
        for m in self.monitors:
            if int(m.get("i", -1)) == index:
                return m
        return None

    def touch(self, who: Participant | None = None) -> None:
        self.last_activity = time.monotonic()
        if who is not None:
            who.touch()

    @property
    def resume_token(self) -> str:
        return self.opener.resume_token

    def live_participants(self) -> list[Participant]:
        return [p for p in self.participants.values() if p.live]

    def active_participants(self) -> list[Participant]:
        return [p for p in self.participants.values() if p.state == "active"]

    @staticmethod
    def _key(who: "Operator | str") -> tuple[str, str]:
        """(user, agent) of an Operator; a bare user id string is a bearer operator's (agent "")."""
        return (who, "") if isinstance(who, str) else who.principal_key

    def places_for(self, op: "Operator | str") -> list[Participant]:
        """Every live place this principal holds here: at most one per kind (a manual place and an AI place). The principal is (user, agent):
        a bearer operator and a gateway principal of the same user are two (a bare user id string is the bearer operator's)."""
        key = self._key(op)
        return [p for p in self.participants.values() if p.operator.principal_key == key and p.live]

    def participant_for(self, op: "Operator | str", kind: str | None = None) -> Participant | None:
        """The caller's place. With ``kind``, the place of that kind. Without it, the place the MCP caller acts as: its AI place
        when it has one admitted, else its manual place, else a place still waiting for consent. On an ended session any place
        it was ever admitted to (status/link keep answering); a refused join does not count."""
        key = self._key(op)
        mine = [p for p in self.participants.values() if p.operator.principal_key == key and (kind is None or p.kind == kind)]
        live = [p for p in mine if p.live and not (kind is None and p.via_ai_link)]
        if live:
            for want in ("ai", "manual"):
                for p in reversed(live):
                    if p.kind == want and p.state == "active":
                        return p
            return live[-1]
        admitted = [p for p in mine if p.consent is not None]  # a refused or failed join keeps its record but was never admitted
        if admitted and self.state == "ended":
            return next((p for p in reversed(admitted) if p.kind == "ai"), admitted[-1])
        return None

    def goes_on_without(self, p: Participant) -> bool:
        """Whether the session stays on for somebody else when the place ``p`` is gone: only then may the viewer of ``p`` be told so.
        A place that is about to go too, or whose access has ended, does not remain."""
        return self.state != "ended" and not self.tunnel.closed and any(
            q is not p and not q.leaving and self.mgr.participant_allowed(q) for q in self.active_participants())

    def participant_list(self) -> list[dict[str, Any]]:
        return [p.public() for p in self.active_participants()]

    def slots_free(self) -> int:
        """Free participant places. A daemon without the multi_operator feature takes one operator only."""
        cap = MAX_OPERATORS if "multi_operator" in self.tunnel.features else 1
        return max(0, cap - len(self.live_participants())) if self.state != "ended" else 0

    def lead(self) -> Participant:
        """The participant session-level lines are attributed to: the opener while it is still here, else the longest-serving
        live one (the opener may have left; a departed operator's name must not label what the relay writes later)."""
        if self.opener.live:
            return self.opener
        live = self.live_participants()
        return min(live, key=lambda p: p.joined_at) if live else self.opener

    def log(self, event: str, detail: str = "", who: Participant | None = None, *, detail_limit: int = MAX_DETAIL) -> None:
        """Journal line (the acting participant's name; the lead participant's when none is given). A failing journal ends the
        session (fail closed) and raises JournalError to the caller. The PC events that wait for the limit are written before it."""
        self.write_waiting_events()
        self._write_line(event, detail, (who or self.lead()).operator.name, detail_limit)

    def _write_line(self, event: str, detail: str, name: str, detail_limit: int = MAX_DETAIL) -> None:
        try:
            self.mgr.relay.journal.append(self.pc_name, self.pc_id, self.id, name, event, detail, detail_limit=detail_limit)
        except JournalError:
            if self.state != "ended":
                self.mgr.spawn(self.mgr.end(self, "relay", "journal_failed"))
            raise

    def write_waiting_events(self) -> None:
        """Every PC event that waits, oldest first, under the lead's name. JournalError as log()."""
        for event in list(self.events_waiting):
            self.write_waiting_event(event, self.lead().operator.name)

    def write_waiting_event(self, event: str, name: str) -> None:
        """The waiting line of one kind, if there is one. JournalError as log()."""
        w = self.events_waiting.pop(event, None)  # taken out first: a line is not tried twice
        if w is not None:
            self._write_line(event, _late_detail(w), name)

    def pc_event(self, event: str, detail: str) -> bool:
        """Journal line of an event that the PC reports (SAS_FAILED, TARGET_CHANGE, SCREEN_ERROR, PICTURE_LATE, INPUT_REFUSED,
        INPUT_FAILED), at most PC_EVENT_BURST in a row and then one per PC_EVENT_EVERY_S for each kind. Over that only the newest event waits, with the number of events that got no line.
        True when the line was written now. JournalError as log()."""
        limit = self.event_limits.setdefault(event, PCEventLimit())
        before = self.events_waiting.pop(event, None)
        skipped = before.skipped + 1 if before else 0
        now = pc_event_clock()
        if limit.wait_s(now) > 0:
            self.events_waiting[event] = WaitingEvent(detail, now_iso(), skipped)
            self._arm_event(event, limit, now)
            return False
        limit.take(now)
        self.log(event, _late_detail(WaitingEvent(detail, now_iso(), skipped)) if skipped else detail)
        return True

    def _arm_event(self, event: str, limit: PCEventLimit, now: float) -> None:
        if limit.timer is None:
            limit.timer = asyncio.get_running_loop().call_later(limit.wait_s(now), self._event_due, event)

    def _event_due(self, event: str) -> None:
        """The timer: writes what waits once the limit allows a line of this kind."""
        limit = self.event_limits[event]
        limit.timer = None
        if self.state == "ended" or event not in self.events_waiting:
            return
        now = pc_event_clock()
        if limit.wait_s(now) > 0:
            self._arm_event(event, limit, now)
            return
        limit.take(now)
        with contextlib.suppress(JournalError):  # a line that fails ends the session (_write_line)
            self.write_waiting_events()

    def stop_event_timers(self) -> None:
        for limit in self.event_limits.values():
            if limit.timer is not None:
                limit.timer.cancel()
                limit.timer = None

    def report_late(self, age_ms: int, dropped: int) -> None:
        """A valid report of the PC: the age of its oldest picture that has not left (0: no longer late) and the frames it has
        dropped in this session so far. The start of a late period is journaled as PICTURE_LATE (a PC event: limited), and the viewers
        are told only when that line was written now; a repeat changes the status only."""
        if age_ms == 0:
            if self.picture_late is not None:
                self.picture_late["dropped"] = dropped
                self._late_over("recovered")
            return
        now, at, age_s = late_clock(), _iso(time.time()), round(age_ms / 1000, 1)
        if self.picture_late is not None:
            self._late_seen = now
            self._late_max_ms = max(self._late_max_ms, age_ms)
            self.picture_late.update(at=at, age_s=age_s, dropped=dropped)
            return
        try:
            written = self.pc_event("PICTURE_LATE", f"phase=start age_s={age_ms // 1000} dropped={dropped}")
        except JournalError:
            return  # the journal write already ended the session (fail closed)
        self.picture_late = {"since": at, "at": at, "age_s": age_s, "dropped": dropped}
        self._late_from = self._late_seen = now
        self._late_max_ms = age_ms
        self._late_told = written
        if written:
            self.broadcast({"t": "picture_late", "late": True})
        self._late_timer = asyncio.get_running_loop().call_later(picture_late.EXPIRY_S, self._late_due)

    def add_refused(self, window: str, by: str, count: int) -> None:
        """Add a report of dropped input. The dropped input of an agent may be its last click: no point of a click is kept."""
        self.input_refused = _sum_rows(self.input_refused, ("window", "by"), {"window": window, "by": by, "count": count})
        if by == "agent":
            self.last_click.clear()

    def add_failed(self, kind: str, by: str, count: int, errno: int) -> None:
        """Add a report of input that Windows did not take. As in add_refused, no point of a click is kept after input of an agent.
        The reports are counted, not the lost presses: a report with count 0 must be seen too."""
        self.input_failed = _sum_rows(self.input_failed, ("kind", "by"), {"kind": kind, "by": by, "count": count, "errno": errno})
        if by == "agent":
            self.last_click.clear()
            self.agent_failures += 1

    @property
    def prompt_open(self) -> bool:
        """The PC user is being asked about one more operator."""
        return any(p.asking and p.live for p in self.participants.values())

    def tell_prompt(self) -> None:
        """R->V `pc_prompt` at each change, only for a PC that does no remote input meanwhile."""
        now = self.tunnel.input_guard and self.prompt_open
        if now != self._prompt_told:
            self._prompt_told = now
            self.broadcast({"t": "pc_prompt", "open": now})

    def tell_late(self, viewer: Viewer) -> None:
        """To a viewer that attaches while the picture is late."""
        if self.picture_late:
            viewer.send_json({"t": "picture_late", "late": True})
            self._late_told = True

    def _late_due(self) -> None:
        """The expiry timer: the period is over when no report came for EXPIRY_S, else the timer is armed again for the rest. A report
        does not touch the timer, so a flood of reports makes no flood of timers."""
        if self._late_timer is not None:
            self._late_timer.cancel()
            self._late_timer = None
        if self.picture_late is None:
            return
        left = self._late_seen + picture_late.EXPIRY_S - late_clock()
        if left > 0:
            self._late_timer = asyncio.get_running_loop().call_later(left, self._late_due)
        else:
            self._late_over("expired")

    def _late_over(self, how: str) -> None:
        """End the late period, if one stands: `recovered`, `expired` or `session_ended`. Its end line alone tells the whole period,
        so it is enough when the limit swallowed the start line. At the end of the session the line only joins those that wait:
        the end writes them, under the name of its SESSION_END line."""
        if self.picture_late is None:
            return
        dropped = self.picture_late["dropped"]
        self.picture_late = None
        if self._late_timer is not None:
            self._late_timer.cancel()
            self._late_timer = None
        in_period = max(0, dropped - self._late_dropped_base)
        self._late_dropped_base = dropped
        detail = (f"phase=end duration_s={int(late_clock() - self._late_from)} max_age_s={self._late_max_ms // 1000} "
                  f"dropped={in_period} end={how}")
        if how == "session_ended":
            before = self.events_waiting.pop("PICTURE_LATE", None)
            self.events_waiting["PICTURE_LATE"] = WaitingEvent(detail, now_iso(), before.skipped + 1 if before else 0)
            return
        if self._late_told:
            self.broadcast({"t": "picture_late", "late": False})
        with contextlib.suppress(JournalError):  # a line that fails ends the session (_write_line)
            self.pc_event("PICTURE_LATE", detail)

    def control_period(self, p: Participant) -> ControlPeriod:
        """The place's period for a control input that is about to be forwarded: the running one, or a new one with its start line
        written first (a pause that ran out gets its end line before that). JournalError: forward nothing."""
        if p.control is not None and p.control.expired():
            self.end_control(p)
        if p.control_lost:
            raise JournalError("journal not writable")
        if p.control is None:
            self.log("VIEWER_CONTROL", f"phase=start pid={p.pid}", who=p)
            p.control = ControlPeriod()
        return p.control

    def end_control(self, p: Participant) -> None:
        """End the place's control period, if one runs: its sends still waiting are dropped and the end line is written. Tried once:
        a place whose end line failed forwards no more control input (its next start line would follow a start line)."""
        period, p.control = p.control, None
        if period is None:
            return
        for task in period.sending:
            task.cancel()
        try:
            self.log("VIEWER_CONTROL", period.end_detail(p.pid), who=p)
        except JournalError:
            p.control_lost = True
            raise

    def end_lines(self, p: Participant, error: str) -> None:
        """Write the result line of every file transfer of the place that has none yet, those that wait for the PC included."""
        if self.tunnel.closed or self.end_reason == "tunnel_replaced":
            error = LINE_PC_OFFLINE
        for line in list(p.lines):
            line.cut(error)

    def _why(self, reason: str | None) -> str:
        """An end or leave reason as it is told; idle also names the limit."""
        if reason == "idle":
            return f"idle: no activity for {seconds(self.mgr.settings.idle_s)} s, the idle limit"
        if reason == "unclaimed":
            return f"unclaimed: no call on the session within {seconds(OPEN_CLAIM_S)} s after the PC user allowed it"
        return reason or "unknown"

    def left_text(self, p: Participant) -> str:
        """When and why the place ``p`` left, "" when it did not."""
        if p.left_at is None:
            return ""
        return f"your {p.kind} place left at {_iso(p.left_at)} ({self._why(p.left_reason)})"

    def ended_text(self, who: Participant | None = None) -> str:
        """When and why the session ended; also when ``who`` left, if it did so before the end, at a time or for a reason of its own."""
        why = self._why(self.end_reason)
        if self.ended_at is None:
            return f"session {self.id} has ended ({why})"
        text = f"session {self.id} ended at {_iso(self.ended_at)} ({why})"
        if (who is not None and who.left_at is not None and who.left_at < self.ended_at
                and (who.left_reason != self.end_reason or self.ended_at - who.left_at >= 1)):
            text += "; " + self.left_text(who)
        return text

    def require_active(self, who: Participant | None = None) -> Tunnel:
        if self.state == "ended":
            raise SessionError("session_ended", f"{self.ended_text(who)}; open a new one")
        if self.state != "active":
            raise SessionError("not_active", f"session {self.id} is {self.state}")
        if self.tunnel.closed:
            raise SessionError("pc_offline", "PC is offline (tunnel closed)")
        self.touch(who)
        return self.tunnel

    def monitor_refusal(self, monitor: int) -> str | None:
        """Why an explicit switch to this monitor is refused, or None (also for the current monitor and an unknown size). Advisory:
        when room runs out meanwhile, the recorder still ends the session."""
        if monitor == self.monitor:
            return None
        m = self.monitor_info(monitor)
        try:
            w, h = (int(m["w"]), int(m["h"])) if m else (0, 0)
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        if w < 1 or h < 1:
            return None
        if w * h > self.max_pixels:
            return "screen_too_large"
        if self.recorder is not None and not self.recorder.fits(w, h):
            return "relay_busy"
        return None

    def plan_recording(self, wall: float) -> None:
        """After half of the size limit, space the frames so that the bytes left last until the session's latest end. The journal
        line comes before the first change; a failing journal raises JournalError and the interval stays."""
        rec = self.recorder
        if rec is None:
            return
        written, limit, base = rec.bytes_written, self.recording_max_bytes, self.mgr.settings.recorder_interval_s
        if written < limit // 2 or not rec.frame_bytes:
            return
        left_b, left_s = max(limit - written, 1), max(self.expires_at - wall, 0.0)
        want = min(max(base, rec.frame_bytes * left_s / left_b), max(base, THIN_MAX_S))
        if not self.recording_thinned:
            if want < base * 1.1:
                return
            self.log("RECORDING_THINNED", f"bytes={written} limit={limit} interval_s={want:.1f}")
            self.recording_thinned = True
        rec.set_interval(want)

    def set_monitor(self, monitor: int) -> None:
        """Explicit choice (viewer or AI tool): final, a later monitors list does not override it."""
        self.monitor_set = True
        if monitor != self.monitor:
            self.monitor = monitor
            if self.recorder is not None:
                self.recorder.set_monitor(monitor)

    def on_monitors_list(self) -> None:
        """The first non-empty monitors list (hello or the helper's `monitors` message) picks the primary monitor when the
        session's monitor was not set explicitly. Later lists never move it."""
        if self.monitor_set or self.state == "ended" or not self.monitors:
            return
        self.monitor_set = True
        mon = self.primary_monitor
        if mon == self.monitor:
            return
        self.monitor = mon
        if self.recorder is not None:
            self.recorder.set_monitor(mon)
        if self.state == "active":
            self.mgr.spawn(self.push_screen_config(keyframe=True))

    @property
    def fps(self) -> int:
        live = self.live_participants()
        if live and all(p.kind == "ai" for p in live):  # a manual participant needs the full rate
            return 5 if self.viewers else 2
        return 15 if self.viewers else 2

    def screen_config_msg(self, keyframe: bool = False) -> dict[str, Any]:
        return {"t": "screen_config", "session_id": self.id, "monitor": self.monitor, "fps_max": self.fps,
                "quality": self.quality, "keyframe": keyframe}

    async def push_screen_config(self, keyframe: bool = False) -> None:
        if self.state != "active":
            return
        try:
            await self.tunnel.send_json(self.screen_config_msg(keyframe))
        except TunnelClosed:
            pass

    def request_keyframe(self) -> None:
        now = time.monotonic()
        if now - self._last_keyframe_req < KEYFRAME_MIN_INTERVAL:
            return
        self._last_keyframe_req = now
        self.mgr.spawn(self.push_screen_config(keyframe=True))

    def broadcast(self, obj: dict[str, Any]) -> None:
        """Queue one control message for every viewer, encoded once. Never raises."""
        if not self.viewers:
            return
        try:
            data = encode_message(obj)
        except Exception as exc:  # noqa: BLE001 — no viewer is at fault: the message is dropped, nobody is closed
            _LOG.warning("a message to the viewers could not be encoded: session=%s error=%s", self.id, type(exc).__name__)
            return
        for v in list(self.viewers):
            v.send_encoded(data)

    def screen_report(self) -> dict[str, Any] | None:
        """The standing cause of no picture as the viewers get it: {code, step, errno}, or None."""
        return self.screen_error and {k: self.screen_error[k] for k in ("code", "step", "errno")}

    def end_view(self) -> dict[str, Any]:
        """What the final message to a viewer says besides the reason: empty unless the session ended without a picture."""
        if self.end_cause is None:
            return {}
        report = self.screen_report()  # there is one exactly when the cause is `reported`: no picture can come after the end
        return {"cause": self.end_cause, **({"screen_error": report} if report else {})}

    def stats(self) -> dict[str, Any]:
        """Stream trace for the logs / healthz: per-viewer first-tile latency, keyframe size, queue and drop counters, the bytes
        the recorder has not written yet and the screen_ack frames held back on the tunnel. Numbers of the relay only."""
        return {"session_id": self.id, "tiles": self.tiles, "viewers": [v.stats() for v in list(self.viewers)],
                "recorder_backlog_bytes": self.recorder.backlog() if self.recorder is not None else 0,
                "acks_held": len(self.tunnel.held_acks)}

    def info(self, mid: str | None = None) -> dict[str, Any]:
        """The session for an agent: the `detail` of `last_error`, which the PC wrote, is marked (under ``mid`` when given)."""
        lead = self.lead()
        last_error = self.last_error and {**self.last_error, "detail": marked(self.last_error["detail"], mid)}
        return {
            "session_id": self.id, "state": self.state, "pc_id": self.pc_id, "pc": self.pc_name,
            "operator": lead.operator.name, "mode": lead.mode, "kind": lead.kind, "purpose": self.purpose,
            "operators": [p.operator.name for p in self.live_participants()],
            "participants": [p.info() for p in self.live_participants()], "slots_free": self.slots_free(),
            "created_at": _iso(self.created_at), "started_at": _iso(self.started_at) if self.started_at else None,
            "expires_at": _iso(self.expires_at), "idle_s": int(time.monotonic() - self.last_activity),
            "viewers": len(self.viewers), "monitor": self.monitor,
            "end_reason": self.end_reason, "ended_at": _iso(self.ended_at) if self.ended_at else None,
            "recording_path": self.recording_rel, "target": self.target_public(),
            "screen": self.screen, "last_error": last_error, "recorder_code": self.recorder_code,
            "screen_error": self.screen_error and dict(self.screen_error), "end_cause": self.end_cause,  # our own words and a number
            "picture_late": self.picture_late and dict(self.picture_late),
            "input_refused": self.input_refused and [dict(r) for r in self.input_refused],
            "input_failed": self.input_failed and [dict(r) for r in self.input_failed],
        }

    def target_public(self, mark: Callable[[Any], Any] | None = None) -> dict[str, Any] | None:
        t = self.target
        if not t:
            return None
        login = t["login"] if mark is None else mark(t.get("raw_login", t["login"]))
        return {"win_session": t["win_session"], "sid": t["sid"], "login": login}


class SessionManager:
    def __init__(self, relay: Any) -> None:
        self.relay = relay
        self.settings = relay.settings
        self.canvas_budget = CanvasBudget(relay.settings.recorder_max_mpixels * MPIXEL)  # shared by every recorder
        self.by_id: dict[str, Session] = {}
        self.by_pc: dict[str, dict[str, Session]] = {}  # pc_id -> its sessions by id, oldest first (one per Windows user with multi_session)
        self.tickets: dict[str, tuple[str, str, float]] = {}  # ticket -> (session_id, participant_id, expires)
        self._own_places: dict[tuple[str, str, str], asyncio.Task] = {}  # (session, user, agent) -> a manual place being made for an AI link
        self._own_waiters: dict[tuple[str, str, str], int] = {}  # (session, user, agent) -> viewers waiting for that place
        self.links: dict[str, ViewerLink] = {}  # link_key(ticket) -> a viewer link opened at least once (in memory: lost on restart)
        self.resume: dict[str, tuple[str, str]] = {}  # resume token -> (session_id, participant_id)
        self._ask_after: dict[tuple, float] = {}  # (principal, pc_id) -> time.monotonic() from which support_session_open may ask again
        self._folder_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()  # pc_id -> lock, while somebody holds or awaits it
        self._tasks: set[asyncio.Task] = set()
        self._end_tasks: set[asyncio.Task] = set()  # the slow parts of ends under way: stop() waits for them, never cancels them
        self.quick_unrevoked: dict[str, dict[str, Any]] = {}  # pc_id -> a quick run that is over but not yet revoked (quick.end_pc)
        self._watchdog: asyncio.Task | None = None

    # -- infra
    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def start(self) -> None:
        self._watchdog = asyncio.get_running_loop().create_task(self._watch())

    async def stop(self) -> None:
        if self._watchdog:
            self._watchdog.cancel()
        await self._end_all(self._all_live(), "relay", "relay_restart", True)
        while self._end_tasks:  # ends already under way, and those the tasks below start during the wait
            await self._wait_slow(list(self._end_tasks))
        for t in list(self._tasks):
            t.cancel()

    def recover(self) -> None:
        """Startup: sessions left open by a dead relay are ended and journaled (their mkv tail is truncated)."""
        for row in self.relay.store.open_sessions():
            pc = self.relay.store.pc(row["pc_id"])
            name = pc["name"] if pc else "unknown"
            try:
                self.relay.journal.append(name, row["pc_id"], row["session_id"], row["operator_name"], "SESSION_END", "by=relay reason=relay_restart")
            except JournalError:
                pass
            self.relay.store.session_update(row["session_id"], state="ended", end_reason="relay_restart")
        self.relay.store.participants_close(None, "relay_restart")
        quick.recover(self.relay)  # a quick run cannot outlive the relay: revoke what is still active

    def stats(self) -> list[dict[str, Any]]:
        return [s.stats() for s in self._all_live()]

    def get(self, session_id: str) -> Session | None:
        return self.by_id.get(session_id)

    def _all_live(self) -> list[Session]:
        return [s for d in list(self.by_pc.values()) for s in d.values() if s.state != "ended"]

    def live_for_pc(self, pc_id: str) -> list[Session]:
        """The PC's live sessions, oldest first."""
        return [s for s in self.by_pc.get(pc_id, {}).values() if s.state != "ended"]

    def folder_lock(self, pc_id: str) -> asyncio.Lock:
        """The lock of the PC's one preparation of a protected folder at a time. The caller's own reference keeps it; without callers it goes."""
        lock = self._folder_locks.get(pc_id)
        if lock is None:
            lock = self._folder_locks[pc_id] = asyncio.Lock()
        return lock

    def protected_names(self, pc_id: str) -> list[str]:
        """The protected folders of the PC's live sessions, also one being prepared."""
        return [s.protected_name for s in self.live_for_pc(pc_id) if s.protected_name]

    def for_pc(self, pc_id: str) -> Session | None:
        """The PC's only live session, or the oldest one when several run (the single-session view of older callers)."""
        live = self.live_for_pc(pc_id)
        return live[0] if live else None

    def for_user(self, pc_id: str, sid: str | None) -> Session | None:
        """The live session of the Windows user `sid` on the PC (case-insensitive). When exactly one session runs and it is not pinned to a
        user (single-user PC, old daemon), that one. Otherwise None."""
        live = self.live_for_pc(pc_id)
        if sid is not None:
            for s in live:
                if s.target is not None and s.target.get("sid") is not None and str(s.target["sid"]).casefold() == sid.casefold():
                    return s
        if len(live) == 1 and live[0].target is None:
            return live[0]
        return None

    # -- open / join
    async def open(self, op: Operator, pc: dict[str, Any], purpose: str, mode: str, kind: str) -> Session:
        return (await self.open_participant(op, pc, purpose, mode, kind))[0]

    async def open_participant(self, op: Operator, pc: dict[str, Any], purpose: str, mode: str, kind: str,
                               target: Target | None = None,
                               reserved: Callable[[Session, Participant], None] | None = None,
                               request: tuple | None = None) -> tuple[Session, Participant, bool]:
        """Open a session on the PC, or join the live one. Returns (session, the caller's participant, joined).

        ``target`` names the Windows user on a multi-user PC. The running session of the same user is joined (without a target the only
        running one is; with several, target_required). A user without a running session gets a NEW parallel session on a multi_session
        daemon (busy_other_user on an older one). A new session without a target on a PC with several active users is refused.
        ``reserved`` is told the new place as soon as it exists, before anything is asked of the PC. ``request``: what
        support_session_open was called with (request_open), None for every other caller."""
        # the tools check this first; a gateway principal opens only a PC of its own ACTIVE pool. A quick PC whose run is over is as revoked.
        if quick.run_over(self.relay, pc["pc_id"]) or not self.relay.store.pc_open_allowed(op.agent_id, pc["pc_id"]):
            raise SessionError("unknown_pc", f"no PC {pc['pc_id']!r}")
        mode = self._forced_mode(op, pc, mode)
        self._check_consent_mode(pc, mode)
        tunnel = self.relay.registry.get(pc["pc_id"])
        if target is not None:
            if tunnel is None:
                raise SessionError("pc_offline", f"PC {pc['name']} is offline")
            if targets.FEATURE not in tunnel.features:
                raise refusal("daemon_outdated", None, "", pc["name"], None, version=tunnel.daemon_version)
        live = self.live_for_pc(pc["pc_id"])
        who, note = (target.label, target.note) if target is not None else ("", "")
        multi = tunnel is not None and tunnel.multi_session
        try:
            idx = targets.place(target, [x.target for x in live], multi)
        except TargetError as exc:
            raise refusal(exc.code, exc.reason, who, pc["name"], tunnel.win_users if tunnel else None, note=note,
                          session=live[0] if live else None, sessions=live) from None
        if idx is not None:
            return await self._join(live[idx], op, pc, purpose, mode, kind, reserved=reserved, request=request)
        chosen: dict[str, Any] | None = None
        if tunnel is None:
            raise SessionError("pc_offline", f"PC {pc['name']} is offline")
        if multi and len(live) >= MAX_PC_SESSIONS:
            raise SessionError("busy", f"PC {pc['name']}: {MAX_PC_SESSIONS} support sessions are running (the limit)")
        logon = False
        if targets.FEATURE in tunnel.features:
            users = tunnel.win_users or []
            nobody = targets.nobody_present(users) and not is_quick(pc)  # a quick PC has one user: the one who ran the program
            try:
                chosen = targets.resolve(target, users, mode) if target is not None else targets.implicit(users)
            except TargetError as exc:
                if not (nobody and exc.code == "user_not_active"):
                    raise refusal(exc.code, exc.reason, who, pc["name"], users, note=note) from None
            if nobody:
                # Nobody is at the PC (nobody signed in, only disconnected users, or the only user behind the lock screen): nobody can
                # answer a consent prompt and a disconnected Windows session has no screen. Refused before anything is sent to the PC.
                if mode != "no_prompt" or tunnel.consent_required:
                    raise refusal("nobody_logged_in", None, who, pc["name"], users, note=note,
                                  consent_only=self._consent_only(pc), pc_consent=tunnel.consent_required)
                if not tunnel.logon_screen:
                    raise refusal("daemon_outdated", "logon_screen", who, pc["name"], users, note=note, version=tunnel.daemon_version)
                # The daemon shows the console's logon or lock screen and follows the user who signs in. An ACTIVE but locked user (e.g. RDP
                # session 3 locked on an RDS server) stays the target: logon:true together with that target. A disconnected or missing user
                # has no screen of its own: the target is dropped and the console logon screen is shown.
                if chosen is not None and chosen.get("state") != "active":
                    chosen = None
                logon = True
        if chosen is not None:
            clash = next((x for x in live if x.target is not None and x.target.get("win_session") == chosen["win_session"]), None)
            if clash is not None:  # the helper of that Windows session is already serving a session: nothing is sent to the PC
                raise refusal("busy_other_user", None, who, pc["name"], tunnel.win_users, note=note, session=clash, same_win=True)
            if (not logon and not is_quick(pc) and chosen["state"] == "active" and chosen["locked"]
                    and (mode != "no_prompt" or tunnel.consent_required)):
                # Somebody else is at the PC, but the user who would be asked is behind the lock screen. Nothing is sent to the PC.
                raise refusal("user_not_active", "locked", who, pc["name"], tunnel.win_users, note=note)
        s = await self._open_new(op, pc, purpose, mode, kind, chosen, who, note, logon=logon, reserved=reserved, request=request)
        return s, s.opener, False

    async def request_open(self, op: Operator, pc: dict[str, Any], purpose: str, mode: str, kind: str,
                           target: Target | None) -> tuple[Session, Participant, bool]:
        """support_session_open: the open runs as a task of the relay, so no caller has to wait for it. Returns as soon as the caller has a
        place here: (session, place, whether this call made it). A refusal before that is raised."""
        made = asyncio.get_running_loop().create_future()
        task = self.spawn(self.open_participant(op, pc, purpose, mode, kind, target, lambda s, p: made.set_result((s, p)),
                                                request=(purpose, mode, target)))
        task.add_done_callback(lambda t: t.cancelled() or t.exception())  # its failure is the place's `error`
        await asyncio.wait({task, made}, return_when=asyncio.FIRST_COMPLETED)
        if made.done():
            return *made.result(), True
        s, p, _ = task.result()
        return s, p, False

    def _forced_mode(self, op: Operator, pc: dict[str, Any], mode: str) -> str:
        """A quick PC: launching the EXE consented to the issuer named in its window (no_prompt); anybody else is asked."""
        if not is_quick(pc):
            return mode
        q = self.relay.store.quick_for_pc(pc["pc_id"])
        return "no_prompt" if q is not None and q["issuer_id"] == op.user_id and self.relay.store.quick_issuer_agent(q) == op.agent_id else "ask"

    def _consent_only(self, pc: dict[str, Any]) -> bool:
        """require_consent applies to this PC: every one but a quick PC, whose user consented by starting the program."""
        return self.settings.require_consent and not is_quick(pc)

    def _check_consent_mode(self, pc: dict[str, Any], mode: str) -> None:
        """Refuse, before anything is sent to the PC, a session or place that would not ask its user (setting require_consent)."""
        if mode != "ask" and self._consent_only(pc):
            raise SessionError("consent_required", consent_required_text(pc["name"]))

    def _busy(self, s: Session, pc: dict[str, Any], why: str = "") -> SessionError:
        names = ", ".join(p.operator.name for p in s.live_participants())
        return SessionError("busy", f"PC {pc['name']} is busy: a session of {names} is running" + (f" ({why})" if why else ""))

    def _fail_request(self, s: Session, p: Participant, exc: SessionError) -> SessionError:
        """Why a place that waits is not admitted. The first reason stands and is returned. A refused, unanswered or withdrawn request of
        support_session_open starts the caller's pause on this PC."""
        if p.state != "joining":
            return p.error or exc
        if p.error is None:
            p.error = exc
            if p.request is not None and exc.code in REQUEST_STATES:
                now = time.monotonic()
                self._ask_after = {k: t for k, t in self._ask_after.items() if t > now}
                self._ask_after[(p.operator.principal_key, s.pc_id)] = now + OPEN_PAUSE_S
        return p.error

    def _gone_error(self, s: Session, reason: str, own: bool) -> SessionError:
        """The error of a request that an event ended, not the PC's answer. ``own``: the event was about this place itself."""
        if own and reason == "operator_close":
            return SessionError("withdrawn", "the request was withdrawn with support_session_close before the PC user's answer")
        if own and reason in ("operator_revoked", "access_revoked"):
            return SessionError("operator_revoked", "your access ended while the request was waiting")
        if s.tunnel.closed or reason in ("tunnel_lost", "tunnel_replaced"):
            return SessionError("pc_offline", f"PC {s.pc_name} went offline")
        return SessionError("session_ended", f"the session on PC {s.pc_name} ended ({reason}) before you were admitted")

    def _request_raised(self, s: Session, p: Participant, exc: BaseException, journal_text: str) -> None:
        """The open of this place raised: the place keeps why, for support_session_open and support_session_status to tell. A cancel
        says nothing; the step that ends the place does."""
        if isinstance(exc, SessionError):
            failure = exc
        elif isinstance(exc, JournalError):
            failure = SessionError("journal_unavailable", journal_text)
        elif isinstance(exc, Exception):
            self.relay.log.exception("open of session %s failed", s.id)
            failure = SessionError("internal_error", "the relay failed; report this to the operator")
        else:
            return
        self._fail_request(s, p, failure)
        if p.error is None and not p.settled.is_set():
            p.error = failure  # it failed after Allow, before the answer was ready: no answer of a good open then

    def _check_ask_pause(self, op: Operator, pc: dict[str, Any], asks: bool, request: tuple | None) -> None:
        """Only support_session_open is paused, and only when it would ask the PC user (a viewer link has its own pause per link)."""
        left = self._ask_after.get((op.principal_key, pc["pc_id"]), 0.0) - time.monotonic()
        if request is not None and asks and left > 0:
            raise SessionError("rate_limited", f"your last request on PC {pc['name']} was refused, not answered or withdrawn; "
                                               f"ask again in {math.ceil(left)} s")

    def _still_allowed(self, p: Participant, pc: dict[str, Any]) -> bool:
        """The access check at Allow: what let the place be asked for still holds. A store error is a refusal."""
        try:
            return self.participant_allowed(p) and self.relay.store.pc_open_allowed(p.operator.agent_id, pc["pc_id"])
        except Exception as exc:  # noqa: BLE001
            self.relay.log.warning("access check at Allow failed: %r", exc)
            return False

    async def _join(self, s: Session, op: Operator, pc: dict[str, Any], purpose: str, mode: str, kind: str, via: str = "",
                    reserved: Callable[[Session, Participant], None] | None = None,
                    request: tuple | None = None) -> tuple[Session, Participant, bool]:
        self._check_consent_mode(pc, mode)  # the backstop for the caller that does not come through open_participant
        mine = s.places_for(op)
        same = [p for p in mine if p.kind == kind]
        if same and same[-1].state == "active" and s.state == "active":
            same[-1].via_ai_link = False  # the operator opened this place itself: it is theirs, not only the AI link's
            same[-1].touch()
            return s, same[-1], False  # the same operator, the same kind again: a fresh link to its own place
        waiting = next((q for q in mine if q.kind == kind and q.state == "joining"), None)
        if request is not None and waiting is not None and waiting.request is not None:
            return s, waiting, False  # its own request still waits: no second prompt (request_open tells the two apart)
        if s.state != "active":
            raise self._busy(s, pc, "it is not started yet")
        if any(p.state == "joining" for p in mine):
            raise self._busy(s, pc, "your own join is still waiting for the PC user")
        # An operator holding a place of the OTHER kind falls through and JOINS with a second place (own consent, ticket, idle clock).
        tunnel = s.tunnel
        if "multi_operator" not in tunnel.features or tunnel.closed:
            raise self._busy(s, pc)
        if len(s.live_participants()) >= MAX_OPERATORS:
            raise self._busy(s, pc, f"all {MAX_OPERATORS} places are taken")
        if mode == "ask" and s.screen != "desktop":
            # The session shows the logon or lock screen: nobody there could answer the consent prompt.
            raise refusal("nobody_logged_in", None, "", pc["name"], tunnel.win_users,
                          consent_only=self._consent_only(pc), pc_consent=tunnel.consent_required)
        if mode == "ask" and s.target and targets.FEATURE in tunnel.features:
            # The pinned user's Windows session is disconnected (the relay's current list): nobody there could answer the consent
            # prompt, and a disconnected user is reached only with mode=no_prompt (the same rule as for a new session). Nor can a
            # user behind the lock screen answer (not on a quick PC).
            t = s.target
            users = tunnel.win_users or []
            pinned = next((u for u in users if u["win_session"] == t["win_session"]
                           and (t["sid"] is None or u["sid"].casefold() == t["sid"].casefold())), None)
            if pinned is not None and pinned["state"] == "disconnected":
                raise refusal("user_not_active", "disconnected", t.get("raw_login", t["login"]) or "", pc["name"], users)
            if pinned is not None and pinned["state"] == "active" and pinned["locked"] and not is_quick(pc):
                raise refusal("user_not_active", "locked", t.get("raw_login", t["login"]) or "", pc["name"], users)
        st = self.settings
        self._check_ask_pause(op, pc, mode == "ask" or tunnel.consent_required, request)
        p = Participant(op, kind, mode, purpose)
        p.request = request
        p.answer_due = p.unclaimed = request is not None
        s.participants[p.pid] = p  # reserve the place before any await: concurrent joins never exceed MAX_OPERATORS
        if reserved is not None:
            reserved(s, p)
        need_leave = False  # session_join was sent and the daemon may still add (or have added) this operator
        join_logged = False  # PARTICIPANT_JOIN is written: the journal is due an outcome
        try:
            try:
                self.relay.journal.check_writable(s.pc_name, s.pc_id)
                s.log("PARTICIPANT_JOIN", f"pid={p.pid} mode={mode} kind={kind} purpose={quote_value(purpose)}" + (f" via={via}" if via else "") + self._target_detail(s.target), who=p)
            except JournalError as exc:
                raise SessionError("journal_unavailable", f"{exc}: join refused (fail closed)") from None
            join_logged = True
            self.relay.store.participant_insert(s.id, {"pid": p.pid, "operator_id": op.user_id, "operator_name": op.name, "kind": kind,
                                                       "mode": mode, "state": p.state, "joined_at": p.joined_at})
            need_leave = True
            try:
                extra = {"target": {"sid": s.target["sid"] or "", "win_session": s.target["win_session"]}} \
                    if s.target and targets.FEATURE in tunnel.features else {}
                p.asking = mode == "ask" or tunnel.consent_required  # such a PC asks its user for no_prompt too
                s.tell_prompt()
                try:
                    res = await tunnel.request("session_join", st.open_wait_s, session_id=s.id, participant_id=p.pid, mode=mode, kind=kind,
                                               operator={"name": op.name}, purpose=purpose, consent_timeout_s=int(st.consent_timeout_s), **extra)
                finally:
                    p.asking = False
                    s.tell_prompt()
            except asyncio.TimeoutError:
                failed = self._fail_request(s, p, SessionError("timeout", "no answer from the PC (consent or helper did not respond)"))
                self._join_gave_up(s, p, "timeout")  # before the await: a cancel there does not change the outcome
                await self._notify_leave(s, p, "timeout")
                need_leave = False
                raise failed from None
            except TunnelClosed:
                need_leave = False
                raise self._fail_request(s, p, SessionError("pc_offline", f"PC {pc['name']} went offline")) from None
            if s.state == "ended" or p.state == "left":  # the event that ended it wrote the reason
                raise self._fail_request(s, p, self._gone_error(s, s.end_reason or p.left_reason or "ended", False))
            if not res.get("ok"):
                # a refusal: the daemon never added this operator. An answer the relay could not read is not one: tell it to leave.
                need_leave = res.get("error") == BAD_ANSWER
                err = str(res.get("error") or "helper_failed")
                err = err if err in DAEMON_ERRORS else "helper_failed"
                detail = _clean_detail(res.get("detail"))
                failed = (refusal(err, None, "", pc["name"], tunnel.win_users, session=s) if err == "busy_other_user"
                          else SessionError(err, daemon_error_text(err, detail, self.settings.brand)))
                failed = self._fail_request(s, p, failed)
                try:
                    s.log("CONSENT", f"result={err} pid={p.pid}" + (f" detail={quote_value(detail)}" if detail else ""), who=p)
                except JournalError:
                    pass
                raise failed
            consent = res.get("consent")
            ok_values = ("granted",) if mode == "ask" else ("granted", "not_required")
            if consent not in ok_values:
                failed = self._fail_request(s, p, SessionError("denied", "the PC did not report the user's consent: access refused (fail closed)"))
                try:
                    s.log("CONSENT", f"result=denied reason=no_explicit_grant daemon_answered={_plain_value(consent)} pid={p.pid}", who=p)
                except JournalError:
                    pass
                self._drop_participant(s, p, "denied")  # as above: the CONSENT line is the outcome, a cancel there adds none
                await self._notify_leave(s, p, "denied")
                need_leave = False
                raise failed
            if not self._still_allowed(p, pc):  # no await from this check to the state "active"
                failed = self._fail_request(s, p, SessionError("operator_revoked", "your access ended while the PC user was being asked"))
                try:
                    s.log("CONSENT", f"result=denied reason=access_ended daemon_answered={_plain_value(consent)} pid={p.pid}", who=p)
                except JournalError:
                    pass
                raise failed  # need_leave stands: the PC is told
            s.log("CONSENT", f"result={consent} pid={p.pid}", who=p)
            p.consent = consent
            p.state = "active"
            p.touch()
            s.touch()
            self.relay.store.participant_update(s.id, p.pid, state="active")
            s.broadcast({"t": "participants", "list": s.participant_list()})
            p.settled.set()
            return s, p, True
        except BaseException as exc:
            # a failed join frees its place and never touches the session (a journal failure already ended it via s.log)
            self._request_raised(s, p, exc, "journal not writable (fail closed)")
            if join_logged and not isinstance(exc, (SessionError, JournalError)):  # those have their line, or none can be written
                self._join_gave_up(s, p, "cancelled" if isinstance(exc, asyncio.CancelledError) else "join_failed")
            else:
                self._drop_participant(s, p, "join_failed" if not isinstance(exc, SessionError) else exc.code)
            if need_leave:  # cancelled (the MCP client gave up) or failed after the daemon may have admitted it: undo it there too
                self.spawn(self._notify_leave(s, p, "join_failed"))
            if isinstance(exc, JournalError):
                raise SessionError("journal_unavailable", "journal not writable (fail closed)") from None
            raise

    def _join_gave_up(self, s: Session, p: Participant, reason: str) -> None:
        """The relay gave up on a join: the journal line of its outcome, then the place goes. No line when the place has left
        already, or when the session ends (a closed tunnel ends it too): that is told by its own line."""
        if p.state != "left" and s.state != "ended" and not s.tunnel.closed:
            with contextlib.suppress(JournalError):  # s.log already ended the session (fail closed): no retry
                s.log("PARTICIPANT_LEAVE", f"pid={p.pid} by=relay reason={reason}", who=p)
        self._drop_participant(s, p, reason)

    def _drop_participant(self, s: Session, p: Participant, reason: str) -> None:
        """Synchronous part of a participant leaving: state, DB row, tokens, downloads, its viewers."""
        if p.state == "left":
            return
        self._fail_request(s, p, self._gone_error(s, reason, True))  # of a place that still waits
        p.state = "left"
        p.left_at, p.left_reason = time.time(), reason
        p.settled.set()
        p.asking = False
        s.tell_prompt()
        try:
            self.relay.store.participant_update(s.id, p.pid, state="left", reason=reason)
        except Exception:  # noqa: BLE001
            pass
        self.resume.pop(p.resume_token, None)
        for k in [k for k, (sid, pid, _) in self.tickets.items() if sid == s.id and pid == p.pid]:
            self.tickets.pop(k, None)
        for dl in p.downloads.values():
            try:
                os.unlink(dl["path"])
            except OSError:
                pass
        p.downloads.clear()
        final = {"t": "state", "state": "ended", "reason": reason}
        if s.goes_on_without(p):
            final["session_continues"] = True
        for v in list(p.viewers):
            v.close(1000, final)
            s.viewers.discard(v)
        p.viewers.clear()

    async def _notify_leave(self, s: Session, p: Participant, reason: str) -> None:
        """Tell the daemon one participant is gone (it removes the name from the indicator). Best effort, 5 s."""
        if s.tunnel.closed or s.state == "ended":
            return
        try:
            await asyncio.wait_for(s.tunnel.request("session_leave", 5, session_id=s.id, participant_id=p.pid, reason=reason), 6)
        except (TunnelClosed, asyncio.TimeoutError):
            pass

    async def leave(self, s: Session, p: Participant, by: str, reason: str) -> None:
        """One participant leaves. The last live one leaving ends the session (with this reason); otherwise the session goes on."""
        await self.settle_own_place(s, p)  # an AI place leaving while a viewer's own place is being made waits for it
        if s.state == "ended" or p.state == "left":
            return
        if not [q for q in s.active_participants() if q is not p]:
            await self.end(s, by, reason, who=p)  # SESSION_END carries the leaver's name
            return
        with contextlib.suppress(JournalError):  # a failed line never blocks the leave (s.log ends the session)
            s.end_control(p)
        s.end_lines(p, LINE_PLACE_LEFT)
        try:
            s.log("PARTICIPANT_LEAVE", f"pid={p.pid} by={by} reason={reason}", who=p)
        except JournalError:
            return  # s.log already ended the session (fail closed)
        self._drop_participant(s, p, reason)
        s.broadcast({"t": "participants", "list": s.participant_list()})
        await self.relay.jobs.kill_for(s, p)  # its background jobs die with the place the indicator named (D1)
        await self._notify_leave(s, p, reason)
        if s.state == "active":
            await s.push_screen_config()

    async def _open_new(self, op: Operator, pc: dict[str, Any], purpose: str, mode: str, kind: str,
                        chosen: dict[str, Any] | None = None, who: str = "", note: str = "", logon: bool = False,
                        reserved: Callable[[Session, Participant], None] | None = None, request: tuple | None = None) -> Session:
        st = self.settings
        tunnel = self.relay.registry.get(pc["pc_id"])
        if tunnel is None:
            raise SessionError("pc_offline", f"PC {pc['name']} is offline")
        if "screen" not in tunnel.features:
            raise SessionError("no_screen_feature", "the program on the PC cannot stream the screen; update it")
        self._check_ask_pause(op, pc, mode == "ask" or tunnel.consent_required, request)
        s = Session(self, pc, tunnel, op, mode, kind, purpose,
                    {k: chosen[k] for k in ("win_session", "sid", "login", "raw_login") if k in chosen} if chosen else None)
        # Reserve before any await: the PC's session set (one per Windows user), the id, the tunnel binding and the stream number.
        self.by_pc.setdefault(pc["pc_id"], {})[s.id] = s
        self.by_id[s.id] = s
        tunnel.sessions[s.id] = s
        s.stream = tunnel.alloc_stream() if tunnel.multi_session else 0
        tunnel.streams[s.stream] = s
        s.opener.request = request
        s.opener.answer_due = s.opener.unclaimed = request is not None
        if reserved is not None:
            reserved(s, s.opener)
        try:
            try:
                self.relay.journal.check_writable(s.pc_name, s.pc_id)
            except JournalError as exc:
                raise SessionError("journal_unavailable", f"{exc}: session refused (fail closed)") from None
            self._preflight_recorder()
            try:
                s.log("SESSION_OPEN", f"mode={mode} kind={kind} purpose={quote_value(purpose)}" + self._target_detail(s.target)
                      + (" logon_screen=1" if logon else ""))
            except JournalError as exc:
                raise SessionError("journal_unavailable", f"{exc}: session refused (fail closed)") from None
            self.relay.store.session_insert({"session_id": s.id, "pc_id": s.pc_id, "operator_id": op.user_id, "operator_name": op.name,
                                             "mode": mode, "kind": kind, "purpose": purpose, "state": s.state, "created_at": s.created_at})
            self.relay.store.participant_insert(s.id, {"pid": s.opener.pid, "operator_id": op.user_id, "operator_name": op.name, "kind": kind,
                                                       "mode": mode, "state": s.opener.state, "joined_at": s.opener.joined_at})
            try:
                extra = {"target": {"sid": chosen["sid"], "win_session": chosen["win_session"]}} if chosen else {}
                if logon:
                    extra["logon"] = True  # no target: the daemon picks the console's logon or lock screen (PROTOCOL.md "Logon screen")
                if tunnel.multi_session:
                    extra["stream"] = s.stream
                s.opener.asking = mode == "ask" or tunnel.consent_required  # a session not active has no viewers to tell
                try:
                    res = await tunnel.request("session_start", st.open_wait_s, session_id=s.id, participant_id=s.opener.pid, mode=mode, kind=kind,
                                               operator={"name": op.name}, purpose=purpose, consent_timeout_s=int(st.consent_timeout_s), **extra)
                finally:
                    s.opener.asking = False
            except asyncio.TimeoutError:
                failed = self._fail_request(s, s.opener, SessionError("timeout", "no answer from the PC (consent or helper did not respond)"))
                await self._abort_open(s, "timeout", notify_daemon=True)
                raise failed from None
            except TunnelClosed:
                failed = self._fail_request(s, s.opener, SessionError("pc_offline", f"PC {pc['name']} went offline"))
                await self._abort_open(s, "tunnel_lost", notify_daemon=False)
                raise failed from None
            if s.state == "ended":  # ended while waiting (withdrawn, tunnel lost, ...): the event that ended it wrote the reason
                raise self._fail_request(s, s.opener, self._gone_error(s, s.end_reason or s.opener.left_reason or "ended", False))
            if not res.get("ok"):
                err = str(res.get("error") or "helper_failed")
                err = err if err in DAEMON_ERRORS else "helper_failed"
                detail = _clean_detail(res.get("detail"))
                if detail:
                    self.relay.log.warning("session_start refused by PC %s (session %s): %s: %s", s.pc_name, s.id, err, detail)
                reason = res.get("reason") if res.get("reason") in REASONS else None
                failed = (refusal(err, reason, who, s.pc_name, tunnel.win_users, note=note) if err in TARGET_ERRORS
                          else SessionError(err, daemon_error_text(err, detail, self.settings.brand)))
                failed = self._fail_request(s, s.opener, failed)
                try:
                    s.log("CONSENT", f"result={err}" + (f" reason={reason}" if err in TARGET_ERRORS and reason else "")
                          + (f" detail={quote_value(detail)}" if detail else ""))
                except JournalError:
                    pass
                # an answer the relay could not read is not a refusal: the PC may have started the session
                await self._abort_open(s, err, notify_daemon=res.get("error") == BAD_ANSWER)
                raise failed
            placed = _target_from_res(res.get("target"))  # where the helper really runs (the daemon re-picks live by SID)
            if placed is not None:
                s.target = placed
            win = f" win_session={s.target['win_session']}" if placed is not None else ""
            screen = res.get("screen") if tunnel.logon_screen and res.get("screen") in targets.SCREENS else (("locked" if chosen else "logon") if logon else "desktop")
            consent = res.get("consent")
            # Fail closed: in ask mode only an explicit "granted" opens the session; a missing, unknown or "not_required"
            # answer is a denial, journaled as such. no_prompt needs no consent, so "not_required" (or "granted") is fine.
            ok_values = ("granted",) if mode == "ask" else ("granted", "not_required")
            if consent not in ok_values:
                failed = self._fail_request(s, s.opener, SessionError("denied", "the PC did not report the user's consent: access refused (fail closed)"))
                try:
                    s.log("CONSENT", f"result=denied reason=no_explicit_grant daemon_answered={_plain_value(consent)}")
                except JournalError:
                    pass
                await self._abort_open(s, "denied", notify_daemon=True)
                raise failed
            if not self._still_allowed(s.opener, pc):  # no await from this check to the state "active"
                failed = self._fail_request(s, s.opener, SessionError("operator_revoked", "your access ended while the PC user was being asked"))
                try:
                    s.log("CONSENT", f"result=denied reason=access_ended daemon_answered={_plain_value(consent)}")
                except JournalError:
                    pass
                await self._abort_open(s, "access_revoked" if op.agent_id else "operator_revoked", notify_daemon=True)
                raise failed
            s.log("CONSENT", f"result={consent}" + (" reason=logon_screen" if logon else "") + win)
            s.screen = screen
            rec = self._make_recorder(s)
            try:
                rec.start(s.monitor)
            except RecorderError as exc:
                failed = self._fail_request(s, s.opener, SessionError("recorder_unavailable", f"{exc}: session refused (fail closed)"))
                await self._abort_open(s, "recorder_unavailable", notify_daemon=True)
                raise failed from None
            s.recorder = rec
            s.consent = s.opener.consent = consent
            s.state = "active"
            s.opener.state = "active"
            s.started_at = time.time()
            s.active_since = time.monotonic()
            s.unrouted_before = tunnel.tiles_unrouted
            s.touch(s.opener)
            self.relay.store.session_update(s.id, state="active")
            self.relay.store.participant_update(s.id, s.opener.pid, state="active")
            if s.pending_target is not None:  # a session_target that overtook the answer is newer than it
                placed_now, screen_now = s.pending_target
                s.pending_target = None
                self._apply_target(s, placed_now, screen_now)
            await s.push_screen_config(keyframe=True)
            s.opener.settled.set()
            return s
        except SessionError as exc:
            self._request_raised(s, s.opener, exc, "")
            if s.state != "ended":
                await self.end(s, "relay", "open_failed")
            raise
        except JournalError as exc:
            text = "journal not writable: session ended (fail closed)"
            self._request_raised(s, s.opener, exc, text)
            if s.state != "ended":
                await self.end(s, "relay", "journal_failed")
            raise SessionError("journal_unavailable", text) from None
        except BaseException as exc:
            self._request_raised(s, s.opener, exc, "")
            if s.state != "ended":
                # support_session_close withdrew the reopen after the user had allowed it: the session ends by that close
                closed = isinstance(exc, asyncio.CancelledError) and exc.args == ("link_closed",) and s.state == "active"
                await self.end(s, "relay", "operator_close" if closed else "open_failed")
            raise

    @staticmethod
    def _target_detail(t: dict[str, Any] | None) -> str:
        if not t:
            return ""
        return (f" target_login={_plain_value(t['login'] or '')} target_sid={t['sid'] or 'none'} win_session={t['win_session']}")

    async def _abort_open(self, s: Session, reason: str, *, notify_daemon: bool) -> None:
        await self.end(s, "relay", reason, notify_daemon=notify_daemon)

    def _preflight_recorder(self) -> None:
        st = self.settings
        if self.relay.recorder_factory is None and not ffmpeg_available(st.ffmpeg):
            raise SessionError("recorder_unavailable", "ffmpeg is not available: session refused (fail closed)")
        try:
            st.recordings_root.mkdir(parents=True, exist_ok=True)
            free = shutil.disk_usage(st.recordings_root).free
        except OSError:
            raise SessionError("recorder_unavailable", "storage is not writable: session refused (fail closed)") from None
        if free < st.min_free_mb * 1024 * 1024:
            raise SessionError("disk_full", "not enough free disk space for the recording: session refused (fail closed)")

    def _make_recorder(self, s: Session) -> Any:
        st = self.settings
        day = dt.datetime.fromtimestamp(s.created_at, dt.timezone.utc).strftime("%Y-%m-%d")
        parts = (f"{safe_name(s.pc_name)}_{pcid8(s.pc_id)}", day, f"{s.id}.mkv")
        # logical path shown to MCP clients (storage/support/recordings/...; recordings/... when recordings_dir keeps them outside storage)
        s.recording_rel = "/".join(("recordings", *parts) if st.recordings_dir else ("storage", "support", "recordings", *parts))
        path = st.recordings_root.joinpath(*parts)
        if self.relay.recorder_factory is not None:
            return self.relay.recorder_factory(path)
        def dims(index: int) -> tuple[int, int] | None:
            m = s.monitor_info(index)
            return (int(m["w"]), int(m["h"])) if m and m.get("w") and m.get("h") else None

        return Recorder(path, ffmpeg=st.ffmpeg, interval=st.recorder_interval_s, keepalive=st.recorder_keepalive_s,
                        min_free_mb=max(st.min_free_mb // 4, 10), monitor_dims=dims, pc=s.pc_id, budget=self.canvas_budget,
                        max_pixels=s.max_pixels, max_bytes=s.recording_max_bytes, reserve_free_mb=reserve_mb(st.min_free_mb))

    # -- end
    async def end(self, s: Session, by: str, reason: str, *, notify_daemon: bool = True, who: Participant | None = None) -> None:
        """End a session. Everything up to the first await is synchronous and runs even when this task is cancelled later:
        state, the SESSION_END journal line and the DB row are written BEFORE the slow steps (daemon stop up to 5 s,
        recorder finalisation up to ~20 s). The slow steps are a task of their own that a cancel of the caller does not
        interrupt; ``s.ended`` is set when it is done, once the recording is closed."""
        task = self._end_begin(s, by, reason, notify_daemon, who)
        if task is not None:
            await self._wait_slow([task])

    def _end_begin(self, s: Session, by: str, reason: str, notify_daemon: bool, who: Participant | None = None,
                   pc_reason: str = "") -> asyncio.Task | None:
        """The synchronous part of one end, then its slow part started. None when s had already ended."""
        quick_pc = self._end_sync(s, by, reason, who, pc_reason)
        if quick_pc is None:
            return None
        return self._start_slow(s, reason, notify_daemon, quick_pc)

    def _start_slow(self, s: Session, reason: str, notify_daemon: bool, quick_pc: bool) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(self._end_slow(s, reason, notify_daemon, quick_pc))
        self._end_tasks.add(task)

        def done(t: asyncio.Task) -> None:  # also for a task cancelled before its first step
            self._end_tasks.discard(t)
            self._end_done(s)

        task.add_done_callback(done)
        return task

    @staticmethod
    async def _wait_slow(tasks: list[asyncio.Task]) -> None:
        """Wait for slow parts; a cancel of the caller leaves them running."""
        if tasks:
            await asyncio.shield(asyncio.gather(*tasks, return_exceptions=True))

    async def _end_all(self, sessions: list[Session], by: str, reason: str, notify_daemon: bool) -> None:
        """The synchronous part of every end first, then the slow parts together. Nothing is awaited before the last session
        reads as ended."""
        slow: list[tuple[Session, bool]] = []
        try:
            for s in sessions:
                try:
                    quick_pc = self._end_sync(s, by, reason, None)
                except Exception:  # noqa: BLE001 — one failing end does not stop the others
                    self.relay.log.exception("session %s: end failed", s.id)
                    continue
                if quick_pc is not None:
                    slow.append((s, quick_pc))
        finally:
            tasks = [self._start_slow(s, reason, notify_daemon, q) for s, q in slow]
        await self._wait_slow(tasks)

    @contextlib.contextmanager
    def _step(self, s: Session, what: str):
        """One step of an end: its failure gets a log line, and the end goes on."""
        try:
            yield
        except Exception as exc:  # noqa: BLE001 — never keep a session from ending
            self.relay.log.warning("session %s: %s failed while ending: %r", s.id, what, exc)

    async def end_recorder(self, s: Session) -> None:
        """End a session whose recorder failed; the recorder's code decides the end reason."""
        if s.state == "ended":
            return
        code = getattr(s.recorder, "failed", None) or "recorder_failed"
        s.recorder_code = code
        await self.end(s, "relay", RECORDER_REASONS.get(code, "recorder_failed"))  # no await before the synchronous part of end()

    async def end_many(self, sessions: list[Session], by: str, reason: str) -> None:
        """End several sessions: the synchronous part of every end first (state, journal, DB, maps, viewers told), then the slow parts (daemon stop,
        recorder finalisation) together, as ``on_tunnel_closed`` does. Nothing is awaited before the last session reads as ended."""
        await self._end_all(sessions, by, reason, True)

    def revoke_links_where(self, match: Callable[[ViewerLink], bool], why: str) -> int:
        """Kill every reusable viewer link ``match`` selects, SYNCHRONOUSLY: out of the table, flagged (a socket that already holds the object
        and waits in link_ended cannot reopen it) and its reopen in flight cancelled. Returns how many."""
        n = 0
        for k, link in list(self.links.items()):
            if not match(link):
                continue
            self.links.pop(k, None)
            link.revoked = why
            if link.asking:
                link.reopening.cancel(why)
            n += 1
        return n

    def _end_sync(self, s: Session, by: str, reason: str, who: Participant | None, pc_reason: str = "") -> bool | None:
        """The synchronous part of end(): None when s had already ended, else whether the PC is a quick one to kick.
        Each step is guarded on its own. ``s.ended`` is left to the slow part; only a BaseException, after which there is
        none, sets it here."""
        if s.state == "ended":
            return None
        try:
            with self._step(s, "PC event timers"):
                s.stop_event_timers()
            name = s.operator.name
            with self._step(s, "lead lookup"):  # before the places leave: without a named leaver, who led the session at its end
                name = (who or s.lead()).operator.name
            # Every place leaves BEFORE the session reads as ended: a reader outside the relay's loop (a status poll, a test thread) that
            # sees state "ended" must never find a live place (the loop below finishes the rest of the places' cleanup).
            now = time.time()
            for q in list(s.participants.values()):
                if q.state == "joining":
                    with self._step(s, "request outcome"):
                        self._fail_request(s, q, self._gone_error(s, reason, q is who))
                if q.live:  # a place that left earlier keeps its own time and reason
                    q.left_at, q.left_reason = now, reason
                q.state = "left"
                q.settled.set()
            s.end_reason = reason  # both before the state: a reader that sees "ended" must find them
            s.ended_at = now
            s.state = "ended"
            if reason == "no_screen_stream":
                s.end_cause = (screen_errors.REPORTED if s.screen_error
                               else screen_errors.NONE_REPORTED if s.tunnel.screen_errors else screen_errors.AGENT_TOO_OLD)
            if s.recorder is not None:
                with self._step(s, "recorder signal_stop"):
                    s.recorder.signal_stop()  # the drain and the release of memory do not wait for the daemon's answer
            with self._step(s, "late picture"):
                s._late_over("session_ended")  # its end line joins the waiting ones, written next
            for event in list(s.events_waiting):
                with self._step(s, f"{event} journal line"):
                    s.write_waiting_event(event, name)  # before the JOB_END, VIEWER_CONTROL and SESSION_END lines, with the name of SESSION_END
            if s.tiles_refused:
                self.relay.log.warning("session %s: %d tiles that were not a JPEG were refused", s.id, s.tiles_refused)
            if s.cursors_refused:
                self.relay.log.warning("session %s: %d cursor positions that were not valid were dropped", s.id, s.cursors_refused)
            with self._step(s, "jobs kill_session"):
                self.relay.jobs.kill_session(s, reason)  # background jobs end with the session: JOB_END lines, push
            for q in list(s.participants.values()):
                with self._step(s, "VIEWER_CONTROL journal line"):
                    s.end_control(q)  # before SESSION_END; input still waiting to be sent is dropped
                with self._step(s, "file transfer journal lines"):
                    s.end_lines(q, LINE_SESSION_ENDED)  # before SESSION_END
            with self._step(s, "SESSION_END journal line"):
                extra = f" pc_reason={quote_value(pc_reason)}" if pc_reason else ""
                if s.recorder_code and s.recorder_code != reason:
                    extra += f" code={s.recorder_code}"  # our constants, never PC text
                if s.end_cause:  # ended without a picture: what the PC said and what the relay saw itself
                    extra += f" cause={s.end_cause}"
                    if s.screen_error:
                        extra += f" screen_error={s.screen_error['code']}/{s.screen_error['step']} errno={s.screen_error['errno']}"
                    extra += (f" tiles_refused={s.tiles_refused} tiles_unrouted={s.tunnel.tiles_unrouted - s.unrouted_before}"
                              f" reports_refused={s.reports_refused} cursor_seen={int(s.cursor_seen)}")
                self.relay.journal.append(s.pc_name, s.pc_id, s.id, name, "SESSION_END", f"by={by} reason={quote_value(reason)}{extra}")
            with self._step(s, "session DB row"):
                self.relay.store.session_update(s.id, state="ended", end_reason=reason)
            if s.quick:
                with self._step(s, "quick end"):
                    quick.on_session_end(self.relay, s, reason)  # a quick PC never outlives its session: revoked here, kicked below
            with self._step(s, "tunnel session map"):
                if s.tunnel.sessions.get(s.id) is s:
                    del s.tunnel.sessions[s.id]
            with self._step(s, "tunnel stream map"):
                if s.tunnel.streams.get(s.stream) is s:
                    del s.tunnel.streams[s.stream]
            with self._step(s, "PC session map"):
                mine = self.by_pc.get(s.pc_id)
                if mine is not None and mine.get(s.id) is s:
                    del mine[s.id]
                    if not mine:
                        del self.by_pc[s.pc_id]
            for v in list(s.viewers):
                with self._step(s, "viewer close"):
                    v.close(1000, {"t": "state", "state": "ended", "reason": reason, **s.end_view()})
            s.viewers.clear()
            for p in list(s.participants.values()):
                p.viewers.clear()
                with self._step(s, "resume token removal"):
                    self.resume.pop(p.resume_token, None)
                for dl in list(p.downloads.values()):
                    with self._step(s, "download removal"):
                        try:
                            os.unlink(dl["path"])
                        except OSError:
                            pass
                p.downloads.clear()
                p.state = "left"
            with self._step(s, "ticket removal"):
                for k in [k for k, (sid, _pid, _) in self.tickets.items() if sid == s.id]:
                    self.tickets.pop(k, None)
            with self._step(s, "participant DB rows"):
                self.relay.store.participants_close(s.id, reason)
        except BaseException:
            s.state = "ended"
            self._end_done(s)
            raise
        return s.quick

    async def _end_slow(self, s: Session, reason: str, notify_daemon: bool, quick_pc: bool) -> None:
        """The slow part of an end, run as a task (_start_slow). Each step is guarded on its own."""
        with self._step(s, "session_stop"):
            if notify_daemon and not s.tunnel.closed:
                try:
                    await asyncio.wait_for(s.tunnel.send_json({"t": "session_stop", "session_id": s.id, "reason": reason}), 5)
                except (TunnelClosed, asyncio.TimeoutError):
                    pass
        if quick_pc:
            with self._step(s, "quick kick"):
                await quick.kick(self.relay, s.pc_id)  # reject{revoked} + 4403: the EXE exits; the recording is finalised after
        if s.recorder is not None:
            with self._step(s, "recorder stop"):
                await asyncio.to_thread(s.recorder.stop)

    def _end_done(self, s: Session) -> None:
        s.ended.set()
        # bound the ended-session memory
        if len(self.by_id) > 500:
            for sid in [k for k, v in self.by_id.items() if v.state == "ended"][:250]:
                self.by_id.pop(sid, None)

    # -- events from the tunnel
    async def on_tunnel_closed(self, t: Tunnel, reason: str) -> None:
        # The state/journal/DB/map part of every end() runs before the first await: _retire_replaced relies on one
        # sleep(0) being enough for a new connection to see the PC as free, whatever the number of sessions. Only the slow
        # steps (recorder finalisation) then run in parallel.
        await self._end_all(list(t.sessions.values()), "relay", reason, False)

    def _tunnel_session(self, t: Tunnel, sid: Any) -> Session | None:
        return t.sessions.get(sid) if isinstance(sid, str) else None

    async def on_daemon_session_ended(self, t: Tunnel, m: dict[str, Any]) -> None:
        """D->R `session_ended`. Returns after the synchronous part of the end: the tunnel's receive loop does not wait for the rest."""
        s = self._tunnel_session(t, m.get("session_id"))
        if s is None:
            return
        by, pc_reason = m.get("by"), ""  # the reason goes to the journal, the DB and the viewers: only a known one, as is
        if by is None or by == "":
            by = "client_abort"
        elif not isinstance(by, str) or by not in PC_END_REASONS:
            by, pc_reason = "pc_other", _clean_detail(by)[:END_REASON_MAX]
        if by == "client_abort" and m.get("detail") == targets.CONSENT_REQUIRED:
            by = "consent_required"  # the PC's consent requirement ended the session, not its user
        self._end_begin(s, "daemon", by, False, pc_reason=pc_reason)

    def on_daemon_error(self, t: Tunnel, m: dict[str, Any]) -> None:
        """D->R `error {session_id, error:"sas_failed", detail}` (PROTOCOL.md "Logon screen"): the PC could not send Ctrl+Alt+Del. Journals
        SAS_FAILED, keeps it as `Session.last_error` (the agent reads it in support_session_status / support_keys) and tells the viewers
        (R->V `error {reason:"sas_failed", detail}`). Any other error code, an unknown or ended session is dropped."""
        s = self._tunnel_session(t, m.get("session_id"))
        if s is None or s.state == "ended" or m.get("error") != "sas_failed":
            return
        detail = _clean_detail(m.get("detail"))
        try:
            s.pc_event("SAS_FAILED", f"detail={quote_value(detail)}" if detail else "")
        except JournalError:
            return  # the journal write already ended the session (fail closed)
        s.last_error = {"error": "sas_failed", "detail": detail, "at": _iso(time.time())}
        s.broadcast({"t": "error", "reason": "sas_failed", "detail": detail})

    def on_screen_error(self, t: Tunnel, m: dict[str, Any]) -> None:
        """D->R `screen_error {session_id, code, step, errno}` (PROTOCOL.md section A): why the PC sends no picture. A new cause is
        journaled as SCREEN_ERROR (a PC event: limited), kept as `Session.screen_error` and, when its line was written now, told to the
        viewers. The PC repeats a report while the failure lasts: the cause that stands already changes nothing. A report that is not
        of the lists is counted; one for a session that is unknown, not active or of another connection is dropped."""
        s = self._tunnel_session(t, m.get("session_id"))
        if s is None or s.state != "active":
            return
        report = screen_errors.parse(m)
        if report is None:
            self._refuse_report(s)
            return
        if s.screen_error is not None and all(s.screen_error[k] == v for k, v in report.items()):
            return
        try:
            written = s.pc_event("SCREEN_ERROR", f"code={report['code']} step={report['step']} errno={report['errno']}")
        except JournalError:
            return  # the journal write already ended the session (fail closed)
        s.screen_error = {**report, "at": _iso(time.time())}
        if written:
            s.broadcast({"t": "screen_error", **report})

    def on_picture_late(self, t: Tunnel, m: dict[str, Any]) -> None:
        """D->R `picture_late {session_id, age_ms, dropped}` (PROTOCOL.md section A): the screen picture waits on the PC
        (Session.report_late). A report that is not valid is counted; one for a session that is unknown, not active or of another
        connection is dropped."""
        s = self._tunnel_session(t, m.get("session_id"))
        if s is None or s.state != "active":
            return
        report = picture_late.parse(m)
        if report is None:
            self._refuse_report(s)
            return
        s.report_late(*report)

    def on_input_refused(self, t: Tunnel, m: dict[str, Any]) -> None:
        """D->R `input_refused {session_id, window, by, count}` (PROTOCOL.md section A): the PC dropped remote input on its own
        windows. Journals INPUT_REFUSED (a PC event: limited) and keeps it (Session.add_refused). A report that is not valid is
        counted; one for a session that is unknown, not active or of another connection is dropped."""
        s = self._tunnel_session(t, m.get("session_id"))
        if s is None or s.state != "active":
            return
        report = input_guard.parse(m)
        if report is None:
            self._refuse_report(s)
            return
        try:
            s.pc_event("INPUT_REFUSED", f"window={report['window']} by={report['by']} count={report['count']}")
        except JournalError:
            return  # the journal write already ended the session (fail closed)
        s.add_refused(**report)

    def on_input_failed(self, t: Tunnel, m: dict[str, Any]) -> None:
        """D->R `input_failed {session_id, kind, by, count, errno}` (PROTOCOL.md section A): Windows did not take remote input.
        Journals INPUT_FAILED (a PC event: limited) and keeps it (Session.add_failed). A report that is not valid is counted; one
        for a session that is unknown, not active or of another connection is dropped."""
        s = self._tunnel_session(t, m.get("session_id"))
        if s is None or s.state != "active":
            return
        report = input_failed.parse(m)
        if report is None:
            self._refuse_report(s)
            return
        try:
            s.pc_event("INPUT_FAILED",
                       f"kind={report['kind']} by={report['by']} count={report['count']} errno={report['errno']}")
        except JournalError:
            return  # the journal write already ended the session (fail closed)
        s.add_failed(**report)

    def _refuse_report(self, s: Session) -> None:
        """Count a report of the PC that is not valid; one warning per session."""
        s.reports_refused += 1
        if s.reports_refused == 1:
            self.relay.log.warning("session %s: a report that is not valid was dropped (counted from now on)", s.id)

    async def on_daemon_session_target(self, t: Tunnel, m: dict[str, Any]) -> None:
        """D->R `session_target {session_id, target, screen}` (PROTOCOL.md "Logon screen"): the helper moved to another Windows session, a user
        signed in or out, or the screen changed between logon, lock and desktop. Updates the session's target and screen, journals
        TARGET_CHANGE, tells the viewers; every later place()/clash check reads the new target. A malformed frame is dropped."""
        s = self._tunnel_session(t, m.get("session_id"))
        screen = m.get("screen")
        if s is None or s.state == "ended" or screen not in targets.SCREENS:
            return
        placed = None
        if m.get("target") is not None:
            placed = _target_from_res(m.get("target"))
            if placed is None:
                return
        if s.state != "active":  # the open is not answered yet: apply it right behind the answer
            s.pending_target = (placed, screen)
            return
        try:
            self._apply_target(s, placed, screen)
        except JournalError:
            pass  # the journal write already ended the session (fail closed)

    def _apply_target(self, s: Session, placed: dict[str, Any] | None, screen: str) -> None:
        """Move the session to `placed` (None keeps the target) and `screen`; nothing happens when neither changes."""
        placed = placed if placed is not None else s.target
        if placed == s.target and screen == s.screen:
            return
        win = placed["win_session"] if placed else "none"
        s.pc_event("TARGET_CHANGE", f"win_session={win} target_sid={(placed or {}).get('sid') or 'none'} "
                                    f"login={_plain_value((placed or {}).get('login') or '')} screen={screen}")
        if placed != s.target:
            s.desktop_dir = None  # the remembered Desktop belongs to the user who was there before
        s.target, s.screen = placed, screen
        s.broadcast({"t": "screen", "screen": screen, "login": (placed or {}).get("login")})

    async def on_cursor(self, t: Tunnel, m: dict[str, Any]) -> None:
        s = self._tunnel_session(t, m.get("session_id"))
        if s is None or s.state != "active":
            return
        s.cursor_seen = True
        if not s.viewers:
            return
        x, y = m.get("x"), m.get("y")
        if not all(type(v) is int and abs(v) <= CURSOR_MAX for v in (x, y)):  # type(): a bool is not a position
            s.cursors_refused += 1
            if s.cursors_refused == 1:
                self.relay.log.warning("session %s: a cursor position that is not valid was dropped (counted from now on)", s.id)
            return
        data = encode_message({"t": "cursor", "x": x, "y": y})
        for v in list(s.viewers):
            v.set_cursor(data)

    def on_monitors(self, t: Tunnel, m: dict[str, Any]) -> None:
        """D->R `monitors {session_id?, list}` (PROTOCOL.md section A). With a session_id only that session's list changes (a session of
        another Windows user never sees it); an unknown session_id is dropped. Without one (a daemon that predates it) the tunnel's list
        and the list of every session of the tunnel change. A legacy tunnel's single session also updates the tunnel's list."""
        lst = targets.clean_monitors(m["list"])
        sid = m.get("session_id")
        if sid is None:
            t.monitors = lst
            hit = list(t.sessions.values())
        else:
            s = self._tunnel_session(t, sid)
            if s is None:
                return
            if not t.multi_session:
                t.monitors = lst
            hit = [s]
        for s in hit:
            s.monitors = list(lst)
            s.on_monitors_list()

    async def on_tile(self, t: Tunnel, tile: frames.Tile, raw: bytes) -> None:
        """Route a tile by (tunnel, stream). A stream with no live session is dropped, never given to another session; on a multi_session
        tunnel its end-of-frame tile is still acked (without a session_id) so that stream's flow-control window does not stall."""
        s = t.streams.get(tile.stream)
        if s is None or s.state != "active":
            t.tiles_unrouted += 1
            if tile.eof and t.multi_session:
                await self._ack(t, tile.seq)
            return
        if not frames.is_jpeg(tile.jpeg):  # neither recorded nor shown; the session goes on
            s.tiles_refused += 1
            if s.tiles_refused == 1:
                self.relay.log.warning("session %s: a tile that is not a JPEG was refused (counted from now on)", s.id)
        else:
            s.tiles += 1
            s.screen_error = None  # a picture arrives: the cause no longer stands
            if s.first_tile_at is None:
                s.first_tile_at = time.monotonic()
            recorded = True
            if s.recorder is not None:
                try:
                    s.recorder.feed(tile)
                except RecorderError as exc:
                    recorded = False  # what is not recorded is not shown
                    self.spawn(self.end_recorder(s))
                    self.relay.log.warning("recorder failed for %s: %s", s.id, exc)
            if recorded:
                for v in list(s.viewers):
                    v.offer_tile(raw, tile.keyframe)
        if tile.eof:
            await self._ack(t, tile.seq, s.id)

    # -- screen_ack. The daemon's window is per stream, but acks are cumulative over the connection, so another session's ack
    # would free a held one: while any recorder of a tunnel is behind, every ack of the tunnel waits.
    def _recorders_behind(self, t: Tunnel) -> bool:
        return any(s.state != "ended" and s.recorder is not None and not s.recorder.failed and s.recorder.backlog() > ACK_HOLD_BYTES
                   for s in t.sessions.values())

    async def _ack(self, t: Tunnel, seq: int, session_id: str | None = None) -> None:
        msg: dict[str, Any] = {"t": "screen_ack", "seq": seq}
        if session_id is not None:
            msg["session_id"] = session_id
        if t.ack_flusher is None and not t.held_acks and not self._recorders_behind(t):
            try:
                await t.send_json(msg)
            except TunnelClosed:
                pass
            return
        t.held_acks.append((time.monotonic() + ACK_HOLD_MAX_S, msg))
        while len(t.held_acks) > ACK_HELD_MAX:  # acks are cumulative: a later one covers the oldest, and takes over its time
            due, _ = t.held_acks.popleft()
            t.held_acks[0] = (due, t.held_acks[0][1])
        if t.ack_flusher is None:
            t.ack_flusher = self.spawn(self._flush_acks(t))  # the receive loop never waits

    async def _flush_acks(self, t: Tunnel) -> None:
        try:
            while t.held_acks and not t.closed:
                if self._recorders_behind(t) and t.held_acks[0][0] > time.monotonic():
                    await asyncio.sleep(ACK_POLL_S)
                    continue
                await t.send_json(t.held_acks.popleft()[1])
        except TunnelClosed:
            pass
        finally:
            if t.closed:
                t.held_acks.clear()
            t.ack_flusher = None

    # -- viewer tickets
    def mint_ticket(self, s: Session, p: Participant | None = None, ttl: float | None = None) -> str:
        now = time.monotonic()
        for k in [k for k, (_, _, exp) in self.tickets.items() if exp < now]:
            self.tickets.pop(k, None)
        ticket = secrets.token_urlsafe(16)  # 128 bit
        self.tickets[ticket] = (s.id, (p or s.opener).pid, now + (ttl if ttl is not None else self.settings.ticket_ttl_s))
        return ticket

    def viewer_links(self, s: Session, p: Participant, ttl: float | None = None) -> dict[str, str] | None:
        """`{viewer_url, link_markdown}` for this participant (a fresh ticket: first open within its ttl, then reusable by that
        browser and IP, see claim_ticket), or None without a public base."""
        base = self.relay.viewer_base()
        if not base:
            return None
        url = f"{base}/view#k={self.mint_ticket(s, p, ttl)}"
        label = re.sub(r"[\[\]()]", "", s.pc_name)
        return {"viewer_url": url, "link_markdown": f"[Open the screen of PC {label}]({url})"}

    def _live(self, sid: str | None, pid: str | None) -> tuple[Session, Participant] | None:
        s = self.by_id.get(sid) if sid else None
        p = s.participants.get(pid) if s is not None and pid else None
        if s is None or p is None or s.state == "ended" or p.state != "active":  # a joiner is admitted only after consent
            return None
        if not self.participant_allowed(p):  # a disabled operator / revoked credential: tickets and resume tokens die with it
            return None
        return s, p

    def participant_allowed(self, p: Participant) -> bool:
        """False when the participant's operator is disabled or the credential that opened its place is revoked. Fails
        closed: an auth store error is a refusal. A gateway principal (``agent_id``) has no operators row and no credential: its place is allowed
        while its pool is active and no `principals/end` for it is newer than the place."""
        if p.operator.agent_id:
            return self._principal_live(p.operator, p.joined_at)
        try:
            return self.relay.auth.credential_live(p.operator.user_id, p.credential)
        except Exception as exc:  # noqa: BLE001
            self.relay.log.warning("credential check failed: %r", exc)
            return False

    def _principal_live(self, op: Operator, since: float) -> bool:
        """A gateway principal made at ``since`` still counts: its pool is active and it was not ended since. A store error is a refusal."""
        try:
            st = self.relay.store
            return st.pool_is_active(op.agent_id) and not st.principal_ended_since(op.user_id, op.agent_id, since)
        except Exception as exc:  # noqa: BLE001
            self.relay.log.warning("principal check failed: %r", exc)
            return False

    def ticket_place(self, ticket: str) -> tuple[Session, Participant] | None:
        """The place a ticket names, without spending it; None when ``claim_ticket`` would refuse it."""
        entry = self.tickets.get(ticket or "")
        if entry is None or entry[2] < time.monotonic():
            return None
        return self._live(entry[0], entry[1])

    def consume_ticket(self, ticket: str) -> tuple[Session, Participant] | None:
        entry = self.tickets.pop(ticket or "", None)  # single use, whatever happens next
        if entry is None or entry[2] < time.monotonic():
            return None
        return self._live(entry[0], entry[1])

    # -- reusable viewer links
    def sweep_links(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        window = self.settings.link_reuse_window_s
        for link in [l for l in self.links.values() if l.expired(now, window)]:
            self._drop_expired(link)
        for k in [k for k, (_, _, exp) in self.tickets.items() if exp < now]:
            self.tickets.pop(k, None)

    def claim_ticket(self, ticket: str, ip: str) -> tuple[Session, Participant, ViewerLink | None, str | None] | None:
        """First open of a ticket. Synchronous end to end (no await between the pop and the insert): of two tabs opening the link
        at once exactly one claims it. Returns (session, participant, link, secret); link/secret are None when reuse is off."""
        found = self.consume_ticket(ticket)
        if found is None:
            return None
        s, p = found
        if self.settings.link_reuse_window_s <= 0 or not parse_ip_ok(ip):
            return s, p, None, None
        self.sweep_links()
        if len(self.links) >= MAX_LINKS:
            self.relay.log.warning("viewer link table is full (%d): the link is single-use", MAX_LINKS)
            return s, p, None, None
        secret = secrets.token_urlsafe(32)
        link = ViewerLink(key=link_key(ticket), pc_id=s.pc_id, pc_name=s.pc_name, session_id=s.id, pid=p.pid, operator=p.operator,
                          kind=p.kind, purpose=p.purpose or s.purpose, ip=normalise_ip(ip), secret_hash=_secret_digest(secret),
                          idle_since=time.monotonic(), target_sid=(s.target or {}).get("sid"), target_login=(s.target or {}).get("login"))
        self.links[link.key] = link
        return s, p, link, secret

    def _credential_state(self, op: Operator, since: float | None = None) -> bool | None:
        """Is the operator's access still good: for a bearer operator its credential, for a gateway principal its pool being active and no
        `principals/end` for it newer than ``since`` (when the link was made)."""
        if op.agent_id:  # a gateway principal: see participant_allowed
            return self._principal_live(op, time.time() if since is None else since)
        try:
            return bool(self.relay.auth.credential_live(op.user_id, op.credential))
        except Exception as exc:  # noqa: BLE001
            self.relay.log.warning("credential check failed: %r", exc)
            return None

    def access_live(self, op: Operator, since: float) -> bool:
        """Is the caller's access still good after a wait (``_credential_state``)? A store error is a refusal."""
        return bool(self._credential_state(op, since))

    def check_link(self, link: ViewerLink, secret: Any, ip: str) -> str:
        """"" when a reopen is allowed, else the refusal reason. The order is fixed: without the secret nothing else is learnt."""
        if not isinstance(secret, str) or not secret or len(secret) > LINK_SECRET_MAX or not link.secret_ok(secret):
            return "link_secret_required"
        if not same_ip(link.ip, ip):
            return "link_ip_mismatch"
        if link.expired(time.monotonic(), self.settings.link_reuse_window_s):
            self._drop_expired(link)
            return "link_expired"
        if link.revoked:
            self.links.pop(link.key, None)
            return link.revoked
        c = self._credential_state(link.operator, link.issued_at)
        if c is None:
            return "link_check_failed"
        if c is False:
            self._forget_link(link, "operator_revoked")
            return "operator_revoked"
        return ""

    def _forget_link(self, link: ViewerLink, why: str) -> None:
        """A check found the link dead: out of the table, and the other connections that hold it get the same reason."""
        link.revoked = why
        self.links.pop(link.key, None)

    def _drop_expired(self, link: ViewerLink) -> None:
        """An expired link leaves the table; while its reopen is under way it stays, so that an explicit close still finds it."""
        if not link.asking:
            self.links.pop(link.key, None)

    def live_links(self, s: Session, p: Participant) -> list[ViewerLink]:
        """The links of this place that a close still has to kill: in the table, not revoked, and not expired (or with a reopen under way)."""
        now, window = time.monotonic(), self.settings.link_reuse_window_s
        return [l for l in self.links.values()
                if l.session_id == s.id and l.pid == p.pid and not l.revoked and (l.asking or not l.expired(now, window))]

    def revoke_links(self, s: Session, p: Participant) -> None:
        """An explicit close by the operator kills the reusable links of that place (they would otherwise reopen it), and the link
        whose reopen under way is making that place: it names the old one until the reopen succeeds."""
        self.revoke_links_where(lambda l: (s.id, p.pid) in ((l.session_id, l.pid), l.making), "link_closed")

    async def settle_own_place(self, s: Session, p: Participant) -> None:
        """Wait for the manual place being made for the viewer of this AI place (if any), so a close does not race it."""
        task = self._own_place_pending(s, p)
        if task is not None:
            try:
                await asyncio.shield(task)
            except Exception:  # noqa: BLE001  (the failure is the waiters' business)
                pass

    def _own_place_pending(self, s: Session, p: Participant) -> asyncio.Task | None:
        """The manual place still being made for the viewer of this AI place, None when there is none."""
        if p.kind != "ai":
            return None
        task = self._own_places.get((s.id, *p.operator.principal_key))
        return task if task is not None and not task.done() else None

    def _own_manual(self, s: Session, p: Participant) -> Participant | None:
        """The operator's active manual place in this session, whatever credential opened it."""
        return next((q for q in s.places_for(p.operator) if q.kind == "manual" and q.state == "active"), None)

    def viewer_place(self, s: Session, p: Participant) -> Participant:
        """Where a viewer that comes for ``p`` would be attached now: for an active AI place the operator's active manual place
        opened with the same credential, else ``p``."""
        if p.kind != "ai" or p.state != "active" or s.state != "active":
            return p
        mine = self._own_manual(s, p)
        return mine if mine is not None and mine.credential == p.credential else p

    async def own_place_for_viewer(self, s: Session, p: Participant, link: ViewerLink | None = None) -> Participant:
        """A human opening the viewer link of an AI place gets their OWN manual place of the same operator in this session (the AI
        leaving must not drop the human's viewer): the operator's live manual place, else a new one joined without a second consent
        prompt (the operator is already here). The link is rebound to it, so it survives the AI's close. Falls back to the AI place
        itself (the old behaviour, logged) when the place cannot be made. Any other place is returned unchanged.
        With require_consent no place is made on an installed PC (it would join without a prompt): an existing manual place is
        used, else the viewer attaches to the AI place."""
        if p.kind != "ai" or p.state != "active" or s.state != "active":
            return p
        log = self.relay.log
        mine = self._own_manual(s, p)
        if mine is not None and mine.credential != p.credential:
            log.warning("viewer of AI place %s in %s: the operator's manual place was opened with another credential: attached to the AI place", p.pid, s.id)
            return p
        if mine is None:
            pc = self.relay.store.pc(s.pc_id)
            if pc is not None and self._consent_only(pc):
                log.info("viewer of AI place %s in %s: require_consent is on, no own place: attached to the AI place", p.pid, s.id)
                return p
            if pc is not None and self._forced_mode(p.operator, pc, "no_prompt") != "no_prompt":
                # a quick PC asks every operator but its issuer: no second prompt, so no own place
                log.info("viewer of AI place %s in %s: not the quick PC's issuer, no own place: attached to the AI place", p.pid, s.id)
                return p
            key = (s.id, *p.operator.principal_key)
            task = self._own_places.get(key)
            if task is None:
                task = self.spawn(self._join_own_manual(s, p))
                self._own_places[key] = task
                task.add_done_callback(lambda t, k=key: (self._own_places.pop(k, None), t.cancelled() or t.exception()))  # retrieve the error
            self._own_waiters[key] = self._own_waiters.get(key, 0) + 1
            try:
                mine = await asyncio.shield(task)
            except asyncio.CancelledError:
                if task.done() and not task.cancelled() and task.exception() is None:
                    self.spawn(self._release_unwatched(s, task.result(), key))  # the browser went away: nobody will attach
                raise
            except SessionError as exc:
                # the PC user refused or did not answer, or the access ended meanwhile: never fall back to the AI place
                if exc.code in ("denied", "timeout", "operator_revoked"):
                    log.warning("viewer of AI place %s in %s: own manual place refused (%s): viewer closed", p.pid, s.id, exc.code)
                    raise
                log.warning("viewer of AI place %s in %s: no own manual place (%s): attached to the AI place", p.pid, s.id, exc)
                return p
            except Exception as exc:  # noqa: BLE001
                log.warning("viewer of AI place %s in %s: no own manual place (%s): attached to the AI place", p.pid, s.id, exc)
                return p
            finally:
                n = self._own_waiters.get(key, 1) - 1
                if n > 0:
                    self._own_waiters[key] = n
                else:
                    self._own_waiters.pop(key, None)
        if link is not None and link.session_id == s.id and link.pid == p.pid:
            link.pid, link.kind = mine.pid, "manual"
            link.purpose = mine.purpose or link.purpose
        return mine

    async def _join_own_manual(self, s: Session, p: Participant) -> Participant:
        pc = self.relay.store.pc(s.pc_id)
        if pc is None:
            raise SessionError("pc_offline", "the PC is gone")
        _s, q, joined = await self._join(s, p.operator, pc, p.purpose or s.purpose, "no_prompt", "manual", via=f"ai_link ai_pid={p.pid}")
        if joined:
            q.via_ai_link = True
        elif q.credential != p.credential:  # a manual place appeared meanwhile, opened with another credential: not for this link
            raise SessionError("busy", "the operator's manual place belongs to another credential")
        for link in self.links.values():  # every opened link of the AI place now serves the manual one (an AI close must not revoke it)
            if link.session_id == s.id and link.pid == p.pid:
                link.pid, link.kind = q.pid, "manual"
                link.purpose = q.purpose or link.purpose
        key = (s.id, *p.operator.principal_key)
        if joined and not self._own_waiters.get(key):  # every browser gave up while the join ran
            await self._release_unwatched(s, q, key)
        return q

    async def _release_unwatched(self, s: Session, q: Participant, key: tuple[str, str, str]) -> None:
        """A place made for an AI link that no viewer attached to (the browser left during the join) must not outlive it."""
        if q.via_ai_link and q.state == "active" and s.state == "active" and not q.viewers and not self._own_waiters.get(key):
            self.relay.log.info("own place %s in %s: no viewer attached: left", q.pid, s.id)
            await self.leave(s, q, "system", "viewer_gone")

    def link_place(self, link: ViewerLink) -> tuple[Session, Participant] | None:
        return self._live(link.session_id, link.pid)

    def _link_gone(self, link: ViewerLink, under_way: bool = False) -> SessionError | None:
        """The check every reopen path shares, for a connection that holds the object: revoked, too old or no longer in the table.
        A request ``under_way`` was made while the link was young enough: its age is not judged again."""
        if link.revoked:
            self.links.pop(link.key, None)
            return SessionError(link.revoked, "the link was revoked")
        if not under_way and link.too_old(time.monotonic()):
            self._drop_expired(link)
            return SessionError("link_expired", "the link has expired")
        if self.links.get(link.key) is not link:
            return SessionError("bad_ticket", "the link no longer works")
        return None

    def reopen_precheck(self, link: ViewerLink, under_way: bool = False) -> SessionError | None:
        gone = self._link_gone(link, under_way)
        if gone is not None:
            return gone
        c = self._credential_state(link.operator, link.issued_at)
        if c is False:
            self._forget_link(link, "operator_revoked")
            return SessionError("operator_revoked", "the operator's access was revoked")
        if c is None:
            return SessionError("link_check_failed", "the server could not check the link")
        pc = self.relay.store.pc(link.pc_id)
        if pc is None or pc["state"] == "revoked" or is_quick(pc):
            self._forget_link(link, "pc_gone")
            return SessionError("pc_gone", "the PC was removed (or it was a one-shot quick-support PC)")
        return None

    def start_reopen(self, link: ViewerLink) -> asyncio.Task:
        """One reopen at a time per link: tabs share the task."""
        gone = self._link_gone(link)
        if gone is not None:
            raise gone
        if link.asking:
            return link.reopening
        if time.monotonic() - link.reopen_failed_at < LINK_REOPEN_COOLDOWN_S:
            raise SessionError("rate_limited", "wait a few seconds before asking again")
        task = self.spawn(self.reopen_link(link))

        def _done(t: asyncio.Task) -> None:
            if link.reopening is t:
                link.reopening = link.making = None
            if t.cancelled() or t.exception() is not None:
                link.reopen_failed_at = time.monotonic()

        task.add_done_callback(_done)
        link.reopening = task
        return task

    async def reopen_link(self, link: ViewerLink) -> tuple[Session, Participant]:
        """Case 4: the place is gone, ask the PC for a new one exactly like a first connection (mode ask, never auto-consent)."""
        found = self.link_place(link)
        if found is not None:
            return found
        err = self.reopen_precheck(link, under_way=True)
        if err is not None:
            raise err
        pc = self.relay.store.pc(link.pc_id)
        target = Target(sid=link.target_sid, label=link.target_login or link.target_sid) if link.target_sid else None
        live = self.live_for_pc(pc["pc_id"])
        tun = self.relay.registry.get(pc["pc_id"])
        try:  # the session open_participant would join (a refusal is raised by it below)
            idx = targets.place(target, [x.target for x in live], tun is not None and tun.multi_session)
        except TargetError:
            idx = None
        joined = live[idx] if idx is not None else None
        # With require_consent an opened AI link is never rebound to a manual place: a person reopens it, so ask for a manual one here.
        kind = "manual" if self._consent_only(pc) else link.kind
        if joined is not None and joined.state == "active" and any(q.kind == kind and q.state == "active" for q in joined.places_for(link.operator)):
            # This link was not issued for that session: never rebind it to a place consented elsewhere (no PC-side confirmation).
            raise SessionError("busy", f"PC {pc['name']}: you already hold a place in the running session; use that place's own link")

        def making(s: Session, p: Participant) -> None:
            link.making = (s.id, p.pid)

        s, p, _ = await self.open_participant(link.operator, pc, link.purpose, "ask", kind, target, reserved=making)
        if link.revoked or (link.operator.agent_id and not self._principal_live(link.operator, link.issued_at)):  # revoked while the PC user was asked: the place made for it must not outlive that
            if s.state != "ended" and p.state != "left":
                await self.leave(s, p, "relay", "operator_close" if link.revoked == "link_closed" else link.revoked or "access_revoked")
            raise SessionError(link.revoked or "operator_revoked", "the link was revoked")
        prev = (link.session_id, link.pid)
        link.session_id, link.pid, link.pc_name, link.kind = s.id, p.pid, s.pc_name, p.kind
        try:
            s.log("VIEWER_LINK_REOPEN", f"pid={p.pid} prev_session={prev[0]} prev_pid={prev[1]}", who=p)
        except JournalError as exc:
            raise SessionError("journal_unavailable", str(exc)) from exc
        self.relay.audit("viewer_link_reopened", link=link.key[:12], session=s.id, pid=p.pid, user=link.operator.user_id)
        return s, p

    def by_resume(self, token: str) -> tuple[Session, Participant] | None:
        entry = self.resume.get(token or "")
        return self._live(*entry) if entry else None

    # -- watchdog
    async def _drop_revoked(self, s: Session) -> None:
        """Remove every live participant whose operator was disabled or whose credential was revoked (reason `operator_revoked`,
        journaled by leave/end). An auth store error keeps the participant for this sweep and is retried at the next one."""
        for p in s.live_participants():
            if p.operator.agent_id:  # a gateway principal: see participant_allowed
                continue
            try:
                allowed = self.relay.auth.credential_live(p.operator.user_id, p.credential)
            except Exception as exc:  # noqa: BLE001
                self.relay.log.warning("credential check failed: %r", exc)
                return
            if not allowed:
                self.relay.audit("participant_revoked", session=s.id, pid=p.pid, user=p.operator.user_id)
                await self.leave(s, p, "relay", "operator_revoked")
                if s.state == "ended":
                    return

    def _expire_control(self) -> None:
        """Write the end line of every control period whose pause ran out."""
        for s in self._all_live():
            for p in s.live_participants():
                if p.control is not None and p.control.expired():
                    try:
                        s.end_control(p)
                    except Exception as exc:  # noqa: BLE001 — the watchdog must survive; a failed line already ends the session
                        self.relay.log.warning("session %s: control period end failed: %r", s.id, exc)

    def _idle(self, s: Session, p: Participant) -> bool:
        """Whether the watchdog may make this place leave now. A place held by a tool call under way is not idle, nor is the owner of a
        running background job: a job over idle_s must not end the session (it is bounded by the job timeout, 2 h, and max_session_s).
        An AI place waits for a later round while its viewer's own place is being made: leave() would suspend on it, and a call could
        start in the meantime. Nor is a place that its operator holds."""
        return (time.monotonic() - p.last_activity > self.settings.idle_s and not p.calls and not self.relay.jobs.has_running(p.pid)
                and time.time() >= p.hold_until and self._own_place_pending(s, p) is None)

    async def _watch(self) -> None:
        n = 0
        while True:
            await asyncio.sleep(self.settings.watchdog_s)
            now = time.monotonic()
            wall = time.time()
            n += 1
            self._expire_control()  # before anything below that awaits
            if n % 5 == 0:
                try:
                    quick.sweep(self.relay, wall)
                except Exception as exc:  # noqa: BLE001
                    self.relay.log.warning("quick sweep error: %r", exc)
                try:
                    quick.retry_revocations(self.relay)
                except Exception as exc:  # noqa: BLE001
                    self.relay.log.warning("quick revocation retry error: %r", exc)
                try:
                    drop_revoked(self.relay)
                except Exception as exc:  # noqa: BLE001
                    self.relay.log.warning("revoked PC sweep error: %r", exc)
                try:
                    self.relay.capacity.check()
                except Exception as exc:  # noqa: BLE001
                    self.relay.log.warning("capacity check error: %r", exc)
                try:
                    self.relay.capacity.check_disks()
                except Exception as exc:  # noqa: BLE001
                    self.relay.log.warning("disk space check error: %r", exc)
            try:
                self.relay.jobs.check_deadlines()
            except Exception as exc:  # noqa: BLE001 — the watchdog must survive
                self.relay.log.warning("job deadline check error: %r", exc)
            try:
                self.relay.mcp_push.expire()
                self.relay.jobs.prune()
                self.sweep_links(now)
            except Exception as exc:  # noqa: BLE001 — the watchdog must survive
                self.relay.log.warning("mcp session expiry error: %r", exc)
            for s in self._all_live():
                if s.state == "ended":
                    continue  # ended by an earlier iteration's awaits
                try:
                    await self._drop_revoked(s)
                    if s.state == "active":
                        for p in s.active_participants():
                            # the clock has stood since Allow: only a call restarts it, and that call claims the place
                            if p.unclaimed and time.monotonic() - p.last_activity > OPEN_CLAIM_S:
                                await self.leave(s, p, "relay", "unclaimed")
                    if s.state == "active":
                        idle = [p for p in s.active_participants() if self._idle(s, p)]
                        if s.recorder is not None and getattr(s.recorder, "failed", None):
                            self.spawn(self.end_recorder(s))  # not awaited: a slow finalisation must not hold the other sessions
                        elif idle:  # each participant idles out on its own; the last one leaving ends the session ("idle")
                            for p in idle:
                                p.leaving = True
                            try:
                                for p in idle:
                                    # asked again: the leave before this one can take seconds, and a call may have started meanwhile
                                    if self._idle(s, p):
                                        await self.leave(s, p, "relay", "idle")
                                    else:
                                        p.leaving = False
                            finally:
                                for p in idle:
                                    p.leaving = False
                        elif wall > s.expires_at:
                            await self.end(s, "relay", "max_duration")
                        elif s.first_tile_at is None and s.active_since and now - s.active_since > self.settings.stream_start_s:
                            await self.end(s, "relay", "no_screen_stream")
                        else:
                            try:
                                s.plan_recording(wall)
                            except JournalError:
                                continue
                except Exception as exc:  # noqa: BLE001 — the watchdog must survive
                    self.relay.log.warning("watchdog error: %r", exc)
