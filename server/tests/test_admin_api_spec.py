# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Independent spec of the admin HTTP API, written from the contract and not from the code (https://abt.nz/it-support/en/docs/operators-and-tokens/ "Admin API"):

* the gate order is 404 (off), 403 (network), then the bearer; a valid token is served at once and never meets the limiter;
  only a missing or wrong bearer is counted, 10 per client address per 10 minutes, then 429 instead of 401;
* the admin token is compared as SHA-256 digests in constant time;
* no secret reaches a log line, the journal or a response body;
* replacing a token's label is atomic from the caller's side: the operator is never left without a live token;
* a disabled operator keeps no live token and gets no new one.
It reaches into three internals the contract does not name: ``relay.admin_fail_limiter``, ``AuthStore._db`` and ``AuthStore.revoke_label``."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import threading

import httpx
import pytest

from it_support.auth import AuthStore
from it_support.auth import admin as admin_mod
from it_support.clientip import rate_key
from it_support.config import parse_networks

ADMIN = "spec-admin-" + "k" * 40
ADMIN_HASH = hashlib.sha256(ADMIN.encode()).hexdigest()
OP = "55555555-5555-4555-8555-555555555555"
OTHER_OP = "66666666-6666-4666-8666-666666666666"
INSIDE, OUTSIDE = "203.0.113.5", "198.51.100.5"
LIST_PCS = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "support_list_pcs", "arguments": {}}}
ROUTES = (("GET", "/admin/operators"), ("PUT", f"/admin/operators/{OP}"), ("POST", f"/admin/operators/{OP}/tokens"),
          ("DELETE", f"/admin/operators/{OP}"), ("DELETE", "/admin/tokens/some-id"))


def _settings(**kw) -> dict:
    # trusted_proxies = the test client, so X-Forwarded-For chooses the address the relay sees.
    return {"settings": {"admin_token_sha256": ADMIN_HASH, "admin_allowed_networks": parse_networks("203.0.113.0/24"),
                         "trusted_proxies": parse_networks("127.0.0.1"), **kw}}


@pytest.fixture()
def adm(env_factory):
    return env_factory(**_settings())


def call(env, method, path, *, token=ADMIN, ip=INSIDE, body=None, headers=None):
    h = {"X-Forwarded-For": ip, **(headers or {})}
    if token is not None:
        h["Authorization"] = f"Bearer {token}"
    return httpx.request(method, f"{env.base}{path}", headers=h, timeout=10, **({"json": body} if body is not None else {}))


def mcp_status(env, token) -> int:
    return httpx.post(f"{env.base}/mcp", headers={"Authorization": f"Bearer {token}"}, json=LIST_PCS, timeout=10).status_code


def setup_operator(env, oid=OP, name="Spec Op") -> None:
    assert call(env, "PUT", f"/admin/operators/{oid}", body={"name": name}).status_code == 200


def failures(env, ip=INSIDE) -> int:
    return len(env.relay.admin_fail_limiter._hits.get(rate_key(ip), ()))


# -- the gate order
def test_off_beats_the_network_check_and_the_token(env_factory):
    env = env_factory(settings={"admin_allowed_networks": parse_networks("203.0.113.0/24"), "trusted_proxies": parse_networks("127.0.0.1")})
    for method, path in ROUTES:
        for ip in (INSIDE, OUTSIDE):
            for token in (ADMIN, "wrong", None):
                assert call(env, method, path, ip=ip, token=token).status_code == 404, (method, path, ip, token)


def test_the_network_check_beats_the_token_check_and_the_limiter(adm):
    for method, path in ROUTES:
        assert call(adm, method, path, ip=OUTSIDE).status_code == 403
        assert call(adm, method, path, ip=OUTSIDE, token="wrong").status_code == 403
        assert call(adm, method, path, ip=OUTSIDE, token=None).status_code == 403
    for _ in range(15):
        call(adm, "GET", "/admin/operators", ip=OUTSIDE, token="wrong")
    assert failures(adm, OUTSIDE) == 0                      # an outsider's wrong tokens never reach the limiter
    assert call(adm, "GET", "/admin/operators", ip=OUTSIDE, token="wrong").status_code == 403   # and are not turned into 429


