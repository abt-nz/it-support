# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Which authentication a request gets, and what the gateway path answers. Fail closed:

* a request carrying ANY gateway header (X-ABT-Gateway-Signature, X-ABT-Delegated-Token, X-ABT-Identity-Token) is checked as a
  gateway request and never falls back to a bearer token, whatever the failure;
* a gateway header together with ``Authorization: Bearer`` is refused (two credentials, no way to tell which one is meant);
* in mode ``bearer`` a gateway header is refused; in mode ``gateway`` a request without one is refused (operator tokens, OAuth
  and the bot token do not work).

What a verified gateway identity may do (app.py, support_bot.py): a signed ``tools/call`` with its delegated token acts in the pool of the token's agent;
an operator identity token opens the bot's push session and signs POST /bot/reply for that agent's pool."""
from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from ..bodies import CLOSE, BadContentLength, BodyTimeout, BodyTooLarge, declared_length, read_limited
from ..rpc_response import RpcResponse
from .bearer import REALM, log_text
from .gateway_identity import (
    OPERATOR_TOKEN_HEADER, SIGNATURE_HEADER, DELEGATED_TOKEN_HEADER, USE_PUSH, IdentityError, SignedRequest, VerifiedToken,
    has_gateway_headers, header_values,
)
from .principal import Principal

_NOSTORE = {"Cache-Control": "no-store"}
_STATUS = {"pool_closed": 403, "pool_suspended": 403, "mode_disabled": 403, "mixed_credentials": 400, "token_not_allowed": 403, "store_full": 503, "store_unavailable": 503}
# The largest body a gateway request may carry before its credentials are checked. A tools/call is small (file content travels by
# path, never in the body); GET and DELETE carry none.
GATEWAY_BODY_MAX = 1 << 20
GATEWAY_BODY_MAX_BODYLESS = 4096
# Such bodies read at once, over all addresses (relay.gateway_bodies, a loginslots.LoginSlots). When full, the oldest one that has been
# read for longer than the second value is dropped for the newcomer; when none is that old, the newcomer is refused.
GATEWAY_BODIES_MAX = 64
GATEWAY_BODY_DROP_AFTER_S = 5.0
ROUTE_BEARER = "bearer"
ROUTE_GATEWAY = "gateway"


@dataclasses.dataclass(frozen=True)
class GatewayAuth:
    """A gateway request whose credentials verified. ``token`` is None for a signature-only request (initialize, tools/list, ping:
    no principal; ``tools/call`` asks for its delegated token with ``delegated``)."""

    signed: SignedRequest | None
    token: VerifiedToken | None

    @property
    def principal(self) -> Principal | None:
        return self.token.principal() if self.token is not None else None


def _body(error: str, detail: str, *, rpc: bool, rpc_id: Any = None, code: int = -32001) -> dict[str, Any]:
    if detail == error:
        detail = ""
    if rpc:
        return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": f"{error}: {detail}" if detail else error}}
    return {"error": error, **({"error_description": detail} if detail else {})}


# The challenge of every 401 here. Not Bearer: that would ask for a token the gateway path does not accept.
_CHALLENGE = {"WWW-Authenticate": f'Gateway-Identity realm="{REALM}"'}


def refusal(reason: str, *, rpc: bool = False, rpc_id: Any = None, error: str | None = None) -> JSONResponse:
    """The answer to a gateway request that did not verify. ``reason`` is an IdentityError reason (no claim value, no key)."""
    status = _STATUS.get(reason, 401)
    headers = {**_NOSTORE, **({"Retry-After": "5"} if status == 503 else {}), **(_CHALLENGE if status == 401 else {})}
    if error is None:
        error = "gateway_identity_refused"
    return RpcResponse(_body(error, reason, rpc=rpc, rpc_id=rpc_id), status_code=status, headers=headers)


def ended_principal_refusal(request: Request, token: VerifiedToken, *, rpc: bool = False, rpc_id: Any = None,
                            error: str | None = None) -> JSONResponse | None:
    """The refusal of a verified token whose principal `principals/end` ended at or after its ``iat`` (whole seconds, so a token of the mark's own
    second is refused too, with no clock-skew margin), or None. The token stays valid until ``exp``: only this check takes it back."""
    r = request.app.state.relay
    reason = r.store.principal_end_refusal(token.user, token.agent_id, token.iat)
    if reason is None:
        return None
    r.audit("gateway_refused", reason=reason, ip=r.client_ip(request), agent_id=token.agent_id)
    return refusal(reason, rpc=rpc, rpc_id=rpc_id, error=error)


def has_bearer_header(request: Request) -> bool:
    return any(v.strip().lower().startswith("bearer") for v in header_values(request.headers, "authorization"))


def route(request: Request) -> str | JSONResponse:
    """``"bearer"``, ``"gateway"`` or the refusal, from the configured modes and the headers alone (no credential is looked at)."""
    r = request.app.state.relay
    modes = r.settings.auth_mode_set
    if has_gateway_headers(request.headers):
        if "gateway" not in modes:
            r.audit("gateway_refused", reason="mode_disabled", ip=r.client_ip(request), path=log_text(request.url.path))
            return refusal("mode_disabled")
        if has_bearer_header(request):
            r.audit("gateway_refused", reason="mixed_credentials", ip=r.client_ip(request), path=log_text(request.url.path))
            return refusal("mixed_credentials")
        return ROUTE_GATEWAY
    if "bearer" not in modes:
        r.audit("auth_refused", reason="bearer_disabled", ip=r.client_ip(request))
        return JSONResponse({"error": "unauthorized"}, status_code=401, headers={**_NOSTORE, **_CHALLENGE})
    return ROUTE_BEARER


def _credentials(request: Request) -> str:
    """Which credential this gateway request carries, ``"signature"`` or ``"operator"``; ``IdentityError`` for a combination that is refused."""
    h = request.headers
    sig, deleg, oper = (header_values(h, n) for n in (SIGNATURE_HEADER, DELEGATED_TOKEN_HEADER, OPERATOR_TOKEN_HEADER))
    if oper and (sig or deleg):
        raise IdentityError("mixed_credentials")
    if deleg and not sig:
        raise IdentityError("signature_required")
    return "signature" if sig else "operator"


def _refused(request: Request, exc: IdentityError, rpc: bool) -> JSONResponse:
    r = request.app.state.relay
    r.audit("gateway_refused", reason=exc.reason, ip=r.client_ip(request), path=log_text(request.url.path))
    return refusal(exc.reason, rpc=rpc)


def preflight(request: Request, *, rpc: bool = False) -> JSONResponse | None:
    """The refusal a gateway request earns from its headers alone (combination, signature or token format, known key id), or None.
    Run BEFORE the body is read: an unauthenticated caller costs the relay no buffering and no hashing."""
    try:
        if _credentials(request) == "signature":
            request.app.state.relay.identity.precheck_signature(request.headers)
        else:
            request.app.state.relay.identity.precheck_operator(request.headers)
    except IdentityError as exc:
        return _refused(request, exc, rpc)
    return None


def _unread(status: int, error: str, *, rpc: bool, detail: str = "", headers: dict[str, str] | None = None) -> JSONResponse:
    """The answer to a request whose body was not read to the end."""
    return RpcResponse(_body(error, detail or error, rpc=rpc, code=-32600), status_code=status, headers={**_NOSTORE, **CLOSE, **(headers or {})})


async def read_body(request: Request, limit: int = GATEWAY_BODY_MAX, *, rpc: bool = False) -> bytes | JSONResponse:
    """The body of a gateway request (bodies.read_limited), or a 413 when it is over ``limit``, a 408 when it is too slow, a 503 when
    there is no place to read it in or its place went to a later request (GATEWAY_BODIES_MAX). A request that announces no body, or a
    length over ``limit``, takes no place."""
    loop = asyncio.get_running_loop()
    dropped = asyncio.timeout(None)  # a drop makes it due at once, which interrupts the read
    slot = None
    busy = {"Retry-After": "5"}
    try:
        if declared_length(request, limit) > 0 or "transfer-encoding" in request.headers:
            # ``dropped`` is entered below before any await, so a drop cannot come sooner
            slot = request.app.state.relay.gateway_bodies.admit("", lambda _why: dropped.reschedule(loop.time()))
            if slot is None:
                return _unread(503, "busy", rpc=rpc, headers=busy)
        async with dropped:
            return await read_limited(request, limit)
    except TimeoutError:
        if not dropped.expired():
            raise
        return _unread(503, "busy", rpc=rpc, headers=busy)
    except BodyTimeout:
        return _unread(408, "request_timeout", rpc=rpc)
    except BodyTooLarge:
        return _unread(413, "payload_too_large", rpc=rpc, detail=f"the body is limited to {limit} bytes" if rpc else "")
    except BadContentLength:
        return JSONResponse({"error": "invalid_request", "error_description": "bad Content-Length"}, status_code=400, headers=_NOSTORE)
    finally:
        if slot is not None:
            slot.release()


def verify(request: Request, body: bytes, *, rpc: bool = False, use: str = USE_PUSH) -> GatewayAuth | JSONResponse:
    """Verify the credentials of a gateway request (``route`` returned "gateway"), or the refusal.

    * signature (+ delegated token): the gateway forwarded this request; the delegated token is asked for later, by ``delegated``;
    * operator token alone: a bot-originated call (push, POST /bot/reply); ``use`` says which, as the two have different lifetimes;
    * an operator token next to a signature, or a delegated token without one: refused.
    """
    r = request.app.state.relay
    ident = r.identity
    try:
        if _credentials(request) == "signature":
            return GatewayAuth(ident.verify_signature(method=request.method, path=request.scope["path"], headers=request.headers, body=body), None)
        token = ident.verify_operator(request.headers, use=use)
    except IdentityError as exc:
        return _refused(request, exc, rpc)
    request.state.principal = token.principal()
    request.state.user_aliases = token.user_aliases  # only the bot reply reads it (responsible matching)
    return GatewayAuth(None, token)


def delegated(request: Request, auth: GatewayAuth, *, rpc_id: Any = None) -> VerifiedToken | JSONResponse:
    """The delegated token of a signed ``tools/call``, bound to the signed headers; ``identity_required`` when it does not verify
    (no token, empty agent id, expired, another user, a spent jti ...)."""
    r = request.app.state.relay
    assert auth.signed is not None
    try:
        token = r.identity.verify_delegated(request.headers, auth.signed)
    except IdentityError as exc:
        r.audit("gateway_refused", reason=exc.reason, ip=r.client_ip(request), path=log_text(request.url.path), stage="delegated_token")
        return refusal(exc.reason, rpc=True, rpc_id=rpc_id, error="identity_required")
    request.state.principal = token.principal()
    return token
