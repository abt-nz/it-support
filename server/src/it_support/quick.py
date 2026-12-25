# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Quick support (PROTOCOL.md "Quick support"): a one-shot, no-install session through a per-ticket EXE.

Issue (support_quick_link) -> `GET /dist/quick?k=` (the published daemon EXE + a trailer) -> `POST /enroll {quick_ticket}` ->
tunnel -> the relay opens the session by itself (the issuer, no_prompt) and sends the viewer link to the notify webhook ->
ANY end of that session revokes the PC row and kicks the tunnel; a revocation that cannot be stored is remembered and retried.
This module holds the pieces that are not routes or tools: the release gate, the trailer, the auto-open and the end-of-life hook."""
from __future__ import annotations

import asyncio
import contextlib
import json
import re
import struct
from typing import Any, Callable

from .config import QUICK_MIN_RELEASE
from .dist import ReleaseRefused
from .journal import JournalError, quote_value
from .notify import Event
from .auth.store import Credential, Operator
from .state import is_quick, quick_id

TRAILER_MAGIC = b"ABTQK1\0\0"
TRAILER_MAX = 4096
NOTIFY_TEXT_MAX = 2000
_STAMP_RE = re.compile(r"^[0-9]{8}(?:[0-9]{4}(?:[0-9]{2})?)?$")
_UNSAFE = re.compile(r"(?:[^\w .@/-]|_)+")
_MD = re.compile(r"[\[\]()<>`*_|\x00-\x1f\x7f]+")


def release_stamp(version: str) -> str | None:
    """Build stamp of a release version `<snap>-<YYYYMMDD[HHMM[SS]]>-<rest>` as 12 digits (yyyymmddHHMM), else None."""
    parts = str(version or "").split("-")
    if len(parts) < 2 or not _STAMP_RE.match(parts[1]):
        return None
    return (parts[1] + "0000")[:12]


def release_gate(dist: Any) -> str | None:
    """None when the published release can run quick mode, else the reason. An older exe ignores the trailer and would fall
    into the service path on the client; a rollback to such a release closes the gate again by itself. A release that the
    signature check refuses (dist.py) cannot run it either."""
    if dist.release_keys:
        try:
            version = dist.release().version
        except ReleaseRefused as exc:
            return str(exc)
    else:
        m = dist.manifest()
        if not m or dist.artifact() is None:
            return "no release is published"
        version = m.get("version", "")
    return version_gate(version)


def version_gate(version: str) -> str | None:
    """The version half of release_gate."""
    stamp = release_stamp(version)
    if stamp is None or stamp < QUICK_MIN_RELEASE:
        return f"the published release {version!r} predates quick support (needs a build stamped {QUICK_MIN_RELEASE} or later)"
    return None


def build_trailer(*, enroll_url: str, ticket: str, project_num: str, operator: str) -> bytes:
    """`JSON{v:1,enroll_url,ticket,project_num,operator}` + u32 LE length + magic, appended at EOF of the EXE."""
    body = json.dumps({"v": 1, "enroll_url": enroll_url, "ticket": ticket, "project_num": project_num, "operator": operator},
                      ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body) > TRAILER_MAX:
        raise ValueError("quick trailer too large")
    return body + struct.pack("<I", len(body)) + TRAILER_MAGIC


def _text(value: Any, limit: int) -> str:
    """Text from the PC (host, user): letters, digits and a few separators only, so it cannot form markdown or a link."""
    return _UNSAFE.sub("", str(value or "")).strip()[:limit]


def notice_text(*, host: str, user: str | None, ip: str, elevated: bool, purpose: str, session_id: str, kind: str, link_markdown: str) -> str:
    """The notice text, composed here and never by the model."""
    host_t = _text(host, 60) or "?"
    parts = [f"A client started quick support: PC {host_t}"]
    if user:
        parts.append(f"user {_text(user, 60)}")
    parts.append(f"IP {_text(ip, 45)}")
    head = ", ".join(parts) + (", running as administrator" if elevated else "")
    purpose_t = _MD.sub(" ", purpose).strip()[:200]
    text = (f"{head}. Purpose: {purpose_t}. Session {session_id} ({kind}). {link_markdown} - the link must be opened soon; "
            f"afterwards only from the same browser and IP, and only while the client's program is open. Check the PC name with the client.")
    return text[:NOTIFY_TEXT_MAX]


def _journal(relay: Any, pc: dict[str, Any], event: str, detail: str, operator: str = "-", session_id: str = "-") -> None:
    try:
        relay.journal.append(pc["name"], pc["pc_id"], session_id, operator, event, detail)
    except JournalError:
        pass


def issuer_credential(q: dict[str, Any]) -> Credential | None:
    """The credential recorded with a quick ticket (None for a ticket from before it was recorded)."""
    tid, gid, sid = q.get("issuer_token_id"), q.get("issuer_grant_id"), q.get("issuer_source_token_id")
    return Credential(token_id=tid, grant_id=gid, source_token_id=sid) if (tid or gid) else None


def _notify_key(pc_id: str, event: str) -> str:
    return f"quick:{pc_id}:{event}"


def run_over(relay: Any, pc_id: str) -> bool:
    """True for a quick PC whose run is over while its revocation is not stored yet: it gets no new tunnel and no session."""
    return pc_id in relay.sessions.quick_unrevoked


def end_pc(relay: Any, pc: dict[str, Any], reason: str, issuer_name: str = "-") -> bool:
    """Synchronous half of the end of a quick run: the PC row is revoked (it leaves the list; journal and recordings stay) and
    QUICK_END is journaled. True when this call revoked it. A revocation that cannot be stored is remembered in memory
    (``run_over``); a later call keeps the reason and issuer of the first one. Never raises."""
    try:
        pc_id = pc["pc_id"]
        held = relay.sessions.quick_unrevoked.get(pc_id)
        if held is not None:
            pc, reason, issuer_name = held["pc"], held["reason"], held["issuer_name"]
        try:
            revoked = relay.store.revoke(pc_id)
        except Exception:  # noqa: BLE001
            if held is None:  # logged once, not on every retry
                relay.sessions.quick_unrevoked[pc_id] = {"pc": {"pc_id": pc_id, "name": pc["name"]}, "reason": reason,
                                                         "issuer_name": issuer_name}
                relay.log.exception("quick revocation of %s was not stored; it will be retried", pc_id)
            return False
        relay.sessions.quick_unrevoked.pop(pc_id, None)
        if not revoked:
            return False
        try:  # a notice still retrying is settled as dropped (its QUICK_NOTIFY line) BEFORE QUICK_END
            relay.notifier.drop(_notify_key(pc_id, "quick_session_started"))
        except Exception:  # noqa: BLE001
            relay.log.exception("quick notice drop of %s failed", pc_id)
        relay.audit("quick_end", pc_id=pc_id, reason=reason)
        _journal(relay, pc, "QUICK_END", f"reason={quote_value(reason)}", issuer_name)
        return True
    except Exception:  # noqa: BLE001
        relay.log.exception("quick end of %s failed", pc.get("pc_id"))
        return False


def retry_revocations(relay: Any) -> None:
    """The watchdog's pass over the remembered runs: store their revocations now. Never raises."""
    for held in list(relay.sessions.quick_unrevoked.values()):
        end_pc(relay, held["pc"], held["reason"], held["issuer_name"])


