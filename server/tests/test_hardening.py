# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Auth hardening: revocation ends what a credential opened (S1), trusted_proxies (S2), no redirects before login (S3), ASCII
redirect hosts (S4), log hygiene (S5), IPv6 rate keys and client eviction (S6), and the smaller review findings (R1-R8)."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import sqlite3
import time
from pathlib import Path

import httpx
import pytest
import websockets
from starlette.requests import Request
from starlette.routing import Match

import conftest
from conftest import OP_ALICE, OP_BOB, new_daemon, run
from it_support import clientip, viewer_ws
from it_support.auth.bearer import LOG_TEXT_MAX
from it_support.auth.oauth import redirect_uri_ok
from it_support.auth.store import AuthStore, Credential
from it_support.clientip import rate_key
from it_support.config import Settings
from it_support.notify import Notifier
from test_oauth_flow_spec import authorize as browser_authorize
from test_oauth_flow_spec import new_client, tokens
from test_viewer import attach, ticket_of

ROOT = Path(__file__).resolve().parents[2]


async def until(pred, timeout=30.0):
    # long on purpose: a stalled runner must not fail a test
    end = asyncio.get_running_loop().time() + timeout
    while not pred():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.03)


def sess(env, sid):
    return env.relay.sessions.get(sid)


def token_id_of(env, user) -> str:
    op = next(o for o in env.relay.auth.list_operators() if o["id"] == user)
    return op["tokens"][0]["id"]


async def two_operators(env, kind="manual", **dkw):
    d, pc_id = await new_daemon(env, **dkw)
    await d.connect()
    a = await env.tool("support_session_open", {"pc": pc_id, "purpose": "hardening", "kind": kind}, user=OP_ALICE)
    assert not a["isError"], a["text"]
    b = await env.tool("support_session_open", {"pc": pc_id, "purpose": "hardening", "kind": kind}, user=OP_BOB)
    assert not b["isError"], b["text"]
    return d, pc_id, a["data"]["session_id"]


def participant_of(env, sid, user):
    return next(p for p in sess(env, sid).participants.values() if p.operator.user_id == user)


# -- S1: a revoked credential ends what it opened ------------------------------------------------------------------
@pytest.fixture
def store(tmp_path):
    s = AuthStore(tmp_path / "auth.sqlite3")
    yield s
    s.close()


def test_credential_live_follows_token_grant_and_operator(store):
    op = store.create_operator("Ann")
    tid, tok = store.create_token(op.user_id)
    found = store.lookup(tok)
    assert found.credential == Credential(token_id=tid)
    assert store.credential_live(op.user_id, found.credential) and store.credential_live(op.user_id, None)
    issued = store.issue_tokens("itc_x", op.user_id, "r", tid)
    via_grant = store.lookup(issued.access_token)
    assert via_grant.credential.source_token_id == tid and via_grant.credential.grant_id
    assert store.credential_live(op.user_id, via_grant.credential)
    assert store.revoke_grant(via_grant.credential.grant_id)
    assert not store.credential_live(op.user_id, via_grant.credential) and store.credential_live(op.user_id, found.credential)
    again = store.lookup(store.issue_tokens("itc_x", op.user_id, "r", tid).access_token).credential
    assert store.credential_live(op.user_id, again)
    assert store.revoke_token(tid)  # the grant made with it dies too
    assert not store.credential_live(op.user_id, found.credential) and not store.credential_live(op.user_id, again)
    tid2, tok2 = store.create_token(op.user_id)
    c2 = store.lookup(tok2).credential
    assert store.disable_operator(op.user_id)
    assert not store.credential_live(op.user_id, c2) and not store.credential_live(op.user_id, None)


