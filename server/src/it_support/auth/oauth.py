# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Built-in OAuth 2.1 authorization server for MCP connectors (MCP authorization spec 2025-06-18).

Metadata (RFC 9728 protected resource, RFC 8414 authorization server), dynamic registration of public clients (RFC 7591),
authorization code + PKCE S256 with a login page (the operator pastes an operator token) and a consent page, token
endpoint (code and rotating refresh tokens), revocation (RFC 7009). The resource is ``public_url + "/mcp"``.
Every redirect back to the client names the issuer, ``public_url``, in ``iss`` (RFC 9207), and the metadata says so.

``public_url`` may carry a path prefix (``https://host/support``) when the reverse proxy strips it before the relay: the
browser-visible paths (login cookie, forms) then include the prefix, and the RFC 8414 / RFC 9728 documents are also served at
their path-suffixed well-known URLs (``/.well-known/oauth-authorization-server/support``, ``.../oauth-protected-resource/support/mcp``),
which the proxy must route to the relay unchanged.

Every route is guarded: no public_url -> 404 (no issuer to name); outside mcp_allowed_networks -> 403; every answer is
``Cache-Control: no-store``. Needs FastAPI and the stdlib only (forms are parsed by hand)."""
from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import html
import ipaddress
import json
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from ..bodies import CLOSE, BadContentLength, BodyTimeout, BodyTooLarge, read_limited
from ..clientip import rate_key
from ..surrogates import has_surrogate
from .bearer import network_refusal
from .store import Operator, OAuthClient

router = APIRouter()

MAX_BODY = 16 * 1024
MAX_REDIRECT_URIS = 10
MAX_URI_LEN = 2048
MAX_STATE_LEN = 2048
CSRF_COOKIE = "its_oauth"
CSRF_TTL_S = 600
TICKET_TTL_S = 300
_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")  # base64url of a sha256
_VERIFIER_RE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_SECONDS_RE = re.compile(r"[0-9]{1,12}")  # a time in a cookie or a ticket: ASCII digits, bounded
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}
_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*$")  # ASCII LDH labels
_NOSTORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
_PAGE_HEADERS = {
    **_NOSTORE,
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    # no form-action: Chrome applies it to the redirect that follows the consent POST and would block the return to the client
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'",
}


def resource_url(public_url: str) -> str:
    return f"{public_url}/mcp"


def public_path(public_url: str) -> str:
    """The path prefix of public_url without slashes at the ends ("" for a bare origin)."""
    return urlsplit(public_url).path.strip("/")


def _host_ok(netloc: str, host: str) -> bool:
    """The host is ASCII only: letters, digits, '-' and '.', or a bracketed IPv6 address. An internationalised name must come
    as punycode (``xn--``): the page shows the host the browser goes to, and a look-alike must not pass for it."""
    if not netloc.isascii():  # checked on the raw text: str.lower() maps some non-ASCII letters (U+212A) onto ASCII ones
        return False
    if netloc.startswith("["):
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            return False
        return True
    return bool(_HOST_RE.fullmatch(host))


def redirect_uri_ok(uri: Any) -> bool:
    """https, or http on a loopback host (any port); no fragment, userinfo, whitespace, control characters or backslash.
    The whole URI is ASCII (RFC 3986: anything else is percent-encoded), so a look-alike character such as U+2044 cannot pass
    for a slash anywhere; the host is letters, digits, '-' and '.' (IDN only as ``xn--``) or a bracketed IPv6 address."""
    if not isinstance(uri, str) or not uri or len(uri) > MAX_URI_LEN or "#" in uri or "\\" in uri or not uri.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in uri):
        return False
    try:
        sp = urlsplit(uri)
        host, _ = sp.hostname, sp.port
    except ValueError:
        return False
    if not host or "@" in sp.netloc or not _host_ok(sp.netloc, host):
        return False
    return sp.scheme == "https" or (sp.scheme == "http" and host in _LOOPBACK)


def pkce_ok(verifier: str, challenge: str) -> bool:
    if not _VERIFIER_RE.match(verifier):
        return False
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return hmac.compare_digest(digest, challenge)


# -- plumbing
def _relay(request: Request) -> Any:
    return request.app.state.relay


def guarded(fn: Callable[[Request], Awaitable[Response]]) -> Callable[[Request], Awaitable[Response]]:
    """The checks every OAuth route shares: issuer known, network allowed, never cached."""

    @functools.wraps(fn)
    async def wrapper(request: Request) -> Response:
        r = _relay(request)
        resp: Response | None = None
        if "bearer" not in r.settings.auth_mode_set:  # OAuth is rooted in operator tokens: gone in gateway-only mode
            resp = JSONResponse({"error": "not_found"}, status_code=404)
        elif not r.settings.public_url:
            resp = JSONResponse({"error": "oauth_disabled", "error_description": "set public_url to enable OAuth"}, status_code=404)
        else:
            resp = network_refusal(request)
        if resp is None:
            try:
                resp = await fn(request)
            except BodyTooLarge:
                resp = _unread(request, 413, "payload_too_large", "The form is too large.")
            except BodyTimeout:
                resp = _unread(request, 408, "request_timeout", "The form took too long to arrive.")
        for k, v in _NOSTORE.items():
            resp.headers.setdefault(k, v)
        return resp

    return wrapper


def _json(body: dict[str, Any], status: int = 200) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers=_NOSTORE)


def _err(error: str, description: str = "", status: int = 400) -> JSONResponse:
    return _json({"error": error, **({"error_description": description} if description else {})}, status)


def _unread(request: Request, status: int, error: str, message: str) -> Response:
    """The answer to a body not read to the end: a page on the authorization endpoint (a browser posts there), else JSON."""
    resp = _error_page(message, status) if request.url.path.endswith("/oauth/authorize") else _err(error, status=status)
    resp.headers.update(CLOSE)
    return resp


async def _body(request: Request) -> bytes | None:
    """The request body, or None for a bad Content-Length. Over MAX_BODY or too slow raises, and ``guarded`` answers."""
    try:
        return await read_limited(request, MAX_BODY)
    except BadContentLength:
        return None


async def _form(request: Request) -> dict[str, list[str]] | None:
    raw = await _body(request)
    if raw is None:
        return None
    try:
        return parse_qs(raw.decode(), keep_blank_values=True, max_num_fields=50)
    except (UnicodeDecodeError, ValueError):
        return None


def _one(form: dict[str, list[str]], key: str) -> str:
    v = form.get(key)
    return v[0] if v else ""


def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)


_CSS = ("body{font:16px/1.4 system-ui,sans-serif;max-width:30rem;margin:12vh auto;padding:0 1rem;color:#1b1b1b;background:#fff}"
        "@media(prefers-color-scheme:dark){body{color:#e8e8e8;background:#161616}input{background:#222;color:#eee}}"
        "h1{font-size:1.3rem}input[type=password]{width:100%;box-sizing:border-box;padding:.5rem;font-size:1rem}"
        "button{font-size:1rem;padding:.5rem 1rem;margin:.5rem .5rem 0 0;cursor:pointer}.err{color:#b00020}.box{border:1px solid #888;padding:.75rem;margin:1rem 0;word-break:break-all}")


def _page(title: str, body: str, status: int = 200, cookie: tuple[str, str] | None = None, secure: bool = False) -> Response:
    """``cookie`` = (value, path): the CSRF cookie and the browser-visible path it is scoped to."""
    doc = (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
           f"<title>{_e(title)}</title><style>{_CSS}</style></head><body><h1>{_e(title)}</h1>{body}</body></html>")
    resp = Response(doc, status_code=status, media_type="text/html", headers=_PAGE_HEADERS)
    if cookie:
        resp.set_cookie(CSRF_COOKIE, cookie[0], max_age=CSRF_TTL_S, path=cookie[1], httponly=True, samesite="strict", secure=secure)
    return resp


def _error_page(message: str, status: int = 400) -> Response:
    return _page("Cannot continue", f'<p class="err">{_e(message)}</p><p>Go back to the application and start the connection again.</p>', status)


def _redirect(uri: str, *, iss: str, **params: str) -> Response:
    """The redirect back to the client. ``iss`` is required: every authorization response names its issuer (RFC 9207)."""
    sp = urlsplit(uri)
    query = (sp.query + "&" if sp.query else "") + urlencode({k: v for k, v in {**params, "iss": iss}.items() if v})
    return RedirectResponse(urlunsplit((sp.scheme, sp.netloc, sp.path, query, "")), status_code=303, headers=_PAGE_HEADERS)


# -- CSRF cookie, tickets
def _eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())  # bytes: compare_digest refuses a non-ASCII str


def _sig(key: bytes, *parts: str) -> str:
    return hmac.new(key, "|".join(parts).encode(), hashlib.sha256).hexdigest()


def _new_cookie() -> str:
    return f"{int(time.time())}.{secrets.token_urlsafe(16)}"


def _seconds(text: str) -> int | None:
    return int(text) if _SECONDS_RE.fullmatch(text) else None


def _cookie_fresh(cookie: str) -> bool:
    ts, _, nonce = cookie.partition(".")
    at = _seconds(ts)
    return at is not None and bool(nonce) and 0 <= time.time() - at <= CSRF_TTL_S


def _csrf_ok(r: Any, request: Request, form: dict[str, list[str]]) -> str | None:
    """The cookie value when the form's token is bound to it and it is fresh, else None."""
    cookie = request.cookies.get(CSRF_COOKIE) or ""
    if not _cookie_fresh(cookie) or not _eq(_sig(r.oauth_key, "csrf", cookie), _one(form, "csrf")):
        return None
    return cookie


def _ticket(r: Any, cookie: str, operator_id: str, token_id: str) -> str:
    """The login proof carried to the consent step: operator and the static token that signed in, bound to the cookie."""
    exp = str(int(time.time()) + TICKET_TTL_S)
    return f"{operator_id}.{token_id}.{exp}.{_sig(r.oauth_key, 'login', cookie, operator_id, token_id, exp)}"


def _ticket_login(r: Any, cookie: str, ticket: str) -> tuple[Operator, str] | None:
    """``(operator, token_id)`` a login ticket names (bound to this cookie, unexpired, operator still enabled)."""
    oid, _, rest = ticket.partition(".")
    tid, _, rest = rest.partition(".")
    exp, _, sig = rest.partition(".")
    until = _seconds(exp)
    if until is None or until < time.time() or not _eq(_sig(r.oauth_key, "login", cookie, oid, tid, exp), sig):
        return None
    op = r.auth.operator(oid)
    return (op, tid) if op else None


# -- metadata
@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource/{suffix:path}")
@guarded
async def protected_resource(request: Request) -> Response:
    pub = _relay(request).settings.public_url
    suffix = request.path_params.get("suffix")
    if suffix is not None and suffix not in {"mcp", f"{public_path(pub)}/mcp".lstrip("/")}:  # RFC 9728: well-known + the resource's path
        return _err("not_found", "no such resource", 404)
    return _json({"resource": resource_url(pub), "authorization_servers": [pub], "bearer_methods_supported": ["header"]})


@router.get("/.well-known/oauth-authorization-server")
@router.get("/.well-known/oauth-authorization-server/{suffix:path}")
@guarded
async def authorization_server(request: Request) -> Response:
    pub = _relay(request).settings.public_url
    suffix = request.path_params.get("suffix")
    if suffix is not None and (not public_path(pub) or suffix != public_path(pub)):  # RFC 8414: well-known + the issuer's path
        return _err("not_found", "no such issuer", 404)
    return _json({
        "issuer": pub,
        "authorization_endpoint": f"{pub}/oauth/authorize",
        "token_endpoint": f"{pub}/oauth/token",
        "registration_endpoint": f"{pub}/oauth/register",
        "revocation_endpoint": f"{pub}/oauth/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "revocation_endpoint_auth_methods_supported": ["none"],
        "authorization_response_iss_parameter_supported": True,
    })


# -- dynamic client registration (RFC 7591), public clients only
@router.post("/oauth/register")
@guarded
async def register(request: Request) -> Response:
    r = _relay(request)
    ip = r.client_ip(request)
    if not r.oauth_register_limiter.allow(rate_key(ip)):
        return JSONResponse({"error": "temporarily_unavailable", "error_description": "too many registrations"}, status_code=429,
                            headers={**_NOSTORE, "Retry-After": "3600"})
    raw = await _body(request)
    try:
        meta = json.loads(raw) if raw else None
    except (ValueError, RecursionError):
        meta = None
    if not isinstance(meta, dict):
        return _err("invalid_client_metadata", "expected a JSON object")
    uris = meta.get("redirect_uris")
    if not isinstance(uris, list) or not 1 <= len(uris) <= MAX_REDIRECT_URIS or not all(redirect_uri_ok(u) for u in uris):
        return _err("invalid_redirect_uri", f"redirect_uris: 1 to {MAX_REDIRECT_URIS} URIs, https or http on localhost/127.0.0.1/[::1], no fragment")
    # Every client here is public (PKCE is the proof). Common MCP clients ask for client_secret_post/basic; RFC 7591 lets the
    # server answer with the method it actually registered, so they get "none" and no secret. Anything else is refused.
    if meta.get("token_endpoint_auth_method", "none") not in ("none", "client_secret_post", "client_secret_basic"):
        return _err("invalid_client_metadata", "token_endpoint_auth_method: only public clients (none) are supported")
    for key, allowed in (("grant_types", {"authorization_code", "refresh_token"}), ("response_types", {"code"})):
        v = meta.get(key)
        if v is not None and (not isinstance(v, list) or not all(isinstance(x, str) and x in allowed for x in v)):
            return _err("invalid_client_metadata", f"{key}: only {sorted(allowed)}")
    name = meta.get("client_name")
    name = name if isinstance(name, str) else ""
    if has_surrogate(name):  # the whole name, before the registry is touched
        return _err("invalid_client_metadata", "client_name: surrogate code points are not allowed")
    client = r.auth.create_client(name, list(dict.fromkeys(uris)), r.settings.oauth_max_clients)
    if client is None:
        return JSONResponse({"error": "temporarily_unavailable", "error_description": "client registry is full"}, status_code=503, headers=_NOSTORE)
    r.audit("oauth_register", client=client.client_id, ip=ip)
    return JSONResponse({
        "client_id": client.client_id, "client_id_issued_at": int(time.time()), "client_name": client.name,
        "redirect_uris": list(client.redirect_uris), "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"], "token_endpoint_auth_method": "none",
    }, status_code=201, headers=_NOSTORE)


