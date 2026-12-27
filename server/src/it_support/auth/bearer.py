# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""``Authorization: Bearer <token>`` on /mcp: a static operator token or an OAuth access token names the operator. A missing
or invalid one gets the 401 below."""
from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from ..clientip import in_networks
from .store import TOKEN_PREFIX, Operator

REALM = "it-support"
MAX_TOKEN_LEN = 256
LOG_TEXT_MAX = 200


def log_text(value: object) -> str:
    """A request-supplied string for a log line: capped, and repr()ed by the caller's ``%r`` (no raw control characters)."""
    return str(value)[:LOG_TEXT_MAX]


class AuthError(Exception):
    """reason: missing (no bearer token) | invalid (one was sent and not accepted: on /mcp the challenge says invalid_token; why it was
    refused is not told) | unavailable (the auth database failed: answer with unavailable_response(), a 503, not a 401 that would make a
    client drop its token)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def resource_metadata_url(public_url: str) -> str:
    """RFC 9728 document of the protected resource (/mcp)."""
    return f"{public_url}/.well-known/oauth-protected-resource"


def challenge(public_url: str = "", *, error: str = "") -> str:
    """The Bearer WWW-Authenticate value; the one place that builds it (the gateway path has its own challenge in gate.py).
    With a public_url it points OAuth clients at the protected-resource metadata (MCP authorization, 2025-06-18). ``error`` is the
    RFC 6750 code."""
    out = f'Bearer realm="{REALM}"'
    if error:
        out += f', error="{error}"'
    return out + f', resource_metadata="{resource_metadata_url(public_url)}"' if public_url else out


def unauthorized(public_url: str = "", *, error: str = "") -> JSONResponse:
    headers = {"WWW-Authenticate": challenge(public_url, error=error), "Cache-Control": "no-store"}
    return JSONResponse({"error": "unauthorized"}, status_code=401, headers=headers)


def unavailable_response() -> JSONResponse:
    return JSONResponse({"error": "auth_unavailable", "error_description": "the authentication store is temporarily unavailable"},
                        status_code=503, headers={"Retry-After": "5", "Cache-Control": "no-store"})


def network_refusal(request: Request) -> JSONResponse | None:
    """403 when mcp_allowed_networks is set and the client is outside it; None otherwise. Guards /mcp and the OAuth endpoints."""
    r: Any = request.app.state.relay
    allowed = r.settings.mcp_allowed_networks
    ip = r.client_ip(request)
    if not allowed or in_networks(ip, allowed):
        return None
    r.log.warning("%r refused: client %r is outside mcp_allowed_networks", log_text(request.url.path), log_text(ip))
    r.audit("mcp_network_refused", ip=ip, path=log_text(request.url.path))
    return JSONResponse({"error": "forbidden"}, status_code=403, headers={"Cache-Control": "no-store"})


def bearer_token(request: Request) -> str:
    """The token from the Authorization header. Raises AuthError("missing") when there is none."""
    raw = (request.headers.get("authorization") or "").strip()
    scheme, _, token = raw.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise AuthError("missing")
    return token.strip()


def authenticate(request: Request) -> Operator:
    """The operator behind the request's bearer token; raises AuthError (answer with unauthorized()) otherwise."""
    token = bearer_token(request)
    if not token.startswith(TOKEN_PREFIX) or len(token) > MAX_TOKEN_LEN:
        raise AuthError("invalid")
    auth: Any = request.app.state.relay.auth
    try:
        op = auth.lookup(token)
    except sqlite3.Error as exc:
        request.app.state.relay.log.error("auth store error on %r: %r", log_text(request.url.path), exc)
        raise AuthError("unavailable") from None
    if op is None:
        raise AuthError("invalid")
    return op
