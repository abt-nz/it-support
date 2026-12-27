# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""`POST /dist/update-report`: an agent on trial after a self-update says that it rolled itself back.

The request is unsigned, so it is an unproven claim. It is kept only when it matches exactly one PC: active, installed (not quick),
of this host name, last seen from the same client address within WINDOW_S, offline now and not on the published version. Every
well-formed request gets the same empty 204, matched or not. No text of the sender is stored or logged."""
from __future__ import annotations

import json
import time
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import bodies
from .clientip import parse_ip_ok, rate_key
from .journal import JournalError

BODY_MAX = 1024
WINDOW_S = 900  # how recently the PC must have been seen
HOSTNAME_MAX = 255
REASONS = {
    "state_dir_untrusted": "the agent's state directory on this PC is not trusted",
    "state_dir_unchecked": "the agent's state directory on this PC could not be checked",
}


def _refused(status: int, error: str, headers: dict[str, str] | None = None) -> Response:
    return JSONResponse({"error": error}, status_code=status, headers=headers)


def _fields(body: dict[str, Any] | None) -> tuple[str, str, str] | None:
    """(hostname, version, reason) when all three are strings that can be stored and the reason is a known one."""
    values = tuple((body or {}).get(k) for k in ("hostname", "version", "reason"))
    if not all(isinstance(v, str) for v in values):
        return None
    hostname, version, reason = values
    try:
        f"{hostname}{version}".encode()
    except UnicodeEncodeError:
        return None
    if not 1 <= len(hostname) <= HOSTNAME_MAX or reason not in REASONS:
        return None
    return hostname, version, reason


def _match(relay: Any, hostname: str, version: str, ip: str) -> dict[str, Any] | None:
    """The one PC row this claim can be about; None when there is none or more than one."""
    manifest = relay.dist.manifest()
    if not manifest or version != manifest.get("version") or not parse_ip_ok(ip):
        return None
    key = rate_key(ip)
    rows = [p for p in relay.store.pcs_for_update_report(hostname, time.time() - WINDOW_S)
            if rate_key(p["ip"] or "") == key and relay.registry.get(p["pc_id"]) is None and p["daemon_version"] != version]
    return rows[0] if len(rows) == 1 else None


def _journal(relay: Any, row: dict[str, Any], event: str, detail: str) -> None:
    try:
        relay.journal.append(row["name"], row["pc_id"], "-", "-", event, detail)
    except JournalError as exc:
        relay.log.error("journal %s failed for %s: %s", event, row["pc_id"], exc)


async def handle(relay: Any, request: Request) -> Response:
    ip = relay.client_ip(request)
    key = rate_key(ip)
    if not relay.update_report_limiter.allow(key):
        return _refused(429, "rate_limited", {"Retry-After": "600"})
    try:
        raw = await bodies.read_limited(request, BODY_MAX)
    except bodies.BodyTooLarge:
        return _refused(413, "too_large", bodies.CLOSE)
    except bodies.BodyTimeout:
        return _refused(408, "request_timeout", bodies.CLOSE)
    except bodies.BadContentLength:
        return _refused(400, "bad_request")
    fields = _fields(bodies.json_object(raw))
    if fields is None:
        return _refused(400, "bad_request")
    hostname, version, reason = fields
    row = _match(relay, hostname, version, ip)
    if row is None:
        if relay.update_report_log_limiter.allow(key):
            relay.log.info("update report without a matching PC ip=%s", ip)
    elif relay.store.set_update_report(row["pc_id"], version, reason):
        # `version` equals the published one here, and `reason` is one of REASONS
        _journal(relay, row, "UPDATE_ROLLED_BACK",
                 f"reported, not proven: version={version} reason={reason}; the PC runs {row['daemon_version']}, "
                 "is as vulnerable as before and counts as possibly compromised until examined")
    return Response(status_code=204)


def public(row: dict[str, Any]) -> dict[str, Any] | None:
    """The `update_report` field of a PC row for `support_list_pcs`; None when the row has no report."""
    mark = json.loads(row.get("update_report") or "{}")
    if "reason" not in mark:  # no report, or a cleared one
        return None
    return {
        "reported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(mark["at"])),
        "version": mark["version"], "reason": mark["reason"], "proven": False,
        "text": f"Reported by the PC's agent, not proven: the update to {mark['version']} was rolled back because "
                f"{REASONS[mark['reason']]}. The PC is as vulnerable as before and counts as possibly compromised until somebody "
                "has examined it.",
    }


def on_login(relay: Any, row: dict[str, Any], version: str) -> None:
    """An installed PC logged in: its report is dropped when it runs another version than at the report, and journaled as cleared when
    a rollback line was written for it (`Store.clear_update_report`). An empty version (none sent, or one the relay does not keep) says
    nothing about what runs: the report stays."""
    if version and relay.store.clear_update_report(row["pc_id"], version):
        _journal(relay, row, "UPDATE_REPORT_CLEARED", f"the PC runs {version} now; the earlier report is not an examination")