# -- authorization endpoint
@dataclass(frozen=True)
class AuthzRequest:
    client: OAuthClient
    redirect_uri: str
    code_challenge: str
    state: str


_AUTHZ_KEYS = ("response_type", "client_id", "redirect_uri", "code_challenge", "code_challenge_method", "state")


def _check_authz(r: Any, p: dict[str, list[str]]) -> AuthzRequest | Response:
    """Validate an authorization request (query or form). Every error found here, before the operator has logged in, is an error
    page and never a redirect: the redirect_uri is only registered, not yet vouched for by anybody who signed in. The client is
    sent back to it only after the login (access_denied, or the code)."""
    if any(len(p.get(k, [])) > 1 for k in _AUTHZ_KEYS):
        return _error_page("The request repeats a parameter.")
    client = r.auth.client(_one(p, "client_id"))
    if client is None:
        return _error_page("Unknown client_id.")
    uri = _one(p, "redirect_uri")
    if uri not in client.redirect_uris:
        return _error_page("redirect_uri is missing or not registered for this client.")
    if not redirect_uri_ok(uri):
        return _error_page("redirect_uri does not meet the current rules (https, or http on localhost; no fragment).")
    state = _one(p, "state")
    if len(state) > MAX_STATE_LEN:
        return _error_page("state is too long.")

    if _one(p, "response_type") != "code":
        return _error_page("response_type must be code.")
    if not _CHALLENGE_RE.match(_one(p, "code_challenge")) or _one(p, "code_challenge_method") != "S256":
        return _error_page("PKCE is required: code_challenge with code_challenge_method=S256.")
    if any(v != resource_url(r.settings.public_url) for v in p.get("resource", [])):
        return _error_page("resource must be " + resource_url(r.settings.public_url) + ".")
    return AuthzRequest(client, uri, _one(p, "code_challenge"), state)


