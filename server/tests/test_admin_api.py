# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The admin HTTP API (auth/admin.py): the gate, the five routes, validation, token replacement, re-enable, audit lines, config
parsing, the store methods behind it and the CLI. The independent spec of the gate order and the guarantees is test_admin_api_spec.py."""
from __future__ import annotations

import hashlib
import io
import json
import logging
import sqlite3
import uuid
from contextlib import redirect_stdout

import httpx
import pytest

from conftest import OP_ALICE, run
from it_support import cli
from it_support.auth import AuthStore
from it_support.config import Settings, parse_networks
from test_prelogin_bodies import send

ADMIN = "adm-" + "q" * 40
ADMIN_HASH = hashlib.sha256(ADMIN.encode()).hexdigest()
OP_NEW = "44444444-4444-4444-8444-444444444444"
LIST_PCS = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "support_list_pcs", "arguments": {}}}


def admin_settings(**kw) -> dict:
    return {"settings": {"admin_token_sha256": ADMIN_HASH, "admin_allowed_networks": parse_networks("127.0.0.0/8"), **kw}}


@pytest.fixture()
def adm(env_factory):
    return env_factory(**admin_settings())


def call(env, method: str, path: str, *, token: str | None = ADMIN, body=None, headers: dict | None = None, raw: bytes | None = None) -> httpx.Response:
    h = dict(headers or {})
    if token is not None:
        h["Authorization"] = f"Bearer {token}"
    kw = {"content": raw} if raw is not None else ({"json": body} if body is not None else {})
    return httpx.request(method, f"{env.base}{path}", headers=h, timeout=10, **kw)


def mcp(env, token: str) -> int:
    return httpx.post(f"{env.base}/mcp", headers={"Authorization": f"Bearer {token}"}, json=LIST_PCS, timeout=10).status_code


def put(env, oid: str = OP_NEW, name: str = "Ada") -> httpx.Response:
    return call(env, "PUT", f"/admin/operators/{oid}", body={"name": name})


def issue(env, oid: str = OP_NEW, **body) -> httpx.Response:
    return call(env, "POST", f"/admin/operators/{oid}/tokens", body=body)


# -- the gate
def test_off_by_default_answers_404_for_every_route(env):
    for method, path in (("GET", "/admin/operators"), ("PUT", f"/admin/operators/{OP_NEW}"), ("POST", f"/admin/operators/{OP_NEW}/tokens"),
                         ("DELETE", f"/admin/operators/{OP_NEW}"), ("DELETE", "/admin/tokens/x")):
        r = call(env, method, path, token=ADMIN)
        assert r.status_code == 404 and r.headers["cache-control"] == "no-store", path


def test_empty_network_list_admits_nobody(env_factory):
    env = env_factory(settings={"admin_token_sha256": ADMIN_HASH})
    r = call(env, "GET", "/admin/operators")
    assert r.status_code == 403 and r.headers["cache-control"] == "no-store"


def test_a_client_outside_the_networks_gets_403_even_with_the_right_token(env_factory):
    env = env_factory(**admin_settings(admin_allowed_networks=parse_networks("203.0.113.0/24")))
    assert call(env, "GET", "/admin/operators").status_code == 403
    assert call(env, "GET", "/admin/operators", token="wrong").status_code == 403


def test_trusted_proxy_forwarded_address_is_the_client(env_factory):
    env = env_factory(**admin_settings(admin_allowed_networks=parse_networks("203.0.113.0/24"), trusted_proxies=parse_networks("127.0.0.1")))
    assert call(env, "GET", "/admin/operators", headers={"X-Forwarded-For": "203.0.113.9"}).status_code == 200
    assert call(env, "GET", "/admin/operators", headers={"X-Forwarded-For": "198.51.100.9"}).status_code == 403


def test_missing_or_wrong_bearer_gets_401_with_challenge(adm):
    for token, h in ((None, {}), (None, {"Authorization": "Basic abc"}), ("wrong", {}), (ADMIN + "x", {}), ("y" * 600, {})):
        r = call(adm, "GET", "/admin/operators", token=token, headers=h)
        assert r.status_code == 401 and r.json() == {"error": "unauthorized"}, (token, h)
        assert r.headers["www-authenticate"] == 'Bearer realm="it-support"' and r.headers["cache-control"] == "no-store"


def test_ten_wrong_tokens_then_429_and_the_right_one_still_works(adm):
    for i in range(10):
        assert call(adm, "GET", "/admin/operators", token=f"bad{i}").status_code == 401
    r = call(adm, "GET", "/admin/operators", token="bad-again")
    assert r.status_code == 429 and r.headers["retry-after"] == "60" and r.headers["cache-control"] == "no-store"
    assert call(adm, "GET", "/admin/operators", token=None).status_code == 429
    assert call(adm, "GET", "/admin/operators").status_code == 200   # a valid token never meets the limiter


def test_successful_calls_do_not_use_up_the_failure_budget(adm):
    for _ in range(25):
        assert call(adm, "GET", "/admin/operators").status_code == 200
    assert call(adm, "GET", "/admin/operators", token="bad").status_code == 401


def test_the_admin_token_does_not_open_mcp_and_an_operator_token_does_not_open_admin(adm):
    assert mcp(adm, ADMIN) == 401
    assert mcp(adm, ADMIN_HASH) == 401
    assert call(adm, "GET", "/admin/operators", token=adm.token_for(OP_ALICE)).status_code == 401


def test_the_hash_is_compared_not_the_token(adm):
    assert call(adm, "GET", "/admin/operators", token=ADMIN_HASH).status_code == 401


def test_uppercase_hash_in_settings_still_matches(env_factory):
    env = env_factory(**admin_settings(admin_token_sha256=ADMIN_HASH.upper()))
    assert call(env, "GET", "/admin/operators").status_code == 200


# -- PUT /admin/operators/{id}
def test_put_creates_renames_and_is_idempotent(adm):
    r = put(adm)
    assert r.status_code == 200 and r.json() == {"id": OP_NEW, "name": "Ada", "disabled": False, "created": True}
    assert r.headers["cache-control"] == "no-store"
    assert put(adm).json()["created"] is False
    r = put(adm, name="  Ada   Lovelace ")
    assert r.json() == {"id": OP_NEW, "name": "Ada Lovelace", "disabled": False, "created": False}
    assert [o["name"] for o in call(adm, "GET", "/admin/operators").json()["operators"]] == ["Ada Lovelace"]


def test_put_normalises_the_uuid(adm):
    assert put(adm, oid=OP_NEW.upper()).json()["id"] == OP_NEW


def test_put_validation(adm):
    assert call(adm, "PUT", "/admin/operators/not-a-uuid", body={"name": "x"}).status_code == 400
    for body in ({}, {"name": ""}, {"name": "   "}, {"name": 5}, {"name": None}, {"name": "x" * 81}):
        assert call(adm, "PUT", f"/admin/operators/{OP_NEW}", body=body).status_code == 400, body
    assert call(adm, "PUT", f"/admin/operators/{OP_NEW}", raw=b"[1]").status_code == 400
    assert call(adm, "PUT", f"/admin/operators/{OP_NEW}", raw=b"{nope").status_code == 400
    got = run(send(adm, "PUT", f"/admin/operators/{OP_NEW}",  # the head only: the relay does not read the body
                   {"Authorization": f"Bearer {ADMIN}", "Content-Length": "5000"}))
    assert got[0] == 413 and json.loads(got[2])["error"] == "payload_too_large", got
    assert call(adm, "GET", "/admin/operators").json() == {"operators": []}
    assert put(adm, name="x" * 80).status_code == 200      # exactly the limit is fine


def test_put_re_enables_a_disabled_operator_without_reviving_its_tokens(adm):
    put(adm)
    old = issue(adm, label="laptop").json()["token"]
    assert mcp(adm, old) == 200
    adm.relay.auth.disable_operator(OP_NEW)                 # e.g. the CLI: the token rows stay live
    assert mcp(adm, old) == 401
    r = put(adm, name="Ada Again")
    assert r.json() == {"id": OP_NEW, "name": "Ada Again", "disabled": False, "created": False}
    assert mcp(adm, old) == 401                             # still dead after the enable
    new = issue(adm, label="laptop").json()["token"]
    assert mcp(adm, new) == 200
    listing = {t["id"]: t for t in call(adm, "GET", "/admin/operators").json()["operators"][0]["tokens"]}
    assert sorted(t["revoked"] for t in listing.values()) == [False, True]


# -- POST tokens
def test_issued_token_is_an_operator_token_shown_once(adm):
    put(adm)
    r = issue(adm, label="ci")
    body = r.json()
    assert r.status_code == 200 and set(body) == {"token_id", "token"} and body["token"].startswith("its_")
    assert mcp(adm, body["token"]) == 200
    toks = call(adm, "GET", "/admin/operators").json()["operators"][0]["tokens"]
    assert [(t["id"], t["label"], t["revoked"]) for t in toks] == [(body["token_id"], "ci", False)]
    assert body["token"] not in json.dumps(call(adm, "GET", "/admin/operators").json())


def test_replace_label_revokes_only_the_same_label_of_the_same_operator(adm):
    put(adm)
    put(adm, oid=OP_ALICE, name="Alice")
    a1, a2 = issue(adm, label="gw").json(), issue(adm, label="other").json()
    other_op = issue(adm, oid=OP_ALICE, label="gw").json()
    b = issue(adm, label="gw", replace_label=True).json()
    assert mcp(adm, a1["token"]) == 401
    assert [mcp(adm, t["token"]) for t in (a2, other_op, b)] == [200, 200, 200]
    again = issue(adm, label="gw", replace_label=True).json()
    assert mcp(adm, b["token"]) == 401 and mcp(adm, again["token"]) == 200


def test_replace_label_ends_the_oauth_grants_of_the_replaced_token(adm):
    put(adm)
    first = issue(adm, label="gw").json()
    store = adm.relay.auth
    client = store.create_client("c", ["https://c.example/cb"], 10)
    issued = store.issue_tokens(client.client_id, OP_NEW, f"{adm.base}/mcp", first["token_id"])
    assert mcp(adm, issued.access_token) == 200
    issue(adm, label="gw", replace_label=True)
    assert mcp(adm, issued.access_token) == 401


def test_token_validation(adm):
    put(adm)
    assert issue(adm, label="x" * 81).status_code == 400
    assert issue(adm, label=5).status_code == 400
    assert issue(adm, replace_label="yes", label="a").status_code == 400
    assert issue(adm, replace_label=True).status_code == 400            # nothing to match on
    assert issue(adm, replace_label=True, label="  ").status_code == 400
    assert issue(adm, label="x" * 80).status_code == 200
    assert issue(adm).status_code == 200                                 # an unlabelled token is allowed
    assert call(adm, "POST", "/admin/operators/nope/tokens", body={}).status_code == 400
    assert len(call(adm, "GET", "/admin/operators").json()["operators"][0]["tokens"]) == 2


def test_token_for_an_unknown_or_disabled_operator(adm):
    assert issue(adm).status_code == 404
    put(adm)
    call(adm, "DELETE", f"/admin/operators/{OP_NEW}")
    r = issue(adm, label="x")
    assert r.status_code == 409 and r.json()["error"] == "operator_disabled"


# -- DELETE operator / token
def test_delete_operator_disables_it_and_ends_its_tokens_and_grants(adm):
    put(adm)
    tok = issue(adm, label="gw").json()
    store = adm.relay.auth
    client = store.create_client("c", ["https://c.example/cb"], 10)
    grant = store.issue_tokens(client.client_id, OP_NEW, f"{adm.base}/mcp", tok["token_id"])
    assert mcp(adm, tok["token"]) == 200 and mcp(adm, grant.access_token) == 200
    r = call(adm, "DELETE", f"/admin/operators/{OP_NEW}")
    assert r.status_code == 200 and r.json() == {"disabled": True}
    assert mcp(adm, tok["token"]) == 401 and mcp(adm, grant.access_token) == 401
    listing = call(adm, "GET", "/admin/operators").json()["operators"][0]
    assert listing["disabled"] is True and all(t["revoked"] for t in listing["tokens"])
    assert call(adm, "DELETE", f"/admin/operators/{OP_NEW}").json() == {"disabled": True}   # idempotent


def test_delete_operator_unknown_or_malformed(adm):
    assert call(adm, "DELETE", f"/admin/operators/{OP_NEW}").status_code == 404
    assert call(adm, "DELETE", "/admin/operators/nope").status_code == 400


def test_revoke_token(adm):
    put(adm)
    a, b = issue(adm, label="a").json(), issue(adm, label="b").json()
    r = call(adm, "DELETE", f"/admin/tokens/{a['token_id']}")
    assert r.status_code == 200 and r.json() == {"revoked": True}
    assert call(adm, "DELETE", f"/admin/tokens/{a['token_id']}").json() == {"revoked": False}
    assert call(adm, "DELETE", f"/admin/tokens/{uuid.uuid4()}").json() == {"revoked": False}
    assert mcp(adm, a["token"]) == 401 and mcp(adm, b["token"]) == 200


# -- GET
def test_list_shape_has_no_secrets_and_epoch_times(adm):
    put(adm)
    t = issue(adm, label="gw").json()
    assert mcp(adm, t["token"]) == 200
    ops = call(adm, "GET", "/admin/operators").json()["operators"]
    assert set(ops[0]) == {"id", "name", "disabled", "tokens"}
    tok = ops[0]["tokens"][0]
    assert set(tok) == {"id", "label", "created_at", "last_used_at", "revoked"}
    assert isinstance(tok["created_at"], float) and isinstance(tok["last_used_at"], float) and tok["revoked"] is False
    dump = json.dumps(ops)
    assert t["token"] not in dump and "hash" not in dump and "grants" not in dump


def test_list_includes_operators_made_elsewhere(adm):
    adm.relay.auth.create_operator("Cli Made", OP_ALICE)
    assert [o["id"] for o in call(adm, "GET", "/admin/operators").json()["operators"]] == [OP_ALICE]


# -- audit
def test_audit_lines_never_carry_a_token_or_a_hash(adm, caplog):
    with caplog.at_level(logging.DEBUG):
        put(adm)
        tok = issue(adm, label="gw").json()
        call(adm, "DELETE", f"/admin/tokens/{tok['token_id']}")
        call(adm, "DELETE", f"/admin/operators/{OP_NEW}")
        call(adm, "GET", "/admin/operators", token="its_" + "z" * 43)
    text = caplog.text
    for secret in (ADMIN, ADMIN_HASH, tok["token"], tok["token"][4:], "z" * 43, hashlib.sha256(tok["token"].encode()).hexdigest()):
        assert secret not in text
    events = [json.loads(r.getMessage())["event"] for r in caplog.records if r.name == "support.audit"]
    assert events == ["admin_operator_put", "admin_token_issued", "admin_token_revoked", "admin_operator_disabled", "admin_auth_refused"]


def test_network_refusal_is_audited(env_factory, caplog):
    env = env_factory(settings={"admin_token_sha256": ADMIN_HASH})
    with caplog.at_level(logging.INFO):
        call(env, "GET", "/admin/operators")
    assert "admin_network_refused" in caplog.text and ADMIN not in caplog.text


def test_network_refusal_log_is_throttled_but_403_is_not(env_factory, caplog):
    env = env_factory(settings={"admin_token_sha256": ADMIN_HASH})
    with caplog.at_level(logging.INFO):
        codes = [call(env, "GET", "/admin/operators").status_code for _ in range(3)]
    assert codes == [403, 403, 403]
    assert caplog.text.count("admin_network_refused") == 1
    warns = [r for r in caplog.records if r.levelno == logging.WARNING and "refused" in r.getMessage() and "admin" in r.getMessage()]
    assert len(warns) == 1


# -- config
def test_config_parses_and_validates_the_admin_settings():
    s = Settings.from_env({"IT_SUPPORT_ADMIN_TOKEN_SHA256": ADMIN_HASH.upper(), "IT_SUPPORT_ADMIN_ALLOWED_NETWORKS": "10.0.0.0/24, 192.0.2.7"})
    assert s.admin_token_sha256 == ADMIN_HASH
    assert [str(n) for n in s.admin_allowed_networks] == ["10.0.0.0/24", "192.0.2.7/32"]
    assert Settings.from_env({}).admin_token_sha256 == "" and Settings.from_env({}).admin_allowed_networks == ()
    for bad in ("abc", "g" * 64, ADMIN_HASH + "0"):
        with pytest.raises(ValueError, match="IT_SUPPORT_ADMIN_TOKEN_SHA256"):
            Settings.from_env({"IT_SUPPORT_ADMIN_TOKEN_SHA256": bad})
    with pytest.raises(ValueError, match="admin_allowed_networks"):
        Settings.from_env({"IT_SUPPORT_ADMIN_ALLOWED_NETWORKS": "nonsense"})


def test_the_hash_is_not_in_the_settings_repr():
    assert ADMIN_HASH not in repr(Settings(admin_token_sha256=ADMIN_HASH))


# -- store
@pytest.fixture()
def store(tmp_path):
    s = AuthStore(tmp_path / "data" / "auth.sqlite3")
    yield s
    s.close()


def test_store_ensure_operator(store):
    op, created = store.ensure_operator(OP_NEW, "Ada")
    assert created and op.user_id == OP_NEW and store.operator_state(OP_NEW) == "enabled"
    assert store.ensure_operator(OP_NEW, "Ada")[1] is False
    assert store.ensure_operator(OP_NEW, "Ada B")[0].name == "Ada B" and store.operator(OP_NEW).name == "Ada B"
    assert store.operator_state(OP_ALICE) is None
    with pytest.raises(ValueError):
        store.ensure_operator("nope", "x")
    with pytest.raises(ValueError):
        store.ensure_operator(OP_ALICE, "  ")


def test_store_create_operator_with_a_taken_id_is_a_value_error(store):
    store.create_operator("a", OP_NEW)
    with pytest.raises(ValueError, match="already exists"):
        store.create_operator("b", OP_NEW)


def test_store_issue_token_replace_and_revoke_label(store):
    store.create_operator("a", OP_NEW)
    t1 = store.issue_token(OP_NEW, "gw")
    t2 = store.issue_token(OP_NEW, "gw", replace_label=True)
    assert store.lookup(t1[1]) is None and store.lookup(t2[1]) is not None
    keep = store.issue_token(OP_NEW, "gw")
    assert store.revoke_label(OP_NEW, "gw", keep=keep[0]) == 1 and store.lookup(keep[1]) is not None
    assert store.revoke_label(OP_NEW, "gw") == 1 and store.revoke_label(OP_NEW, "gw") == 0
    with pytest.raises(ValueError):
        store.issue_token(OP_NEW, "", replace_label=True)
    with pytest.raises(ValueError):
        store.issue_token(OP_ALICE, "x")


def test_store_revoke_all_tokens(store):
    store.create_operator("a", OP_NEW)
    toks = [store.create_token(OP_NEW, str(i)) for i in range(3)]
    assert store.revoke_all_tokens(OP_NEW) == 3 and store.revoke_all_tokens(OP_NEW) == 0
    assert all(store.lookup(t[1]) is None for t in toks)


def test_a_failing_replace_leaves_the_old_and_the_new_token_alive(store, monkeypatch):
    store.create_operator("a", OP_NEW)
    old = store.issue_token(OP_NEW, "gw")
    monkeypatch.setattr(store, "revoke_label", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("boom")))
    with pytest.raises(sqlite3.OperationalError):
        store.issue_token(OP_NEW, "gw", replace_label=True)
    live = [t for t in store.list_operators()[0]["tokens"] if t["revoked_at"] is None]
    assert len(live) == 2 and store.lookup(old[1]) is not None


# -- CLI
def _cli(args: list[str], monkeypatch, tmp_path) -> tuple[int, str]:
    monkeypatch.setenv("IT_SUPPORT_DATA_DIR", str(tmp_path / "data"))
    ns = cli.argparse.Namespace
    parser_args = {"op": "add", "name": "Ada", "label": "", "id": None}
    for a, v in zip(args[::2], args[1::2]):
        parser_args[a.lstrip("-")] = v
    out = io.StringIO()
    with redirect_stdout(out):
        code = cli.operators_cmd(ns(**parser_args), out=out)
    return code, out.getvalue()


def test_cli_operators_add_with_an_id(monkeypatch, tmp_path):
    code, out = _cli(["--id", OP_NEW], monkeypatch, tmp_path)
    assert code == 0 and f"operator {OP_NEW}" in out
    code, _ = _cli(["--id", OP_NEW], monkeypatch, tmp_path)
    assert code == 1                                                     # taken: an error, not a traceback
    code, _ = _cli(["--id", "nope"], monkeypatch, tmp_path)
    assert code == 1


def test_cli_parser_accepts_id(monkeypatch):
    seen = {}
    monkeypatch.setattr(cli, "operators_cmd", lambda args, out=None: seen.update(vars(args)) or 0)
    with pytest.raises(SystemExit):
        cli.main(["operators", "add", "--name", "Ada", "--id", OP_NEW])
    assert seen["id"] == OP_NEW and seen["name"] == "Ada"


def test_disable_and_revoke_disables_revokes_and_is_idempotent(store):
    store.ensure_operator(OP_NEW, "Ada")
    tid, _ = store.create_token(OP_NEW, "a")
    store.create_token(OP_NEW, "b")
    assert store.disable_and_revoke(OP_NEW) == 2
    assert store.operator_state(OP_NEW) == "disabled"
    assert store.disable_and_revoke(OP_NEW) == 0 and store.disable_and_revoke(OP_ALICE) == 0
    assert not store.revoke_token(tid)


def test_disable_and_revoke_rolls_back_on_error(store):
    store.ensure_operator(OP_NEW, "Ada")
    store.create_token(OP_NEW, "a")
    store._db.execute("CREATE TRIGGER boom BEFORE UPDATE ON tokens BEGIN SELECT RAISE(ABORT, 'boom'); END")
    with pytest.raises(sqlite3.Error):
        store.disable_and_revoke(OP_NEW)
    assert store.operator_state(OP_NEW) == "enabled"
    assert not store._db.in_transaction


def test_disable_and_revoke_surfaces_the_original_error_when_sqlite_rolled_back_itself(store):
    store.ensure_operator(OP_NEW, "Ada")
    store.create_token(OP_NEW, "a")
    # RAISE(ROLLBACK) ends the transaction inside sqlite, so our own ROLLBACK would fail with "no transaction is active"
    store._db.execute("CREATE TRIGGER boom BEFORE UPDATE ON tokens BEGIN SELECT RAISE(ROLLBACK, 'original-boom'); END")
    with pytest.raises(sqlite3.Error, match="original-boom"):
        store.disable_and_revoke(OP_NEW)
    assert not store._db.in_transaction
    assert store.operator_state(OP_NEW) == "enabled"
    store._db.execute("DROP TRIGGER boom")
    assert store.disable_and_revoke(OP_NEW) == 1  # a later write commits
    assert store.operator_state(OP_NEW) == "disabled"
    assert not store._db.in_transaction
