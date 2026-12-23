# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Security review round on the gateway path: a per-agent share of the replay store, a warning before the stores fill, the failure limiter
of POST /bot/reply consulted only after a verification failure, and nothing buffered or hashed before the credentials look plausible."""
from __future__ import annotations

import json
import logging

import httpx
import pytest

from conftest import run
from gw_helpers import ALICE, BOB, Gateway
from it_support.auth import gate
from it_support.auth import gateway_identity as gi
from it_support.auth.gateway_identity import USE_PUSH, USE_REPLY, GatewayIdentity
from test_gateway_auth_app import BOT_TOKEN, CALL, HOOK_URL, LIST, GW, body_of, gpost, make_env, message, post, refused, reply
from test_gateway_identity import BODY, NOW, Clock, make, op, reason, sign
from test_prelogin_bodies import chunked, send

AGENT_A, AGENT_B = "support-a", "support-b"


def tok(agent: str, i: int, *, life: int = 60) -> str:
    return GW.operator(iat=NOW - 2, jti=f"jti-{agent}-{i:05d}", agent_id=agent, life=life)


# ============================================================ one agent cannot use up the replay store of the others
def test_one_agents_share_of_the_jti_store_is_bounded():
    v = make(store_max=8, agent_share=0.25)  # two entries per agent, eight in all
    assert op(v, USE_REPLY, token=tok(AGENT_A, 0)) and op(v, USE_REPLY, token=tok(AGENT_A, 1))
    assert reason(op, v, USE_REPLY, token=tok(AGENT_A, 2)) == "store_full"
    assert reason(op, v, USE_REPLY, token=tok(AGENT_A, 3)) == "store_full"
    for i in range(2):  # the others are served: the store has room
        assert op(v, USE_REPLY, token=tok(AGENT_B, i))
    assert op(v, USE_REPLY, token=tok("support-c", 0))
    for i in range(2):  # nothing of agent A was pushed out
        assert reason(op, v, USE_REPLY, token=tok(AGENT_A, i)) == "replay"


def test_a_delegated_token_counts_against_its_agents_share_too():
    v = make(store_max=4, agent_share=0.25)  # one entry per agent
    for agent, ok in ((AGENT_A, True), (AGENT_A, False), (AGENT_B, True)):
        h = GW.signed("POST", "/mcp", BODY, ts=NOW, token=GW.delegated(iat=NOW - 2, agent_id=agent))
        signed = v.verify_signature(method="POST", path="/mcp", headers=h, body=BODY)
        if ok:
            assert v.verify_delegated(h, signed).agent_id == agent
        else:
            assert reason(v.verify_delegated, h, signed) == "store_full"


def test_an_agents_share_is_free_again_once_its_entries_expire():
    clock = Clock()
    v = make(store_max=4, agent_share=0.25, clock=clock)
    first = GW.operator(iat=NOW - 2, jti="jti-expiring-01", agent_id=AGENT_A, life=60)
    assert op(v, USE_REPLY, token=first)
    assert reason(op, v, USE_REPLY, token=tok(AGENT_A, 1)) == "store_full"
    clock.t = NOW + 200  # past exp + skew
    assert op(v, USE_REPLY, token=GW.operator(iat=NOW + 198, jti="jti-fresh-0001", agent_id=AGENT_A, life=60))


def test_a_push_token_shown_again_does_not_take_a_second_slot_and_a_refused_one_takes_none():
    v = make(store_max=4, agent_share=0.5)  # two per agent
    pushed = tok(AGENT_A, 0, life=600)
    for _ in range(5):
        assert op(v, USE_PUSH, token=pushed)
    assert op(v, USE_PUSH, token=tok(AGENT_A, 1, life=600))
    assert reason(op, v, USE_PUSH, token=tok(AGENT_A, 2, life=600)) == "store_full"
    assert v._jtis.owned(AGENT_A) == 2


def test_the_agent_share_is_validated_and_defaults_to_a_quarter():
    assert gi.DEFAULT_AGENT_SHARE == 0.25 and make(store_max=100)._jtis._owner_cap == 25
    for bad in (0, -1, 1.5, float("nan")):
        with pytest.raises(ValueError):
            make(agent_share=bad)


def test_the_store_warns_before_it_is_full(caplog):
    clock = Clock()
    v = make(store_max=10, clock=clock)
    with caplog.at_level(logging.WARNING, logger="support.identity"):
        for i in range(7):
            sign(v, nonce=f"nonce-low-{i:04d}")
        assert not caplog.records  # 70 percent: quiet
        sign(v, nonce="nonce-high-0001")  # 80 percent
        sign(v, nonce="nonce-high-0002")
    warned = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warned) == 1 and "nonce store is 80% full" in warned[0].getMessage() and "IT_SUPPORT_IDENTITY_STORE_MAX" in warned[0].getMessage()


def test_the_agent_quota_refusal_is_logged_once_a_minute(caplog):
    v = make(store_max=8, agent_share=0.125)
    op(v, USE_REPLY, token=tok(AGENT_A, 0))
    with caplog.at_level(logging.ERROR, logger="support.identity"):
        for i in range(1, 6):
            reason(op, v, USE_REPLY, token=tok(AGENT_A, i))
    errors = [r.getMessage() for r in caplog.records]
    assert len(errors) == 1 and AGENT_A in errors[0] and "share" in errors[0]


# ============================================================ POST /bot/reply: the limiter follows the verification
def test_a_valid_identity_token_is_served_while_the_address_is_locked_out(env_factory):
    env = make_env(env_factory, "bearer,gateway", bot_token=BOT_TOKEN, **HOOK_URL)
    codes = [reply(env, {"X-ABT-Identity-Token": f"garbage-{i}"}).status_code for i in range(12)]
    assert codes[:10] == [401] * 10 and codes[10:] == [429, 429]  # the address is locked out
    ok = reply(env, {"X-ABT-Identity-Token": GW.operator(life=60)})
    assert ok.status_code == 400 and ok.json()["error"] == "invalid_request"  # past the gate (the empty body is judged): a valid token never meets the limiter


def test_gateway_headers_cannot_lock_the_bot_out_with_valid_tokens(env_factory):
    env = make_env(env_factory, "gateway", **HOOK_URL)
    for i in range(30):  # many requests that verify: the limiter is not fed
        assert reply(env, {"X-ABT-Identity-Token": GW.operator(life=60)}).status_code == 400  # past the gate
    assert reply(env, {"X-ABT-Identity-Token": "garbage"}).status_code == 401  # and a first failure is a first failure


def test_a_full_replay_store_is_not_counted_as_a_failed_attempt(env_factory):
    env = make_env(env_factory, "gateway", identity_store_max=4, **HOOK_URL)  # one jti per agent
    assert reply(env, {"X-ABT-Identity-Token": GW.operator(agent_id=AGENT_A, life=60)}).status_code == 400  # past the gate
    for _ in range(15):  # agent A is over its share: 503 store_full, never 429, whatever the count
        r = reply(env, {"X-ABT-Identity-Token": GW.operator(agent_id=AGENT_A, life=60)})
        assert r.status_code == 503 and "store_full" in message(r) and r.headers["retry-after"]
    assert reply(env, {"X-ABT-Identity-Token": GW.operator(agent_id=AGENT_B, life=60)}).status_code == 400  # another agent is served
    assert reply(env, {"X-ABT-Identity-Token": "garbage"}).status_code == 401  # the address was never counted: this is its first failure


def test_a_signature_on_bot_reply_still_counts_as_a_failure(env_factory):
    env = make_env(env_factory, "gateway", **HOOK_URL)
    codes = [reply(env, {"X-ABT-Delegated-Token": GW.delegated()}).status_code for _ in range(12)]
    assert codes[:10] == [403] * 10 and codes[10] == 429


# ============================================================ /mcp: nothing is read before the headers look like a credential, and never past a cap
def test_precheck_signature_and_operator_need_no_body():
    v = make()
    good = GW.signed("POST", "/mcp", BODY, ts=NOW)
    v.precheck_signature(good)  # plausible: format and known kid
    assert not v._nonces._seen  # nothing recorded
    cases = [({}, "missing_signature"), ({"X-ABT-Gateway-Signature": "v1;nonsense"}, "malformed_signature"),
             (Gateway(seed=bytes(range(100, 132))).signed("POST", "/mcp", BODY, ts=NOW), "unknown_key")]
    for headers, expected in cases:
        assert reason(v.precheck_signature, headers) == expected
    v.precheck_operator({"X-ABT-Identity-Token": GW.operator(iat=NOW - 2)})
    assert reason(v.precheck_operator, {}) == "missing_token"
    assert reason(v.precheck_operator, {"X-ABT-Identity-Token": "garbage"}) == "malformed_token"
    assert reason(v.precheck_operator, {"X-ABT-Identity-Token": Gateway(seed=bytes(range(100, 132))).operator(iat=NOW - 2)}) == "unknown_key"
    assert not v._jtis._seen
    empty = GatewayIdentity(project_num="1901", pubkeys={})
    assert reason(empty.precheck_signature, good) == "no_verify_key" and reason(empty.precheck_operator, {"X-ABT-Identity-Token": "x"}) == "no_verify_key"


BIG = b"x" * (gate.GATEWAY_BODY_MAX + 1)


def test_an_oversized_declared_body_is_refused_before_it_is_read(env_factory):
    env = make_env(env_factory, "gateway")
    h = GW.signed("POST", "/mcp", BIG)
    got = run(send(env, "POST", "/mcp", {**h, "Content-Length": str(len(BIG))}))  # the head only: the relay does not read the body
    assert got[0] == 413 and json.loads(got[2])["error"]["message"].startswith("payload_too_large") and got[1]["cache-control"] == "no-store", got
    # one byte under the cap is read and judged on its signature as usual
    ok = b" " * (gate.GATEWAY_BODY_MAX - len(body_of(LIST)) - 0) + body_of(LIST)
    assert len(ok) == gate.GATEWAY_BODY_MAX
    r = post(env, headers=GW.signed("POST", "/mcp", ok), raw=ok)
    assert r.status_code == 200


def test_an_oversized_chunked_body_is_cut_off(env_factory):
    env = make_env(env_factory, "gateway")
    h = GW.signed("POST", "/mcp", BIG)

    body = chunked(BIG, 65536)[:-2]  # no Content-Length; ends at the first byte over the cap, so nothing is left unread
    got = run(send(env, "POST", "/mcp", {**h, "Transfer-Encoding": "chunked"}, body))
    assert got[0] == 413, got


def test_a_body_is_not_judged_before_the_headers_are(env_factory):
    env = make_env(env_factory, "gateway")
    for headers, what in (({"X-ABT-Gateway-Signature": "v1;nonsense"}, "malformed_signature"),
                          (Gateway(seed=bytes(range(100, 132))).signed("POST", "/mcp", BIG), "unknown_key"),
                          ({"X-ABT-Identity-Token": "garbage"}, "malformed_token"), ({"X-ABT-Delegated-Token": "x"}, "signature_required")):
        refused(post(env, headers=headers, raw=BIG), 401, what)  # 401 for the credential, not a 413 for the body


def test_get_and_delete_with_a_gateway_header_carry_no_real_body(env_factory):
    env = make_env(env_factory, "gateway")
    for method in ("GET", "DELETE"):
        h = {**GW.signed(method, "/mcp", b"x" * 8192), "Accept": "text/event-stream"}
        got = run(send(env, method, "/mcp", {**h, "Content-Length": "8192"}))  # the head only: the relay does not read the body
        assert got[0] == 413, (method, got)
        h = {**GW.signed(method, "/mcp", b"x" * 8192), "Accept": "text/event-stream"}
        refused(httpx.request(method, f"{env.base}/mcp", content=b"x" * 8192, headers={**h, "X-ABT-Gateway-Signature": "v1;bad"}, timeout=10), 401,
                "malformed_signature")


def test_the_bearer_path_is_unchanged_by_the_cap(env_factory):
    env = make_env(env_factory, "bearer,gateway")
    from test_gateway_auth_app import bearer
    assert post(env, LIST, headers=bearer(env)).status_code == 200