def _hidden(req: AuthzRequest) -> str:
    fields = {"response_type": "code", "client_id": req.client.client_id, "redirect_uri": req.redirect_uri,
              "code_challenge": req.code_challenge, "code_challenge_method": "S256", "state": req.state}
    return "".join(f'<input type="hidden" name="{k}" value="{_e(v)}">' for k, v in fields.items())


def _cookie_path(r: Any) -> str:
    """The path the browser sees the form at (the proxy may add a prefix the relay never sees)."""
    prefix = public_path(r.settings.public_url)
    return f"/{prefix}/oauth/authorize" if prefix else "/oauth/authorize"


# The forms have no action attribute: they post back to the URL the browser is on, whatever prefix a proxy put in front.
def _login_page(r: Any, req: AuthzRequest, error: str = "", status: int = 200) -> Response:
    cookie = _new_cookie()
    msg = f'<p class="err">{_e(error)}</p>' if error else ""
    body = (f"{msg}<p>Sign in to let <b>{_e(req.client.name or req.client.client_id)}</b> use this support server. "
            f"Paste your operator token (<code>its_...</code>).</p>"
            f'<div class="box">After you sign in and choose, your browser goes to <b>{_e(urlsplit(req.redirect_uri).netloc)}</b></div>'
            f'<form method="post">{_hidden(req)}<input type="hidden" name="step" value="login">'
            f'<input type="hidden" name="csrf" value="{_e(_sig(r.oauth_key, "csrf", cookie))}">'
            f'<input type="password" name="token" autocomplete="off" autofocus required maxlength="256" aria-label="Operator token">'
            f'<button type="submit">Continue</button></form>')
    return _page("Sign in", body, status, (cookie, _cookie_path(r)), r.settings.public_url.startswith("https://"))