def test_a_blocked_client_gets_429_not_401_and_the_refusal_adds_no_hit(adm):
    for i in range(10):
        assert call(adm, "GET", "/admin/operators", token=f"bad-{i}").status_code == 401
    assert failures(adm) == 10
    for token in ("bad-more", None, ADMIN + "x"):
        r = call(adm, "GET", "/admin/operators", token=token)
        assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
    assert failures(adm) == 10
    assert call(adm, "GET", "/admin/operators", ip="203.0.113.77", token="wrong").status_code == 401   # another address has its own budget


def test_every_route_applies_the_same_gate(adm):
    for method, path in ROUTES:
        r = call(adm, method, path, token=None)
        assert r.status_code == 401 and "www-authenticate" in r.headers, (method, path)
        assert call(adm, method, path, token="wrong").status_code == 401
        assert call(adm, method, path, ip=OUTSIDE).status_code == 403
    adm.relay.admin_fail_limiter._hits.clear()
    setup_operator(adm)
    for method, path, body in (("GET", "/admin/operators", None), ("POST", f"/admin/operators/{OP}/tokens", {"label": "x"}),
                               ("DELETE", "/admin/tokens/unknown", None), ("DELETE", f"/admin/operators/{OP}", None)):
        assert call(adm, method, path, body=body).status_code == 200, (method, path)


def test_valid_requests_neither_count_nor_reset_the_failure_budget(adm):
    for i in range(5):
        assert call(adm, "GET", "/admin/operators", token=f"bad-{i}").status_code == 401
    for _ in range(30):
        assert call(adm, "GET", "/admin/operators").status_code == 200
    assert failures(adm) == 5                                # a success does not reset the count either
    for i in range(5):
        assert call(adm, "GET", "/admin/operators", token=f"bad2-{i}").status_code == 401
    assert call(adm, "GET", "/admin/operators", token="bad3").status_code == 429


def test_a_spoofer_cannot_lock_out_a_valid_caller(adm):
    """Anyone who can put a victim's address in X-Forwarded-For can fill that address's budget. The valid token must still work."""
    for i in range(12):
        call(adm, "GET", "/admin/operators", token=f"spoof-{i}")
    assert call(adm, "GET", "/admin/operators", token="spoof-x").status_code == 429
    assert call(adm, "GET", "/admin/operators").status_code == 200
    assert call(adm, "PUT", f"/admin/operators/{OP}", body={"name": "still works"}).status_code == 200
    assert call(adm, "POST", f"/admin/operators/{OP}/tokens", body={"label": "w"}).status_code == 200
    assert call(adm, "DELETE", f"/admin/operators/{OP}").status_code == 200


def test_malformed_authorization_headers_are_401_and_every_answer_is_no_store(adm):
    for h in ({}, {"Authorization": ""}, {"Authorization": "Bearer"}, {"Authorization": "Basic " + ADMIN},
              {"Authorization": ADMIN}, {"Authorization": "Token " + ADMIN}):
        r = call(adm, "GET", "/admin/operators", token=None, headers=h)
        assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Bearer"), h
        assert r.headers["cache-control"] == "no-store"
    ok = call(adm, "GET", "/admin/operators")
    outside = call(adm, "GET", "/admin/operators", ip=OUTSIDE)
    assert ok.status_code == 200 and outside.status_code == 403
    assert ok.headers["cache-control"] == outside.headers["cache-control"] == "no-store"
    for i in range(10):
        call(adm, "GET", "/admin/operators", token=f"b{i}")
    assert call(adm, "GET", "/admin/operators", token="b").headers["cache-control"] == "no-store"      # 429
    bad = call(adm, "PUT", f"/admin/operators/{OP}", body={"name": ""})
    assert bad.status_code == 400 and bad.headers["cache-control"] == "no-store"


