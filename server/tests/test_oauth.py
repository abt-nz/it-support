# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The built-in OAuth 2.1 server (metadata, registration, authorize + login + consent, token, refresh, revoke)."""
from __future__ import annotations

import base64
import hashlib
import re
import secrets
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from conftest import OP_ALICE, OP_BOB
from it_support.auth.oauth import pkce_ok, redirect_uri_ok

CB = "https://claude.ai/api/mcp/auth_callback"
LIST_PCS = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "support_list_pcs", "arguments": {}}}


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    return verifier, base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def register(env, uris=(CB,), **extra) -> dict:
    r = httpx.post(f"{env.base}/oauth/register", json={"redirect_uris": list(uris), "client_name": "Test client", **extra})
    assert r.status_code == 201, r.text
    return r.json()


def hidden(page: str, name: str) -> str:
    m = re.search(rf'name="{name}" value="([^"]*)"', page)
    assert m, f"no {name} field in the page"
    return m.group(1).replace("&amp;", "&").replace("&quot;", '"')


def q(env, client_id, challenge, uri=CB, **extra) -> dict:
    return {"response_type": "code", "client_id": client_id, "redirect_uri": uri, "code_challenge": challenge,
            "code_challenge_method": "S256", "state": "st-1", **extra}


def authorize(env, client_id, challenge, token, *, uri=CB, decision="allow", c=None, **extra):
    """The whole browser flow; returns (final redirect response, httpx client)."""
    c = c or httpx.Client(base_url=env.base)
    page = c.get("/oauth/authorize", params=q(env, client_id, challenge, uri, **extra))
    assert page.status_code == 200, page.text
    form = {k: hidden(page.text, k) for k in ("response_type", "client_id", "redirect_uri", "code_challenge", "code_challenge_method", "state", "csrf")}
    login = c.post("/oauth/authorize", data={**form, "step": "login", "token": token})
    if login.status_code != 200:
        return login, c
    consent = {k: hidden(login.text, k) for k in (*form, "ticket")}
    return c.post("/oauth/authorize", data={**consent, "step": "consent", "decision": decision}), c


def code_of(resp: httpx.Response) -> str:
    assert resp.status_code == 303, resp.text
    loc = urlsplit(resp.headers["location"])
    assert f"{loc.scheme}://{loc.netloc}{loc.path}" == CB
    qs = parse_qs(loc.query)
    assert qs["state"] == ["st-1"]
    return qs["code"][0]


def redirect_query(resp: httpx.Response, uri: str = CB) -> dict:
    """The query of the redirect back to the client, after checking that it goes to `uri` (its own query aside)."""
    assert resp.status_code == 303, resp.text
    loc, want = urlsplit(resp.headers["location"]), urlsplit(uri)
    assert (loc.scheme, loc.netloc, loc.path, loc.fragment) == (want.scheme, want.netloc, want.path, "")
    return parse_qs(loc.query, keep_blank_values=True)


def issuer_of(env, suffix: str = "") -> str:
    r = httpx.get(f"{env.base}/.well-known/oauth-authorization-server{suffix}")
    assert r.status_code == 200, r.text
    return r.json()["issuer"]


def exchange(env, client_id, code, verifier, uri=CB, **extra) -> httpx.Response:
    return httpx.post(f"{env.base}/oauth/token", data={"grant_type": "authorization_code", "client_id": client_id, "code": code,
                                                        "redirect_uri": uri, "code_verifier": verifier, **extra})


def get_tokens(env, user=OP_ALICE, client=None) -> tuple[dict, dict]:
    client = client or register(env)
    verifier, challenge = pkce()
    resp, _ = authorize(env, client["client_id"], challenge, env.token_for(user))
    r = exchange(env, client["client_id"], code_of(resp), verifier)
    assert r.status_code == 200, r.text
    return client, r.json()


def mcp(env, token: str) -> httpx.Response:
    return httpx.post(f"{env.base}/mcp", headers={"Authorization": f"Bearer {token}"}, json=LIST_PCS)


def refresh(env, client_id: str, rt: str) -> httpx.Response:
    return httpx.post(f"{env.base}/oauth/token", data={"grant_type": "refresh_token", "client_id": client_id, "refresh_token": rt})


# -- metadata
def test_protected_resource_metadata(env):
    for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
        r = httpx.get(env.base + path)
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        assert r.json() == {"resource": env.base + "/mcp", "authorization_servers": [env.base], "bearer_methods_supported": ["header"]}


def test_authorization_server_metadata(env):
    r = httpx.get(env.base + "/.well-known/oauth-authorization-server")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    m = r.json()
    assert m["issuer"] == env.base
    for k, p in (("authorization_endpoint", "authorize"), ("token_endpoint", "token"), ("registration_endpoint", "register"), ("revocation_endpoint", "revoke")):
        assert m[k] == f"{env.base}/oauth/{p}"
    assert m["response_types_supported"] == ["code"]
    assert m["grant_types_supported"] == ["authorization_code", "refresh_token"]
    assert m["code_challenge_methods_supported"] == ["S256"]
    assert m["token_endpoint_auth_methods_supported"] == ["none"]
    assert m["authorization_response_iss_parameter_supported"] is True