def _consent_page(r: Any, req: AuthzRequest, op: Operator, token_id: str) -> Response:
    cookie = _new_cookie()  # fresh cookie: the consent step gets its own full lifetime
    host = urlsplit(req.redirect_uri).netloc
    body = (f'<p><b>{_e(req.client.name or "An application")}</b> (client <code>{_e(req.client.client_id)}</code>) asks to use the '
            f"support tools as <b>{_e(op.name)}</b>: it can list PCs, open sessions and run commands on them.</p>"
            f'<div class="box">After you choose, your browser goes to <b>{_e(host)}</b></div>'
            f"<p>Allow only if you just started this connection yourself.</p>"
            f'<form method="post">{_hidden(req)}<input type="hidden" name="step" value="consent">'
            f'<input type="hidden" name="csrf" value="{_e(_sig(r.oauth_key, "csrf", cookie))}">'
            f'<input type="hidden" name="ticket" value="{_e(_ticket(r, cookie, op.user_id, token_id))}">'
            f'<button type="submit" name="decision" value="allow">Allow</button>'
            f'<button type="submit" name="decision" value="deny">Deny</button></form>')
    return _page("Allow access?", body, 200, (cookie, _cookie_path(r)), r.settings.public_url.startswith("https://"))


@router.get("/oauth/authorize")
@guarded
async def authorize(request: Request) -> Response:
    r = _relay(request)
    try:
        query = parse_qs(request.url.query, keep_blank_values=True, max_num_fields=50)
    except ValueError:  # too many fields
        return _error_page("The request has too many parameters.")
    req = _check_authz(r, query)
    return req if isinstance(req, Response) else _login_page(r, req)