def test_revoking_a_token_drops_its_participant_and_its_viewer(env):
    async def go():
        d, pc_id, sid = await two_operators(env)
        link = await env.tool("support_session_link", {"session_id": sid}, user=OP_BOB)
        bob_v = await attach(env, ticket_of(link["data"]))
        await bob_v.wait(lambda: bob_v.of("attached"))
        resume = bob_v.of("attached")[0]["resume_token"]
        spare = ticket_of((await env.tool("support_session_link", {"session_id": sid}, user=OP_BOB))["data"])
        bob = participant_of(env, sid, OP_BOB)
        assert bob.credential == Credential(token_id=token_id_of(env, OP_BOB))
        assert env.relay.auth.revoke_token(token_id_of(env, OP_BOB))
        await until(lambda: bob.state == "left")
        await bob_v.wait(lambda: bob_v.closed.is_set())
        assert sess(env, sid).state == "active"  # Alice's place is untouched
        assert "PARTICIPANT_LEAVE" in env.journal() and "reason=operator_revoked" in env.journal()
        for attempt in ({"t": "attach", "ticket": spare}, {"t": "resume", "resume_token": resume}):
            ws = await websockets.connect(f"{env.ws_base}/viewer/ws")
            await ws.send(json.dumps(attempt))
            assert json.loads(await ws.recv())["reason"] == "bad_ticket"
            await ws.close()
        await d.close()
    run(go())


def test_disabling_the_last_operator_ends_the_session(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        a = (await env.tool("support_session_open", {"pc": pc_id, "purpose": "hardening"}))["data"]
        assert env.relay.auth.disable_operator(OP_ALICE)
        await until(lambda: sess(env, a["session_id"]).state == "ended")
        assert sess(env, a["session_id"]).end_reason == "operator_revoked"
        assert "SESSION_END" in env.journal() and "reason=operator_revoked" in env.journal()
        await d.close()
    run(go())


def test_the_liveness_check_refuses_a_revoked_participant_before_the_watchdog_runs(env_factory):
    env = env_factory(settings={"watchdog_s": 1000.0})

    async def go():
        d, pc_id, sid = await two_operators(env)
        ticket = ticket_of((await env.tool("support_session_link", {"session_id": sid}, user=OP_BOB))["data"])
        bob = participant_of(env, sid, OP_BOB)
        resume = bob.resume_token
        env.relay.auth.disable_operator(OP_BOB)
        assert bob.state == "active"  # no sweep yet
        mgr = env.relay.sessions
        got = await env.on_relay_loop(lambda: _consume(mgr, ticket, resume))
        assert got == (None, None)
        await env.on_relay_loop(lambda: mgr._drop_revoked(sess(env, sid)))
        assert bob.state == "left"
        await d.close()
    run(go())


async def _consume(mgr, ticket, resume):
    return mgr.consume_ticket(ticket), mgr.by_resume(resume)


def test_an_oauth_grant_participant_dies_with_its_grant_and_with_its_source_token(env):
    async def go():
        cid = new_client(env)
        d, pc_id = await new_daemon(env)
        await d.connect()
        for how in ("grant", "source"):
            t = await asyncio.to_thread(tokens, env, cid, OP_ALICE)
            async with httpx.AsyncClient(timeout=30) as c:
                r = await c.post(f"{env.base}/mcp", headers={"Authorization": f"Bearer {t['access_token']}"}, json={
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "support_session_open", "arguments": {"pc": pc_id, "purpose": "oauth"}}})
            res = r.json()["result"]
            assert not res["isError"], res
            sid = json.loads(res["content"][0]["text"])["session_id"]
            p = sess(env, sid).opener
            assert p.credential.grant_id and p.credential.source_token_id == token_id_of(env, OP_ALICE)
            if how == "grant":
                assert env.relay.auth.revoke_grant(p.credential.grant_id)
            else:
                assert env.relay.auth.revoke_token(p.credential.source_token_id)
            await until(lambda: sess(env, sid).state == "ended")
            assert sess(env, sid).end_reason == "operator_revoked"
            if how == "grant":
                await asyncio.sleep(0.1)
        await d.close()
    run(go())


def test_a_dropped_participants_input_is_not_forwarded(env):
    async def go():
        d, pc_id, sid = await two_operators(env)
        link = await env.tool("support_session_link", {"session_id": sid}, user=OP_BOB)
        v = await attach(env, ticket_of(link["data"]))
        await v.wait(lambda: v.of("attached"))
        s, bob = sess(env, sid), participant_of(env, sid, OP_BOB)
        viewer = next(iter(bob.viewers))
        ev = [{"k": "move", "x": 1, "y": 2}]
        await v.send({"t": "input", "ev": ev})
        await d.wait_for(lambda: d.inputs == ev)
        bob.state = "left"  # dropped; the viewer object is still around
        await env.on_relay_loop(lambda: viewer_ws._on_message(env.relay, s, viewer, {}, {"t": "input", "ev": [{"k": "move", "x": 9, "y": 9}]}))
        await asyncio.sleep(0.2)
        assert d.inputs == ev
        await d.close()
    run(go())