def test_oauth_is_off_without_public_url(env_factory):
    e = env_factory(settings={"public_url": ""})
    assert httpx.get(e.base + "/.well-known/oauth-authorization-server").status_code == 404
    assert httpx.post(e.base + "/oauth/register", json={"redirect_uris": [CB]}).status_code == 404
    assert httpx.post(f"{e.base}/mcp", json=LIST_PCS).headers["www-authenticate"] == 'Bearer realm="it-support"'


# -- registration
@pytest.mark.parametrize("uri", [CB, "http://localhost/cb", "http://localhost:6274/oauth/cb", "http://127.0.0.1:8080/cb", "http://[::1]:9/cb"])
def test_good_redirect_uris(uri):
    assert redirect_uri_ok(uri)


@pytest.mark.parametrize("uri", ["http://example.com/cb", "http://localhost.evil.com/cb", "ftp://x.example/cb", "javascript:alert(1)", "myapp://cb",
                                 "https://x.example/cb#frag", "https://user:pw@x.example/cb", "https://x.example\\@evil.example/", "https:///cb",
                                 "https://x.example/ cb", "", "https://x.example:99999/cb", 5, None])
def test_bad_redirect_uris(uri):
    assert not redirect_uri_ok(uri)


def test_register_returns_a_public_client(env):
    c = register(env, ("http://localhost:6274/cb", CB))
    assert c["client_id"].startswith("itc_") and c["token_endpoint_auth_method"] == "none"
    assert c["redirect_uris"] == ["http://localhost:6274/cb", CB]
    assert "client_secret" not in c
    assert env.relay.auth.client(c["client_id"]).redirect_uris == ("http://localhost:6274/cb", CB)


@pytest.mark.parametrize("body", [{}, {"redirect_uris": []}, {"redirect_uris": "https://x.example/cb"}, {"redirect_uris": ["http://evil.example/cb"]},
                                  {"redirect_uris": [CB], "token_endpoint_auth_method": "private_key_jwt"},
                                  {"redirect_uris": [CB], "grant_types": ["password"]}, {"redirect_uris": [CB] * 11}, [1]])
def test_register_refuses_bad_metadata(env, body):
    r = httpx.post(f"{env.base}/oauth/register", json=body)
    assert r.status_code == 400 and r.json()["error"] in ("invalid_redirect_uri", "invalid_client_metadata")
    assert env.relay.auth.client_count() == 0


def test_register_is_rate_limited_per_ip(env_factory):
    e = env_factory(settings={"oauth_register_per_hour": 3})
    assert [httpx.post(f"{e.base}/oauth/register", json={"redirect_uris": [CB]}).status_code for _ in range(5)] == [201, 201, 201, 429, 429]


def test_client_cap(env_factory):
    e = env_factory(settings={"oauth_max_clients": 2})
    ids = [httpx.post(f"{e.base}/oauth/register", json={"redirect_uris": [CB]}) for _ in range(2)]
    assert [r.status_code for r in ids] == [201, 201]
    # a full registry with nothing old enough to drop refuses
    assert httpx.post(f"{e.base}/oauth/register", json={"redirect_uris": [CB]}).status_code == 503
    # clients that never authorized are evicted, oldest first, once they are older than 10 minutes
    first, second = (r.json()["client_id"] for r in ids)
    db = e.relay.auth._db
    db.execute("UPDATE oauth_clients SET created_at=created_at-900 WHERE client_id=?", (first,))
    db.execute("UPDATE oauth_clients SET created_at=created_at-300 WHERE client_id=?", (second,))
    assert httpx.post(f"{e.base}/oauth/register", json={"redirect_uris": [CB]}).status_code == 201
    assert e.relay.auth.client(first) is None and e.relay.auth.client(second) is not None and e.relay.auth.client_count() == 2
    assert httpx.post(f"{e.base}/oauth/register", json={"redirect_uris": [CB]}).status_code == 503  # `second` is too young


# -- authorize: errors
def test_errors_before_a_valid_redirect_uri_are_pages_not_redirects(env):
    c = register(env)
    _, ch = pkce()
    for params in (q(env, "itc_unknown", ch), q(env, c["client_id"], ch, "https://evil.example/cb"), {k: v for k, v in q(env, c["client_id"], ch).items() if k != "redirect_uri"},
                   {k: v for k, v in q(env, "", ch).items() if k != "client_id"}):
        r = httpx.get(f"{env.base}/oauth/authorize", params=params)
        assert r.status_code == 400 and "location" not in r.headers and "text/html" in r.headers["content-type"], params
    r = httpx.get(f"{env.base}/oauth/authorize", params=[*q(env, c["client_id"], ch).items(), ("state", "second")])
    assert r.status_code == 400


