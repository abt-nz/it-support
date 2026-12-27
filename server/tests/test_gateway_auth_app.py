# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The relay app under gateway identity (real uvicorn through ``env_factory``): which authentication a request gets in each ``auth_modes``
(fail closed), mixed credentials, what a signature alone may do, the identity-required refusals, bearer behaviour unchanged.

What a VERIFIED gateway identity does (tools/call, push, resources, POST /bot/reply) in its own pool: test_gateway_pools.py."""
from __future__ import annotations

import hashlib
import json
import logging
import time

import httpx
import pytest

from conftest import OP_ALICE, run
from gw_helpers import ALICE, BOB, Gateway
from it_support.auth import gate
from it_support.auth.principal import KIND_BEARER, KIND_DELEGATED, KIND_OPERATOR, Principal
from it_support.config import parse_networks

GW = Gateway()
OTHER = Gateway(seed=bytes(range(100, 132)))
BOT_TOKEN = "bot-" + "k" * 40
ADMIN = "adm-" + "q" * 40
ADMIN_HASH = hashlib.sha256(ADMIN.encode()).hexdigest()
LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
PING = {"jsonrpc": "2.0", "id": 3, "method": "ping"}
CALL = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "support_list_pcs", "arguments": {}}}
HOOK_URL = {"notify_webhook_url": "http://hook/notify"}
GATEWAY_CHALLENGE = 'Gateway-Identity realm="it-support"'  # every 401 of the gate: not Bearer, no resource_metadata


def body_of(payload) -> bytes:
    return json.dumps(payload, separators=(",", ":")).encode()


def make_env(env_factory, modes: str, **extra):
    return env_factory(settings={"auth_modes": modes, "identity_pubkeys": GW.pub_b64, **extra})


def post(env, payload=None, *, headers=None, path="/mcp", raw: bytes | None = None) -> httpx.Response:
    return httpx.post(f"{env.base}{path}", content=raw if raw is not None else body_of(payload), timeout=10,
                      headers=headers if isinstance(headers, list) else {"Content-Type": "application/json", **(headers or {})})


def gpost(env, payload, *, path="/mcp", token=None, extra=None, **kw) -> httpx.Response:
    """A signed POST (the gateway's way); ``extra`` headers are added unsigned."""
    raw = body_of(payload)
    h = GW.signed("POST", path, raw, token=token, **kw)
    return post(env, headers={**h, **(extra or {})}, path=path, raw=raw)


def bearer(env, user=OP_ALICE) -> dict:
    return {"Authorization": f"Bearer {env.token_for(user)}", "Content-Type": "application/json"}


def message(r: httpx.Response) -> str:
    j = r.json()
    return j["error"]["message"] if isinstance(j.get("error"), dict) else f"{j.get('error')}: {j.get('error_description', '')}"


def refused(r: httpx.Response, status: int, what: str) -> None:
    assert r.status_code == status and what in message(r), (r.status_code, r.text)
    assert r.headers["cache-control"] == "no-store"
    assert r.headers.get("www-authenticate") == (GATEWAY_CHALLENGE if status == 401 else None), r.headers


def tool_names(r: httpx.Response) -> list[str]:
    return sorted(t["name"] for t in r.json()["result"]["tools"])


# ============================================================ mode bearer (the default): nothing changes, gateway headers are refused
def test_the_default_mode_is_bearer(env):
    assert env.settings.auth_mode_set == ("bearer",)
    r = post(env, LIST, headers=bearer(env))
    assert r.status_code == 200 and "support_list_pcs" in tool_names(r)


@pytest.mark.parametrize("header", ["X-ABT-Gateway-Signature", "X-ABT-Delegated-Token", "X-ABT-Identity-Token"])
def test_mode_bearer_refuses_every_gateway_header_even_a_valid_one(env_factory, header):
    env = make_env(env_factory, "bearer")
    for headers in ({header: "anything"}, {**bearer(env), header: "anything"}):
        r = post(env, LIST, headers=headers)
        refused(r, 403, "mode_disabled")
    signed = gpost(env, LIST)  # a perfectly valid signature changes nothing: the mode refuses it
    refused(signed, 403, "mode_disabled")


def test_mode_bearer_refuses_gateway_headers_on_every_route(env_factory):
    env = make_env(env_factory, "bearer", bot_token=BOT_TOKEN, **HOOK_URL)
    sig = GW.signed("GET", "/mcp", b"")
    tok = {"X-ABT-Identity-Token": GW.operator()}
    for resp in (httpx.get(f"{env.base}/mcp", headers={**sig, "Accept": "text/event-stream"}), httpx.delete(f"{env.base}/mcp", headers=tok),
                 httpx.post(f"{env.base}/bot/reply", content=b"{}", headers={**tok, "Authorization": f"Bearer {BOT_TOKEN}"}),
                 httpx.post(f"{env.base}/bot/reply", content=b"{}", headers=tok), httpx.post(f"{env.base}/", content=body_of(LIST), headers=tok)):
        refused(resp, 403, "mode_disabled")


def test_identity_headers_alone_are_not_credentials(env):
    """X-ABT-User-Id and friends without a gateway header: the bearer path, and they change nothing."""
    ids = GW.identity_headers(BOB)
    assert post(env, LIST, headers={**bearer(env), **ids}).status_code == 200
    r = post(env, LIST, headers=ids)
    assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Bearer")


def test_bearer_calls_a_tool_in_every_mode_that_has_bearer(env_factory):
    for modes in ("bearer", "bearer,gateway"):
        env = make_env(env_factory, modes)
        r = run(env.tool("support_list_pcs", {}))
        assert r["isError"] is False and r["data"] is not None, (modes, r)


def test_bearer_initialize_still_opens_a_session(env_factory):
    for modes in ("bearer", "bearer,gateway"):
        env = make_env(env_factory, modes)
        r = post(env, INIT, headers=bearer(env))
        assert r.status_code == 200 and r.headers["mcp-session-id"], modes


def test_a_bad_bearer_is_401_with_a_challenge_in_modes_that_have_bearer(env_factory):
    for modes in ("bearer", "bearer,gateway"):
        env = make_env(env_factory, modes)
        r = post(env, LIST, headers={"Authorization": "Bearer its_" + "x" * 43})
        assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Bearer"), modes
        assert post(env, LIST).status_code == 401


# ============================================================ mode bearer,gateway
def test_a_signature_alone_serves_tools_list_initialize_ping_and_notifications(env_factory):
    env = make_env(env_factory, "bearer,gateway")
    expected = tool_names(post(env, LIST, headers=bearer(env)))
    for path in ("/mcp", "/"):
        r = gpost(env, LIST, path=path)
        assert r.status_code == 200 and tool_names(r) == expected, path
        r = gpost(env, PING, path=path)
        assert r.status_code == 200 and r.json()["result"] == {}
        assert gpost(env, {"jsonrpc": "2.0", "method": "notifications/initialized"}, path=path).status_code == 202


def test_a_signed_initialize_is_stateless(env_factory):
    env = make_env(env_factory, "bearer,gateway")
    r = gpost(env, INIT)
    assert r.status_code == 200 and "mcp-session-id" not in r.headers
    assert r.json()["result"]["protocolVersion"] and "tools" in r.json()["result"]["capabilities"]
    assert env.relay.mcp_push.by_id == {}  # no push session, no principal


def test_tools_list_is_the_same_for_every_user(env_factory):
    env = make_env(env_factory, "gateway")
    a = tool_names(gpost(env, LIST, user=ALICE))
    b = tool_names(gpost(env, LIST, user=BOB, company="c0c0c0c0-0000-4000-8000-000000000002"))
    assert a == b and a


def test_both_credentials_are_refused_not_preferred(env_factory):
    env = make_env(env_factory, "bearer,gateway")
    for good_bearer in (bearer(env), {"Authorization": "Bearer its_" + "x" * 43}):
        r = gpost(env, LIST, extra={"Authorization": good_bearer["Authorization"]})  # a valid signature and a bearer token
        refused(r, 400, "mixed_credentials")
        r = post(env, LIST, headers={**good_bearer, "X-ABT-Gateway-Signature": "garbage"})  # a broken signature and a valid bearer: no fallback
        refused(r, 400, "mixed_credentials")
    for header in ("X-ABT-Delegated-Token", "X-ABT-Identity-Token"):
        r = post(env, LIST, headers={**bearer(env), header: GW.operator()})
        refused(r, 400, "mixed_credentials")


def test_a_failed_gateway_check_never_falls_back_to_bearer(env_factory):
    env = make_env(env_factory, "bearer,gateway")
    for headers in ({"X-ABT-Gateway-Signature": "garbage"}, {"X-ABT-Delegated-Token": "garbage"}, {"X-ABT-Identity-Token": "garbage"},
                    {"X-ABT-Gateway-Signature": ""}, {"X-ABT-Identity-Token": ""}):
        r = post(env, LIST, headers=headers)
        assert r.status_code == 401 and message(r).startswith("gateway_identity_refused"), (headers, r.text)
        assert r.headers["www-authenticate"] == GATEWAY_CHALLENGE  # not the bearer challenge: it was never a bearer request


@pytest.mark.parametrize("mutate,status,reason", [
    (lambda h, raw: (h, raw + b" "), 401, "bad_signature"),                                            # body changed after signing
    (lambda h, raw: ({**h, "X-ABT-User-Id": BOB}, raw), 401, "bad_signature"),                         # a signed header changed
    (lambda h, raw: ({**h, "X-ABT-Project-Num": "9999"}, raw), 401, "bad_signature"),
    (lambda h, raw: (h, raw), 200, None),
])
def test_signature_failures_over_http(env_factory, mutate, status, reason):
    env = make_env(env_factory, "bearer,gateway")
    raw = body_of(LIST)
    h, raw = mutate(GW.signed("POST", "/mcp", raw), raw)
    r = post(env, headers=h, raw=raw)
    assert r.status_code == status
    if reason:
        assert reason in message(r)


def test_wrong_project_unknown_key_and_stale_timestamps_over_http(env_factory):
    env = make_env(env_factory, "bearer,gateway")
    raw = body_of(LIST)
    # an old timestamp is older than this process too: the floor answers first (the plain "expired" is covered with a controlled clock in the unit tests)
    cases = [(GW.signed("POST", "/mcp", raw, project="9999"), "wrong_project"), (OTHER.signed("POST", "/mcp", raw), "unknown_key"),
             (GW.signed("POST", "/mcp", raw, ts=int(time.time()) - 3600), "before_start"), (GW.signed("POST", "/mcp", raw, ts=int(time.time()) + 3600), "future")]
    for h, why in cases:
        r = post(env, headers=h, raw=raw)
        assert r.status_code == 401 and why in message(r), (why, r.text)


def test_a_timestamp_from_before_the_process_started_is_refused(env_factory):
    from it_support.auth import gateway_identity as gi
    env = make_env(env_factory, "bearer,gateway", identity_skew_s=300)
    raw = body_of(LIST)
    r = post(env, headers=GW.signed("POST", "/mcp", raw, ts=gi._PROCESS_START - 5), raw=raw)
    assert r.status_code == 401 and "before_start" in message(r)


def test_a_replayed_request_is_refused_over_http(env_factory):
    env = make_env(env_factory, "bearer,gateway")
    raw = body_of(LIST)
    h = GW.signed("POST", "/mcp", raw)
    assert post(env, headers=h, raw=raw).status_code == 200
    r = post(env, headers=h, raw=raw)
    assert r.status_code == 401 and "replay" in message(r)


def test_a_duplicate_signed_header_is_refused_over_http(env_factory):
    env = make_env(env_factory, "bearer,gateway")
    raw = body_of(LIST)
    h = GW.signed("POST", "/mcp", raw)
    pairs = [("Content-Type", "application/json"), *h.items(), ("X-ABT-User-Id", BOB)]
    r = httpx.post(f"{env.base}/mcp", content=raw, headers=pairs, timeout=10)
    assert r.status_code == 401 and "duplicate_header" in message(r)
    pairs = [("Content-Type", "application/json"), *h.items(), ("X-ABT-Gateway-Signature", h["X-ABT-Gateway-Signature"])]
    r = httpx.post(f"{env.base}/mcp", content=raw, headers=pairs, timeout=10)
    assert r.status_code == 401 and "duplicate_header" in message(r)


def test_the_path_that_was_signed_is_the_path_that_is_served(env_factory):
    env = make_env(env_factory, "bearer,gateway")
    raw = body_of(LIST)
    r = post(env, headers=GW.signed("POST", "/", raw), raw=raw, path="/mcp")  # signed for /, sent to /mcp
    assert r.status_code == 401 and "bad_signature" in message(r)
    r = post(env, headers=GW.signed("POST", "/mcp", raw), raw=raw, path="/")  # and the other way round
    assert r.status_code == 401 and "bad_signature" in message(r)
    assert post(env, headers=GW.signed("POST", "/", raw), raw=raw, path="/").status_code == 200
    assert post(env, headers=GW.signed("POST", "/mcp", raw), raw=raw, path="/mcp").status_code == 200


def test_the_query_string_is_not_part_of_the_signed_path(env_factory):
    env = make_env(env_factory, "bearer,gateway")
    raw = body_of(LIST)
    r = httpx.post(f"{env.base}/mcp?x=1", content=raw, headers={**GW.signed("POST", "/mcp", raw), "Content-Type": "application/json"}, timeout=10)
    assert r.status_code == 200


def test_the_body_is_verified_before_it_is_parsed(env_factory):
    env = make_env(env_factory, "bearer,gateway")
    for junk in (b"{not json", b"", b"[1,2]"):
        r = post(env, headers={"X-ABT-Gateway-Signature": "garbage"}, raw=junk)
        assert r.status_code == 401 and "malformed_signature" in message(r), junk  # a forger learns nothing about the parser
    raw = b"{not json"  # correctly signed junk: now it is a parse error
    r = post(env, headers=GW.signed("POST", "/mcp", raw), raw=raw)
    assert r.status_code == 400 and r.json()["error"]["code"] == -32700


# -- tools/call: the delegated token (identity_required)
def identity_required(r: httpx.Response, why: str) -> None:
    assert r.status_code == 401 and message(r).startswith(f"identity_required: {why}"), (r.status_code, r.text)
    assert r.headers["www-authenticate"] == GATEWAY_CHALLENGE


def test_tools_call_without_a_delegated_token_is_identity_required(env_factory):
    env = make_env(env_factory, "gateway")
    identity_required(gpost(env, CALL), "missing_token")


def test_tools_call_with_an_empty_or_malformed_agent_id_is_identity_required(env_factory):
    env = make_env(env_factory, "gateway")
    for agent in ("", " ", "a b", "x" * 129, "-a"):
        c = GW.claims("delegated", agent_id=agent)
        r = gpost(env, CALL, token=GW.token_from_bytes(json.dumps(c, sort_keys=True, separators=(",", ":")).encode()))
        identity_required(r, "agent_id_missing")
    identity_required(gpost(env, CALL, token=GW.delegated(agent_id=None)), "bad_claims")  # no agent_id claim at all


def test_tools_call_never_reads_the_agent_from_a_header_or_an_argument(env_factory):
    env = make_env(env_factory, "gateway")
    call = {**CALL, "params": {"name": "support_list_pcs", "arguments": {"agent_id": "pool-A"}}}
    r = gpost(env, call, token=GW.delegated(agent_id=""), extra={"X-ABT-Agent-Id": "pool-A"})
    identity_required(r, "agent_id_missing")
    r = post(env, headers=GW.signed("POST", "/mcp", body_of(call)) | {"X-ABT-Agent": "pool-A"}, raw=body_of(call))  # X-ABT-Agent is signed: tampering is bad_signature
    assert r.status_code == 401


def test_tools_call_token_must_match_the_signed_user_and_company(env_factory):
    env = make_env(env_factory, "gateway")
    identity_required(gpost(env, CALL, token=GW.delegated(user=BOB)), "user_mismatch")
    identity_required(gpost(env, CALL, token=GW.delegated(company="c0c0c0c0-0000-4000-8000-000000000002")), "company_mismatch")


def test_tools_call_token_kind_lifetime_and_time(env_factory):
    env = make_env(env_factory, "gateway")
    identity_required(gpost(env, CALL, token=GW.operator()), "wrong_kind")  # an operator token does not make a tool call
    identity_required(gpost(env, CALL, token=GW.delegated(life=701)), "lifetime")
    identity_required(gpost(env, CALL, token=GW.delegated(iat=int(time.time()) - 5000, life=600)), "before_start")  # older than this process
    identity_required(gpost(env, CALL, token=GW.delegated(iat=int(time.time()) + 5000, life=600)), "not_yet_valid")
    identity_required(gpost(env, CALL, token=OTHER.delegated()), "unknown_key")
    identity_required(gpost(env, CALL, token=GW.delegated(aud="other")), "wrong_audience")


def test_a_delegated_token_without_a_signature_is_refused_everywhere(env_factory):
    env = make_env(env_factory, "gateway")
    tok = GW.delegated()
    for method, path in (("POST", "/mcp"), ("POST", "/"), ("GET", "/mcp"), ("DELETE", "/mcp")):
        r = httpx.request(method, f"{env.base}{path}", content=body_of(CALL) if method == "POST" else b"", headers={"X-ABT-Delegated-Token": tok}, timeout=10)
        assert r.status_code == 401 and "signature_required" in message(r), (method, path, r.text)
        assert r.headers["www-authenticate"] == GATEWAY_CHALLENGE, (method, path)


def test_an_operator_token_does_not_make_tool_calls(env_factory):
    env = make_env(env_factory, "gateway")
    r = post(env, CALL, headers={"X-ABT-Identity-Token": GW.operator(life=600)})
    refused(r, 403, "token_not_allowed")
    r = post(env, {**CALL, "method": "resources/list"}, headers={"X-ABT-Identity-Token": GW.operator(life=600)})
    assert r.status_code == 200 and r.json()["result"]["resources"][0]["uri"] == "it-support://requests"  # allowed by kind (test_gateway_pools.py)
    r = post(env, {**CALL, "method": "no/such"}, headers={"X-ABT-Identity-Token": GW.operator(life=600)})
    refused(r, 403, "token_not_allowed")


def test_an_operator_token_serves_ping_and_notifications(env_factory):
    env = make_env(env_factory, "gateway")
    assert post(env, PING, headers={"X-ABT-Identity-Token": GW.operator(life=600)}).json()["result"] == {}
    assert post(env, {"jsonrpc": "2.0", "method": "notifications/initialized"}, headers={"X-ABT-Identity-Token": GW.operator(life=600)}).status_code == 202


def test_an_operator_token_next_to_a_signature_is_refused(env_factory):
    env = make_env(env_factory, "gateway")
    raw = body_of(LIST)
    r = post(env, headers={**GW.signed("POST", "/mcp", raw), "X-ABT-Identity-Token": GW.operator()}, raw=raw)
    refused(r, 400, "mixed_credentials")
    r = post(env, headers={**GW.signed("POST", "/mcp", raw, token=GW.delegated()), "X-ABT-Identity-Token": GW.operator()}, raw=raw)
    refused(r, 400, "mixed_credentials")


def test_operator_token_failures_over_http(env_factory):
    env = make_env(env_factory, "gateway")
    for tok, why in ((GW.operator(life=601), "lifetime"), (OTHER.operator(), "unknown_key"), (GW.operator(iat=int(time.time()) - 5000, life=100), "before_start"),
                     (GW.delegated(), "wrong_kind"), ("garbage", "malformed_token"), (GW.operator(aud="x"), "wrong_audience")):
        r = post(env, PING, headers={"X-ABT-Identity-Token": tok})
        assert r.status_code == 401 and why in message(r), (why, r.text)


def test_the_principal_of_a_verified_request_is_on_the_request_state(env_factory, monkeypatch):
    env = make_env(env_factory, "bearer,gateway")
    seen: list[Principal | None] = []
    real_delegated, real_verify = gate.delegated, gate.verify

    def spy_delegated(request, auth, **kw):
        out = real_delegated(request, auth, **kw)
        seen.append(getattr(request.state, "principal", None))
        return out

    def spy_verify(request, body, **kw):
        out = real_verify(request, body, **kw)
        seen.append(getattr(request.state, "principal", None))
        return out

    monkeypatch.setattr(gate, "delegated", spy_delegated)
    monkeypatch.setattr(gate, "verify", spy_verify)
    gpost(env, CALL, token=GW.delegated(agent_id="pool-A"))  # verify (signature only: no principal yet), then delegated
    gpost(env, CALL, token=GW.delegated(agent_id="pool-B"))
    post(env, PING, headers={"X-ABT-Identity-Token": GW.operator(agent_id="pool-A", life=600)})
    assert seen[0] is None
    assert seen[1] == Principal(KIND_DELEGATED, ALICE, "pool-A") and seen[3] == Principal(KIND_DELEGATED, ALICE, "pool-B") and seen[1] != seen[3]
    assert seen[4] == Principal(KIND_OPERATOR, ALICE, "pool-A") and seen[4] == seen[1]  # same user and agent, another gateway kind: the same principal
    assert seen[1] != Principal(KIND_BEARER, ALICE)


# ============================================================ mode gateway
def test_mode_gateway_refuses_bearer_everywhere(env_factory):
    env = make_env(env_factory, "gateway", bot_token=BOT_TOKEN, **HOOK_URL)

    def unauthorized(r: httpx.Response) -> None:
        assert r.status_code == 401 and r.json() == {"error": "unauthorized"}, (r.request.method, r.request.url, r.text)
        assert r.headers["www-authenticate"] == GATEWAY_CHALLENGE, (r.request.method, r.request.url)

    for payload in (LIST, INIT, CALL, PING):
        unauthorized(post(env, payload, headers=bearer(env)))
        unauthorized(post(env, payload))  # no gateway header and no token
    for path in ("/mcp", "/"):
        for headers in (bearer(env), {}):
            unauthorized(httpx.get(f"{env.base}{path}", headers={**headers, "Accept": "text/event-stream"}, timeout=10))
            unauthorized(httpx.delete(f"{env.base}{path}", headers=headers, timeout=10))
    unauthorized(post(env, LIST, headers={"Authorization": "Bearer its_" + "x" * 43}))
    unauthorized(reply(env))
    unauthorized(reply(env, {"Authorization": f"Bearer {BOT_TOKEN}"}))


def test_mode_gateway_still_serves_a_signed_request(env_factory):
    env = make_env(env_factory, "gateway")
    assert gpost(env, LIST).status_code == 200
    assert gpost(env, LIST, path="/").status_code == 200


def test_mode_gateway_refuses_a_bearer_next_to_a_gateway_header(env_factory):
    env = make_env(env_factory, "gateway")
    refused(gpost(env, LIST, extra=bearer(env)), 400, "mixed_credentials")


def test_mode_gateway_oauth_and_token_issuing_are_gone(env_factory):
    adm = {"admin_token_sha256": ADMIN_HASH, "admin_allowed_networks": parse_networks("127.0.0.0/8")}
    oauth = ("/.well-known/oauth-authorization-server", "/.well-known/oauth-protected-resource")
    for modes, gone in (("bearer", False), ("bearer,gateway", False), ("gateway", True)):
        env = make_env(env_factory, modes, **adm)
        for path in oauth:
            assert (httpx.get(f"{env.base}{path}", timeout=10).status_code == 404) is gone, (modes, path)
        assert (httpx.post(f"{env.base}/oauth/register", json={"redirect_uris": ["http://localhost/cb"]}, timeout=10).status_code == 404) is gone
        put = httpx.put(f"{env.base}/admin/operators/{OP_ALICE}", json={"name": "Ada"}, headers={"Authorization": f"Bearer {ADMIN}"}, timeout=10)
        assert put.status_code == 200, (modes, put.text)  # the name directory stays in every mode
        issue = httpx.post(f"{env.base}/admin/operators/{OP_ALICE}/tokens", json={"label": "x"}, headers={"Authorization": f"Bearer {ADMIN}"}, timeout=10)
        assert (issue.status_code == 404) is gone, (modes, issue.status_code, issue.text)
        assert issue.status_code in ((404,) if gone else (200, 201))


def test_mode_gateway_admin_api_is_unchanged(env_factory):
    env = make_env(env_factory, "gateway", admin_token_sha256=ADMIN_HASH, admin_allowed_networks=parse_networks("127.0.0.0/8"))
    r = httpx.get(f"{env.base}/admin/operators", headers={"Authorization": f"Bearer {ADMIN}"}, timeout=10)
    assert r.status_code == 200
    # a gateway identity is not the admin credential, and /admin keeps its own plain Bearer challenge in this mode too
    for headers in ({}, GW.signed("GET", "/admin/operators", b"")):
        r = httpx.get(f"{env.base}/admin/operators", headers=headers, timeout=10)
        assert r.status_code == 401 and r.headers["www-authenticate"] == 'Bearer realm="it-support"'


def test_no_keys_refuses_every_gateway_request_and_logs_an_error_at_start(env_factory, caplog):
    caplog.set_level(logging.ERROR, logger="support")
    env = env_factory(settings={"auth_modes": "bearer,gateway", "identity_pubkeys": ""})
    assert any("identity_pubkeys" in rec.getMessage() for rec in caplog.records)
    raw = body_of(LIST)
    r = post(env, headers=GW.signed("POST", "/mcp", raw), raw=raw)
    assert r.status_code == 401 and "no_verify_key" in message(r)
    for headers in ({"X-ABT-Identity-Token": GW.operator()}, {"X-ABT-Delegated-Token": GW.delegated()}):
        r = post(env, PING, headers=headers)
        assert r.status_code == 401, r.text
    assert post(env, LIST, headers=bearer(env)).status_code == 200  # bearer is unaffected in this mode


def test_a_bad_mode_or_key_stops_the_start():
    from it_support.config import Settings
    with pytest.raises(ValueError):
        Settings.from_env({"IT_SUPPORT_AUTH_MODES": "gateway,oauth"})
    with pytest.raises(ValueError):
        Settings.from_env({"IT_SUPPORT_AUTH_MODES": "gateway", "IT_SUPPORT_IDENTITY_PUBKEYS": "nope"})


def test_the_gateway_health_shows_key_ids_only(env_factory):
    env = make_env(env_factory, "gateway")
    assert env.relay.identity.health() == {"identity_kids": [GW.kid]}
    assert GW.pub_b64 not in json.dumps(env.relay.identity.health())


# ============================================================ POST /bot/reply: dispatch (the identity token's use: see test_gateway_pools.py)
def reply(env, headers=None, raw=b"{}") -> httpx.Response:
    return httpx.post(f"{env.base}/bot/reply", content=raw, headers={"Content-Type": "application/json", **(headers or {})}, timeout=10)


def test_bot_reply_modes(env_factory):
    for modes, bot_ok in (("bearer", True), ("bearer,gateway", True), ("gateway", False)):
        env = make_env(env_factory, modes, bot_token=BOT_TOKEN, **HOOK_URL)
        r = reply(env, {"Authorization": f"Bearer {BOT_TOKEN}"}, body_of({"x": 1}))
        if bot_ok:
            assert r.status_code == 400, (modes, r.text)  # past the gate: the (invalid) body is judged
        else:
            assert r.status_code == 401 and r.json() == {"error": "unauthorized"}, (modes, r.text)
        assert reply(env).status_code == 401  # no credential
        assert reply(env, {"Authorization": "Bearer wrong"}).status_code == 401


def test_bot_reply_gateway_header_never_falls_back_to_the_bot_token(env_factory):
    env = make_env(env_factory, "bearer,gateway", bot_token=BOT_TOKEN, **HOOK_URL)
    r = reply(env, {"X-ABT-Identity-Token": "garbage"})
    assert r.status_code == 401 and r.json()["error"] == "gateway_identity_refused"
    assert r.headers["www-authenticate"] == GATEWAY_CHALLENGE  # the gateway challenge, not the bot token's Bearer one
    refused(reply(env, {"X-ABT-Identity-Token": GW.operator(), "Authorization": f"Bearer {BOT_TOKEN}"}), 400, "mixed_credentials")
    refused(reply(env, {"X-ABT-Identity-Token": "garbage", "Authorization": f"Bearer {BOT_TOKEN}"}), 400, "mixed_credentials")
    # a gateway request is not a bot-token request: the endpoint does not even need the bot token to be configured
    off = make_env(env_factory, "bearer,gateway", **HOOK_URL)
    assert reply(off, {"Authorization": f"Bearer {BOT_TOKEN}"}).status_code == 404  # bearer mode: off without a token, as before
    assert reply(off, {"X-ABT-Identity-Token": "garbage"}).status_code == 401  # the gateway path answers for itself


def test_bot_reply_takes_only_an_operator_token(env_factory):
    env = make_env(env_factory, "gateway", bot_token=BOT_TOKEN, **HOOK_URL)
    raw = b"{}"
    refused(reply(env, GW.signed("POST", "/bot/reply", raw), raw), 403, "token_not_allowed")  # a signature
    refused(reply(env, {"X-ABT-Delegated-Token": GW.delegated()}, raw), 403, "token_not_allowed")  # a delegated token
    r = reply(env, GW.signed("POST", "/bot/reply", raw, token=GW.delegated()), raw)
    refused(r, 403, "token_not_allowed")


def test_bot_reply_gateway_failures_count_against_the_client_address(env_factory):
    env = make_env(env_factory, "bearer,gateway", bot_token=BOT_TOKEN, **HOOK_URL)
    codes = [reply(env, {"X-ABT-Identity-Token": f"garbage-{i}"}).status_code for i in range(12)]
    assert codes[:10] == [401] * 10 and codes[10] == 429
    assert reply(env, {"Authorization": f"Bearer {BOT_TOKEN}"}, b"{}").status_code == 400  # the bot token is served (past the gate), as before


def test_bot_reply_operator_token_rules(env_factory):
    """These hold in every release: at most 60 s (+ skew), single use, never one that was seen on push."""
    env = make_env(env_factory, "bearer,gateway", bot_token=BOT_TOKEN, **HOOK_URL)
    r = reply(env, {"X-ABT-Identity-Token": GW.operator(life=600)})
    assert r.status_code == 401 and "lifetime" in message(r)  # a push token is not a reply token
    r = reply(env, {"X-ABT-Identity-Token": GW.operator(life=91)})  # 60 s + the 30 s token skew is the limit
    assert r.status_code == 401 and "lifetime" in message(r)
    tok = GW.operator(life=90)
    first = reply(env, {"X-ABT-Identity-Token": tok})
    assert first.status_code != 401  # past the gate
    again = reply(env, {"X-ABT-Identity-Token": tok})
    assert again.status_code == 401 and "replay" in message(again)
    seen_on_push = GW.operator(life=60)
    assert post(env, PING, headers={"X-ABT-Identity-Token": seen_on_push}).status_code == 200  # shown on a push connection
    r = reply(env, {"X-ABT-Identity-Token": seen_on_push})
    assert r.status_code == 401 and "replay" in message(r)
    # the other way round: spent on a reply, it cannot open a push connection
    spent = GW.operator(life=60)
    assert reply(env, {"X-ABT-Identity-Token": spent}).status_code != 401
    assert post(env, PING, headers={"X-ABT-Identity-Token": spent}).status_code == 401


def test_a_push_token_serves_every_request_of_its_connection_over_http(env_factory):
    env = make_env(env_factory, "gateway")
    tok = GW.operator(life=600)
    for _ in range(3):
        assert post(env, PING, headers={"X-ABT-Identity-Token": tok}).status_code == 200