# -- S2: trusted_proxies --------------------------------------------------------------------------------------------
def _request(peer: str, xff: str | None = None) -> Request:
    headers = [(b"x-forwarded-for", xff.encode())] if xff else []
    return Request({"type": "http", "method": "GET", "path": "/", "headers": headers, "client": (peer, 1234), "query_string": b""})


def test_untrusted_peer_sending_xff_warns_once(caplog, monkeypatch):
    monkeypatch.setattr(clientip, "_warned_untrusted_xff", False)
    with caplog.at_level(logging.WARNING, logger="support"):
        assert clientip.client_ip(_request("10.0.0.5", "1.2.3.4")) == "10.0.0.5"
        assert clientip.client_ip(_request("10.0.0.6", "1.2.3.5")) == "10.0.0.6"
        assert clientip.client_ip(_request("10.0.0.7")) == "10.0.0.7"
    warns = [r for r in caplog.records if "X-Forwarded-For" in r.getMessage()]
    assert len(warns) == 1 and "trusted_proxies" in warns[0].getMessage()


def test_trusted_peer_sending_xff_does_not_warn(caplog, monkeypatch):
    monkeypatch.setattr(clientip, "_warned_untrusted_xff", False)
    from it_support.config import parse_networks
    nets = parse_networks("10.0.0.0/8")
    with caplog.at_level(logging.WARNING, logger="support"):
        assert clientip.client_ip(_request("10.0.0.5", "1.2.3.4"), nets) == "1.2.3.4"
    assert not [r for r in caplog.records if "X-Forwarded-For" in r.getMessage()]


@pytest.mark.parametrize("public_url,proxies,warns", [("https://support.example.com", (), True), ("https://support.example.com", ("10.0.0.0/8",), False),
                                                     ("http://127.0.0.1:8130", (), False), ("", (), False)])
def test_startup_warns_for_https_without_trusted_proxies(tmp_path, caplog, public_url, proxies, warns):
    from it_support import app as srv
    from it_support.config import parse_networks

    async def go():
        relay = srv.Relay(Settings(public_url=public_url, trusted_proxies=parse_networks(list(proxies)), data_dir=tmp_path / "d", storage_dir=tmp_path / "s",
                                   dist_dir=tmp_path / "x"), recorder_factory=conftest.FakeRecorder)
        try:
            with caplog.at_level(logging.WARNING, logger="support"):
                await relay.startup()
            await relay.sessions.stop()
        finally:
            await relay.shutdown()
    run(go())
    assert bool([r for r in caplog.records if "trusted_proxies is empty" in r.getMessage()]) is warns


def test_example_config_says_trusted_proxies_is_required_behind_a_proxy():
    example = (ROOT / "deploy/config.example.toml").read_text()
    assert "MUST be set when the relay runs behind a reverse proxy" in example and "overwrite (or append to)" in example


# -- S3 / S4 / R2 / R3: the OAuth endpoints -------------------------------------------------------------------------
def _register(env, **meta) -> httpx.Response:
    return httpx.post(f"{env.base}/oauth/register", json={"redirect_uris": ["http://127.0.0.1:9/cb"], **meta})


def test_post_errors_before_login_are_pages_and_only_login_decisions_redirect(env):
    from test_oauth_flow_spec import authz_params, hidden
    cid = new_client(env)
    with httpx.Client(base_url=env.base) as b:
        page = b.get("/oauth/authorize", params=authz_params(cid))
        f = hidden(page.text)
        f.update(step="login", token=env.token_for(OP_ALICE), response_type="token")  # tampered after the page was served
        r = b.post("/oauth/authorize", data=f)
        assert r.status_code == 400 and "location" not in r.headers
        f["response_type"] = "code"
        consent = b.post("/oauth/authorize", data=f)
        assert consent.status_code == 200
    denied = browser_authorize(env, cid, decision="deny")
    assert denied.status_code == 303 and "error=access_denied" in denied.headers["location"]
    allowed = browser_authorize(env, cid)
    assert allowed.status_code == 303 and "code=" in allowed.headers["location"]