def test_errors_found_before_login_are_pages_never_redirects(env):
    c = register(env)
    _, ch = pkce()

    def page(**kw):
        params = {**q(env, c["client_id"], ch), **kw}
        params = {k: v for k, v in params.items() if v is not None}
        r = httpx.get(f"{env.base}/oauth/authorize", params=params)
        assert r.status_code == 400 and "location" not in r.headers and "text/html" in r.headers["content-type"], r.text
        return r.text

    assert "response_type" in page(response_type="token")
    assert "PKCE" in page(code_challenge=None)
    assert "PKCE" in page(code_challenge_method="plain")
    assert "PKCE" in page(code_challenge_method=None)
    assert "PKCE" in page(code_challenge="short")
    assert "resource" in page(resource="https://other.example/mcp")
    assert "resource" in page(resource=env.base)


def test_a_registered_uri_that_fails_the_current_rules_is_refused_with_a_page(env):
    """A client registered before the rule tightened (inserted directly, bypassing registration checks) cannot be sent to a URI
    redirect_uri_ok() rejects today; other URIs of the same client keep working and the record is left alone."""
    old = ["http://evil.example/cb", "https://old.example/cb#frag"]
    client = env.relay.auth.create_client("Old client", [*old, CB], 100)
    assert client is not None
    for uri in old:
        assert not redirect_uri_ok(uri)
    before = env.relay.auth.client(client.client_id)
    _, ch = pkce()
    for uri in old:
        params = q(env, client.client_id, ch, uri)
        r = httpx.get(f"{env.base}/oauth/authorize", params=params)
        assert r.status_code == 400 and "location" not in r.headers and "text/html" in r.headers["content-type"], r.text
        assert "current rules" in r.text and "not registered" not in r.text
        r = httpx.post(f"{env.base}/oauth/authorize", data={**params, "step": "login", "token": "its_x", "csrf": "x"})
        assert r.status_code == 400 and "location" not in r.headers, r.text
        assert "current rules" in r.text
        r = httpx.post(f"{env.base}/oauth/authorize", data={**params, "step": "consent", "decision": "deny", "ticket": "x", "csrf": "x"})
        assert r.status_code == 400 and "location" not in r.headers and "current rules" in r.text
    ok = httpx.get(f"{env.base}/oauth/authorize", params=q(env, client.client_id, ch, CB))
    assert ok.status_code == 200 and 'name="csrf"' in ok.text
    assert env.relay.auth.client(client.client_id) == before
    assert before.redirect_uris == (*old, CB)


def test_resource_param_is_accepted_when_it_matches(env):
    c = register(env)
    _, ch = pkce()
    r = httpx.get(f"{env.base}/oauth/authorize", params=q(env, c["client_id"], ch, resource=env.base + "/mcp"))
    assert r.status_code == 200 and "Operator token" in r.text


# -- login, consent
def test_login_page_is_self_contained_and_hardened(env):
    c = register(env)
    _, ch = pkce()
    r = httpx.get(f"{env.base}/oauth/authorize", params=q(env, c["client_id"], ch))
    assert r.headers["cache-control"] == "no-store"
    assert "default-src 'none'" in r.headers["content-security-policy"] and r.headers["x-frame-options"] == "DENY"
    assert not re.search(r"(src|href)=|<script|@import|url\(", r.text)
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "max-age=" in cookie and "path=/oauth/authorize" in cookie


def test_reflected_values_are_escaped(env):
    c = register(env, client_name='<script>alert(1)</script>"><b>')
    _, ch = pkce()
    state = '"><script>alert(2)</script>'
    page = httpx.get(f"{env.base}/oauth/authorize", params=q(env, c["client_id"], ch, state=state))
    assert "<script" not in page.text and "alert(1)</script>" not in page.text and '"><b>' not in page.text
    assert "&lt;script&gt;alert(1)" in page.text and "&quot;&gt;&lt;script&gt;alert(2)" in page.text


def test_full_flow_gives_a_working_token_for_the_same_operator(env):
    client, tok = get_tokens(env)
    assert tok["token_type"] == "Bearer" and tok["expires_in"] == 3600
    assert tok["access_token"].startswith("its_at_") and tok["refresh_token"].startswith("its_rt_")
    r = mcp(env, tok["access_token"])
    assert r.status_code == 200 and "error" not in r.json()
    assert env.relay.auth.lookup(tok["access_token"]) == env.relay.auth.lookup(env.token_for(OP_ALICE))
    assert mcp(env, env.token_for(OP_ALICE)).status_code == 200            # the static token keeps working
    assert mcp(env, tok["refresh_token"]).status_code == 401               # a refresh token is not an access token


def test_consent_page_names_the_client_and_the_redirect_host(env):
    c = register(env, ("http://localhost:6274/cb",), client_name="Inspector")
    _, ch = pkce()
    cl = httpx.Client(base_url=env.base)
    page = cl.get("/oauth/authorize", params=q(env, c["client_id"], ch, "http://localhost:6274/cb"))
    form = {k: hidden(page.text, k) for k in ("response_type", "client_id", "redirect_uri", "code_challenge", "code_challenge_method", "state", "csrf")}
    login = cl.post("/oauth/authorize", data={**form, "step": "login", "token": env.token_for(OP_ALICE)})
    assert login.status_code == 200 and login.headers["cache-control"] == "no-store"
    assert "Inspector" in login.text and "localhost:6274" in login.text and "Алиса Админова" in login.text and c["client_id"] in login.text