@router.post("/oauth/authorize")
@guarded
async def authorize_post(request: Request) -> Response:
    r = _relay(request)
    ip = r.client_ip(request)
    form = await _form(request)
    if form is None:
        return _error_page("Bad form.")
    req = _check_authz(r, form)
    if isinstance(req, Response):
        return req
    cookie = _csrf_ok(r, request, form)
    if cookie is None:
        return _error_page("The sign-in page expired or was not opened in this browser.")
    if _one(form, "step") == "login":
        if r.oauth_login_limiter.blocked(rate_key(ip)):
            return _page("Too many attempts", '<p class="err">Too many wrong tokens from this address. Try again in a few minutes.</p>', 429)
        token = _one(form, "token").strip()
        found = r.auth.static_login(token) if token.startswith("its_") and len(token) <= 256 else None  # static tokens only
        if found is None:
            r.oauth_login_limiter.hit(rate_key(ip))
            r.audit("oauth_login_failed", ip=ip, client=req.client.client_id)
            return _login_page(r, req, "That token is not valid.", 401)
        return _consent_page(r, req, found[1], found[0])
    login = _ticket_login(r, cookie, _one(form, "ticket")) if _one(form, "step") == "consent" else None
    if login is None:
        return _login_page(r, req, "Your sign-in expired. Sign in again.", 401)
    op, token_id = login
    if _one(form, "decision") != "allow":
        r.audit("oauth_denied", client=req.client.client_id, user=op.user_id, ip=ip)
        return _redirect(req.redirect_uri, error="access_denied", error_description="the operator denied access", state=req.state, iss=r.settings.public_url)
    code = r.auth.create_code(req.client.client_id, req.redirect_uri, req.code_challenge, op.user_id, resource_url(r.settings.public_url), token_id)
    if code is None:
        return _error_page("The operator or the token you signed in with is no longer valid.", 403)
    r.audit("oauth_code_issued", client=req.client.client_id, user=op.user_id, ip=ip)
    return _redirect(req.redirect_uri, code=code, state=req.state, iss=r.settings.public_url)


