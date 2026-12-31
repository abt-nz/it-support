# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Target user on a multi-user PC (PROTOCOL.md "Target user (multi-user PCs)").

The daemon reports the Windows sessions with a logged-on user (`win_users`); a support session is pinned to ONE of them. The pick
rules here are the same as the daemon's `winusers.Pick` (which has no login rule: the relay turns a login into a SID/win_session
before it asks the PC). Pure: no imports from the package (tunnel.py, requests.py and sessions.py import this module)."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Callable

FEATURE = "target_user"  # hello feature of the installed Windows service
MULTI_SESSION = "multi_session"  # hello feature (always together with target_user): one support session per Windows user at once
LOGON_SCREEN = "logon_screen"  # hello feature (always together with target_user): the PC can serve the Windows logon / lock screen and follow the user
CONSENT_REQUIRED = "consent_required"  # hello feature: the PC itself requires its user's consent (a hint; the daemon enforces it)
UPLOAD_DESKTOP = "upload_desktop"  # hello feature: the PC takes a file_put without a path and writes to the Desktop of the session's user
INDICATOR_PLACE = "indicator_place"  # hello feature: the PC moves its it-support window to a corner an AI agent asks for
USER_LOCKED = "user_locked"  # start of the detail of a daemon's no_user refusal: the user it would ask is behind the lock screen
SCREENS = ("desktop", "logon", "locked")  # what the session shows: a user's desktop, the logon screen (nobody signed in), the lock screen
STATES = ("active", "disconnected")
MAX_USERS = 200
MAX_MONITORS = 64
MAX_MONITOR_OFFSET = 1_000_000  # x and y of a monitor, either sign
MAX_WIN_SESSION = 0xFFFFFFFE
SID_RE = re.compile(r"S-1-[0-9-]{3,180}")  # used with fullmatch: `$` would accept a trailing newline
MAX_LOGIN = 256
_CTRL = re.compile(r"[\x00-\x1f\x7f]")
SEEN_PATTERN = r"^(0|1\.(-|[0-9a-f]{8}\.[0-9a-f]{8}\.[0-9a-f]{8}))$"  # what seen_state() returns
_SEEN_PARTS = ("users", "state", "locked")


def norm_sid(sid: Any) -> str | None:
    """The SID with an uppercase `S-1-` prefix, or None when it is not a well-formed SID."""
    if not isinstance(sid, str) or sid[:4].upper() != "S-1-":
        return None
    sid = "S-1-" + sid[4:]
    return sid if SID_RE.fullmatch(sid) else None


def clean_login(login: Any) -> str:
    """A login for messages and JSON: control characters become spaces, capped."""
    return _CTRL.sub(" ", str(login or ""))[:MAX_LOGIN].strip()