@pytest.mark.parametrize("uri,ok", [
    ("https://example.com/cb", True), ("https://sub-domain.example.co.uk:8443/cb?x=1", True), ("https://xn--e1afmkfd.xn--p1ai/cb", True),
    ("http://[::1]:8000/cb", True), ("https://[2001:db8::1]/cb", True), ("http://127.0.0.1:1/cb", True), ("http://localhost/cb", True),
    ("https://пример.рф/cb", False), ("https://exаmple.com/cb", False), ("https://ｅxample.com/cb", False), ("https://a_b.example/cb", False),
    ("https://a..b/cb", False), ("https://-a.example/cb", False), ("https://example.com./cb", False), ("https://[2001:db8::zz]/cb", False),
    ("https://ex ample.com/cb", False), ("http://example.com/cb", False), ("https://user@example.com/cb", False)])
def test_redirect_uri_hosts_are_ascii(uri, ok):
    assert redirect_uri_ok(uri) is ok


def test_registration_refuses_an_idn_host_and_the_login_page_shows_the_host(env):
    assert _register(env, redirect_uris=["https://пример.рф/cb"]).status_code == 400
    from test_oauth_flow_spec import authz_params
    c = httpx.post(f"{env.base}/oauth/register", json={"redirect_uris": ["https://app.example.org:8443/cb"]}).json()
    r = httpx.get(f"{env.base}/oauth/authorize", params=authz_params(c["client_id"], redirect_uri="https://app.example.org:8443/cb"))
    assert r.status_code == 200 and "<b>app.example.org:8443</b>" in r.text


def test_too_many_query_fields_is_a_400_page_not_a_500(env):
    cid = new_client(env)
    r = httpx.get(f"{env.base}/oauth/authorize", params={"client_id": cid, **{f"p{i}": "1" for i in range(80)}})
    assert r.status_code == 400 and "text/html" in r.headers["content-type"]
    r = httpx.post(f"{env.base}/oauth/authorize", data={f"p{i}": "1" for i in range(80)})
    assert r.status_code == 400


@pytest.mark.parametrize("method", ["client_secret_post", "client_secret_basic", "none"])
def test_registration_accepts_secret_based_methods_as_public_clients(env, method):
    r = _register(env, token_endpoint_auth_method=method, grant_types=["authorization_code", "refresh_token"], response_types=["code"])
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["token_endpoint_auth_method"] == "none" and "client_secret" not in body
    md = httpx.get(f"{env.base}/.well-known/oauth-authorization-server").json()
    assert md["code_challenge_methods_supported"] == ["S256"]  # PKCE stays required


def test_registration_still_refuses_unknown_methods(env):
    assert _register(env, token_endpoint_auth_method="private_key_jwt").status_code == 400
    assert _register(env, token_endpoint_auth_method=["none"]).status_code == 400


# -- S5: log hygiene ------------------------------------------------------------------------------------------------
def test_network_refusal_logs_the_path_escaped_and_capped(env_factory, caplog):
    from it_support.config import parse_networks
    env = env_factory(settings={"mcp_allowed_networks": parse_networks("203.0.113.0/24")})
    with caplog.at_level(logging.INFO, logger="support"):
        r = httpx.get(f"{env.base}/.well-known/oauth-protected-resource/FORGED%0d%1b[31m" + "a" * 500)
    assert r.status_code == 403, r.text
    lines = [x.getMessage() for x in caplog.records if "outside mcp_allowed_networks" in x.getMessage()]
    assert len(lines) == 1
    line = lines[0]
    assert "\n" not in line and "\r" not in line and "\x1b" not in line and "FORGED" in line and "\\x1b[31m" in line and len(line) < 400
    audits = [json.loads(x.getMessage()) for x in caplog.records if x.name == "support.audit"]
    refused = [a for a in audits if a["event"] == "mcp_network_refused"]
    assert len(refused) == 1
    assert refused[0]["path"].startswith("/.well-known/oauth-protected-resource/FORGED") and len(refused[0]["path"]) == LOG_TEXT_MAX


