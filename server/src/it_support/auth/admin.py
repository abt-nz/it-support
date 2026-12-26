# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Admin HTTP API: an automation (an identity-provider sync, a hosting panel) creates operators under its own ids and issues or
revokes their bearer tokens without shell access. Off unless ``admin_token_sha256`` is set.

    GET    /admin/operators                    -> {"operators": [{id, name, disabled, tokens: [{id, label, created_at, last_used_at, revoked}]}]}
    PUT    /admin/operators/{id}   {name}      -> {id, name, disabled: false, created}   (create, rename, re-enable)
    POST   /admin/operators/{id}/tokens  {label, replace_label?} -> {token_id, token}    (the token is shown once)
    DELETE /admin/operators/{id}               -> {disabled: true}                        (tokens and OAuth grants end)
    DELETE /admin/tokens/{token_id}            -> {revoked: bool}

Pools (https://abt.nz/it-support/en/docs/pools/; same gate, every change audited; errors are {"error": code}):

    GET    /admin/pools                         -> [{agent_id, state, state_reason, state_since, pcs, online}]
    PUT    /admin/pools/{agent_id}              -> {agent_id, state, created}     (ensure the pool; 409 pool_closed for a tombstone, 409 pool_suspended while suspended: only `resume` lifts a suspension)
    POST   /admin/pools/{agent_id}/suspend {reason}  -> {agent_id, state, changed, sessions, ...}
    POST   /admin/pools/{agent_id}/resume       -> {agent_id, state, changed}
    POST   /admin/pools/{agent_id}/close {reason}    -> {agent_id, state, pcs_orphaned, sessions, ...}   (final)
    GET    /admin/orphans                       -> [{pc_id, name, hostname, last_seen, online, former_agent_id, state}]
    POST   /admin/pcs/{pc_id}/assign {agent_id} -> {pc_id, agent_id, revoked}     (409 not_orphan | pool_not_active | machine_exists)
    POST   /admin/migrate-legacy {agent_id, dry_run}  -> the plan (dry_run) or the stored result; one time
    POST   /admin/principals/end {user_id, agent_id|null} -> counts

Gate, in this order: the API is off (404); the client is outside ``admin_allowed_networks`` (403; empty = nobody); the bearer is
verified. A valid admin token is served at once and never touches the failure limiter. Only a missing or wrong bearer counts:
once a client address has used up its budget it gets 429 (``Retry-After``) instead of 401. The limiter sits after the
verification on purpose: a client address anyone can spoof must not be able to lock the real caller out. The admin token is not
an operator token and does not work on /mcp. Every answer is ``Cache-Control: no-store``; audit lines never carry a token or a hash."""
from __future__ import annotations

import hmac
import re
import sqlite3
import uuid
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from ..bodies import CLOSE, BadContentLength, BodyTimeout, BodyTooLarge, json_object, read_limited
from ..clientip import in_networks, rate_key
from .bearer import MAX_TOKEN_LEN, AuthError, bearer_token, challenge, log_text, unavailable_response
from ..state import PoolError
from .store import LABEL_MAX, NAME_MAX, hash_token

ADMIN_FAIL_LIMIT = 10  # wrong or missing admin bearers per client address ...
ADMIN_FAIL_WINDOW_S = 600  # ... per this many seconds
RETRY_AFTER_S = 60
MAX_BODY = 4096
AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")  # the same shape the gateway's token carries
REASON_MAX = 200
PC_ID_RE = re.compile(r"^pc_[a-z2-7]{26}$")

router = APIRouter()
_NOSTORE = {"Cache-Control": "no-store"}


def _relay(request: Request) -> Any:
    return request.app.state.relay


def _json(body: Any, status: int = 200, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers={**_NOSTORE, **(headers or {})})


def _err(code: str, status: int, detail: str = "", headers: dict[str, str] | None = None) -> JSONResponse:
    return _json({"error": code, **({"error_description": detail} if detail else {})}, status, headers)


def _gate(request: Request) -> JSONResponse | None:
    """None when the caller may use the API, else the refusal to return (see the module docstring for the order)."""
    r = _relay(request)
    st = r.settings
    expected = (st.admin_token_sha256 or "").strip().lower()
    if not expected:
        return _json({"error": "not_found"}, 404)
    ip = r.client_ip(request)
    if not st.admin_allowed_networks or not in_networks(ip, st.admin_allowed_networks):
        if r.admin_network_log_limiter.allow(rate_key(ip)):  # the log line and the audit entry: once a minute per client; the 403 is always sent
            r.log.warning("admin API %r refused: client %r is outside admin_allowed_networks", log_text(request.url.path), log_text(ip))
            r.audit("admin_network_refused", ip=ip, path=request.url.path)
        return _err("forbidden", 403)
    reason = "missing"
    try:
        token = bearer_token(request)
        reason = "invalid"
        # Both sides are fixed-length digests, so the comparison does not depend on how much of the token matched.
        if len(token) <= MAX_TOKEN_LEN and hmac.compare_digest(hash_token(token), expected):
            return None
    except AuthError:
        pass
    key, limiter = rate_key(ip), r.admin_fail_limiter
    if limiter.blocked(key):
        r.audit("admin_auth_refused", ip=ip, path=request.url.path, reason="rate_limited")
        return _json({"error": "too_many_requests", "error_description": "too many failed attempts"}, 429,
                     {"Retry-After": str(RETRY_AFTER_S)})
    limiter.hit(key)
    r.audit("admin_auth_refused", ip=ip, path=request.url.path, reason=reason)
    return _json({"error": "unauthorized"}, 401, {"WWW-Authenticate": challenge()})


async def _body(request: Request) -> dict[str, Any] | JSONResponse:
    """The JSON object in the request body (empty = {}), or the 400 to return."""
    try:
        raw = await read_limited(request, MAX_BODY)
    except BodyTooLarge:
        return _err("payload_too_large", 413, headers=CLOSE)
    except BodyTimeout:
        return _err("request_timeout", 408, headers=CLOSE)
    except BadContentLength:
        return _err("invalid_request", 400, "bad Content-Length")
    if not raw.strip():
        return {}
    data = json_object(raw)
    if data is None:
        return _err("invalid_request", 400, "expected a JSON object")
    return data


def _operator_id(raw: str) -> str | None:
    try:
        return str(uuid.UUID(raw))
    except ValueError:
        return None


def _text_field(data: dict[str, Any], key: str, limit: int, *, required: bool) -> str | JSONResponse:
    """A string field, whitespace-normalised as the store keeps it. Longer than ``limit`` is a 400, never a silent cut."""
    value = data.get(key, "")
    if not isinstance(value, str):
        return _err("invalid_request", 400, f"{key} must be a string")
    text = " ".join(value.split())
    if required and not text:
        return _err("invalid_request", 400, f"{key} must not be empty")
    if len(text) > limit:
        return _err("invalid_request", 400, f"{key} is longer than {limit} characters")
    return text


def _store_failure(request: Request, exc: sqlite3.Error) -> Response:
    _relay(request).log.error("auth store error on %r: %r", log_text(request.url.path), exc)
    return unavailable_response()


def _epoch(value: float | None) -> float | None:
    return None if value is None else round(float(value), 3)


@router.get("/admin/operators")
async def list_operators(request: Request) -> Response:
    if (refusal := _gate(request)) is not None:
        return refusal
    try:
        ops = _relay(request).auth.list_operators()
    except sqlite3.Error as exc:
        return _store_failure(request, exc)
    return _json({"operators": [{
        "id": o["id"], "name": o["name"], "disabled": o["disabled"],
        "tokens": [{"id": t["id"], "label": t["label"], "created_at": _epoch(t["created_at"]), "last_used_at": _epoch(t["last_used_at"]),
                    "revoked": t["revoked_at"] is not None} for t in o["tokens"]]} for o in ops]})


@router.put("/admin/operators/{operator_id}")
async def put_operator(request: Request, operator_id: str) -> Response:
    if (refusal := _gate(request)) is not None:
        return refusal
    oid = _operator_id(operator_id)
    if oid is None:
        return _err("invalid_request", 400, "the operator id must be a UUID")
    data = await _body(request)
    if isinstance(data, JSONResponse):
        return data
    name = _text_field(data, "name", NAME_MAX, required=True)
    if isinstance(name, JSONResponse):
        return name
    r = _relay(request)
    try:
        op, created = r.auth.ensure_operator(oid, name)
    except sqlite3.Error as exc:
        return _store_failure(request, exc)
    r.audit("admin_operator_put", ip=r.client_ip(request), operator=op.user_id, name=op.name, created=created)
    return _json({"id": op.user_id, "name": op.name, "disabled": False, "created": created})


@router.post("/admin/operators/{operator_id}/tokens")
async def issue_token(request: Request, operator_id: str) -> Response:
    if (refusal := _gate(request)) is not None:
        return refusal
    if "bearer" not in _relay(request).settings.auth_mode_set:
        return _err("not_found", 404)  # no operator tokens in gateway-only mode
    oid = _operator_id(operator_id)
    if oid is None:
        return _err("invalid_request", 400, "the operator id must be a UUID")
    data = await _body(request)
    if isinstance(data, JSONResponse):
        return data
    replace = data.get("replace_label", False)
    if not isinstance(replace, bool):
        return _err("invalid_request", 400, "replace_label must be true or false")
    label = _text_field(data, "label", LABEL_MAX, required=replace)
    if isinstance(label, JSONResponse):
        return label
    r = _relay(request)
    try:
        state = r.auth.operator_state(oid)
        if state is None:
            return _err("operator_not_found", 404)
        if state == "disabled":
            return _err("operator_disabled", 409, "enable the operator with PUT first")
        try:
            tid, token = r.auth.issue_token(oid, label, replace_label=replace)
        except ValueError:  # disabled between the check and the insert
            return _err("operator_disabled", 409, "enable the operator with PUT first")
    except sqlite3.Error as exc:
        return _store_failure(request, exc)
    r.audit("admin_token_issued", ip=r.client_ip(request), operator=oid, token_id=tid, label=label, replace_label=replace)
    return _json({"token_id": tid, "token": token})


@router.delete("/admin/operators/{operator_id}")
async def disable_operator(request: Request, operator_id: str) -> Response:
    if (refusal := _gate(request)) is not None:
        return refusal
    oid = _operator_id(operator_id)
    if oid is None:
        return _err("invalid_request", 400, "the operator id must be a UUID")
    r = _relay(request)
    try:
        if r.auth.operator_state(oid) is None:
            return _err("operator_not_found", 404)
        revoked = r.auth.disable_and_revoke(oid)  # one transaction: a disabled operator keeps no live token; an enable later starts clean
    except sqlite3.Error as exc:
        return _store_failure(request, exc)
    r.audit("admin_operator_disabled", ip=r.client_ip(request), operator=oid, tokens_revoked=revoked)
    return _json({"disabled": True})


@router.delete("/admin/tokens/{token_id}")
async def revoke_token(request: Request, token_id: str) -> Response:
    if (refusal := _gate(request)) is not None:
        return refusal
    r = _relay(request)
    try:
        revoked = r.auth.revoke_token(token_id[:128])
    except sqlite3.Error as exc:
        return _store_failure(request, exc)
    r.audit("admin_token_revoked", ip=r.client_ip(request), token_id=log_text(token_id), revoked=revoked)
    return _json({"revoked": revoked})


# -- pools ------------------------------------------------------------------------------------------------------------------------

_POOL_STATUS = {"unknown_pool": 404, "unknown_pc": 404, "pool_closed": 409, "pool_suspended": 409, "pool_not_active": 409, "not_orphan": 409,
                "machine_exists": 409, "pools_hold_pcs": 409}


def _pool_error(exc: PoolError) -> JSONResponse:
    return _err(exc.code, _POOL_STATUS.get(exc.code, 409), exc.message if exc.message != exc.code else "")


def _agent(raw: Any) -> str | None:
    return raw if isinstance(raw, str) and AGENT_ID_RE.fullmatch(raw) else None


def _reason(data: dict[str, Any]) -> str | JSONResponse:
    return _text_field(data, "reason", REASON_MAX, required=False)


@router.get("/admin/pools")
async def list_pools(request: Request) -> Response:
    if (refusal := _gate(request)) is not None:
        return refusal
    r = _relay(request)
    out = []
    for p in r.store.pools():
        pcs = r.store.pool_pcs(p["pool_id"])
        out.append({"agent_id": p["agent_id"], "state": p["state"], "state_reason": p["state_reason"], "state_since": _epoch(p["state_since"]),
                    "pcs": len(pcs), "online": sum(1 for c in pcs if r.registry.get(c["pc_id"]) is not None)})
    return _json(out)


@router.put("/admin/pools/{agent_id}")
async def put_pool(request: Request, agent_id: str) -> Response:
    if (refusal := _gate(request)) is not None:
        return refusal
    if _agent(agent_id) is None:
        return _err("invalid_request", 400, "invalid agent id")
    r = _relay(request)
    pool, created = r.store.pool_ensure(agent_id)
    if pool["state"] == "closed":
        return _pool_error(PoolError("pool_closed", "this agent's support pool was closed"))
    if pool["state"] != "active":  # a suspension is an admin's deliberate act: a PUT neither lifts it silently nor pretends the pool is usable
        return _pool_error(PoolError("pool_suspended", "this agent's support pool is suspended; resume it"))
    if created:
        r.audit("admin_pool_put", ip=r.client_ip(request), agent_id=agent_id, created=True)
        r.audit("pool_created", agent_id=agent_id, pool=pool["pool_id"], via="admin")
    return _json({"agent_id": agent_id, "state": pool["state"], "created": created})


async def _pool_action(request: Request, agent_id: str, action: str) -> Response:
    if (refusal := _gate(request)) is not None:
        return refusal
    if _agent(agent_id) is None:
        return _err("invalid_request", 400, "invalid agent id")
    data = await _body(request)
    if isinstance(data, JSONResponse):
        return data
    reason = _reason(data)
    if isinstance(reason, JSONResponse):
        return reason
    r = _relay(request)
    r.audit("admin_pool_" + action, ip=r.client_ip(request), agent_id=agent_id, reason=reason)
    try:
        if action == "suspend":
            return _json(await r.pools.suspend(agent_id, reason))
        if action == "resume":
            return _json(await r.pools.resume(agent_id))
        return _json(await r.pools.close(agent_id, reason))
    except PoolError as exc:
        return _pool_error(exc)
    except sqlite3.Error as exc:
        return _store_failure(request, exc)


@router.post("/admin/pools/{agent_id}/suspend")
async def suspend_pool(request: Request, agent_id: str) -> Response:
    return await _pool_action(request, agent_id, "suspend")


@router.post("/admin/pools/{agent_id}/resume")
async def resume_pool(request: Request, agent_id: str) -> Response:
    return await _pool_action(request, agent_id, "resume")


@router.post("/admin/pools/{agent_id}/close")
async def close_pool(request: Request, agent_id: str) -> Response:
    return await _pool_action(request, agent_id, "close")


@router.get("/admin/orphans")
async def list_orphans(request: Request) -> Response:
    if (refusal := _gate(request)) is not None:
        return refusal
    r = _relay(request)
    return _json([{"pc_id": c["pc_id"], "name": c["name"], "hostname": c["hostname"], "last_seen": _epoch(c["last_seen"]),
                   "online": r.registry.get(c["pc_id"]) is not None, "former_agent_id": c["former_agent_id"], "state": c["state"]}
                  for c in r.store.orphans()])


@router.post("/admin/pcs/{pc_id}/assign")
async def assign_pc(request: Request, pc_id: str) -> Response:
    if (refusal := _gate(request)) is not None:
        return refusal
    data = await _body(request)
    if isinstance(data, JSONResponse):
        return data
    agent_id = _agent(data.get("agent_id"))
    if agent_id is None or not PC_ID_RE.fullmatch(pc_id):
        return _err("invalid_request", 400, "agent_id and a PC id are required")
    r = _relay(request)
    try:
        out = r.pools.assign(pc_id, agent_id)
    except PoolError as exc:
        return _pool_error(exc)
    except sqlite3.Error as exc:
        return _store_failure(request, exc)
    r.audit("admin_pc_assign", ip=r.client_ip(request), pc_id=pc_id, agent_id=agent_id)
    return _json(out)


@router.post("/admin/migrate-legacy")
async def migrate_legacy(request: Request) -> Response:
    if (refusal := _gate(request)) is not None:
        return refusal
    data = await _body(request)
    if isinstance(data, JSONResponse):
        return data
    agent_id = _agent(data.get("agent_id"))
    dry_run = data.get("dry_run", True)  # a call that does not say is a plan, never the one-time move
    if agent_id is None or not isinstance(dry_run, bool):
        return _err("invalid_request", 400, "agent_id (string) and dry_run (boolean) are required")
    r = _relay(request)
    try:
        result, repeat = r.pools.migrate_legacy(agent_id, dry_run)
    except PoolError as exc:
        return _pool_error(exc)
    except sqlite3.Error as exc:
        return _store_failure(request, exc)
    r.audit("admin_migrate_legacy", ip=r.client_ip(request), agent_id=agent_id, dry_run=dry_run, repeat=repeat)
    return _json({**result, **({"repeat": True} if repeat else {})})


@router.post("/admin/principals/end")
async def end_principal(request: Request) -> Response:
    if (refusal := _gate(request)) is not None:
        return refusal
    data = await _body(request)
    if isinstance(data, JSONResponse):
        return data
    user = data.get("user_id")
    if not isinstance(user, str) or not 0 < len(user) <= 128 or "agent_id" not in data:
        return _err("invalid_request", 400, "user_id (string) and agent_id (string or null) are required")
    agent_id = data["agent_id"]
    if agent_id is not None and _agent(agent_id) is None:
        return _err("invalid_request", 400, "agent_id must be an agent id or null")
    try:
        user = str(uuid.UUID(user))  # the gateway's tokens carry a lower-case uuid
    except ValueError:
        pass
    r = _relay(request)
    r.audit("admin_principal_end", ip=r.client_ip(request), user=user, agent_id=agent_id)
    return _json(await r.pools.end_principal(user, agent_id))