def on_session_end(relay: Any, session: Any, reason: str) -> bool:
    """SessionManager.end() hook, in its synchronous section. True when the PC of this session is a quick one. The session says
    which PC it is; the database is asked only for the issuer's name, which is optional."""
    if not session.quick:
        return False
    try:
        issuer_name = (relay.store.quick_for_pc(session.pc_id) or {}).get("issuer_name") or "-"
    except Exception:  # noqa: BLE001
        relay.log.exception("quick issuer lookup of %s failed", session.pc_id)
        issuer_name = "-"
    end_pc(relay, {"pc_id": session.pc_id, "name": session.pc_name}, reason, issuer_name)
    return True


async def kick(relay: Any, pc_id: str) -> bool:
    from .tunnel import kick_revoked  # lazy: tunnel imports this module's quick_start the same way
    try:
        return await kick_revoked(relay, pc_id)
    except Exception:  # noqa: BLE001
        relay.log.exception("quick kick of %s failed", pc_id)
        return False


async def finish(relay: Any, pc: dict[str, Any], reason: str, issuer_name: str = "-") -> None:
    """Idempotent: revoke (journal once) and drop the tunnel."""
    end_pc(relay, pc, reason, issuer_name)
    await kick(relay, pc["pc_id"])


async def _notify(relay: Any, pc: dict[str, Any], session: Any | None, event: str, issuer_id: str, issuer_name: str, text: str,
                  still_relevant: Callable[[], bool] | None = None, **fields: Any) -> str:
    """One webhook notice to the issuer's side; a failed or disabled one is logged and journaled, the run goes on. The journal line
    `QUICK_NOTIFY result=... attempts=n` is written once, after the last attempt: at once for ok / failed / disabled, and by the
    notifier (`on_done`, so not again here) for a notice that is ``retrying`` (this call then returns ``retrying``): by its retry
    task after the last attempt, or by `end_pc` as ``dropped`` before QUICK_END when the session ends first. The notice is
    registered under its key before the first attempt, so a session that ends DURING that attempt settles it as ``dropped`` at once
    (this call then returns ``dropped``, with no retry); `attempts` counts the attempts that had returned by then."""
    sid = session.id if session is not None else "-"

    def record(result: str, attempts: int) -> None:
        try:
            if result == "failed":
                relay.log.warning("quick notice %s for %s failed after %d attempts", event, pc["pc_id"], attempts)
            if session is not None and session.state != "ended":
                with contextlib.suppress(JournalError):  # the session's waiting lines go first; a failed one ends it
                    session.write_waiting_events()
            _journal(relay, pc, "QUICK_NOTIFY", f"result={result} attempts={attempts}", issuer_name, sid)
            relay.audit("quick_notify", pc_id=pc["pc_id"], notice=event, result=result, attempts=attempts)
        except Exception:  # noqa: BLE001 — runs from the notifier's task
            relay.log.exception("quick notice record of %s failed", pc.get("pc_id"))

    if session is not None and session.state == "ended":
        result = "session_ended"  # the link is dead; do not send it
    else:
        fields = {"pc": pc["name"], "pc_id": pc["pc_id"], **({"session_id": session.id} if session is not None else {}), **fields}
        result = await relay.notifier.notify(Event(event, issuer_id, issuer_name, text[:NOTIFY_TEXT_MAX], fields),
                                             still_relevant=still_relevant, on_done=record,
                                             key=_notify_key(pc["pc_id"], event))
    if result not in ("retrying", "dropped"):  # those two are recorded by `record` itself (on_done), exactly once
        record(result, 1 if result in ("ok", "failed") else 0)
    return result


