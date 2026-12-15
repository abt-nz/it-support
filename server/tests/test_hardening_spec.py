# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Hardening, written from the spec only: revocation ends sessions, OAuth authorize/register strictness, config validation."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import websockets

import conftest
from conftest import OP_ALICE, OP_BOB, run
from it_support.config import Settings
from test_multi_operator import more_members, two, until, sess  # noqa: F401  (more_members is an autouse fixture there)
from test_oauth import CB, get_tokens, mcp, pkce, q, register
from test_viewer import Viewer, attach, ticket_of

GRACE = 6.0  # "within the watchdog period" (watchdog_s=0.1 in the harness): generous upper bound


def tid_of(env, user):
    return env.relay.auth.static_login(env.token_for(user))[0]


async def bob_state(env, a, b, d):
    """Bob is attached with a viewer; return (viewer, resume_token, spare unused ticket)."""
    v = await attach(env, ticket_of(b))
    await v.wait(lambda: v.of("attached"))
    resume = v.of("attached")[0]["resume_token"]
    link = await env.tool("support_session_link", {"session_id": a["session_id"]}, user=OP_BOB)
    assert not link["isError"], link["text"]
    return v, resume, ticket_of(link["data"])


async def assert_bob_dropped(env, a, d, v, resume, spare):
    sid = a["session_id"]
    await until(lambda: [p for p in sess(env, sid).participants.values() if p.name == "Bob" and p.state == "left"], GRACE)
    await d.wait_for(lambda: any(x.get("reason") == "operator_revoked" for x in d.leaves), GRACE)
    assert "operator_revoked" in env.journal()
    # the viewer socket no longer delivers input to the PC
    before = len(d.inputs)
    try:
        await v.send({"t": "input", "ev": [{"k": "move", "x": 1, "y": 2}]})
    except websockets.ConnectionClosed:
        pass
    await asyncio.sleep(0.5)
    assert len(d.inputs) == before
    # resume token and ticket no longer attach
    for first in ({"t": "resume", "resume_token": resume}, {"t": "attach", "ticket": spare}):
        ws = await websockets.connect(f"{env.ws_base}/viewer/ws", max_size=None)
        await ws.send(json.dumps(first))
        x = Viewer(ws)
        await x.wait(lambda: x.closed.is_set())
        assert not x.of("attached"), first
    # Alice is untouched
    assert [p.name for p in sess(env, sid).live_participants()] == [conftest.MEMBERS[OP_ALICE]]


def test_disabling_an_operator_drops_the_participant(env):
    async def go():
        d, pc_id, a, b = await two(env)
        v, resume, spare = await bob_state(env, a, b, d)
        assert env.relay.auth.disable_operator(OP_BOB)
        await assert_bob_dropped(env, a, d, v, resume, spare)
        await d.close()
    run(go())


def test_revoking_the_opening_token_drops_the_participant(env):
    async def go():
        d, pc_id, a, b = await two(env)
        v, resume, spare = await bob_state(env, a, b, d)
        assert env.relay.auth.revoke_token(tid_of(env, OP_BOB))
        await assert_bob_dropped(env, a, d, v, resume, spare)
        await d.close()
    run(go())


def test_revoking_a_different_token_keeps_the_participant(env):
    async def go():
        d, pc_id, a, b = await two(env)
        v, resume, spare = await bob_state(env, a, b, d)
        other_id, _ = env.relay.auth.create_token(OP_BOB, "other")
        assert env.relay.auth.revoke_token(other_id)
        await asyncio.sleep(1.5)  # many watchdog periods
        s = sess(env, a["session_id"])
        assert sorted(p.name for p in s.live_participants()) == sorted(["Bob", conftest.MEMBERS[OP_ALICE]])
        assert not d.leaves and v.ws.close_code is None
        before = len(d.inputs)
        await v.send({"t": "input", "ev": [{"k": "move", "x": 3, "y": 4}]})
        await d.wait_for(lambda: len(d.inputs) > before)
        await d.close()
    run(go())


def test_oauth_access_token_dies_with_its_source_static_token(env):
    client, tokens = get_tokens(env, OP_ALICE)
    assert mcp(env, tokens["access_token"]).status_code == 200
    assert env.relay.auth.revoke_token(tid_of(env, OP_ALICE))
    assert mcp(env, tokens["access_token"]).status_code == 401


# ---- authorize / register
def _no_redirect(r):
    assert not 300 <= r.status_code < 400, (r.status_code, r.headers.get("location"))
    assert r.status_code in (200, 400), r.status_code


def test_authorize_refuses_response_type_token_without_redirect(env):
    c = register(env)
    _, ch = pkce()
    r = httpx.get(f"{env.base}/oauth/authorize", params=q(env, c["client_id"], ch, response_type="token"))
    _no_redirect(r)


def test_authorize_refuses_missing_code_challenge_without_redirect(env):
    c = register(env)
    p = q(env, c["client_id"], "x")
    del p["code_challenge"]
    _no_redirect(httpx.get(f"{env.base}/oauth/authorize", params=p))


def test_authorize_with_60_params_is_4xx_not_500(env):
    c = register(env)
    _, ch = pkce()
    p = q(env, c["client_id"], ch)
    p.update({f"x{i}": "1" for i in range(60)})
    r = httpx.get(f"{env.base}/oauth/authorize", params=p)
    assert 400 <= r.status_code < 500, r.status_code


@pytest.mark.parametrize("uri", ["https://сlaude.ai/cb", "https://claude⁄evil.example/cb", "https://claude.ai/a⁄b"])
def test_register_refuses_lookalike_uris(env, uri):
    r = httpx.post(f"{env.base}/oauth/register", json={"redirect_uris": [uri], "client_name": "x"})
    assert r.status_code == 400, (uri, r.status_code, r.text)


def test_register_accepts_punycode_host(env):
    r = httpx.post(f"{env.base}/oauth/register", json={"redirect_uris": ["https://xn--80ak6aa92e.com/cb"], "client_name": "x"})
    assert 200 <= r.status_code < 300, r.text


def test_register_accepts_client_secret_post(env):
    r = httpx.post(f"{env.base}/oauth/register", json={"redirect_uris": [CB], "client_name": "x", "token_endpoint_auth_method": "client_secret_post"})
    assert 200 <= r.status_code < 300, r.text


# ---- config
@pytest.mark.parametrize("bad", ["a" * 33, 'ab"c', "a'b", "a b"])
def test_bad_instance_id_is_a_config_error(bad):
    with pytest.raises(ValueError):
        Settings.from_env({"IT_SUPPORT_INSTANCE_ID": bad})


def test_good_instance_id():
    assert Settings.from_env({"IT_SUPPORT_INSTANCE_ID": "acme-1001"}).instance_id == "acme-1001"


def test_toml_empty_bot_url_loads_and_unknown_key_fails(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('bot_url = ""\n')
    Settings.from_env({"IT_SUPPORT_CONFIG": str(f)})
    f.write_text("foo = 1\n")
    with pytest.raises(ValueError):
        Settings.from_env({"IT_SUPPORT_CONFIG": str(f)})


def test_webhook_url_without_host_is_a_config_error():
    with pytest.raises(ValueError):
        Settings.from_env({"IT_SUPPORT_NOTIFY_WEBHOOK_URL": "https://"})
