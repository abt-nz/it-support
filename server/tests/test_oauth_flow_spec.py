# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Independent of the implementation: the whole OAuth 2.1 flow over HTTP against the real app (discovery, DCR,
authorize + login + consent, PKCE token exchange, refresh rotation, revoke, /mcp bearer auth, escaping, CSRF)."""
from __future__ import annotations

import base64
import hashlib
import html as htmllib
import re
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from conftest import OP_ALICE, OP_BOB

REDIRECT = "http://127.0.0.1:9/cb"
VERIFIER = "v" * 64
XSS = '<script>alert(1)</script>'


def s256(v: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()


def register(env, **meta) -> httpx.Response:
    body = {"client_name": "Test app", "redirect_uris": [REDIRECT], "token_endpoint_auth_method": "none", **meta}
    return httpx.post(f"{env.base}/oauth/register", json=body)


def new_client(env, **meta) -> str:
    r = register(env, **meta)
    assert r.status_code == 201, r.text
    return r.json()["client_id"]


def authz_params(cid: str, **over) -> dict:
    p = {"response_type": "code", "client_id": cid, "redirect_uri": REDIRECT, "code_challenge": s256(VERIFIER),
         "code_challenge_method": "S256", "state": "st-123"}
    p.update(over)
    return {k: v for k, v in p.items() if v is not None}


def hidden(page: str) -> dict:
    return {m.group(1): htmllib.unescape(m.group(2)) for m in re.finditer(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', page)}


def authorize(env, cid: str, operator: str = OP_ALICE, decision: str = "allow", **over) -> httpx.Response:
    """Drive the browser: GET page, login with the operator's token, consent. Returns the final response."""
    with httpx.Client(base_url=env.base) as b:
        page = b.get("/oauth/authorize", params=authz_params(cid, **over))
        assert page.status_code == 200, page.text
        f = hidden(page.text)
        f.update(step="login", token=env.token_for(operator))
        consent = b.post("/oauth/authorize", data=f)
        assert consent.status_code == 200, consent.text
        f = hidden(consent.text)
        f.update(step="consent", decision=decision)
        return b.post("/oauth/authorize", data=f)


def get_code(env, cid: str, operator: str = OP_ALICE) -> str:
    r = authorize(env, cid, operator)
    assert r.status_code in (302, 303), r.text
    q = parse_qs(urlsplit(r.headers["location"]).query)
    assert q["state"] == ["st-123"]
    return q["code"][0]


def exchange(env, cid: str, code: str, verifier: str = VERIFIER) -> httpx.Response:
    return httpx.post(f"{env.base}/oauth/token", data={"grant_type": "authorization_code", "client_id": cid, "code": code,
                                                         "redirect_uri": REDIRECT, "code_verifier": verifier})


def refresh(env, cid: str, rt: str) -> httpx.Response:
    return httpx.post(f"{env.base}/oauth/token", data={"grant_type": "refresh_token", "client_id": cid, "refresh_token": rt})


def tokens(env, cid: str, operator: str = OP_ALICE) -> dict:
    r = exchange(env, cid, get_code(env, cid, operator))
    assert r.status_code == 200, r.text
    return r.json()


