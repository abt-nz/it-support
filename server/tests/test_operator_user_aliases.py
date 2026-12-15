# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The optional ``user_aliases`` claim of a gateway operator identity token: other identifiers of the same user in the bot's messenger.
Only POST /bot/reply (gateway branch) reads it: a responsible of the caller's pool matches the token user or any alias. Malformed -> 401 bad_claims
(whenever an operator token is parsed); delegated tokens never read it."""
from __future__ import annotations

import asyncio

import pytest

from it_support.auth.gateway_identity import USE_PUSH
from it_support.auth.principal import KIND_OPERATOR, Principal
from test_gateway_identity import ALICE, NOW, GW as IDGW, make as make_identity, reason, signed_call
from test_gateway_pools import GW, USER1, _body, _reply, gok, opost, pools_env, request_daemons, rpc
from conftest import run
from test_requests import LOGIN, NAME, SID

MESSENGER_ID = "419786068"  # a numeric messenger id, the usual shape of an alias


async def _setup(env, responsible):
    da, pa, db, pb = await request_daemons(env)
    a1 = await da.request_msg(SID, "printer is down", login=LOGIN, full_name=NAME, company="Acme")
    conv = env.relay.requests.store.get(a1["request_id"])["conversation_id"]
    await gok(env, "a", "support_responsible_add", {"user_id": responsible, "name": "Olya"})
    return da, db, a1["request_id"], conv


async def _reply_with(env, conv, aliases, *, body_user=USER1, rid="r1", **extra):
    token = GW.operator(user=USER1, agent_id="a", **({"user_aliases": aliases} if aliases is not ... else {}), **extra)
    return await asyncio.to_thread(_reply, env, "a", USER1, _body(conv, "hello", rid, uid=body_user), token)


def test_an_alias_matches_a_responsible_and_the_author_stays_the_token_user(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, db, rid, conv = await _setup(env, MESSENGER_ID)
        r = await _reply_with(env, conv, [MESSENGER_ID])
        assert r.status_code == 200, r.text
        assert [m["msg"]["text"] for m in da.replies] == ["hello"]
        authors = {m.get("author_id") for m in env.relay.requests.store.messages(rid) if m.get("kind") == "bot"}
        assert authors == {USER1}  # never the alias
        await da.close(); await db.close()
    run(go())


def test_without_the_claim_the_alias_responsible_is_not_responsible(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, db, rid, conv = await _setup(env, MESSENGER_ID)
        r = await _reply_with(env, conv, ...)
        assert r.status_code == 403 and r.json()["error"] == "not_responsible" and da.replies == []
        r = await _reply_with(env, conv, [], rid="r2")  # an empty list is the same as absent
        assert r.status_code == 403 and r.json()["error"] == "not_responsible" and da.replies == []
        await da.close(); await db.close()
    run(go())


def test_an_alias_that_is_not_a_responsible_does_not_match(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, db, rid, conv = await _setup(env, MESSENGER_ID)
        r = await _reply_with(env, conv, ["555000111", "tg:777"])
        assert r.status_code == 403 and r.json()["error"] == "not_responsible" and da.replies == []
        await da.close(); await db.close()
    run(go())


@pytest.mark.parametrize("aliases", [
    MESSENGER_ID,  # a string instead of a list
    {"id": MESSENGER_ID},
    ["1", "2", "3", "4", "5"],  # more than 4
    ["ok", "-bad-start"],  # an item not matching USER_ID_RE
    ["has space"],
    [""],
    ["x" * 129],
    [MESSENGER_ID, 5],  # a non-string item
    [None],
    [["nested"]],
])
def test_a_malformed_user_aliases_claim_is_401_bad_claims(env_factory, aliases):
    env = pools_env(env_factory)

    async def go():
        da, db, rid, conv = await _setup(env, MESSENGER_ID)
        r = await _reply_with(env, conv, aliases)
        assert r.status_code == 401 and "bad_claims" in r.text and da.replies == []
        await da.close(); await db.close()
    run(go())


def test_four_aliases_are_accepted_and_any_of_them_matches(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, db, rid, conv = await _setup(env, MESSENGER_ID)
        r = await _reply_with(env, conv, ["1", "2", "3", MESSENGER_ID])
        assert r.status_code == 200, r.text
        await da.close(); await db.close()
    run(go())


def test_the_body_operator_must_still_be_the_token_user_not_an_alias(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, db, rid, conv = await _setup(env, MESSENGER_ID)
        r = await _reply_with(env, conv, [MESSENGER_ID], body_user=MESSENGER_ID)
        assert r.status_code == 403 and r.json()["error"] == "operator_mismatch" and da.replies == []
        await da.close(); await db.close()
    run(go())


def test_an_uppercase_uuid_alias_matches_a_lowercase_uuid_responsible(env_factory):
    env = pools_env(env_factory)
    other = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"

    async def go():
        da, db, rid, conv = await _setup(env, other)
        r = await _reply_with(env, conv, [other.upper()])
        assert r.status_code == 200, r.text
        await da.close(); await db.close()
    run(go())


def test_a_malformed_claim_is_refused_on_push_too(env_factory):
    env = pools_env(env_factory)
    r = opost(env, rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}), "a",
              token=GW.operator(user=USER1, agent_id="a", life=600, user_aliases="nope"))
    assert r.status_code == 401 and "bad_claims" in r.text


def test_a_valid_claim_leaves_the_principal_without_aliases():
    v = make_identity()
    c = IDGW.operator(iat=NOW - 2, life=100, user_aliases=[MESSENGER_ID])
    got = v.verify_operator({"X-ABT-Identity-Token": c}, use=USE_PUSH)
    assert got.principal() == Principal(KIND_OPERATOR, ALICE, "support-main")


@pytest.mark.parametrize("aliases", ["not-a-list", ["1", "2", "3", "4", "5"], [5], ["-bad"]])
def test_a_malformed_claim_in_an_operator_token_is_bad_claims_at_parse(aliases):
    v = make_identity()
    assert reason(v.verify_operator, {"X-ABT-Identity-Token": IDGW.operator(iat=NOW - 2, life=100, user_aliases=aliases)}, use=USE_PUSH) == "bad_claims"


@pytest.mark.parametrize("aliases", ["not-a-list", ["1", "2", "3", "4", "5"], [5], ["-bad"]])
def test_user_aliases_in_a_delegated_token_is_neither_read_nor_validated(aliases):
    v = make_identity()
    h, s = signed_call(v, token=IDGW.delegated(iat=NOW - 2, user_aliases=aliases))
    got = v.verify_delegated(h, s)
    assert got.user == ALICE and got.agent_id == "support-main"


def test_token_user_entry_wins_over_an_alias_entry_when_both_are_responsibles(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, db, rid, conv = await _setup(env, MESSENGER_ID)  # the alias is listed as "Olya"
        await gok(env, "a", "support_responsible_add", {"user_id": USER1, "name": "Boris"})
        body = _body(conv, "hello", "r1")
        body["operator"]["name"] = ""
        token = GW.operator(user=USER1, agent_id="a", user_aliases=[MESSENGER_ID])
        r = await asyncio.to_thread(_reply, env, "a", USER1, body, token)
        assert r.status_code == 200, r.text
        names = {m.get("operator") for m in env.relay.requests.store.messages(rid) if m.get("kind") == "bot"}
        assert names == {"Boris"}
        await da.close(); await db.close()
    run(go())