@pytest.mark.parametrize("uri", [CB, CB + "?tenant=acme&flag=1"], ids=["plain", "own-query"])
@pytest.mark.parametrize("decision, answer", [("allow", {"code"}), ("deny", {"error", "error_description"})])
def test_consent_redirect_names_the_issuer(env, uri, decision, answer):
    c = register(env, (uri,))
    _, ch = pkce()
    resp, _ = authorize(env, c["client_id"], ch, env.token_for(OP_ALICE), uri=uri, decision=decision)
    qs = redirect_query(resp, uri)
    own = parse_qs(urlsplit(uri).query)
    assert set(qs) == {*own, *answer, "state", "iss"}
    assert {k: qs[k] for k in own} == own
    assert qs["state"] == ["st-1"] and qs["iss"] == [issuer_of(env)]          # exactly one, the metadata's own string
    if decision == "deny":
        assert qs["error"] == ["access_denied"]


def test_wrong_token_fails_and_failures_are_rate_limited(env_factory):
    e = env_factory(settings={"oauth_login_fail_per_10min": 2})
    c = register(e)
    _, ch = pkce()
    good = e.token_for(OP_ALICE)
    for _ in range(2):
        resp, _ = authorize(e, c["client_id"], ch, "its_" + "x" * 43)
        assert resp.status_code == 401 and "code=" not in resp.headers.get("location", "")
    resp, _ = authorize(e, c["client_id"], ch, good)
    assert resp.status_code == 429                                          # blocked, even for the right token
    assert "location" not in resp.headers


def test_only_static_tokens_log_in(env):
    _, tok = get_tokens(env)
    c = register(env)
    _, ch = pkce()
    for bad in (tok["access_token"], tok["refresh_token"]):
        resp, _ = authorize(env, c["client_id"], ch, bad)
        assert resp.status_code == 401


def test_disabled_operator_cannot_log_in(env):
    env.token_for(OP_BOB)
    tok = env.token_for(OP_BOB)
    env.relay.auth.disable_operator(OP_BOB)
    c = register(env)
    _, ch = pkce()
    resp, _ = authorize(env, c["client_id"], ch, tok)
    assert resp.status_code == 401


def test_csrf_is_bound_to_the_cookie(env):
    c = register(env)
    _, ch = pkce()
    cl = httpx.Client(base_url=env.base)
    page = cl.get("/oauth/authorize", params=q(env, c["client_id"], ch))
    form = {k: hidden(page.text, k) for k in ("response_type", "client_id", "redirect_uri", "code_challenge", "code_challenge_method", "state", "csrf")}
    data = {**form, "step": "login", "token": env.token_for(OP_ALICE)}
    # no cookie (a cross-site form post), a forged token, and a token from another browser all fail
    assert httpx.post(f"{env.base}/oauth/authorize", data=data).status_code == 400
    assert cl.post("/oauth/authorize", data={**data, "csrf": "0" * 64}).status_code == 400
    other = httpx.Client(base_url=env.base)
    other.get("/oauth/authorize", params=q(env, c["client_id"], ch))
    assert other.post("/oauth/authorize", data=data).status_code == 400
    assert cl.post("/oauth/authorize", data=data).status_code == 200


def test_consent_ticket_cannot_be_replayed_with_another_cookie(env):
    c = register(env)
    _, ch = pkce()
    cl = httpx.Client(base_url=env.base)
    page = cl.get("/oauth/authorize", params=q(env, c["client_id"], ch))
    form = {k: hidden(page.text, k) for k in ("response_type", "client_id", "redirect_uri", "code_challenge", "code_challenge_method", "state", "csrf")}
    login = cl.post("/oauth/authorize", data={**form, "step": "login", "token": env.token_for(OP_ALICE)})
    consent = {k: hidden(login.text, k) for k in (*form, "ticket")}
    # a ticket without a consent step, a forged ticket, and a stolen ticket in another browser are all refused
    attacker = httpx.Client(base_url=env.base)
    apage = attacker.get("/oauth/authorize", params=q(env, c["client_id"], ch))
    acsrf = hidden(apage.text, "csrf")
    for cl2, data in ((attacker, {**consent, "csrf": acsrf, "step": "consent", "decision": "allow"}),
                      (cl, {**consent, "ticket": OP_ALICE + ".9999999999." + "0" * 64, "step": "consent", "decision": "allow"}),
                      (cl, {**consent, "step": "login", "decision": "allow"})):
        r = cl2.post("/oauth/authorize", data=data)
        assert "location" not in r.headers and r.status_code in (400, 401), r.text