async def _open_failed(relay: Any, pc: dict[str, Any], q: dict[str, Any], code: str) -> None:
    """Tell the issuer of a quick link that its run could not start."""
    host = _text(pc.get("hostname"), 60) or "?"
    await _notify(relay, pc, None, "quick_open_failed", q["issuer_id"], q["issuer_name"],
                  f"Quick support did not start: PC {host}, code {code}. Ask the client to run the program again from a new link.",
                  host=host, code=code, quick_id=quick_id(q["ticket_hash"]))


def _issuer(relay: Any, pc: dict[str, Any], q: dict[str, Any]) -> Operator | str:
    """The operator the run of a quick PC belongs to while the issuer of its link still has access, else the reason the run ends with (the
    issuer is told nothing then). Synchronous."""
    issuer_id, issuer_name = q["issuer_id"], q["issuer_name"]
    agent_id = relay.store.quick_issuer_agent(q)
    if agent_id:  # a gateway principal issued the link: no operators row, no credential; its access is the pool being active and no `principals/end` since the link
        st = relay.store
        if st.agent_id_of_active_pool(pc["pc_id"]) != agent_id or st.principal_ended_since(issuer_id, agent_id, float(q["created_at"])):
            return "issuer_revoked"  # the pool was suspended or closed, or the issuer's access ended, after the PC enrolled
        return Operator(issuer_id, issuer_name, None, agent_id)
    op = relay.auth.operator(issuer_id)  # the issuer may have been disabled since the link was issued
    if op is None:
        return "issuer_disabled"
    cred = issuer_credential(q)
    try:
        live = relay.auth.credential_live(issuer_id, cred)
    except Exception:  # noqa: BLE001 — fail closed
        relay.log.exception("quick credential check of %s failed", pc["pc_id"])
        live = False
    if not live:  # the token / grant that issued the link was revoked: the link dies with it
        return "issuer_revoked"
    return Operator(op.user_id, op.name, cred)  # the participant carries it, so the watchdog drops it when the credential is revoked


def refused(relay: Any, pc: dict[str, Any], code: str) -> None:
    """A quick PC whose tunnel the relay refuses with ``code``: the run ends for good (its program's next try gets `revoked`) and the issuer
    is told, once — unless it has no access any more. Synchronous: called by serve_tunnel before its reject."""
    q = relay.store.quick_for_pc(pc["pc_id"])
    if q is None:
        end_pc(relay, pc, f"open_failed_{code}")
        return
    op = _issuer(relay, pc, q)
    if isinstance(op, str):
        end_pc(relay, pc, op, q["issuer_name"] or "-")
    elif end_pc(relay, pc, f"open_failed_{code}", q["issuer_name"] or "-") or run_over(relay, pc["pc_id"]):  # ended, stored or not
        relay.sessions.spawn(_open_failed(relay, pc, q, code))