# -- token endpoint
def _tokens_response(t: Any) -> Response:
    return _json({"access_token": t.access_token, "token_type": "Bearer", "expires_in": t.expires_in, "refresh_token": t.refresh_token})


@router.post("/oauth/token")
@guarded
async def token(request: Request) -> Response:
    r = _relay(request)
    ip = r.client_ip(request)
    if not r.oauth_token_limiter.allow(rate_key(ip)):
        return JSONResponse({"error": "temporarily_unavailable"}, status_code=429, headers={**_NOSTORE, "Retry-After": "60"})
    form = await _form(request)
    if form is None:
        return _err("invalid_request", "bad form")
    client = r.auth.client(_one(form, "client_id"))
    if client is None:
        return _err("invalid_client", "unknown client_id", 401)
    if any(v != resource_url(r.settings.public_url) for v in form.get("resource", [])):
        return _err("invalid_target", "resource must be " + resource_url(r.settings.public_url))
    grant = _one(form, "grant_type")
    if grant == "authorization_code":
        row = r.auth.take_code(_one(form, "code"))
        if (row is None or row["client_id"] != client.client_id or row["redirect_uri"] != _one(form, "redirect_uri")
                or not pkce_ok(_one(form, "code_verifier"), row["code_challenge"])):
            return _err("invalid_grant", "the code is invalid, expired or already used, or does not match the request")
        issued = r.auth.issue_tokens(client.client_id, row["operator_id"], row["resource"], row["source_token_id"], code=_one(form, "code"))
        if issued is None:
            return _err("invalid_grant", "the operator is disabled or the token that authorized this grant was revoked")
        r.audit("oauth_token", grant=grant, client=client.client_id, user=row["operator_id"], ip=ip)
        return _tokens_response(issued)
    if grant == "refresh_token":
        outcome, issued = r.auth.rotate_refresh(_one(form, "refresh_token"), client.client_id)
        if issued is None:
            if outcome == "reuse":
                r.audit("oauth_refresh_reuse", client=client.client_id, ip=ip)
            return _err("invalid_grant", "the refresh token is invalid, expired or revoked")
        r.audit("oauth_token", grant=grant, client=client.client_id, ip=ip)
        return _tokens_response(issued)
    return _err("unsupported_grant_type", "authorization_code or refresh_token")


# -- revocation (RFC 7009)
@router.post("/oauth/revoke")
@guarded
async def revoke(request: Request) -> Response:
    r = _relay(request)
    if not r.oauth_token_limiter.allow(rate_key(r.client_ip(request))):
        return JSONResponse({"error": "temporarily_unavailable"}, status_code=429, headers={**_NOSTORE, "Retry-After": "60"})
    form = await _form(request)
    if form is None or not _one(form, "token") or not _one(form, "client_id"):
        return _err("invalid_request", "token and client_id are required")
    client = r.auth.client(_one(form, "client_id"))
    if client is None:
        return _err("invalid_client", "unknown client_id", 401)
    if r.auth.revoke_oauth_token(_one(form, "token"), client.client_id):  # revokes the whole family; an unknown token is still a 200
        r.audit("oauth_revoke", client=client.client_id, ip=r.client_ip(request))
    return Response(status_code=200, headers=_NOSTORE)