# -- token endpoint
def test_code_is_single_use_and_a_replay_revokes_what_it_made(env):
    c = register(env)
    verifier, ch = pkce()
    resp, _ = authorize(env, c["client_id"], ch, env.token_for(OP_ALICE))
    code = code_of(resp)
    first = exchange(env, c["client_id"], code, verifier)
    assert first.status_code == 200 and mcp(env, first.json()["access_token"]).status_code == 200
    second = exchange(env, c["client_id"], code, verifier)
    assert second.status_code == 400 and second.json()["error"] == "invalid_grant" and second.headers["cache-control"] == "no-store"
    assert mcp(env, first.json()["access_token"]).status_code == 401
    assert refresh(env, c["client_id"], first.json()["refresh_token"]).status_code == 400


def test_code_expires_after_60_seconds(env):
    c = register(env)
    verifier, ch = pkce()
    resp, _ = authorize(env, c["client_id"], ch, env.token_for(OP_ALICE))
    code = code_of(resp)
    (exp,) = env.relay.auth._db.execute("SELECT expires_at FROM oauth_codes").fetchone()
    assert 55 < exp - time.time() <= 60
    env.relay.auth._db.execute("UPDATE oauth_codes SET expires_at=?", (time.time() - 1,))
    assert exchange(env, c["client_id"], code, verifier).json()["error"] == "invalid_grant"


def test_code_is_bound_to_client_redirect_uri_and_pkce(env):
    c = register(env, (CB, "https://other.example/cb"))
    other = register(env)
    verifier, ch = pkce()
    wrong = [dict(code_verifier=pkce()[0]), dict(uri="https://other.example/cb"), dict(client_id=other["client_id"]), dict(code_verifier="short"),
             dict(resource="https://other.example/mcp")]
    for kw in wrong:                                                        # each failure also burns the code
        resp, _ = authorize(env, c["client_id"], ch, env.token_for(OP_ALICE))
        code = code_of(resp)
        args = dict(client_id=c["client_id"], code=code, verifier=verifier)
        args.update({k: v for k, v in kw.items() if k in ("client_id",)})
        extra = {k: v for k, v in kw.items() if k in ("uri", "resource")}
        if "code_verifier" in kw:
            args["verifier"] = kw["code_verifier"]
        r = exchange(env, args["client_id"], code, args["verifier"], **({"uri": extra["uri"]} if "uri" in extra else {}),
                     **({"resource": extra["resource"]} if "resource" in extra else {}))
        assert r.status_code == 400 and r.json()["error"] in ("invalid_grant", "invalid_target"), kw
    resp, _ = authorize(env, c["client_id"], ch, env.token_for(OP_ALICE))
    assert exchange(env, c["client_id"], code_of(resp), verifier).status_code == 200


def test_token_endpoint_errors(env):
    c = register(env)
    post = lambda **d: httpx.post(f"{env.base}/oauth/token", data=d)           # noqa: E731
    assert post(grant_type="authorization_code", client_id="nope").status_code == 401
    assert post(grant_type="password", client_id=c["client_id"]).json()["error"] == "unsupported_grant_type"
    assert post(grant_type="authorization_code", client_id=c["client_id"]).json()["error"] == "invalid_grant"
    assert post(grant_type="refresh_token", client_id=c["client_id"], refresh_token="its_rt_nope").json()["error"] == "invalid_grant"


def test_pkce_helper():
    v, ch = pkce()
    assert pkce_ok(v, ch) and not pkce_ok(v + "x", ch) and not pkce_ok("a" * 42, ch)


def test_tokens_are_stored_hashed(env):
    client, tok = get_tokens(env)
    env.relay.auth._db.execute("PRAGMA wal_checkpoint(FULL)")
    blob = b"".join(p.read_bytes() for p in env.settings.data_dir.glob("auth.sqlite3*"))
    for secret in (tok["access_token"], tok["refresh_token"]):
        assert secret.encode() not in blob and secret[7:].encode() not in blob
    rows = env.relay.auth._db.execute("SELECT kind, token_hash FROM oauth_tokens").fetchall()
    assert {(r[0], r[1]) for r in rows} == {("access", hashlib.sha256(tok["access_token"].encode()).hexdigest()),
                                            ("refresh", hashlib.sha256(tok["refresh_token"].encode()).hexdigest())}


def test_access_token_expires_after_an_hour(env):
    _, tok = get_tokens(env)
    (exp,) = env.relay.auth._db.execute("SELECT expires_at FROM oauth_tokens WHERE kind='access'").fetchone()
    (rexp,) = env.relay.auth._db.execute("SELECT expires_at FROM oauth_tokens WHERE kind='refresh'").fetchone()
    assert 3590 < exp - time.time() <= 3600 and 29.9 * 86400 < rexp - time.time() <= 30 * 86400
    env.relay.auth._db.execute("UPDATE oauth_tokens SET expires_at=? WHERE kind='access'", (time.time() - 1,))
    assert mcp(env, tok["access_token"]).status_code == 401


# -- refresh
def test_refresh_rotates_and_reuse_revokes_the_family(env):
    client, t1 = get_tokens(env)
    r2 = refresh(env, client["client_id"], t1["refresh_token"])
    assert r2.status_code == 200
    t2 = r2.json()
    assert t2["access_token"] != t1["access_token"] and t2["refresh_token"] != t1["refresh_token"]
    assert mcp(env, t2["access_token"]).status_code == 200
    # the old refresh token is replayed: everything of the family dies, the newest tokens too
    again = refresh(env, client["client_id"], t1["refresh_token"])
    assert again.status_code == 400 and again.json()["error"] == "invalid_grant"
    assert mcp(env, t2["access_token"]).status_code == 401 and mcp(env, t1["access_token"]).status_code == 401
    assert refresh(env, client["client_id"], t2["refresh_token"]).status_code == 400


