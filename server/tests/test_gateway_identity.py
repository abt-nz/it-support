# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The gateway identity verifier (auth/gateway_identity.py), the Principal and the settings: every edge case of the contract.
The signer here is tests/gw_helpers.py, written from the wire format; the golden vectors are in test_gateway_identity_vectors.py."""
from __future__ import annotations

import base64
import json
import math

import pytest

from gw_helpers import ALICE, BOB, COMPANY, Gateway, b64u
from it_support.auth import gateway_identity as gi
from it_support.auth.gateway_identity import (
    DEFAULT_STORE_MAX, GatewayIdentity, IdentityError, REASONS, USE_PUSH, USE_REPLY, check_modes, key_id, parse_pubkeys,
)
from it_support.auth.principal import KIND_BEARER, KIND_DELEGATED, KIND_OPERATOR, Principal
from it_support.config import Settings

NOW = 1_800_000_000
START = NOW - 1000
BODY = b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
GW = Gateway()
OTHER = Gateway(seed=bytes(range(100, 132)))


class Clock:
    def __init__(self, t: float = NOW) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def make(*, gw: Gateway = GW, clock: Clock | None = None, **kw) -> GatewayIdentity:
    kw.setdefault("project_num", gw.project)
    kw.setdefault("pubkeys", parse_pubkeys(gw.pub_b64))
    kw.setdefault("started_at", START)
    return GatewayIdentity(clock=clock or Clock(), **kw)


def reason(fn, *a, **kw) -> str:
    with pytest.raises(IdentityError) as exc:
        fn(*a, **kw)
    assert exc.value.reason in REASONS
    return exc.value.reason


def sign(v: GatewayIdentity, *, method="POST", path="/mcp", body=BODY, hdrs=None, **kw):
    """Sign a request with the test gateway and verify it."""
    h = hdrs if hdrs is not None else GW.signed(method, path, body, ts=kw.pop("ts", NOW), **kw)
    return v.verify_signature(method=method, path=path, headers=h, body=body)


# ============================================================ keys, modes, principal
def test_key_id_is_the_first_16_hex_of_sha256_of_the_raw_key():
    assert key_id(GW.raw_pub) == GW.kid and len(GW.kid) == 16 and GW.kid != OTHER.kid


def test_parse_pubkeys_blank_many_and_malformed():
    assert parse_pubkeys(None) == parse_pubkeys("") == parse_pubkeys("  , ,") == {}
    both = parse_pubkeys(f" {GW.pub_b64} , {OTHER.pub_b64},")
    assert sorted(both) == sorted([GW.kid, OTHER.kid])
    for bad in ("not base64!!", base64.b64encode(b"x" * 31).decode(), base64.b64encode(b"x" * 33).decode(), GW.pub_b64.rstrip("=") + "A", b64u(GW.raw_pub) + "-"):
        with pytest.raises(ValueError) as exc:
            parse_pubkeys(bad)
        assert bad not in str(exc.value)  # the text never echoes the value


def test_check_modes():
    assert check_modes("bearer") == ("bearer",)
    assert check_modes("gateway") == ("gateway",)
    assert check_modes("bearer,gateway") == check_modes(" Gateway , BEARER ") == ("bearer", "gateway")
    for bad in ("", "oauth", "bearer,oauth", "bearer;gateway", " ", ","):
        with pytest.raises(ValueError):
            check_modes(bad)


def test_principal_equality_is_kind_user_and_agent_id():
    a = Principal(KIND_DELEGATED, ALICE, "agent-1")
    assert a == Principal(KIND_DELEGATED, ALICE, "agent-1", "Алиса")  # the display name is not compared
    assert hash(a) == hash(Principal(KIND_DELEGATED, ALICE, "agent-1", "x"))
    assert a != Principal(KIND_DELEGATED, ALICE, "agent-2")  # one user through two agents: two principals
    assert a != Principal(KIND_DELEGATED, BOB, "agent-1")
    assert a == Principal(KIND_OPERATOR, ALICE, "agent-1")  # kind only separates bearer from gateway: delegated == operator, same user and agent
    assert hash(a) == hash(Principal(KIND_OPERATOR, ALICE, "agent-1"))
    assert a != Principal(KIND_OPERATOR, ALICE, "agent-2") and a != Principal(KIND_OPERATOR, BOB, "agent-1")
    assert Principal(KIND_BEARER, ALICE) != Principal(KIND_DELEGATED, ALICE, "agent-1")  # a bearer operator is not a gateway user with the same id
    assert Principal(KIND_BEARER, ALICE) == Principal(KIND_BEARER, ALICE, "", "any name")
    assert len({a, Principal(KIND_DELEGATED, ALICE, "agent-1"), Principal(KIND_BEARER, ALICE)}) == 2


def test_principal_rules():
    for kind in (KIND_DELEGATED, KIND_OPERATOR):
        with pytest.raises(ValueError):
            Principal(kind, ALICE, "")  # a gateway principal has a pool
    with pytest.raises(ValueError):
        Principal("root", ALICE, "a")
    assert Principal(KIND_BEARER, ALICE).is_gateway is False and Principal(KIND_OPERATOR, ALICE, "a").is_gateway is True


def test_a_verified_token_makes_its_principal():
    v = make()
    got = v.verify_operator(GW.signed("GET", "/mcp") | {"X-ABT-Identity-Token": GW.operator(user=ALICE, iat=NOW - 1)}, use=USE_PUSH)
    assert got.principal() == Principal(KIND_OPERATOR, ALICE, "support-main")


# ============================================================ settings
def test_settings_defaults_and_env():
    s = Settings.from_env({})
    assert (s.auth_modes, s.auth_mode_set, s.identity_pubkeys, s.identity_stream_max_s) == ("bearer", ("bearer",), "", 600.0)
    assert (s.identity_skew_s, s.identity_token_skew_s, s.identity_store_max) == (60.0, 30.0, DEFAULT_STORE_MAX)
    s = Settings.from_env({"IT_SUPPORT_AUTH_MODES": " gateway , bearer", "IT_SUPPORT_IDENTITY_PUBKEYS": f" {GW.pub_b64},{OTHER.pub_b64} ",
                           "IT_SUPPORT_IDENTITY_STREAM_MAX_S": "120", "IT_SUPPORT_IDENTITY_SKEW_S": "10", "IT_SUPPORT_IDENTITY_TOKEN_SKEW_S": "0",
                           "IT_SUPPORT_IDENTITY_STORE_MAX": "7"})
    assert s.auth_mode_set == ("bearer", "gateway") and s.auth_modes == "bearer,gateway"
    assert s.identity_pubkeys == f"{GW.pub_b64},{OTHER.pub_b64}"
    assert (s.identity_stream_max_s, s.identity_skew_s, s.identity_token_skew_s, s.identity_store_max) == (120.0, 10.0, 0.0, 7)


def test_settings_from_toml(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'auth_modes = "gateway"\nidentity_pubkeys = "{GW.pub_b64}"\nidentity_skew_s = 5\n')
    s = Settings.from_env({"IT_SUPPORT_CONFIG": str(cfg)})
    assert s.auth_mode_set == ("gateway",) and s.identity_pubkeys == GW.pub_b64 and s.identity_skew_s == 5.0
    assert Settings.from_env({"IT_SUPPORT_CONFIG": str(cfg), "IT_SUPPORT_AUTH_MODES": "bearer"}).auth_mode_set == ("bearer",)  # the env wins


@pytest.mark.parametrize("env", [
    {"IT_SUPPORT_AUTH_MODES": "oauth"}, {"IT_SUPPORT_AUTH_MODES": "bearer,"},
    {"IT_SUPPORT_IDENTITY_PUBKEYS": "not-a-key"}, {"IT_SUPPORT_IDENTITY_PUBKEYS": base64.b64encode(b"short").decode()},
    {"IT_SUPPORT_IDENTITY_SKEW_S": "0"}, {"IT_SUPPORT_IDENTITY_SKEW_S": "-1"}, {"IT_SUPPORT_IDENTITY_SKEW_S": "301"}, {"IT_SUPPORT_IDENTITY_SKEW_S": "nan"},
    {"IT_SUPPORT_IDENTITY_SKEW_S": "inf"},
    {"IT_SUPPORT_IDENTITY_TOKEN_SKEW_S": "-1"}, {"IT_SUPPORT_IDENTITY_TOKEN_SKEW_S": "301"}, {"IT_SUPPORT_IDENTITY_TOKEN_SKEW_S": "nan"},
    {"IT_SUPPORT_IDENTITY_STREAM_MAX_S": "0"}, {"IT_SUPPORT_IDENTITY_STREAM_MAX_S": "86401"}, {"IT_SUPPORT_IDENTITY_STREAM_MAX_S": "nan"},
    {"IT_SUPPORT_IDENTITY_STORE_MAX": "0"}, {"IT_SUPPORT_IDENTITY_STORE_MAX": "-5"},
])
def test_invalid_settings_stop_the_start(env):
    with pytest.raises(ValueError) as exc:
        Settings.from_env(env)
    assert "IT_SUPPORT_" in str(exc.value) or "auth_modes" in str(exc.value)


def test_settings_boundaries_are_accepted():
    s = Settings.from_env({"IT_SUPPORT_IDENTITY_SKEW_S": "300", "IT_SUPPORT_IDENTITY_TOKEN_SKEW_S": "300", "IT_SUPPORT_IDENTITY_STREAM_MAX_S": "86400",
                           "IT_SUPPORT_IDENTITY_STORE_MAX": "1"})
    assert (s.identity_skew_s, s.identity_token_skew_s, s.identity_stream_max_s, s.identity_store_max) == (300.0, 300.0, 86400.0, 1)


def test_the_pubkey_error_does_not_echo_the_value():
    with pytest.raises(ValueError) as exc:
        Settings.from_env({"IT_SUPPORT_IDENTITY_PUBKEYS": "SECRET-LOOKING-VALUE"})
    assert "SECRET-LOOKING-VALUE" not in str(exc.value)


def test_the_verifier_refuses_bad_skews():
    for kw in ({"signature_skew_s": 0}, {"signature_skew_s": 301}, {"signature_skew_s": math.nan}, {"token_skew_s": -1}, {"token_skew_s": 301},
               {"token_skew_s": math.nan}):
        with pytest.raises(ValueError):
            make(**kw)
    make(signature_skew_s=300, token_skew_s=0)


# ============================================================ signature
def test_a_signed_request_verifies_and_returns_the_signed_headers():
    got = sign(make(), user=ALICE.upper())
    assert (got.user, got.company, got.project, got.agent_header, got.kid, got.ts) == (ALICE.upper(), COMPANY, "1901", "support", GW.kid, NOW)


def test_no_keys_configured_refuses_everything():
    v = make(pubkeys={})
    assert reason(sign, v) == "no_verify_key"
    h = GW.signed("POST", "/mcp", BODY, ts=NOW)
    assert reason(v.verify_signature, method="POST", path="/mcp", headers=h, body=BODY) == "no_verify_key"
    assert reason(v.verify_operator, {"X-ABT-Identity-Token": GW.operator(iat=NOW - 1)}, use=USE_PUSH) == "no_verify_key"
    signed_ok = sign(make())
    assert reason(v.verify_delegated, {"X-ABT-Delegated-Token": GW.delegated(iat=NOW - 1)}, signed_ok) == "no_verify_key"
    assert v.kids == [] and v.health() == {"identity_kids": []}


def test_no_project_number_refuses_everything():
    assert reason(sign, make(project_num="")) == "no_project"
    assert reason(sign, make(project_num="  ")) == "no_project"


def test_health_has_key_ids_only():
    h = make(pubkeys=parse_pubkeys(f"{GW.pub_b64},{OTHER.pub_b64}")).health()
    assert h == {"identity_kids": sorted([GW.kid, OTHER.kid])}
    assert GW.pub_b64 not in json.dumps(h)


def test_unknown_kid():
    v = make()
    h = OTHER.signed("POST", "/mcp", BODY, ts=NOW)
    assert reason(v.verify_signature, method="POST", path="/mcp", headers=h, body=BODY) == "unknown_key"


@pytest.mark.parametrize("mangle", [
    lambda s: s.replace("v1;", "v2;"),
    lambda s: s + ";x=1",
    lambda s: s.rsplit(";", 1)[0],                                        # no sig
    lambda s: s.replace("ts=", "tx="),
    lambda s: s.replace("kid=", "kid=ZZ"),
    lambda s: s.replace(f"ts={NOW}", "ts=18e8"),
    lambda s: s.replace(f"ts={NOW}", "ts=-5"),
    lambda s: s.replace(f"ts={NOW}", f"ts={'9' * 16}"),
    lambda s: s.replace(f"ts={NOW}", "ts=١٢"),                  # non-ascii digits
    lambda s: s.replace(";nonce=", ";nonce=!"),
    lambda s: s.rsplit("sig=", 1)[0] + "sig=" + b64u(b"x" * 63),
    lambda s: s.rsplit("sig=", 1)[0] + "sig=" + b64u(b"x" * 65),
    lambda s: s.rsplit("sig=", 1)[0] + "sig=!!!!",
    lambda s: s.replace(";nonce=", ";ts=2;nonce="),                      # ts twice
    lambda s: "x" * 600,
])
def test_a_malformed_signature_header(mangle):
    v = make()
    h = GW.signed("POST", "/mcp", BODY, ts=NOW)
    h["X-ABT-Gateway-Signature"] = mangle(h["X-ABT-Gateway-Signature"])
    assert reason(v.verify_signature, method="POST", path="/mcp", headers=h, body=BODY) == "malformed_signature"


def test_a_short_nonce_is_malformed_and_a_long_one_too():
    v = make()
    for nonce in ("short", "n" * 65):
        h = GW.signed("POST", "/mcp", BODY, ts=NOW, nonce=nonce)
        assert reason(v.verify_signature, method="POST", path="/mcp", headers=h, body=BODY) == "malformed_signature"
    for nonce in ("n" * 8, "n" * 64):
        sign(v, nonce=nonce)


def test_missing_and_blank_signature():
    v = make()
    h = GW.signed("POST", "/mcp", BODY, ts=NOW)
    del h["X-ABT-Gateway-Signature"]
    assert reason(v.verify_signature, method="POST", path="/mcp", headers=h, body=BODY) == "missing_signature"
    assert reason(v.verify_signature, method="POST", path="/mcp", headers={**h, "X-ABT-Gateway-Signature": "  "}, body=BODY) == "missing_signature"


@pytest.mark.parametrize("name", ["X-ABT-Project-Num", "X-ABT-Company-Id", "X-ABT-User-Id", "X-ABT-Task-Id", "X-ABT-Run-Id", "X-ABT-Agent",
                                   "X-ABT-Gateway-Signature", "X-ABT-Delegated-Token", "X-ABT-Identity-Token"])
def test_a_duplicate_signed_or_gateway_header_is_refused(name):
    from starlette.datastructures import Headers
    v = make()
    h = GW.signed("POST", "/mcp", BODY, ts=NOW)
    h["X-ABT-Delegated-Token"] = "v1"
    raw = [(k.lower().encode(), val.encode()) for k, val in h.items() if k != name]
    raw += [(name.lower().encode(), b"first"), (name.lower().encode(), b"second")]  # Starlette lower-cases names: case-insensitive by construction
    assert reason(v.verify_signature, method="POST", path="/mcp", headers=Headers(raw=raw), body=BODY) == "duplicate_header"


def test_a_duplicate_header_in_a_plain_mapping_by_case():
    v = make()
    h = GW.signed("POST", "/mcp", BODY, ts=NOW)
    h["x-abt-user-id"] = BOB  # the same header spelled twice in a dict
    assert reason(v.verify_signature, method="POST", path="/mcp", headers=h, body=BODY) == "duplicate_header"


def test_header_names_are_case_insensitive_for_the_signed_values():
    v = make()
    h = {k.lower(): val for k, val in GW.signed("POST", "/mcp", BODY, ts=NOW).items()}
    assert sign(v, hdrs=h).user == ALICE


def test_task_and_run_ids_are_signed_when_present_and_empty_when_absent():
    v = make()
    h = GW.identity_headers() | {"X-ABT-Task-Id": "t-1", "X-ABT-Run-Id": "r-1"}
    h["X-ABT-Gateway-Signature"] = GW.signature(method="POST", path="/mcp", body=BODY, headers=h, ts=NOW)
    sign(v, hdrs=h)
    assert reason(sign, make(), hdrs={**h, "X-ABT-Run-Id": "r-2"}) == "bad_signature"
    absent = {k: val for k, val in h.items() if k not in ("X-ABT-Task-Id", "X-ABT-Run-Id")}
    assert reason(sign, make(), hdrs=absent) == "bad_signature"  # absent is the empty string, which is not "t-1"


@pytest.mark.parametrize("header,value", [("X-ABT-User-Id", BOB), ("X-ABT-Company-Id", "c0c0c0c0-0000-4000-8000-000000000009"), ("X-ABT-Agent", "other"),
                                           ("X-ABT-Task-Id", "t-1")])
def test_changing_a_signed_header_breaks_the_signature(header, value):
    h = GW.signed("POST", "/mcp", BODY, ts=NOW)
    h[header] = value
    assert reason(make().verify_signature, method="POST", path="/mcp", headers=h, body=BODY) == "bad_signature"


def test_the_body_method_and_path_are_signed_and_the_query_is_not():
    v = make()
    h = GW.signed("POST", "/mcp", BODY, ts=NOW)
    assert reason(make().verify_signature, method="POST", path="/mcp", headers=h, body=BODY + b" ") == "bad_signature"
    assert reason(make().verify_signature, method="GET", path="/mcp", headers=h, body=BODY) == "bad_signature"
    assert reason(make().verify_signature, method="POST", path="/", headers=h, body=BODY) == "bad_signature"
    assert reason(make().verify_signature, method="POST", path="/mcp/", headers=h, body=BODY) == "bad_signature"
    assert v.verify_signature(method="POST", path="/mcp?a=b&c=d", headers=h, body=BODY).ts == NOW
    # the signer signed the exact (empty) body of a GET
    g = GW.signed("GET", "/mcp", b"", ts=NOW)
    assert make().verify_signature(method="GET", path="/mcp", headers=g, body=b"").ts == NOW
    assert make().verify_signature(method="GET", path="/mcp", headers=GW.signed("GET", "/mcp", b"", ts=NOW), body=None).ts == NOW  # type: ignore[arg-type]


def test_mcp_and_root_are_each_signed_with_their_own_path():
    for path, other in (("/mcp", "/"), ("/", "/mcp")):
        h = GW.signed("POST", path, BODY, ts=NOW)
        assert make().verify_signature(method="POST", path=path, headers=h, body=BODY).ts == NOW
        assert reason(make().verify_signature, method="POST", path=other, headers=h, body=BODY) == "bad_signature"


def test_a_signature_for_another_audience_is_bad():
    h = GW.identity_headers()
    h["X-ABT-Gateway-Signature"] = GW.signature(method="POST", path="/mcp", body=BODY, headers=h, ts=NOW, aud="workstation")
    assert reason(sign, make(), hdrs=h) == "bad_signature"


def test_a_line_break_in_a_signed_field_is_a_bad_signature_not_a_crash():
    h = GW.signed("POST", "/mcp", BODY, ts=NOW)
    h["X-ABT-Agent"] = "a\nb"
    assert reason(make().verify_signature, method="POST", path="/mcp", headers=h, body=BODY) == "bad_signature"


def test_wrong_project():
    h = GW.signed("POST", "/mcp", BODY, ts=NOW, project="9999")
    assert reason(make().verify_signature, method="POST", path="/mcp", headers=h, body=BODY) == "wrong_project"
    assert reason(make(project_num="1902").verify_signature, method="POST", path="/mcp", headers=GW.signed("POST", "/mcp", BODY, ts=NOW), body=BODY) == "wrong_project"
    h = GW.signed("POST", "/mcp", BODY, ts=NOW)
    assert make(project_num=" 1901 ").verify_signature(method="POST", path="/mcp", headers=h, body=BODY).project == "1901"


def test_the_signature_is_checked_before_the_project_and_the_time():
    """An unsigned caller learns nothing about the window or the instance number."""
    v = make()
    h = GW.signed("POST", "/mcp", BODY, ts=NOW - 10_000, project="9999")
    h["X-ABT-User-Id"] = BOB  # now the signature is wrong too
    assert reason(v.verify_signature, method="POST", path="/mcp", headers=h, body=BODY) == "bad_signature"


def test_the_time_window_boundaries():
    clock = Clock()
    v = make(clock=clock, signature_skew_s=60)
    for ts, ok in ((NOW - 60, True), (NOW - 61, False), (NOW + 60, True), (NOW + 61, False)):
        h = GW.signed("POST", "/mcp", BODY, ts=ts)
        if ok:
            assert v.verify_signature(method="POST", path="/mcp", headers=h, body=BODY).ts == ts
        else:
            assert reason(v.verify_signature, method="POST", path="/mcp", headers=h, body=BODY) == ("expired" if ts < NOW else "future")


def test_the_skew_setting_changes_the_window():
    v = make(signature_skew_s=5)
    assert reason(v.verify_signature, method="POST", path="/mcp", headers=GW.signed("POST", "/mcp", BODY, ts=NOW - 6), body=BODY) == "expired"
    assert v.verify_signature(method="POST", path="/mcp", headers=GW.signed("POST", "/mcp", BODY, ts=NOW - 5), body=BODY)
    wide = make(signature_skew_s=300)
    assert wide.verify_signature(method="POST", path="/mcp", headers=GW.signed("POST", "/mcp", BODY, ts=NOW - 300), body=BODY)


def test_the_process_start_floor_for_ts():
    v = make(started_at=NOW - 30, signature_skew_s=300)
    assert reason(v.verify_signature, method="POST", path="/mcp", headers=GW.signed("POST", "/mcp", BODY, ts=NOW - 31), body=BODY) == "before_start"
    assert v.verify_signature(method="POST", path="/mcp", headers=GW.signed("POST", "/mcp", BODY, ts=NOW - 30), body=BODY)  # the start second itself
    # the floor is checked before the skew window
    assert reason(make(started_at=NOW - 30).verify_signature, method="POST", path="/mcp", headers=GW.signed("POST", "/mcp", BODY, ts=NOW - 100), body=BODY) == "before_start"


def test_the_default_floor_is_the_import_time_of_the_module():
    import time
    t = time.time()
    v = GatewayIdentity(project_num="1901", pubkeys=parse_pubkeys(GW.pub_b64), signature_skew_s=300, clock=lambda: t)
    assert reason(v.verify_signature, method="POST", path="/mcp", headers=GW.signed("POST", "/mcp", BODY, ts=gi._PROCESS_START - 1), body=BODY) == "before_start"
    assert v.verify_signature(method="POST", path="/mcp", headers=GW.signed("POST", "/mcp", BODY, ts=int(t)), body=BODY)
    # a verifier built late must not move the floor
    assert make().health() and GatewayIdentity(project_num="1", pubkeys={})._started_at == gi._PROCESS_START


def test_a_replayed_nonce_is_refused_and_a_fresh_one_is_not():
    v = make()
    h = GW.signed("POST", "/mcp", BODY, ts=NOW, nonce="nonce-aaaaaaaa")
    assert v.verify_signature(method="POST", path="/mcp", headers=h, body=BODY)
    assert reason(v.verify_signature, method="POST", path="/mcp", headers=h, body=BODY) == "replay"
    # the same nonce in another request (another body) is the same nonce: single-use per verifier
    h2 = GW.signed("POST", "/mcp", b"{}", ts=NOW, nonce="nonce-aaaaaaaa")
    assert reason(v.verify_signature, method="POST", path="/mcp", headers=h2, body=b"{}") == "replay"
    assert v.verify_signature(method="POST", path="/mcp", headers=GW.signed("POST", "/mcp", BODY, ts=NOW, nonce="nonce-bbbbbbbb"), body=BODY)


def test_a_nonce_is_forgotten_after_ts_plus_skew_when_the_store_purges():
    clock = Clock()
    v = make(clock=clock, signature_skew_s=60, store_max=1)
    sign(v, nonce="nonce-aaaaaaaa")
    assert reason(sign, v, nonce="nonce-bbbbbbbb") == "store_full"
    clock.t = NOW + 61  # past ts + skew: the entry is expired and makes room (the old signature itself is outside the window by then)
    assert sign(v, nonce="nonce-cccccccc", ts=NOW + 61)


def test_a_nonce_is_recorded_only_after_the_signature_verified():
    v = make()
    good = GW.signed("POST", "/mcp", BODY, ts=NOW, nonce="nonce-aaaaaaaa")
    # the same nonce on a forged request, a wrong-project one, a stale one, one with a wrong body ... never burns it
    forged = dict(good)
    forged["X-ABT-User-Id"] = BOB
    assert reason(v.verify_signature, method="POST", path="/mcp", headers=forged, body=BODY) == "bad_signature"
    assert reason(v.verify_signature, method="POST", path="/mcp", headers=good, body=b"other") == "bad_signature"
    stale = GW.signed("POST", "/mcp", BODY, ts=NOW - 1000, nonce="nonce-aaaaaaaa")
    assert reason(v.verify_signature, method="POST", path="/mcp", headers=stale, body=BODY) == "expired"
    wrong = GW.signed("POST", "/mcp", BODY, ts=NOW, nonce="nonce-aaaaaaaa", project="9999")
    assert reason(v.verify_signature, method="POST", path="/mcp", headers=wrong, body=BODY) == "wrong_project"
    assert v.verify_signature(method="POST", path="/mcp", headers=good, body=BODY)


def test_unsigned_traffic_cannot_fill_the_nonce_store():
    v = make(store_max=2)
    for i in range(50):
        h = GW.signed("POST", "/mcp", BODY, ts=NOW, nonce=f"nonce-bad{i:05d}")
        h["X-ABT-User-Id"] = BOB
        reason(v.verify_signature, method="POST", path="/mcp", headers=h, body=BODY)
        reason(v.verify_signature, method="POST", path="/mcp", headers=OTHER.signed("POST", "/mcp", BODY, ts=NOW), body=BODY)
    assert sign(v) and sign(v)  # two real requests still fit


def test_a_full_nonce_store_refuses_and_never_evicts():
    v = make(store_max=3)
    sent = [GW.signed("POST", "/mcp", BODY, ts=NOW, nonce=f"nonce-{i:08d}") for i in range(3)]
    for h in sent:
        assert v.verify_signature(method="POST", path="/mcp", headers=h, body=BODY)
    late = GW.signed("POST", "/mcp", BODY, ts=NOW, nonce="nonce-late0000")
    assert reason(v.verify_signature, method="POST", path="/mcp", headers=late, body=BODY) == "store_full"
    for h in sent:  # none of them was pushed out: each is still a replay, not accepted again
        assert reason(v.verify_signature, method="POST", path="/mcp", headers=h, body=BODY) == "replay"
    assert reason(v.verify_signature, method="POST", path="/mcp", headers=late, body=BODY) == "store_full"  # and the refused one was not recorded


def test_the_store_full_error_is_logged_once_a_minute(caplog):
    v = make(store_max=1)
    sign(v)
    with caplog.at_level("ERROR", logger="support.identity"):
        for _ in range(5):
            reason(sign, v)
    errors = [r for r in caplog.records if r.levelno >= 40]  # the 80 percent warning is another record
    assert len([r for r in errors if "full" in r.getMessage()]) == 1
    assert "nonce" in errors[0].getMessage()


# ============================================================ the expiry store itself
def test_expiry_store_semantics():
    s = gi._ExpiryStore(2)
    assert s.claim("a", 10, 0) == "ok" and s.claim("a", 10, 1) == "replay" and len(s) == 1
    assert s.claim("b", 20, 1) == "ok" and s.claim("c", 30, 2) == "full" and len(s) == 2  # never evicts to make room
    assert s.claim("a", 10, 2) == "replay"
    assert s.claim("c", 30, 11) == "ok"  # "a" expired at 10 and is purged first
    assert s.claim("a", 40, 12) == "full"
    # a tag lets the same holder show a key again, nobody else
    t = gi._ExpiryStore(5)
    assert t.claim("k", 10, 0, "push", same_tag_ok=True) == "ok"
    assert t.claim("k", 10, 0, "push", same_tag_ok=True) == "ok"
    assert t.claim("k", 10, 0, "reply", same_tag_ok=True) == "replay"
    assert t.claim("k", 10, 0, "push") == "replay"  # same_tag_ok is the caller's choice per call
    assert gi._ExpiryStore(0)._capacity == 1  # at least one slot


# ============================================================ delegated token
def signed_call(v: GatewayIdentity, *, user: str = ALICE, company: str = COMPANY, token: str | None, ts: int = NOW):
    """A signed tools/call with ``token`` as its delegated token -> (headers, SignedRequest)."""
    h = GW.signed("POST", "/mcp", BODY, user=user, company=company, ts=ts, token=token)
    return h, v.verify_signature(method="POST", path="/mcp", headers=h, body=BODY)


def deleg(v, **kw):
    token = kw.pop("token", None) or GW.delegated(iat=kw.pop("iat", NOW - 2), **kw)
    user = kw.pop("sign_user", ALICE)
    h, signed = signed_call(v, user=user, company=kw.pop("sign_company", COMPANY), token=token)
    return v.verify_delegated(h, signed)


def test_delegated_token_ok():
    got = deleg(make(), agent_id="pool-A")
    assert (got.kind, got.user, got.company, got.agent_id, got.agent_queue) == ("delegated", ALICE, COMPANY, "pool-A", "support")
    assert got.principal() == Principal(KIND_DELEGATED, ALICE, "pool-A")


def test_the_token_is_bound_to_the_signed_user_and_company_case_insensitively():
    assert deleg(make(), sign_user=ALICE.upper()).user == ALICE  # signed header upper, claim lower
    assert deleg(make(), sign_company=COMPANY.upper()).company == COMPANY
    v = make()
    h, signed = signed_call(v, user=ALICE, token=GW.delegated(iat=NOW - 2, user=BOB))
    assert reason(v.verify_delegated, h, signed) == "user_mismatch"
    v = make()
    h, signed = signed_call(v, token=GW.delegated(iat=NOW - 2, company="c0c0c0c0-0000-4000-8000-000000000002"))
    assert reason(v.verify_delegated, h, signed) == "company_mismatch"


def test_a_token_that_mismatches_is_not_spent():
    v = make()
    tok = GW.delegated(iat=NOW - 2, user=BOB, jti="jti-reusable-1")
    h, signed = signed_call(v, user=ALICE, token=tok)
    assert reason(v.verify_delegated, h, signed) == "user_mismatch"
    h2, signed2 = signed_call(v, user=BOB, token=tok)  # presented properly afterwards: the jti was not burnt by the refusal
    assert v.verify_delegated(h2, signed2).user == BOB


def test_project_binding():
    v = make()
    claims = GW.claims("delegated", iat=NOW - 2) | {"project": "1902"}
    tok = GW.token_from_bytes(json.dumps(claims, sort_keys=True, separators=(",", ":")).encode())
    h, signed = signed_call(v, token=tok)
    assert reason(v.verify_delegated, h, signed) == "wrong_project"


def test_delegated_jti_is_single_use_until_exp_plus_skew():
    clock = Clock()
    v = make(clock=clock)
    tok = GW.delegated(iat=NOW - 2, jti="jti-single-use-1", life=100)
    h, signed = signed_call(v, token=tok)
    assert v.verify_delegated(h, signed)
    h2, signed2 = signed_call(v, token=tok)  # another signed request (fresh nonce), same token
    assert reason(v.verify_delegated, h2, signed2) == "replay"


def test_the_jti_store_full_refuses_and_never_evicts():
    v = make(store_max=2, agent_share=1.0)  # one agent may hold the whole store here (its share is tested in test_gateway_auth_review.py)
    toks = [GW.operator(iat=NOW - 2, jti=f"jti-store-{i:04d}", life=60) for i in range(3)]
    for t in toks[:2]:
        assert op(v, USE_REPLY, token=t)
    assert reason(op, v, USE_REPLY, token=toks[2]) == "store_full"
    for t in toks[:2]:
        assert reason(op, v, USE_REPLY, token=t) == "replay"  # nothing was pushed out
    assert reason(op, v, USE_REPLY, token=toks[2]) == "store_full"  # and the refused one was not recorded


def test_the_jti_store_full_also_refuses_a_delegated_token():
    v = make(store_max=2, agent_share=1.0)  # two slots in each store: the nonce store has room, the jti store is filled by operator tokens
    op(v, USE_REPLY, token=GW.operator(iat=NOW - 2, jti="jti-fill-000001"))
    op(v, USE_REPLY, token=GW.operator(iat=NOW - 2, jti="jti-fill-000002"))
    h = GW.signed("POST", "/mcp", BODY, ts=NOW, token=GW.delegated(iat=NOW - 2))
    signed = v.verify_signature(method="POST", path="/mcp", headers=h, body=BODY)
    assert reason(v.verify_delegated, h, signed) == "store_full"


def test_a_jti_is_recorded_only_after_the_token_verified():
    v = make(store_max=1)
    for i in range(20):  # forged, foreign-key, wrong-kind, too-long and expired tokens never use up the single slot
        forged = GW.operator(iat=NOW - 2, jti=f"jti-forged-{i:03d}").replace("sig=", "sig=A", 1)
        for bad in (forged, OTHER.operator(iat=NOW - 2, jti=f"jti-other-{i:04d}"), GW.delegated(iat=NOW - 2, jti=f"jti-kind-{i:05d}"),
                    GW.operator(iat=NOW - 2, jti=f"jti-longer-{i:04d}", life=5000), GW.operator(iat=NOW - 900, jti=f"jti-expired-{i:03d}", life=100)):
            reason(v.verify_operator, {"X-ABT-Identity-Token": bad}, use=USE_PUSH)
    assert op(v, USE_PUSH, life=100)


def test_delegated_lifetime_ceiling_is_700s():
    for life, ok in ((700, True), (701, False)):
        v = make()
        h, s = signed_call(v, token=GW.delegated(iat=NOW - 2, life=life))
        if ok:
            assert v.verify_delegated(h, s)
        else:
            assert reason(v.verify_delegated, h, s) == "lifetime"


def test_operator_lifetime_ceiling_is_600s():
    for life, ok in ((600, True), (601, False)):
        v = make()
        h = {"X-ABT-Identity-Token": GW.operator(iat=NOW - 2, life=life)}
        if ok:
            assert v.verify_operator(h, use=USE_PUSH)
        else:
            assert reason(v.verify_operator, h, use=USE_PUSH) == "lifetime"


def test_token_time_window_with_skew():
    clock = Clock()
    v = make(clock=clock, token_skew_s=30)
    ok = GW.operator(iat=NOW - 630, life=600, jti="jti-edge-a-0001")  # exp = NOW - 30: still inside the skew
    assert v.verify_operator({"X-ABT-Identity-Token": ok}, use=USE_PUSH)
    expired = GW.operator(iat=NOW - 630, life=599, jti="jti-edge-b-0001")  # exp = NOW - 31
    assert reason(v.verify_operator, {"X-ABT-Identity-Token": expired}, use=USE_PUSH) == "expired"
    early = GW.operator(iat=NOW + 30, life=60, jti="jti-edge-c-0001")
    assert v.verify_operator({"X-ABT-Identity-Token": early}, use=USE_PUSH)
    late = GW.operator(iat=NOW + 31, life=60, jti="jti-edge-d-0001")
    assert reason(v.verify_operator, {"X-ABT-Identity-Token": late}, use=USE_PUSH) == "not_yet_valid"
    strict = make(token_skew_s=0)
    assert reason(strict.verify_operator, {"X-ABT-Identity-Token": GW.operator(iat=NOW + 1, jti="jti-edge-e-0001")}, use=USE_PUSH) == "not_yet_valid"


def test_the_process_start_floor_for_iat():
    v = make(started_at=NOW - 100)
    assert reason(v.verify_operator, {"X-ABT-Identity-Token": GW.operator(iat=NOW - 101, life=100, jti="jti-floor-0001")}, use=USE_PUSH) == "before_start"
    assert v.verify_operator({"X-ABT-Identity-Token": GW.operator(iat=NOW - 100, life=100, jti="jti-floor-0002")}, use=USE_PUSH)
    # checked on the delegated kind too
    h, s = signed_call(v, token=GW.delegated(iat=NOW - 500, life=600, jti="jti-floor-0003"))
    assert reason(v.verify_delegated, h, s) == "before_start"


def test_empty_or_bad_agent_id_is_agent_id_missing():
    for agent in ("", "-lead", " a", "a b", "a/b", "é", "x" * 129, 5, None, ["a"]):
        v = make()
        c = GW.claims("delegated", iat=NOW - 2, life=100)
        c["agent_id"] = agent
        h, s = signed_call(v, token=GW.token_from_bytes(json.dumps(c, sort_keys=True, separators=(",", ":")).encode()))
        assert reason(v.verify_delegated, h, s) == "agent_id_missing", agent


def test_agent_id_shape_boundaries():
    for agent in ("a", "A1", "x" * 128, "pool-A", "a.b_c:d-e", "9lives"):
        assert deleg(make(), agent_id=agent).agent_id == agent


def test_a_missing_agent_id_claim_is_refused():
    v = make()
    h, s = signed_call(v, token=GW.delegated(iat=NOW - 2, agent_id=None))
    assert reason(v.verify_delegated, h, s) == "bad_claims"


@pytest.mark.parametrize("claim,value", [
    ("iss", "someone"), ("iss", 5), ("kind", 5), ("aud", ""), ("aud", "a b"), ("project", ""), ("project", 1901), ("project", "a b"), ("jti", "short"),
    ("jti", "x" * 65), ("jti", 7), ("iat", "1"), ("iat", True), ("iat", 1.5), ("iat", -1), ("exp", "1"), ("exp", None), ("user", "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"),
    ("user", "not-a-uuid"), ("user", 5), ("company", COMPANY.upper()), ("company", ""), ("agent_queue", "a b"), ("agent_queue", 5), ("parent_jti", "x"),
])
def test_claim_shape_is_checked(claim, value):
    v = make()
    c = GW.claims("delegated", iat=NOW - 2, life=100)
    c[claim] = value
    h, s = signed_call(v, token=GW.token_from_bytes(json.dumps(c, sort_keys=True, separators=(",", ":")).encode()))
    assert reason(v.verify_delegated, h, s) in {"bad_claims", "agent_id_missing", "wrong_project", "wrong_audience", "wrong_kind", "before_start", "user_mismatch",
                                                  "company_mismatch", "expired", "not_yet_valid"}


@pytest.mark.parametrize("claim", ["iss", "kind", "aud", "project", "iat", "exp", "jti", "user", "company"])
def test_a_missing_required_claim_is_bad_claims(claim):
    v = make()
    c = {k: val for k, val in GW.claims("delegated", iat=NOW - 2).items() if k != claim}
    h, s = signed_call(v, token=GW.token_from_bytes(json.dumps(c, sort_keys=True, separators=(",", ":")).encode()))
    assert reason(v.verify_delegated, h, s) == "bad_claims"


def test_exp_must_follow_iat_and_numbers_must_be_integers():
    for iat, exp in ((NOW, NOW), (NOW, NOW - 1)):
        v = make()
        c = GW.claims("operator", iat=iat) | {"exp": exp}
        assert reason(v.verify_operator, {"X-ABT-Identity-Token": GW.token_from_bytes(json.dumps(c).encode())}, use=USE_PUSH) == "bad_claims"
    for text in ('"iat":%d.0' % (NOW - 2), '"iat":NaN', '"iat":Infinity'):
        c = json.dumps(GW.claims("operator", iat=NOW - 2, life=100), sort_keys=True, separators=(",", ":")).replace('"iat":%d' % (NOW - 2), text)
        assert reason(make().verify_operator, {"X-ABT-Identity-Token": GW.token_from_bytes(c.encode())}, use=USE_PUSH) == "bad_claims"


def test_duplicate_keys_in_claims_and_non_object_claims_are_bad():
    v = make()
    good = json.dumps(GW.claims("operator", iat=NOW - 2, life=100), sort_keys=True, separators=(",", ":"))
    dup = good[:-1] + ',"user":"%s"}' % BOB  # a second "user": which one is meant?
    for raw in (dup.encode(), b"[]", b"null", b'"x"', b"{", b"\xff\xfe", b"{}", b"1"):
        assert reason(v.verify_operator, {"X-ABT-Identity-Token": GW.token_from_bytes(raw)}, use=USE_PUSH) == "bad_claims", raw


def test_unknown_claims_are_ignored():
    v = make()
    c = GW.claims("operator", iat=NOW - 2, life=100, adm=True, whatever={"x": [1]}, runtime_queue="q")
    got = v.verify_operator({"X-ABT-Identity-Token": GW.token_from_bytes(json.dumps(c).encode())}, use=USE_PUSH)
    assert got.principal() == Principal(KIND_OPERATOR, ALICE, "support-main")  # `adm` grants nothing: it is not even read


def test_wrong_issuer_kind_and_audience():
    v = make()
    assert reason(v.verify_operator, {"X-ABT-Identity-Token": GW.operator(iat=NOW - 2, iss="other")}, use=USE_PUSH) == "bad_claims"
    assert reason(v.verify_operator, {"X-ABT-Identity-Token": GW.token("delegated", iat=NOW - 2)}, use=USE_PUSH) == "wrong_kind"
    h, s = signed_call(v, token=GW.operator(iat=NOW - 2))
    assert reason(v.verify_delegated, h, s) == "wrong_kind"
    for kind in ("run", "admission", "poll", "grant"):
        assert reason(v.verify_operator, {"X-ABT-Identity-Token": GW.token(kind, iat=NOW - 2)}, use=USE_PUSH) == "wrong_kind"
    assert reason(v.verify_operator, {"X-ABT-Identity-Token": GW.operator(iat=NOW - 2, aud="mcp-gateway")}, use=USE_PUSH) == "wrong_audience"


def test_tokens_verify_the_received_bytes_and_never_reserialise():
    v = make()
    spaced = json.dumps(GW.claims("operator", iat=NOW - 2, life=100), indent=2).encode()  # not sorted, not compact
    assert v.verify_operator({"X-ABT-Identity-Token": GW.token_from_bytes(spaced)}, use=USE_PUSH)
    # the same claims spelled another way under the first one's signature
    tok = GW.token_from_bytes(spaced)
    kid, c, sig = tok.split(";")[1:]
    other = json.dumps(json.loads(spaced), sort_keys=True, separators=(",", ":")).encode()
    forged = f"v1;{kid};c={b64u(other)};{sig}"
    assert reason(make().verify_operator, {"X-ABT-Identity-Token": forged}, use=USE_PUSH) == "bad_signature"
    flipped = f"v1;{kid};c={c[2:-2]}AA;{sig}"
    assert reason(make().verify_operator, {"X-ABT-Identity-Token": flipped}, use=USE_PUSH) in ("bad_signature", "malformed_token")


@pytest.mark.parametrize("mangle", [
    lambda t: t.replace("v1;", "v2;"), lambda t: t + ";x=1", lambda t: t.rsplit(";", 1)[0], lambda t: t.replace("kid=", "kd="), lambda t: t.replace(";c=", ";c=!"),
    lambda t: "x" * 5000, lambda t: t + "é", lambda t: t.replace(";sig=", ";sig=A"), lambda t: t.replace(";c=", ";c=;c="), lambda t: "",
    lambda t: t.rsplit("sig=", 1)[0] + "sig=" + b64u(b"x" * 63),
])
def test_a_malformed_token(mangle):
    tok = mangle(GW.operator(iat=NOW - 2))
    r = reason(make().verify_operator, {"X-ABT-Identity-Token": tok}, use=USE_PUSH)
    assert r in ("malformed_token", "missing_token")


def test_missing_and_duplicate_token_headers():
    v = make()
    assert reason(v.verify_operator, {}, use=USE_PUSH) == "missing_token"
    assert reason(v.verify_operator, {"X-ABT-Identity-Token": "  "}, use=USE_PUSH) == "missing_token"
    from starlette.datastructures import Headers
    t = GW.operator(iat=NOW - 2)
    dup = Headers(raw=[(b"x-abt-identity-token", t.encode()), (b"x-abt-identity-token", t.encode())])
    assert reason(v.verify_operator, dup, use=USE_PUSH) == "duplicate_header"
    h, s = signed_call(v, token=GW.delegated(iat=NOW - 2))
    ddup = Headers(raw=[*Headers(h).raw, (b"x-abt-delegated-token", b"v1;kid=0;c=;sig=")])
    assert reason(v.verify_delegated, ddup, s) == "duplicate_header"
    with pytest.raises(ValueError):
        v.verify_operator({"X-ABT-Identity-Token": t}, use="tool")


def test_unknown_token_kid_and_bad_token_signature():
    v = make()
    assert reason(v.verify_operator, {"X-ABT-Identity-Token": OTHER.operator(iat=NOW - 2)}, use=USE_PUSH) == "unknown_key"
    tok = GW.operator(iat=NOW - 2)
    kid, c, sig = tok.split(";")[1:]
    other = Gateway(seed=bytes(range(7, 39)))
    bad = f"v1;{kid};{c};sig={b64u(other.key.sign(b'abt-id-tok/1' + chr(10).encode() + b'x'))}"
    assert reason(v.verify_operator, {"X-ABT-Identity-Token": bad}, use=USE_PUSH) == "bad_signature"


def test_a_token_is_not_a_signature_and_a_signature_is_not_a_token():
    v = make()
    tok = GW.operator(iat=NOW - 2)
    h = GW.signed("POST", "/mcp", BODY, ts=NOW)
    h["X-ABT-Gateway-Signature"] = tok
    assert reason(v.verify_signature, method="POST", path="/mcp", headers=h, body=BODY) == "malformed_signature"
    sig = GW.signed("POST", "/mcp", BODY, ts=NOW)["X-ABT-Gateway-Signature"]
    assert reason(v.verify_operator, {"X-ABT-Identity-Token": sig}, use=USE_PUSH) == "malformed_token"
    # the domain tags differ: a signature over token bytes under the request-signature domain is no token
    claims = json.dumps(GW.claims("operator", iat=NOW - 2, life=100), sort_keys=True, separators=(",", ":")).encode()
    wrong_domain = f"v1;kid={GW.kid};c={b64u(claims)};sig={b64u(GW.key.sign(b'abt-gw-sig/1' + chr(10).encode() + claims))}"
    assert reason(v.verify_operator, {"X-ABT-Identity-Token": wrong_domain}, use=USE_PUSH) == "bad_signature"


# ============================================================ operator tokens: push and reply
def op(v, use, **kw):
    return v.verify_operator({"X-ABT-Identity-Token": kw.pop("token", None) or GW.operator(iat=NOW - 2, **kw)}, use=use)


def test_reply_token_lifetime_is_at_most_60s_plus_skew():
    for life, ok in ((60, True), (90, True), (91, False), (600, False)):
        v = make(token_skew_s=30)
        if ok:
            assert op(v, USE_REPLY, life=life)
        else:
            assert reason(op, v, USE_REPLY, life=life) == "lifetime"
    assert reason(op, make(token_skew_s=0), USE_REPLY, life=61) == "lifetime"
    assert op(make(token_skew_s=0), USE_REPLY, life=60)
    # the same token is fine for push
    assert op(make(), USE_PUSH, life=600)


def test_reply_jti_is_single_use():
    v = make()
    tok = GW.operator(iat=NOW - 2, life=60, jti="jti-reply-once-1")
    assert op(v, USE_REPLY, token=tok)
    assert reason(op, v, USE_REPLY, token=tok) == "replay"
    assert reason(op, v, USE_PUSH, token=tok) == "replay"


def test_a_jti_seen_on_push_is_refused_on_reply():
    v = make()
    tok = GW.operator(iat=NOW - 2, life=60, jti="jti-push-first-1")
    assert op(v, USE_PUSH, token=tok)
    assert reason(op, v, USE_REPLY, token=tok) == "replay"


def test_a_push_token_serves_every_request_of_its_connection():
    v = make()
    tok = GW.operator(iat=NOW - 2, life=600, jti="jti-push-many-1")
    for _ in range(5):
        assert op(v, USE_PUSH, token=tok).jti == "jti-push-many-1"


def test_a_reply_token_refusal_for_lifetime_does_not_burn_the_jti():
    v = make()
    tok = GW.operator(iat=NOW - 2, life=600, jti="jti-long-then-push")
    assert reason(op, v, USE_REPLY, token=tok) == "lifetime"
    assert op(v, USE_PUSH, token=tok)  # the push use of the same token is untouched


def test_a_delegated_token_is_not_an_operator_token_even_with_a_signature():
    v = make()
    h, s = signed_call(v, token=GW.delegated(iat=NOW - 2))
    assert reason(v.verify_operator, h, use=USE_PUSH) == "missing_token"  # it travels in its own header
    assert reason(v.verify_operator, {"X-ABT-Identity-Token": GW.delegated(iat=NOW - 2)}, use=USE_PUSH) == "wrong_kind"


def test_the_token_skew_is_independent_of_the_signature_skew():
    v = make(signature_skew_s=5, token_skew_s=120)
    tok = GW.operator(iat=NOW - 700, life=600, jti="jti-skew-indep-1")  # exp = NOW - 100: inside a 120 s token skew
    assert v.verify_operator({"X-ABT-Identity-Token": tok}, use=USE_PUSH)


# ============================================================ docs
def test_the_configuration_reference_describes_every_gateway_setting():
    from docs_helpers import configuration_page
    conf = configuration_page()
    for env in ("IT_SUPPORT_AUTH_MODES", "IT_SUPPORT_IDENTITY_PUBKEYS", "IT_SUPPORT_IDENTITY_STREAM_MAX_S", "IT_SUPPORT_IDENTITY_SKEW_S",
                "IT_SUPPORT_IDENTITY_TOKEN_SKEW_S", "IT_SUPPORT_IDENTITY_STORE_MAX"):
        assert env in conf, env