# -- S6: IPv6 /64 and client eviction -------------------------------------------------------------------------------
def test_rate_key():
    assert rate_key("203.0.113.9") == "203.0.113.9" and rate_key("::ffff:203.0.113.9") == "203.0.113.9"
    assert rate_key("2001:db8:1:2:3:4:5:6") == rate_key("2001:db8:1:2:ffff::1") == "2001:db8:1:2::/64"
    assert rate_key("2001:db8:1:3::1") != rate_key("2001:db8:1:2::1")
    assert rate_key("garbage") == "garbage"


def test_register_limiter_counts_an_ipv6_64_together(env_factory):
    from it_support.config import parse_networks
    env = env_factory(settings={"oauth_register_per_hour": 2, "trusted_proxies": parse_networks("127.0.0.1")})

    def reg(xff):
        return httpx.post(f"{env.base}/oauth/register", headers={"X-Forwarded-For": xff}, json={"redirect_uris": ["http://127.0.0.1:9/cb"]}).status_code

    assert [reg("2001:db8:0:1::1"), reg("2001:db8:0:1:aaaa::2"), reg("2001:db8:0:1:bbbb::3")] == [201, 201, 429]
    assert reg("2001:db8:0:2::1") == 201  # another /64
    assert [reg("198.51.100.1"), reg("198.51.100.1"), reg("198.51.100.1")] == [201, 201, 429]


# -- R1, R5, R6: config ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("value", ["abc", "A1", "1", "a.b_c-d", "1901", "x" * 32])
def test_instance_id_accepts(value):
    assert Settings.from_env({"IT_SUPPORT_INSTANCE_ID": value}).instance_id == value


@pytest.mark.parametrize("value", ["x" * 33, "-a", ".a", "_a", "a b", "a/b", "a\\b", "a:b", "a\"b", "a%b", "ä", "漢", "a\nb", "a;b", "a&b", "a$b"])
def test_instance_id_refuses(value):
    with pytest.raises(ValueError, match=r"instance_id \(IT_SUPPORT_INSTANCE_ID\)"):
        Settings.from_env({"IT_SUPPORT_INSTANCE_ID": value})