def test_other_families_survive_a_reuse(env):
    c = register(env)
    _, a = get_tokens(env, client=c)
    _, b = get_tokens(env, client=c)
    refresh(env, c["client_id"], a["refresh_token"])
    refresh(env, c["client_id"], a["refresh_token"])
    assert mcp(env, b["access_token"]).status_code == 200


def test_refresh_token_belongs_to_its_client(env):
    c, tok = get_tokens(env)
    other = register(env)
    assert refresh(env, other["client_id"], tok["refresh_token"]).status_code == 400
    assert refresh(env, c["client_id"], tok["refresh_token"]).status_code == 200


def test_expired_refresh_token_is_refused(env):
    c, tok = get_tokens(env)
    env.relay.auth._db.execute("UPDATE oauth_tokens SET expires_at=? WHERE kind='refresh'", (time.time() - 1,))
    assert refresh(env, c["client_id"], tok["refresh_token"]).status_code == 400


# -- revoke
def test_revoke_kills_the_family(env):
    c, tok = get_tokens(env)
    r = httpx.post(f"{env.base}/oauth/revoke", data={"token": tok["refresh_token"], "client_id": c["client_id"]})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert mcp(env, tok["access_token"]).status_code == 401
    assert refresh(env, c["client_id"], tok["refresh_token"]).status_code == 400


def test_revoke_by_access_token_and_unknown_token(env):
    c, tok = get_tokens(env)
    other = register(env)
    post = lambda **d: httpx.post(f"{env.base}/oauth/revoke", data=d)           # noqa: E731
    assert post(token="its_at_nothing", client_id=c["client_id"]).status_code == 200
    assert post(token=tok["access_token"], client_id=other["client_id"]).status_code == 200      # not its client: no effect
    assert mcp(env, tok["access_token"]).status_code == 200
    assert post(token=tok["access_token"], client_id=c["client_id"]).status_code == 200
    assert mcp(env, tok["access_token"]).status_code == 401
    assert post(token="x").status_code == 400 and post(token="x", client_id="nope").status_code == 401


def test_disabling_an_operator_kills_its_oauth_tokens(env):
    c, tok = get_tokens(env, OP_BOB)
    assert mcp(env, tok["access_token"]).status_code == 200
    assert env.relay.auth.disable_operator(OP_BOB)
    assert mcp(env, tok["access_token"]).status_code == 401
    assert refresh(env, c["client_id"], tok["refresh_token"]).status_code == 400


def static_token_id(env, user: str = OP_ALICE) -> str:
    (tid,) = [t["id"] for o in env.relay.auth.list_operators() if o["id"] == user for t in o["tokens"]]
    return tid


def test_revoking_the_login_token_ends_its_oauth_grants(env):
    c, tok = get_tokens(env)
    assert mcp(env, tok["access_token"]).status_code == 200
    assert env.relay.auth.revoke_token(static_token_id(env))
    assert mcp(env, env.token_for(OP_ALICE)).status_code == 401
    assert mcp(env, tok["access_token"]).status_code == 401
    assert refresh(env, c["client_id"], tok["refresh_token"]).status_code == 400
    assert env.relay.auth.list_grants() == []


def test_revoking_one_token_leaves_grants_made_with_another(env):
    _, first = get_tokens(env)
    tid2, token2 = env.relay.auth.create_token(OP_ALICE, "second")
    c2 = register(env)
    verifier, challenge = pkce()
    resp, _ = authorize(env, c2["client_id"], challenge, token2)
    second = exchange(env, c2["client_id"], code_of(resp), verifier).json()
    assert env.relay.auth.revoke_token(tid2)
    assert mcp(env, second["access_token"]).status_code == 401
    assert refresh(env, c2["client_id"], second["refresh_token"]).status_code == 400
    assert mcp(env, first["access_token"]).status_code == 200


def test_a_token_revoked_between_login_and_consent_issues_no_code(env):
    c = register(env)
    _, challenge = pkce()
    cl = httpx.Client(base_url=env.base)
    page = cl.get("/oauth/authorize", params=q(env, c["client_id"], challenge))
    form = {k: hidden(page.text, k) for k in ("response_type", "client_id", "redirect_uri", "code_challenge", "code_challenge_method", "state", "csrf")}
    login = cl.post("/oauth/authorize", data={**form, "step": "login", "token": env.token_for(OP_ALICE)})
    env.relay.auth.revoke_token(static_token_id(env))
    r = cl.post("/oauth/authorize", data={**{k: hidden(login.text, k) for k in (*form, "ticket")}, "step": "consent", "decision": "allow"})
    assert r.status_code == 403 and "location" not in r.headers