# -- the comparison
def test_the_comparison_is_constant_time_over_two_sha256_digests(adm, monkeypatch):
    seen = []
    real = hmac.compare_digest

    def spy(a, b):
        seen.append((a, b))
        return real(a, b)

    monkeypatch.setattr(admin_mod.hmac, "compare_digest", spy)
    assert call(adm, "GET", "/admin/operators").status_code == 200
    assert call(adm, "GET", "/admin/operators", token="wrong").status_code == 401
    assert call(adm, "GET", "/admin/operators", token=ADMIN_HASH).status_code == 401      # the stored hash is not the credential
    assert len(seen) == 3
    for a, b in seen:
        assert len(a) == len(b) == 64 and set(a + b) <= set("0123456789abcdef")
    assert seen[0][0] == seen[0][1] == ADMIN_HASH


# -- no secret anywhere it should not be
def test_no_secret_in_logs_journal_or_responses(adm, caplog):
    seen_bodies = []
    with caplog.at_level(logging.DEBUG):
        for method, path, body in (("PUT", f"/admin/operators/{OP}", {"name": "Spec"}), ("GET", "/admin/operators", None)):
            seen_bodies.append(call(adm, method, path, body=body))
        issued = call(adm, "POST", f"/admin/operators/{OP}/tokens", body={"label": "gw"})
        token = issued.json()["token"]
        seen_bodies.append(call(adm, "GET", "/admin/operators"))
        seen_bodies.append(call(adm, "GET", "/admin/operators", token="its_" + "w" * 43))
        seen_bodies.append(call(adm, "GET", "/admin/operators", ip=OUTSIDE))
        seen_bodies.append(call(adm, "DELETE", f"/admin/tokens/{issued.json()['token_id']}"))
        seen_bodies.append(call(adm, "DELETE", f"/admin/operators/{OP}"))
        assert mcp_status(adm, token) == 401
    secrets = [ADMIN, ADMIN_HASH, token, token[4:], hashlib.sha256(token.encode()).hexdigest(), "w" * 43]
    for s in secrets:
        assert s not in caplog.text
        assert s not in adm.journal()
        assert all(s not in r.text for r in seen_bodies)
    for r in caplog.records:
        if r.name == "support.audit":
            line = json.loads(r.getMessage())
            assert not [k for k in line if any(w in k.lower() for w in ("token_hash", "secret", "password", "bearer", "authorization")) or k == "token"]


def test_a_network_refusal_logs_no_credentials(env_factory, caplog):
    env = env_factory(**_settings())
    with caplog.at_level(logging.DEBUG):
        call(env, "GET", "/admin/operators", ip=OUTSIDE, token=ADMIN)
    assert ADMIN not in caplog.text and ADMIN_HASH not in caplog.text and "admin_network_refused" in caplog.text


# -- replacing a label
@pytest.fixture()
def store(tmp_path):
    s = AuthStore(tmp_path / "auth.sqlite3")
    s.create_operator("one", OP)
    s.create_operator("two", OTHER_OP)
    yield s
    s.close()


def _live(store, op=OP, label=None) -> int:
    q, args = "SELECT COUNT(*) FROM tokens WHERE operator_id=? AND revoked_at IS NULL", [op]
    if label is not None:
        q, args = q + " AND label=?", args + [label]
    return store._db.execute(q, args).fetchone()[0]