def valid_win_session(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= MAX_WIN_SESSION


def parse_win_users(raw: Any) -> list[dict[str, Any]]:
    """The daemon's `win_users` list, validated: malformed entries are dropped, logins cleaned, sorted by win_session, capped."""
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for e in raw:
        if not isinstance(e, dict):
            continue
        ws, login, state, console = e.get("win_session"), e.get("login"), e.get("state"), e.get("console")
        sid = norm_sid(e.get("sid"))
        if not valid_win_session(ws) or sid is None or state not in STATES or not isinstance(console, bool):
            continue
        if not isinstance(login, str) or len(login) > MAX_LOGIN:
            continue
        locked = e.get("locked")  # optional (a daemon without logon_screen omits it): anything but a bool counts as not locked
        entry = {"win_session": ws, "sid": sid, "login": _CTRL.sub("", login), "state": state, "console": console,
                 "locked": locked if isinstance(locked, bool) else False}
        if entry["login"] != login:
            entry["raw_login"] = login  # for agents: a name is judged as received (pcnames)
        out.append(entry)
    out.sort(key=lambda u: u["win_session"])
    return out[:MAX_USERS]


def seen_state(online: bool, users: list[dict[str, Any]] | None) -> str:
    """What a waiting support_list_pcs compares, as one short value: "0" offline, "1.-" online with users not reported, else
    "1.<users>.<disconnected>.<locked>", a hash of each. Login text, console and the order of the entries are not part of it."""
    if not online:
        return "0"
    if users is None:
        return "1.-"
    parts = (sorted([u["win_session"], u["sid"].casefold()] for u in users),
             sorted(u["win_session"] for u in users if u["state"] == "disconnected"),
             sorted(u["win_session"] for u in users if u["locked"]))
    return "1." + ".".join(hashlib.sha256(json.dumps(x).encode()).hexdigest()[:8] for x in parts)


def seen_changed(a: str, b: str) -> list[str]:
    """What differs between two seen_state() values: "online", else those of "users", "state", "locked" ("users" when one side did
    not report them)."""
    if a == b:
        return []
    if a[:1] != b[:1]:
        return ["online"]
    x, y = a.split(".")[1:], b.split(".")[1:]
    if len(x) != len(_SEEN_PARTS) or len(y) != len(_SEEN_PARTS):
        return ["users"]
    return [name for name, i, j in zip(_SEEN_PARTS, x, y) if i != j]


def _int_in(v: Any, lo: int, hi: int) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi


def clean_monitors(raw: Any) -> list[dict[str, Any]]:
    """The daemon's monitor list (hello and `monitors`), validated: not a list is empty, the list is cut at MAX_MONITORS, a bad entry is
    dropped alone, only the known fields are kept and the order stays (the first entry is the fallback primary)."""
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for e in raw[:MAX_MONITORS]:
        if not isinstance(e, dict):
            continue
        i, x, y, w, h = (e.get(k) for k in ("i", "x", "y", "w", "h"))
        if not (_int_in(i, 0, 255) and _int_in(x, -MAX_MONITOR_OFFSET, MAX_MONITOR_OFFSET)
                and _int_in(y, -MAX_MONITOR_OFFSET, MAX_MONITOR_OFFSET) and _int_in(w, 1, 65535) and _int_in(h, 1, 65535)):
            continue
        out.append({"i": i, "x": x, "y": y, "w": w, "h": h, "primary": e.get("primary") is True})
    return out


@dataclass(frozen=True)
class Target:
    """What an operator asked for. `label` and `note` are for messages only: the login or SID as received, then the relay's own words,
    e.g. 'EXAMPLE\\alice' and ' (request rq_x)'."""
    sid: str | None = None
    login: str | None = None
    win_session: int | None = None
    label: str = ""
    note: str = ""


class TargetError(Exception):
    """code: target_required | target_ambiguous | user_not_active; reason (user_not_active only): not_logged_on | disconnected."""

    def __init__(self, code: str, reason: str | None = None) -> None:
        super().__init__(code if reason is None else f"{code}: {reason}")
        self.code = code
        self.reason = reason


def _login_match(spec_login: str, entry_login: str) -> bool:
    if "\\" in spec_login:
        return spec_login.casefold() == entry_login.casefold()
    return spec_login.casefold() == entry_login.rsplit("\\", 1)[-1].casefold()


def _by_win_session(spec: Target, users: list[dict[str, Any]]) -> dict[str, Any] | None:
    for u in users:
        if u["win_session"] != spec.win_session:
            continue
        if spec.sid is not None and spec.sid.casefold() != u["sid"].casefold():
            return None
        if spec.sid is None and spec.login is not None and not _login_match(spec.login, u["login"]):
            return None
        return u
    return None


def resolve(spec: Target, users: list[dict[str, Any]], mode: str) -> dict[str, Any]:
    """The entry of `users` the target means (PICK RULES a-f); raises TargetError."""
    if spec.win_session is not None:
        u = _by_win_session(spec, users)
        if u is not None:
            cands = [u]
        elif spec.sid is None and spec.login is None:
            raise TargetError("user_not_active", "not_logged_on")
        else:
            cands = _candidates(spec, users)  # the session id is stale: fall back to the user
    else:
        cands = _candidates(spec, users)
    if not cands:
        raise TargetError("user_not_active", "not_logged_on")
    active = [u for u in cands if u["state"] == "active"]
    if len(active) == 1:
        return active[0]
    if len(active) > 1:
        raise TargetError("target_ambiguous")
    if mode != "no_prompt":
        raise TargetError("user_not_active", "disconnected")
    if len(cands) == 1:
        return cands[0]
    raise TargetError("target_ambiguous")


def _candidates(spec: Target, users: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if spec.sid is not None:
        cands = [u for u in users if u["sid"].casefold() == spec.sid.casefold()]
    elif spec.login is not None:
        cands = [u for u in users if _login_match(spec.login, u["login"])]
        if len({u["sid"].casefold() for u in cands}) > 1:
            raise TargetError("target_ambiguous")
    else:
        cands = []
    return cands


def nobody_present(users: list[dict[str, Any]] | None) -> bool:
    """Is nobody at the PC: no entry that is active and not locked (an empty list, only disconnected users, or the only active user
    behind the lock screen). Nobody there can answer a consent prompt; only the Windows logon / lock screen can be shown."""
    return not any(u.get("state") == "active" and not u.get("locked") for u in (users or []))


def implicit(users: list[dict[str, Any]]) -> dict[str, Any] | None:
    """No target given on a new session: more than one active user -> target_required; exactly one active entry -> it;
    anything else -> None (the daemon's own default pick, as before)."""
    active = [u for u in users if u["state"] == "active"]
    if len({u["sid"].casefold() for u in active}) > 1:
        raise TargetError("target_required")
    return active[0] if len(active) == 1 else None


def matches(spec: Target, running: dict[str, Any] | None) -> bool:
    """Is the running session (its target: win_session/sid/login) the one `spec` asks for? The SID is authoritative: when both sides
    have a SID they are compared by SID only (a renamed account is still the same user); the login (same rule as resolve()) is used
    only when either side has no SID. A win_session given must be equal."""
    if running is None:
        return False
    rsid = running.get("sid")
    if spec.sid is not None and rsid is not None:
        if spec.sid.casefold() != str(rsid).casefold():
            return False
    else:
        if spec.sid is not None and spec.login is None:
            return False  # the running session has no SID and the spec has no login: nothing to compare
        if spec.login is not None and (running.get("login") is None or not _login_match(spec.login, str(running["login"]))):
            return False
    if spec.win_session is not None and spec.win_session != running.get("win_session"):
        return False
    return True


def place(spec: Target | None, running: list[dict[str, Any] | None], multi: bool) -> int | None:
    """Where an open/join for `spec` lands among the PC's live sessions (`running`: their targets, oldest first; an entry is None for a
    session that is not pinned or whose Windows session is unknown). Returns the index of the session to JOIN, or None for a NEW session.
    Raises TargetError(target_required | target_ambiguous | busy_other_user). Pure."""
    if not running:
        return None
    if spec is None:
        if len(running) == 1:
            return 0
        raise TargetError("target_required")
    hits = [i for i, t in enumerate(running) if matches(spec, t)]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        raise TargetError("target_ambiguous")
    if multi:
        return None
    raise TargetError("busy_other_user")


def _shown_login(entry: dict[str, Any], mark: Callable[[Any], Any] | None) -> Any:
    """The login of a user or session entry: cleaned (for people), or what `mark` makes of the login as received (for agents)."""
    return clean_login(entry.get("login")) if mark is None else mark(entry.get("raw_login", entry.get("login")))


def sessions_json(items: list[dict[str, Any]] | None, mark: Callable[[Any], Any] | None = None) -> str:
    """The PC's running sessions for refusal texts: compact JSON `[{session_id, state, login, sid, win_session, operators}]`."""
    out = [{"session_id": i.get("session_id"), "state": i.get("state"), "login": _shown_login(i, mark) if i.get("login") else None,
            "sid": i.get("sid"), "win_session": i.get("win_session"), "operators": [clean_login(n) for n in (i.get("operators") or [])]}
           for i in (items or [])]
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))


def public(users: list[dict[str, Any]] | None, mark: Callable[[Any], Any] | None = None) -> list[dict[str, Any]]:
    """The list as agents (`mark`) and people see it."""
    return [{"login": _shown_login(u, mark), "sid": u.get("sid"), "state": u.get("state"), "console": bool(u.get("console")),
             "win_session": u.get("win_session"), "locked": bool(u.get("locked"))} for u in (users or [])]


def users_json(users: list[dict[str, Any]] | None, mark: Callable[[Any], Any] | None = None) -> str:
    return json.dumps(public(users, mark), ensure_ascii=False, separators=(",", ":"))


def parse_user_arg(s: Any) -> Target:
    """The `user` argument of support_session_open: a SID, or a login (DOMAIN\\name or name). Anything else -> ValueError."""
    if not isinstance(s, str):
        raise ValueError("user must be a string")
    s = s.strip()
    sid = norm_sid(s)
    if sid is not None:
        return Target(sid=sid, label=sid)
    if not 1 <= len(s) <= MAX_LOGIN or _CTRL.search(s):
        raise ValueError("user must be DOMAIN\\name, name or a SID")
    return Target(login=s, label=s)
