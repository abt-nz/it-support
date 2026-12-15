# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Golden vectors: what the signer's own reference code produced (fixtures/gateway_identity/README.md) must verify, or be refused for the
named reason, with the relay's verifier. A verifier that only agrees with a signer written by the same hand proves nothing."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from starlette.datastructures import Headers

from it_support.auth.gateway_identity import (
    DELEGATED_TOKEN_HEADER, OPERATOR_TOKEN_HEADER, USE_PUSH, USE_REPLY, GatewayIdentity, IdentityError, canonical_bytes, key_id, parse_pubkeys,
)

FIX = Path(__file__).parent / "fixtures" / "gateway_identity"
VECTORS_SHA256 = "3750bc7ae333f161bcfd979f688a9f0284b172afc4dcbfbf93ad48be3e43647c"
V = json.loads((FIX / "vectors.json").read_text(encoding="utf-8"))
SIGS = {c["name"]: c for c in V["signatures"]}
TOKS = {c["name"]: c for c in V["tokens"]}

# The reasons the reference verifier names differently from the relay (the vector says what the SIGNER got wrong; the relay says why it refused).
EXPECT = {c["name"]: c["expect"] for c in [*V["signatures"], *V["tokens"]]}


def headers_of(pairs) -> Headers:
    """Starlette's multi-map, as the relay sees a request: duplicates survive."""
    return Headers(raw=[(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in pairs])


def verifier(now: float) -> GatewayIdentity:
    return GatewayIdentity(project_num=V["project"], pubkeys=parse_pubkeys(V["keys"]["pubkey_b64"]), clock=lambda: now, started_at=V["started_at"])


def verify_sig(v: GatewayIdentity, case: dict, extra=()):
    return v.verify_signature(method=case["method"], path=case["path"], headers=headers_of([*case["headers"], *extra]), body=case["body"].encode())


def test_the_fixture_is_the_documented_one():
    assert V["keys"]["kid"] == key_id(__import__("base64").b64decode(V["keys"]["pubkey_b64"]))
    assert list(parse_pubkeys(V["keys"]["pubkey_b64"])) == [V["keys"]["kid"]]
    assert V["audience"] == "support"
    assert len(V["signatures"]) >= 15 and len(V["tokens"]) >= 20
    readme = (FIX / "README.md").read_text(encoding="utf-8")
    assert "gateway_identity.py" in readme and "vectors.json" in readme
    # pinned: the vectors come from the signer's reference code and must not be regenerated or edited to fit the verifier
    assert hashlib.sha256((FIX / "vectors.json").read_bytes()).hexdigest() == VECTORS_SHA256


@pytest.mark.parametrize("name", sorted(SIGS))
def test_signature_vector(name):
    case = SIGS[name]
    v = verifier(case["now"])
    if case["expect"] == "ok":
        got = verify_sig(v, case)
        assert got.kid == V["keys"]["kid"] and got.project == V["project"] and got.company == V["company"]
        assert got.user.lower() == dict(case["headers"])["X-ABT-User-Id"].lower()
    else:
        with pytest.raises(IdentityError) as exc:
            verify_sig(v, case)
        assert exc.value.reason == case["expect"], (name, exc.value.reason)


# Vectors whose signature was deliberately made over something other than the request that is sent: their canonical bytes differ on purpose.
MADE_OVER_ANOTHER_REQUEST = {"neg_duplicate_user_header", "neg_wrong_audience", "neg_body_tampered", "neg_method_tampered", "neg_path_tampered"}


@pytest.mark.parametrize("name", sorted(set(SIGS) - MADE_OVER_ANOTHER_REQUEST))
def test_canonical_bytes_equal_the_reference_bytes(name):
    import hashlib
    case = SIGS[name]
    parts = dict(p.partition("=")[::2] for p in dict(case["headers"])["X-ABT-Gateway-Signature"].split(";")[1:])
    got = canonical_bytes(method=case["method"], path=case["path"], body_sha256=hashlib.sha256(case["body"].encode()).hexdigest(), ts=parts["ts"],
                          nonce=parts["nonce"], headers=dict(case["headers"]))
    assert got.decode() == case["canonical"]


def test_the_two_paths_are_signed_separately():
    mcp, root = SIGS["post_mcp_tools_list"], SIGS["post_root_tools_list"]
    assert mcp["canonical"] != root["canonical"] and mcp["canonical"].split("\n")[-4] == "/mcp" and root["canonical"].split("\n")[-4] == "/"
    # a signature made for / is not good for /mcp and the other way round
    for case, other in ((root, "/mcp"), (mcp, "/")):
        with pytest.raises(IdentityError) as exc:
            verifier(case["now"]).verify_signature(method="POST", path=other, headers=headers_of(case["headers"]), body=case["body"].encode())
        assert exc.value.reason == "bad_signature"


def test_a_good_vector_is_single_use():
    case = SIGS["post_mcp_tools_list"]
    v = verifier(case["now"])
    verify_sig(v, case)
    with pytest.raises(IdentityError) as exc:
        verify_sig(v, case)
    assert exc.value.reason == "replay"


def test_no_vector_is_accepted_with_no_keys_configured():
    for case in V["signatures"]:
        v = GatewayIdentity(project_num=V["project"], pubkeys={}, clock=lambda: case["now"], started_at=V["started_at"])
        with pytest.raises(IdentityError) as exc:
            verify_sig(v, case)
        assert exc.value.reason == "no_verify_key"


def test_rotation_the_new_key_is_added_before_the_old_one_is_removed():
    both = f"{V['keys']['other_pubkey_b64']},{V['keys']['pubkey_b64']}"
    v = GatewayIdentity(project_num=V["project"], pubkeys=parse_pubkeys(both), clock=lambda: V["now"], started_at=V["started_at"])
    assert len(v.kids) == 2
    assert verify_sig(v, SIGS["post_mcp_tools_list"]).kid == V["keys"]["kid"]
    assert verify_sig(v, SIGS["neg_unknown_kid"]).kid == V["keys"]["other_kid"]  # signed by the second configured key: now accepted


# -- tokens
def run_token(case: dict, now: float | None = None):
    v = verifier(case["now"] if now is None else now)
    token_hdr = (case["token_header"], case["token"])
    if case["kind"] == "delegated":
        sig_case = SIGS[case["signature_case"]]
        signed = verify_sig(v, sig_case)  # the signature is fine in every token vector
        return v.verify_delegated(headers_of([*sig_case["headers"], token_hdr]), signed)
    return v.verify_operator(headers_of([token_hdr]), use=case["use"])


@pytest.mark.parametrize("name", sorted(TOKS))
def test_token_vector(name):
    case = TOKS[name]
    if case["expect"] == "ok":
        got = run_token(case)
        c = case["claims"]
        assert (got.kind, got.user, got.company, got.agent_id, got.jti, got.iat, got.exp) == (
            c["kind"], c["user"], c["company"], c["agent_id"], c["jti"], c["iat"], c["exp"])
        assert got.principal().kind == case["kind"] and got.principal().agent_id == V["agent_id"]
    else:
        with pytest.raises(IdentityError) as exc:
            run_token(case)
        assert exc.value.reason == case["expect"], (name, exc.value.reason)


def test_token_headers_are_the_documented_names():
    assert {c["token_header"] for c in V["tokens"] if c["kind"] == "operator"} == {OPERATOR_TOKEN_HEADER} == {"X-ABT-Identity-Token"}
    assert {c["token_header"] for c in V["tokens"] if c["kind"] == "delegated"} == {DELEGATED_TOKEN_HEADER} == {"X-ABT-Delegated-Token"}


def test_a_push_token_is_not_a_reply_token_and_a_good_vector_replays():
    case = TOKS["operator_push_ok"]
    v = verifier(case["now"])
    assert v.verify_operator(headers_of([(case["token_header"], case["token"])]), use=USE_PUSH).jti == case["claims"]["jti"]
    # the same push token again (one connection, many requests) is fine, but it can never be spent as a reply
    assert v.verify_operator(headers_of([(case["token_header"], case["token"])]), use=USE_PUSH)
    with pytest.raises(IdentityError) as exc:
        v.verify_operator(headers_of([(case["token_header"], case["token"])]), use=USE_REPLY)
    assert exc.value.reason == "lifetime"


def test_a_reply_vector_is_single_use():
    case = TOKS["operator_reply_ok"]
    v = verifier(case["now"])
    h = headers_of([(case["token_header"], case["token"])])
    v.verify_operator(h, use=USE_REPLY)
    for use in (USE_REPLY, USE_PUSH):
        with pytest.raises(IdentityError) as exc:
            v.verify_operator(h, use=use)
        assert exc.value.reason == "replay"


def test_a_delegated_vector_is_single_use():
    case = TOKS["delegated_ok"]
    v = verifier(case["now"])
    sig_case = SIGS[case["signature_case"]]
    signed = verify_sig(v, sig_case)
    h = headers_of([*sig_case["headers"], (case["token_header"], case["token"])])
    v.verify_delegated(h, signed)
    with pytest.raises(IdentityError) as exc:
        v.verify_delegated(h, signed)
    assert exc.value.reason == "replay"


def test_every_expected_reason_in_the_vectors_is_a_relay_reason():
    from it_support.auth.gateway_identity import REASONS
    assert {e for e in EXPECT.values() if e != "ok"} <= REASONS