def test_the_new_token_is_stored_before_the_old_ones_are_revoked(store, monkeypatch):
    old = store.issue_token(OP, "gw")
    real = store.revoke_label
    at_revoke = {}

    def probe(op, label, keep=None):
        at_revoke["live"] = _live(store, op, label)
        at_revoke["keep_alive"] = keep is not None and store._db.execute("SELECT revoked_at FROM tokens WHERE id=?", (keep,)).fetchone()[0] is None
        return real(op, label, keep=keep)

    monkeypatch.setattr(store, "revoke_label", probe)
    new = store.issue_token(OP, "gw", replace_label=True)
    assert at_revoke == {"live": 2, "keep_alive": True}
    assert store.lookup(old[1]) is None and store.lookup(new[1]) is not None


def test_if_the_revoke_fails_a_live_token_remains(store, monkeypatch):
    old = store.issue_token(OP, "gw")

    def boom(*a, **k):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(store, "revoke_label", boom)
    with pytest.raises(RuntimeError):
        store.issue_token(OP, "gw", replace_label=True)
    assert _live(store, OP, "gw") >= 1 and store.lookup(old[1]) is not None


def test_concurrent_replacements_leave_exactly_one_live_token_and_never_zero(store):
    store.issue_token(OP, "gw")
    zero_seen, stop = [], threading.Event()

    def reader():
        while not stop.is_set():
            if _live(store, OP, "gw") == 0:
                zero_seen.append(1)

    def worker():
        for _ in range(10):
            store.issue_token(OP, "gw", replace_label=True)

    rd = threading.Thread(target=reader)
    rd.start()
    threads = [threading.Thread(target=worker) for _ in range(4)]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    stop.set()
    rd.join(10)
    assert _live(store, OP, "gw") == 1 and not zero_seen


def test_replacement_is_scoped_to_the_operator_and_the_exact_label(store):
    other_op = store.issue_token(OTHER_OP, "gw")
    other_label = store.issue_token(OP, "gw2")
    prefix = store.issue_token(OP, "g")
    unlabelled = store.issue_token(OP, "")
    store.issue_token(OP, "gw")
    store.issue_token(OP, "gw", replace_label=True)
    for tid_tok in (other_op, other_label, prefix, unlabelled):
        assert store.lookup(tid_tok[1]) is not None
    assert _live(store, OP, "gw") == 1


def test_replacing_a_token_ends_the_oauth_grants_made_with_it(store):
    old = store.issue_token(OP, "gw")
    keep = store.issue_token(OP, "other")
    client = store.create_client("c", ["https://c.example/cb"], 10)
    gone = store.issue_tokens(client.client_id, OP, "https://x/mcp", old[0])
    kept = store.issue_tokens(client.client_id, OP, "https://x/mcp", keep[0])
    store.issue_token(OP, "gw", replace_label=True)
    assert store.lookup_access(gone.access_token) is None and store.lookup_access(kept.access_token) is not None


# -- a disabled operator
def test_a_disabled_operator_keeps_no_live_token_and_gets_no_new_one(adm):
    setup_operator(adm)
    tok = call(adm, "POST", f"/admin/operators/{OP}/tokens", body={"label": "gw"}).json()
    store = adm.relay.auth
    client = store.create_client("c", ["https://c.example/cb"], 10)
    grant = store.issue_tokens(client.client_id, OP, f"{adm.base}/mcp", tok["token_id"])
    assert mcp_status(adm, tok["token"]) == 200 and mcp_status(adm, grant.access_token) == 200
    assert call(adm, "DELETE", f"/admin/operators/{OP}").json() == {"disabled": True}
    assert mcp_status(adm, tok["token"]) == 401 and mcp_status(adm, grant.access_token) == 401
    assert _live(store, OP) == 0
    r = call(adm, "POST", f"/admin/operators/{OP}/tokens", body={"label": "again"})
    assert r.status_code == 409
    listing = call(adm, "GET", "/admin/operators").json()
    assert listing["operators"][0]["disabled"] is True
    assert set(listing["operators"][0]) == {"id", "name", "disabled", "tokens"}
    assert all(set(t) == {"id", "label", "created_at", "last_used_at", "revoked"} for t in listing["operators"][0]["tokens"])
    assert tok["token"] not in json.dumps(listing)