async def quick_start(relay: Any, tunnel: Any, pc: dict[str, Any]) -> None:
    """Auto-open of a quick PC after its tunnel is up. Spawned (not awaited) by serve_tunnel: the open waits for a `res` that only
    the tunnel's receive loop resolves. Every failure path revokes the PC and drops the tunnel (nothing persists)."""
    q = relay.store.quick_for_pc(pc["pc_id"])
    if q is None:
        await finish(relay, pc, "no_ticket")
        return
    issuer_id, issuer_name = q["issuer_id"], q["issuer_name"]
    qid = quick_id(q["ticket_hash"])  # the id support_quick_link returned: the receiver matches the notice to the link it issued
    try:
        _journal(relay, pc, "QUICK_LAUNCH", f"elevated={bool(getattr(tunnel, 'elevated', False))} user={quote_value(_text(tunnel.user_name, 60) or '-')} host={quote_value(_text(tunnel.hostname or pc['hostname'], 60) or '?')}", issuer_name)
        if relay.sessions.for_pc(pc["pc_id"]) is not None:
            # Another operator opened first (joins are forced to `ask`, so consent holds); the issuer must still hear of it.
            _journal(relay, pc, "QUICK_PREEMPTED", "another operator opened the session first", issuer_name)
            host = _text(pc.get("hostname"), 60) or "?"
            await _notify(relay, pc, None, "quick_preempted", issuer_id, issuer_name,
                          f"A client started quick support (PC {host}), but another operator already has a session on this PC. "
                          "Join it with support_session_open (it joins the running session).", host=host, quick_id=qid)
            return
        op = _issuer(relay, pc, q)
        if isinstance(op, str):
            await finish(relay, pc, op, issuer_name)
            return
        if run_over(relay, pc["pc_id"]):
            await kick(relay, pc["pc_id"])
            return
        from .sessions import SessionError  # lazy: sessions imports this module
        try:
            s, p, _joined = await relay.sessions.open_participant(op, pc, q["purpose"], "no_prompt", q["kind"])
        except SessionError as exc:
            await finish(relay, pc, f"open_failed_{exc.code}", issuer_name)
            await _open_failed(relay, pc, q, exc.code)
            return
        links = relay.sessions.viewer_links(s, p, ttl=relay.settings.idle_s)
        if links is None:
            await finish(relay, pc, "not_configured", issuer_name)
            return
        text = notice_text(host=tunnel.hostname or pc["hostname"], user=tunnel.user_name, ip=tunnel.ip,
                           elevated=bool(getattr(tunnel, "elevated", False)), purpose=q["purpose"], session_id=s.id, kind=p.kind,
                           link_markdown=links["link_markdown"])
        await _notify(relay, pc, s, "quick_session_started", issuer_id, issuer_name, text,
                      still_relevant=lambda: s.state != "ended", quick_id=qid, host=_text(tunnel.hostname or pc["hostname"], 60) or "?",
                      user=_text(tunnel.user_name, 60), ip=tunnel.ip, elevated=bool(getattr(tunnel, "elevated", False)), purpose=q["purpose"],
                      kind=p.kind, viewer_url=links["viewer_url"], link_markdown=links["link_markdown"])
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 — a crash here must not leave a connectable PC behind
        relay.log.exception("quick start of %s failed", pc["pc_id"])
        await finish(relay, pc, "internal_error", issuer_name)


def sweep(relay: Any, now_wall: float) -> list[dict[str, Any]]:
    """Revoke quick PCs that are neither connected nor in a session long after enroll (an EXE that died before its tunnel came up).
    Returns the PCs revoked; the caller kicks nothing (they have no tunnel)."""
    out = []
    for pc in relay.store.quick_active_pcs():
        if run_over(relay, pc["pc_id"]) or relay.registry.get(pc["pc_id"]) is not None or relay.sessions.for_pc(pc["pc_id"]) is not None:
            continue
        if now_wall - float(pc["created_at"]) <= relay.settings.quick_orphan_s:
            continue
        q = relay.store.quick_for_pc(pc["pc_id"])
        if end_pc(relay, pc, "orphan", (q or {}).get("issuer_name") or "-"):
            out.append(pc)
    return out


def recover(relay: Any) -> None:
    """Relay start: every still-active quick PC belongs to a dead process (its run cannot survive a restart): revoke it."""
    for pc in relay.store.quick_active_pcs():
        q = relay.store.quick_for_pc(pc["pc_id"])
        end_pc(relay, pc, "relay_restart", (q or {}).get("issuer_name") or "-")