def mcp(env, token: str | None) -> httpx.Response:
    h = {"Content-Type": "application/json"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return httpx.post(f"{env.base}/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})


def test_discovery_documents(env):
    pr = httpx.get(f"{env.base}/.well-known/oauth-protected-resource").json()
    assert env.base in pr["authorization_servers"] or env.base + "/" in pr["authorization_servers"]
    assert pr["resource"].startswith(env.base)
    md = httpx.get(f"{env.base}/.well-known/oauth-authorization-server").json()
    assert md["issuer"].rstrip("/") == env.base
    for k, path in (("authorization_endpoint", "/oauth/authorize"), ("token_endpoint", "/oauth/token"),
                    ("registration_endpoint", "/oauth/register"), ("revocation_endpoint", "/oauth/revoke")):
        assert md[k] == env.base + path
    assert md["code_challenge_methods_supported"] == ["S256"]
    assert "code" in md["response_types_supported"]
    assert {"authorization_code", "refresh_token"} <= set(md["grant_types_supported"])
    assert "none" in md["token_endpoint_auth_methods_supported"]


@pytest.mark.parametrize("uri", ["http://evil.example/cb", "ftp://x/cb", "javascript:alert(1)", "https://x/cb#frag"])
def test_dcr_rejects_bad_redirect(env, uri):
    r = register(env, redirect_uris=[uri])
    assert r.status_code == 400
    assert r.json()["error"] in ("invalid_redirect_uri", "invalid_client_metadata")


def test_dcr_accepts_https_and_localhost(env):
    r = register(env, redirect_uris=["https://app.example/cb", "http://localhost:8080/cb", "http://127.0.0.1/cb"])
    assert r.status_code == 201
    assert r.json()["client_id"]
    assert r.json()["redirect_uris"][0] == "https://app.example/cb"


def test_authorize_requires_pkce_s256(env):
    cid = new_client(env)
    for over in ({"code_challenge": None, "code_challenge_method": None}, {"code_challenge": None},
                 {"code_challenge_method": "plain"}, {"code_challenge_method": None}):
        r = httpx.get(f"{env.base}/oauth/authorize", params=authz_params(cid, **over))
        assert r.status_code in (302, 303, 400), over
        if r.status_code in (302, 303):
            q = parse_qs(urlsplit(r.headers["location"]).query)
            assert urlsplit(r.headers["location"]).netloc == "127.0.0.1:9"
            assert "error" in q and "code" not in q
            assert q["state"] == ["st-123"]


@pytest.mark.parametrize("bad", ["http://127.0.0.1:9/other", "https://evil.example/cb"])
def test_wrong_redirect_uri_is_a_page_not_a_redirect(env, bad):
    cid = new_client(env)
    r = httpx.get(f"{env.base}/oauth/authorize", params=authz_params(cid, redirect_uri=bad))
    assert r.status_code == 400
    assert "location" not in r.headers
    assert "redirect_uri" in r.text


def test_unknown_client_is_a_page(env):
    r = httpx.get(f"{env.base}/oauth/authorize", params=authz_params("nope"))
    assert r.status_code == 400 and "location" not in r.headers


def test_login_consent_redirects_with_code_and_state(env):
    cid = new_client(env)
    r = authorize(env, cid)
    assert r.status_code in (302, 303)
    loc = urlsplit(r.headers["location"])
    assert f"{loc.scheme}://{loc.netloc}{loc.path}" == REDIRECT
    q = parse_qs(loc.query)
    assert q["state"] == ["st-123"] and q["code"][0]


def test_deny_redirects_access_denied(env):
    cid = new_client(env)
    r = authorize(env, cid, decision="deny")
    q = parse_qs(urlsplit(r.headers["location"]).query)
    assert q["error"] == ["access_denied"] and "code" not in q and q["state"] == ["st-123"]


def test_bad_operator_token_gets_no_consent(env):
    cid = new_client(env)
    with httpx.Client(base_url=env.base) as b:
        f = hidden(b.get("/oauth/authorize", params=authz_params(cid)).text)
        f.update(step="login", token="its_" + "z" * 43)
        r = b.post("/oauth/authorize", data=f)
    assert r.status_code in (200, 401, 403) and "Allow" not in r.text and "location" not in r.headers


def test_wrong_verifier_then_correct(env):
    cid = new_client(env)
    code = get_code(env, cid)
    bad = exchange(env, cid, code, "w" * 64)
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_grant"
    # a failed attempt must not leave a usable code for the attacker, but the legitimate flow is checked with a fresh code
    code = get_code(env, cid)
    ok = exchange(env, cid, code)
    assert ok.status_code == 200
    body = ok.json()
    assert body["access_token"] and body["refresh_token"] and body["token_type"].lower() == "bearer"


def test_access_token_authenticates_mcp(env):
    cid = new_client(env)
    t = tokens(env, cid, OP_BOB)
    assert mcp(env, t["access_token"]).status_code == 200
    assert mcp(env, env.token_for(OP_ALICE)).status_code == 200


def test_code_reuse_is_invalid_grant(env):
    cid = new_client(env)
    code = get_code(env, cid)
    assert exchange(env, cid, code).status_code == 200
    r = exchange(env, cid, code)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


def test_code_bound_to_redirect_uri(env):
    cid = new_client(env, redirect_uris=[REDIRECT, "http://127.0.0.1:9/cb2"])
    code = get_code(env, cid)
    r = httpx.post(f"{env.base}/oauth/token", data={"grant_type": "authorization_code", "client_id": cid, "code": code,
                                                    "redirect_uri": "http://127.0.0.1:9/cb2", "code_verifier": VERIFIER})
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


def test_refresh_rotates_and_reuse_revokes_family(env):
    cid = new_client(env)
    t0 = tokens(env, cid)
    r1 = refresh(env, cid, t0["refresh_token"])
    assert r1.status_code == 200
    t1 = r1.json()
    assert t1["refresh_token"] != t0["refresh_token"] and t1["access_token"] != t0["access_token"]
    assert mcp(env, t1["access_token"]).status_code == 200
    r2 = refresh(env, cid, t0["refresh_token"])  # old one replayed
    assert r2.status_code == 400 and r2.json()["error"] == "invalid_grant"
    r3 = refresh(env, cid, t1["refresh_token"])  # the newer one is revoked too
    assert r3.status_code == 400 and r3.json()["error"] == "invalid_grant"


def test_revoke_kills_token(env):
    cid = new_client(env)
    t = tokens(env, cid)
    assert mcp(env, t["access_token"]).status_code == 200
    r = httpx.post(f"{env.base}/oauth/revoke", data={"client_id": cid, "token": t["access_token"]})
    assert r.status_code == 200
    assert mcp(env, t["access_token"]).status_code == 401
    t = tokens(env, cid)
    assert httpx.post(f"{env.base}/oauth/revoke", data={"client_id": cid, "token": t["refresh_token"]}).status_code == 200
    assert refresh(env, cid, t["refresh_token"]).status_code == 400


def test_revoke_unknown_token_is_ok(env):
    cid = new_client(env)
    assert httpx.post(f"{env.base}/oauth/revoke", data={"client_id": cid, "token": "its_nothing"}).status_code == 200


def test_disabled_operator_access_token_is_401(env):
    cid = new_client(env)
    t = tokens(env, cid, OP_BOB)
    ta = tokens(env, cid, OP_ALICE)
    assert mcp(env, t["access_token"]).status_code == 200
    assert env.relay.auth.disable_operator(OP_BOB)
    assert mcp(env, t["access_token"]).status_code == 401
    assert mcp(env, ta["access_token"]).status_code == 200  # only Bob's tokens died


def test_mcp_401_points_to_resource_metadata(env):
    for tok in (None, "its_" + "q" * 43, "garbage"):
        r = mcp(env, tok)
        assert r.status_code == 401
        h = r.headers["www-authenticate"]
        assert h.lower().startswith("bearer")
        assert f'resource_metadata="{env.base}/.well-known/oauth-protected-resource"' in h


def test_reflected_values_are_escaped(env):
    cid = new_client(env, client_name=XSS)
    with httpx.Client(base_url=env.base) as b:
        page = b.get("/oauth/authorize", params=authz_params(cid, state=XSS)).text
        assert XSS not in page and "<script>alert" not in page
        assert htmllib.escape(XSS) in page or "&lt;script&gt;" in page
        f = hidden(page)
        assert f["state"] == XSS  # round-trips through the escaped hidden field
        f.update(step="login", token=env.token_for(OP_ALICE))
        consent = b.post("/oauth/authorize", data=f).text
        assert "<script>alert" not in consent and "&lt;script&gt;" in consent
        f = hidden(consent)
        f.update(step="consent", decision="allow")
        r = b.post("/oauth/authorize", data=f)
    assert parse_qs(urlsplit(r.headers["location"]).query)["state"] == [XSS]


def test_bad_csrf_refused(env):
    cid = new_client(env)
    with httpx.Client(base_url=env.base) as b:
        f = hidden(b.get("/oauth/authorize", params=authz_params(cid)).text)
        f.update(step="login", token=env.token_for(OP_ALICE), csrf="0" * 64)
        r = b.post("/oauth/authorize", data=f)
    assert r.status_code >= 400 and "Allow" not in r.text and "location" not in r.headers
    # no cookie at all (token from another browser)
    with httpx.Client(base_url=env.base) as b1, httpx.Client(base_url=env.base) as b2:
        f = hidden(b1.get("/oauth/authorize", params=authz_params(cid)).text)
        f.update(step="login", token=env.token_for(OP_ALICE))
        r = b2.post("/oauth/authorize", data=f)
    assert r.status_code >= 400 and "Allow" not in r.text


def test_bad_csrf_on_consent_refused(env):
    cid = new_client(env)
    with httpx.Client(base_url=env.base) as b:
        f = hidden(b.get("/oauth/authorize", params=authz_params(cid)).text)
        f.update(step="login", token=env.token_for(OP_ALICE))
        f = hidden(b.post("/oauth/authorize", data=f).text)
        f.update(step="consent", decision="allow", csrf="f" * 64)
        r = b.post("/oauth/authorize", data=f)
    assert "location" not in r.headers and r.status_code >= 400