def test_a_token_revoked_between_code_and_exchange_issues_no_tokens(env):
    c = register(env)
    verifier, challenge = pkce()
    resp, _ = authorize(env, c["client_id"], challenge, env.token_for(OP_ALICE))
    code = code_of(resp)
    env.relay.auth.revoke_token(static_token_id(env))
    assert exchange(env, c["client_id"], code, verifier).status_code == 400


def test_a_grant_without_a_source_token_is_dead(env):
    """Rows from before source_token_id existed (NULL) never authenticate."""
    c, tok = get_tokens(env)
    env.relay.auth._db.execute("UPDATE oauth_tokens SET source_token_id=NULL")
    assert mcp(env, tok["access_token"]).status_code == 401
    assert refresh(env, c["client_id"], tok["refresh_token"]).status_code == 400


def test_old_auth_database_is_migrated(tmp_path):
    import sqlite3
    from it_support.auth.store import AuthStore
    path = tmp_path / "old.sqlite3"
    db = sqlite3.connect(path)
    db.executescript("CREATE TABLE oauth_codes (code_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL, redirect_uri TEXT NOT NULL, code_challenge TEXT NOT NULL,"
                     " operator_id TEXT NOT NULL, resource TEXT NOT NULL, expires_at REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0, family_id TEXT);"
                     "CREATE TABLE oauth_tokens (id TEXT PRIMARY KEY, family_id TEXT NOT NULL, kind TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE,"
                     " client_id TEXT NOT NULL, operator_id TEXT NOT NULL, resource TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,"
                     " revoked_at REAL, used_at REAL);")
    db.close()
    store = AuthStore(path)
    op = store.create_operator("Old")
    tid, _ = store.create_token(op.user_id)
    assert store.issue_tokens("c", op.user_id, "r", tid) is not None
    store.close()


def test_grants_are_listed_and_revocable_one_by_one(env):
    c, tok = get_tokens(env)
    (g,) = env.relay.auth.list_grants()
    assert g["operator_id"] == OP_ALICE and g["client_name"] == "Test client" and g["source_token_id"] == static_token_id(env)
    (alice,) = [o for o in env.relay.auth.list_operators() if o["id"] == OP_ALICE]
    assert [x["id"] for x in alice["grants"]] == [g["id"]] and "operator_id" not in alice["grants"][0]
    assert env.relay.auth.revoke_grant(g["id"]) and not env.relay.auth.revoke_grant(g["id"])
    assert mcp(env, tok["access_token"]).status_code == 401
    assert mcp(env, env.token_for(OP_ALICE)).status_code == 200      # the static token itself is untouched


def test_cli_lists_and_revokes_grants(env, capsys, monkeypatch):
    import argparse
    from it_support import cli
    _, tok = get_tokens(env)
    (g,) = env.relay.auth.list_grants()
    monkeypatch.setenv("IT_SUPPORT_DATA_DIR", str(env.relay.settings.data_dir))
    assert cli.operators_cmd(argparse.Namespace(op="list")) == 0
    assert f"OAuth grant {g['id']}" in capsys.readouterr().out
    assert cli.operators_cmd(argparse.Namespace(op="revoke", token_id=None, grant_id=g["id"], operator=None)) == 0
    assert mcp(env, tok["access_token"]).status_code == 401


# -- public_url with a path prefix (a proxy strips it before the relay)
class StripPrefix(httpx.BaseTransport):
    """What the browser's proxy does: /support/x -> /x; the cookie jar still sees the /support URL."""

    def __init__(self, prefix: str) -> None:
        self.prefix, self.inner = prefix, httpx.HTTPTransport()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path.startswith(self.prefix + "/"), request.url
        request.url = request.url.copy_with(raw_path=request.url.raw_path[len(self.prefix):])
        return self.inner.handle_request(request)


def test_oauth_works_behind_a_path_prefix(env_factory):
    pub = "http://proxy.example/support"
    e = env_factory(settings={"public_url": pub})
    client = httpx.post(f"{e.base}/oauth/register", json={"redirect_uris": [CB], "client_name": "Test client"}).json()
    verifier, challenge = pkce()
    browser = httpx.Client(base_url="http://127.0.0.1:" + str(e.port), transport=StripPrefix("/support"))
    params = q(e, client["client_id"], challenge, resource=pub + "/mcp")
    page = browser.get("/support/oauth/authorize", params=params)
    assert page.status_code == 200 and "action=" not in page.text.split("<form", 1)[1].split(">", 1)[0]
    assert "Path=/support/oauth/authorize" in page.headers["set-cookie"]
    form = {k: hidden(page.text, k) for k in ("response_type", "client_id", "redirect_uri", "code_challenge", "code_challenge_method", "state", "csrf")}
    login = browser.post("/support/oauth/authorize", data={**form, "step": "login", "token": e.token_for(OP_ALICE)})
    assert login.status_code == 200, login.text
    assert "Path=/support/oauth/authorize" in login.headers["set-cookie"]
    done = browser.post("/support/oauth/authorize", data={**{k: hidden(login.text, k) for k in (*form, "ticket")}, "step": "consent", "decision": "allow"})
    code = code_of(done)
    issuer = issuer_of(e, "/support")                                       # what a client discovers behind the prefix
    assert issuer == pub and redirect_query(done)["iss"] == [issuer]
    prefixed = httpx.Client(base_url=f"http://127.0.0.1:{e.port}/support", transport=StripPrefix("/support"))
    denied, _ = authorize(e, client["client_id"], challenge, e.token_for(OP_ALICE), decision="deny", c=prefixed, resource=pub + "/mcp")
    qs = redirect_query(denied)
    assert qs["error"] == ["access_denied"] and qs["iss"] == [issuer]
    tok = httpx.post(f"{e.base}/oauth/token", data={"grant_type": "authorization_code", "client_id": client["client_id"], "code": code,
                                                    "redirect_uri": CB, "code_verifier": verifier, "resource": pub + "/mcp"})
    assert tok.status_code == 200, tok.text
    assert mcp(e, tok.json()["access_token"]).status_code == 200