def test_instance_id_from_a_file_is_checked_too(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('instance_id = "a b"\n')
    with pytest.raises(ValueError, match="instance_id"):
        Settings.from_env({"IT_SUPPORT_CONFIG": str(f)})


def test_bot_url_is_a_deprecated_key_and_other_unknown_keys_still_fail(tmp_path, caplog):
    f = tmp_path / "c.toml"
    f.write_text('bot_url = "http://bot:8080"\ninstance_id = "7"\n')
    with caplog.at_level(logging.WARNING):
        s = Settings.from_env({"IT_SUPPORT_CONFIG": str(f)})
    assert s.instance_id == "7"
    assert any("bot_url" in r.getMessage() and "removed" in r.getMessage() for r in caplog.records)
    f.write_text('bot_url = "x"\nmystery = 1\n')
    with pytest.raises(ValueError, match="unknown setting 'mystery'"):
        Settings.from_env({"IT_SUPPORT_CONFIG": str(f)})


@pytest.mark.parametrize("url", ["https://hooks.example.com/it-support", "http://127.0.0.1:9000/x", "HTTPS://Hooks.example.com", "http://[::1]:80/x"])
def test_webhook_url_accepts(url):
    assert Settings.from_env({"IT_SUPPORT_NOTIFY_WEBHOOK_URL": url}).notify_webhook_url == url


@pytest.mark.parametrize("url", ["http://", "https://", "https:///path", "http:///", "ftp://host/x", "hooks.example.com/x", "//hooks.example.com", "https://host:99999/x",
                                 "https://ho st/x", "http://:80/x", "javascript:alert(1)", "https:host"])
def test_webhook_url_refuses(url):
    with pytest.raises(ValueError, match="notify_webhook_url"):
        Settings.from_env({"IT_SUPPORT_NOTIFY_WEBHOOK_URL": url})


def test_webhook_url_is_validated_on_the_value_the_notifier_uses(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('notify_webhook_url = "  https://hooks.example.com/x  "\n')
    s = Settings.from_env({"IT_SUPPORT_CONFIG": str(f)})
    assert s.notify_webhook_url == "https://hooks.example.com/x"
    assert Notifier(s.notify_webhook_url)._url == Notifier("  https://hooks.example.com/x  ")._url == s.notify_webhook_url
    f.write_text('notify_webhook_url = "   "\n')
    assert Settings.from_env({"IT_SUPPORT_CONFIG": str(f)}).notify_webhook_url == ""  # blank = disabled, as for the Notifier


# -- R4: the auth store fails ----------------------------------------------------------------------------------------
def test_a_sqlite_error_on_the_mcp_auth_path_is_a_503_json(env, monkeypatch):
    def boom(token):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(env.relay.auth, "lookup", boom)
    r = httpx.post(f"{env.base}/mcp", headers=env.headers(), json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 503 and r.headers["content-type"].startswith("application/json")
    assert r.json()["error"] == "auth_unavailable" and "www-authenticate" not in r.headers and r.headers["retry-after"]
    assert "Traceback" not in r.text and "locked" not in r.text


def test_a_failing_credential_check_never_admits_a_viewer_and_never_kills_the_watchdog(env, monkeypatch):
    async def go():
        d, pc_id, sid = await two_operators(env)
        ticket = ticket_of((await env.tool("support_session_link", {"session_id": sid}, user=OP_BOB))["data"])

        def boom(*a):
            raise sqlite3.OperationalError("disk I/O error")
        monkeypatch.setattr(env.relay.auth, "credential_live", boom)
        v = await attach(env, ticket)
        await v.wait(lambda: v.closed.is_set())
        assert v.of("error")[0]["reason"] == "bad_ticket"  # fail closed
        await asyncio.sleep(0.5)  # several sweeps with the failing store: both participants stay, the watchdog lives
        assert sess(env, sid).state == "active" and len(sess(env, sid).live_participants()) == 2
        await d.close()
    run(go())


# -- R7, R8: docs -----------------------------------------------------------------------------------------------------
def test_protocol_md_describes_the_current_storage_and_identity():
    text = (ROOT / "PROTOCOL.md").read_text()
    assert "/data/" not in text and "/data/support.sqlite3" not in text
    assert not re.search(r"bot_url|telegram", text, re.I)  # the removed chat bot; the operator bot of the support requests is documented ("Operator bot")
    for needle in ("IT_SUPPORT_DATA_DIR", "IT_SUPPORT_STORAGE_DIR", "IT_SUPPORT_DIST_DIR", "https://abt.nz/it-support/en/docs/notifications/", "bearer token", "operator_revoked"):
        assert needle in text, needle


# -- the relay serves none of FastAPI's default pages --------------------------------------------------------------
DEFAULT_PAGES = ("/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json")


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("path", DEFAULT_PAGES)
def test_a_default_page_answers_like_an_unknown_path(env, method, path):
    unknown = httpx.request(method, f"{env.base}/no-such-page")
    r = httpx.request(method, env.base + path)
    assert unknown.status_code == 404
    assert (r.status_code, r.headers.get("content-type"), r.content) == (404, unknown.headers.get("content-type"), unknown.content)
    for listed in ("/enroll", "/healthz", "/mcp", "/tunnel"):
        assert listed not in r.text


def _routes_answering(env, method: str, path: str) -> list:
    """The app's routes whose path is `path`, whatever their method (included routers too)."""
    scope = {"type": "http", "method": method, "path": path, "root_path": "", "headers": [], "query_string": b""}
    return [route for route in env.app.routes if route.matches(scope)[0] is not Match.NONE]


def test_no_route_of_the_app_has_the_path_of_a_default_page(env):
    assert _routes_answering(env, "GET", "/healthz")  # the lookup itself finds a route that exists
    assert {path: _routes_answering(env, "GET", path) for path in DEFAULT_PAGES} == {path: [] for path in DEFAULT_PAGES}


def test_healthz_still_answers_beside_the_missing_pages(env):
    assert httpx.get(f"{env.base}/healthz").status_code == 200