def test_prefixed_public_url_serves_the_rfc_path_suffixed_metadata(env_factory):
    pub = "http://proxy.example/support"
    e = env_factory(settings={"public_url": pub})
    as_meta = httpx.get(e.base + "/.well-known/oauth-authorization-server/support")
    assert as_meta.status_code == 200 and as_meta.json()["issuer"] == pub
    assert as_meta.json()["authorization_endpoint"] == pub + "/oauth/authorize"
    rs_meta = httpx.get(e.base + "/.well-known/oauth-protected-resource/support/mcp")
    assert rs_meta.status_code == 200 and rs_meta.json() == {"resource": pub + "/mcp", "authorization_servers": [pub], "bearer_methods_supported": ["header"]}
    for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-authorization-server"):
        assert httpx.get(e.base + path).status_code == 200      # what the 401's resource_metadata (proxy-stripped) reaches
    for path in ("/.well-known/oauth-authorization-server/other", "/.well-known/oauth-protected-resource/other/mcp", "/.well-known/oauth-protected-resource/"):
        r = httpx.get(e.base + path)
        assert r.status_code == 404 and r.headers["cache-control"] == "no-store", path
    assert 'resource_metadata="http://proxy.example/support/.well-known/oauth-protected-resource"' in httpx.post(f"{e.base}/mcp", json=LIST_PCS).headers["www-authenticate"]


def test_unprefixed_public_url_has_no_path_suffixed_issuer_document(env):
    assert httpx.get(env.base + "/.well-known/oauth-authorization-server/support").status_code == 404


# -- network restriction, 401 pointer
def test_network_allow_list_guards_oauth_too(env_factory):
    import ipaddress
    e = env_factory(settings={"mcp_allowed_networks": (ipaddress.ip_network("10.9.0.0/16"),)})
    for method, path in (("GET", "/.well-known/oauth-protected-resource"), ("GET", "/.well-known/oauth-protected-resource/mcp"),
                         ("GET", "/.well-known/oauth-authorization-server"), ("POST", "/oauth/register"), ("GET", "/oauth/authorize"),
                         ("POST", "/oauth/authorize"), ("POST", "/oauth/token"), ("POST", "/oauth/revoke")):
        r = httpx.request(method, e.base + path)
        assert r.status_code == 403 and r.json() == {"error": "forbidden"}, path
    assert httpx.post(f"{e.base}/mcp", json=LIST_PCS).status_code == 403
    assert e.relay.auth.client_count() == 0


def test_network_allow_list_lets_a_listed_client_in(env_factory):
    import ipaddress
    e = env_factory(settings={"mcp_allowed_networks": (ipaddress.ip_network("127.0.0.0/8"),)})
    assert httpx.get(e.base + "/.well-known/oauth-authorization-server").status_code == 200


def test_every_oauth_answer_is_no_store(env):
    c = register(env)
    _, ch = pkce()
    answers = [httpx.get(env.base + "/.well-known/oauth-authorization-server"), httpx.get(env.base + "/oauth/authorize"),
               httpx.get(f"{env.base}/oauth/authorize", params=q(env, c["client_id"], ch)), httpx.post(env.base + "/oauth/register", json={}),
               httpx.post(env.base + "/oauth/token", data={}), httpx.post(env.base + "/oauth/revoke", data={}),
               httpx.get(f"{env.base}/oauth/authorize", params=q(env, c["client_id"], ch, response_type="x")),
               httpx.post(env.base + "/oauth/authorize", data={})]
    assert all(a.headers["cache-control"] == "no-store" for a in answers), [a.url for a in answers if a.headers.get("cache-control") != "no-store"]


def test_401_points_at_the_resource_metadata(env):
    r = httpx.post(f"{env.base}/mcp", json=LIST_PCS)
    assert r.status_code == 401
    assert f'resource_metadata="{env.base}/.well-known/oauth-protected-resource"' in r.headers["www-authenticate"]
    meta = httpx.get(re.search(r'resource_metadata="([^"]+)"', r.headers["www-authenticate"]).group(1)).json()
    assert meta["resource"] == env.base + "/mcp"
