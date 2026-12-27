# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Operator identity by bearer token: the auth store, the /mcp 401, the operators CLI."""
from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import time
import uuid
from contextlib import redirect_stdout

import httpx
import pytest

from conftest import MEMBERS, OP_ALICE, run
from it_support import cli
from it_support.auth import AuthStore
from it_support.auth.bearer import challenge
from it_support.auth.store import TOKEN_PREFIX

LIST_PCS = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "support_list_pcs", "arguments": {}}}


@pytest.fixture()
def store(tmp_path):
    s = AuthStore(tmp_path / "data" / "auth.sqlite3")
    yield s
    s.close()


# -- store
def test_token_shape_and_only_the_hash_is_stored(store, tmp_path):
    op = store.create_operator("Ivan")
    uuid.UUID(op.user_id)
    tid, token = store.create_token(op.user_id, "laptop")
    assert token.startswith(TOKEN_PREFIX) and len(token) >= 4 + 43
    store.close()
    raw = sqlite3.connect(str(tmp_path / "data" / "auth.sqlite3"))
    row = raw.execute("SELECT id, token_hash, label FROM tokens").fetchone()
    assert row == (tid, hashlib.sha256(token.encode()).hexdigest(), "laptop")
    dump = "\n".join(raw.iterdump())
    assert token not in dump and token[len(TOKEN_PREFIX):] not in dump
    raw.close()
    assert (tmp_path / "data" / "auth.sqlite3").read_bytes().find(token.encode()) < 0


def test_lookup_revoke_and_disable(store):
    op = store.create_operator("Ivan")
    t1 = store.create_token(op.user_id)
    t2 = store.create_token(op.user_id, "second")
    assert store.lookup(t1[1]) == op and store.lookup(t2[1]) == op
    assert store.lookup(TOKEN_PREFIX + "nope") is None and store.lookup("") is None
    assert store.revoke_token(t1[0]) and not store.revoke_token(t1[0])
    assert store.lookup(t1[1]) is None and store.lookup(t2[1]) == op      # only that token
    assert store.disable_operator(op.user_id) and not store.disable_operator(op.user_id)
    assert store.lookup(t2[1]) is None and store.operator(op.user_id) is None
    with pytest.raises(ValueError):
        store.create_token(op.user_id)                                    # no token for a disabled operator


def test_tokens_are_unique_and_last_used_is_recorded(store):
    op = store.create_operator("Ivan")
    toks = {store.create_token(op.user_id)[1] for _ in range(20)}
    assert len(toks) == 20
    tok = next(iter(toks))
    assert store.list_operators()[0]["tokens"][0]["last_used_at"] is None
    store.lookup(tok)
    used = [t["last_used_at"] for t in store.list_operators()[0]["tokens"]]
    assert any(u and abs(u - time.time()) < 5 for u in used)


def test_name_is_required_and_bounded(store):
    with pytest.raises(ValueError):
        store.create_operator("   ")
    assert len(store.create_operator("x" * 500).name) == 80


def test_list_has_no_secrets(store):
    op = store.create_operator("Ivan")
    _, token = store.create_token(op.user_id)
    assert token not in json.dumps(store.list_operators()) and "hash" not in json.dumps(store.list_operators())


# -- /mcp
def _post(env, headers: dict, body: dict = LIST_PCS) -> httpx.Response:
    return httpx.post(f"{env.base}/mcp", headers=headers, json=body, timeout=10)


@pytest.mark.parametrize("public_url", [True, False], ids=["public_url", "no_public_url"])
def test_missing_and_bad_tokens_get_401_with_challenge(env_factory, public_url):
    env = env_factory() if public_url else env_factory(settings={"public_url": ""})
    pointer = f', resource_metadata="{env.base}/.well-known/oauth-protected-resource"' if public_url else ""
    missing = 'Bearer realm="it-support"' + pointer
    invalid = 'Bearer realm="it-support", error="invalid_token"' + pointer
    good = env.token_for(OP_ALICE)
    tid, revoked = env.relay.auth.create_token(OP_ALICE, "revoked")
    assert env.relay.auth.revoke_token(tid)
    disabled = env.token_for("22222222-2222-4222-8222-222222222222")
    assert env.relay.auth.disable_operator("22222222-2222-4222-8222-222222222222")
    cases = [(missing, h) for h in ({}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer"}, {"X-It-Support-User-Id": OP_ALICE})]
    cases += [(invalid, {"Authorization": "Bearer " + t}) for t in ("its_wrong", good + "x", "y" * 600, revoked, disabled)]
    for path in ("/mcp", "/"):
        for method in ("POST", "GET", "DELETE"):
            for expected, h in cases:
                r = httpx.request(method, f"{env.base}{path}", headers={"Accept": "application/json, text/event-stream", **h},
                                  json=LIST_PCS if method == "POST" else None, timeout=10)
                assert r.status_code == 401, (method, path, h)
                assert r.headers["www-authenticate"] == expected, (method, path, h)
                assert r.json() == {"error": "unauthorized"}


def test_challenge_without_public_url_has_no_metadata_pointer():
    assert challenge() == 'Bearer realm="it-support"'


def test_valid_token_is_the_operator(env):
    for body in ({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, LIST_PCS):
        assert _post(env, env.headers(), body).status_code == 200
    r = _post(env, {**env.headers(), "Authorization": "bearer " + env.token_for(OP_ALICE)})   # the scheme is case-insensitive
    assert r.status_code == 200


def test_revoked_token_and_disabled_operator_are_refused_at_once(env):
    h = env.headers()
    assert _post(env, h).status_code == 200
    tid = env.relay.auth.list_operators()[0]["tokens"][0]["id"]
    assert env.relay.auth.revoke_token(tid)
    assert _post(env, h).status_code == 401
    other = env.headers("22222222-2222-4222-8222-222222222222")
    assert _post(env, other).status_code == 200
    assert env.relay.auth.disable_operator("22222222-2222-4222-8222-222222222222")
    assert _post(env, other).status_code == 401


def test_the_token_never_reaches_logs_or_audit(env, caplog):
    import logging
    token = env.token_for(OP_ALICE)
    with caplog.at_level(logging.DEBUG):
        _post(env, env.headers())
        _post(env, {"Authorization": "Bearer its_" + "z" * 43})
    assert token not in caplog.text and "z" * 43 not in caplog.text


def test_healthz_has_no_identity_fields(env):
    j = httpx.get(f"{env.base}/healthz").json()
    assert j["ok"] is True and not [k for k in j if "identity" in k or "gateway" in k]


def test_tools_run_as_the_token_operator(env):
    from test_quick import publish
    publish(env)
    r = run(env.tool("support_quick_link", {"purpose": "name check"}))
    assert r["isError"] is False and r["data"]["operator"] == MEMBERS[OP_ALICE]


# -- CLI
def _cli(monkeypatch, tmp_path, *argv) -> tuple[int, str]:
    monkeypatch.setenv("IT_SUPPORT_DATA_DIR", str(tmp_path / "cli-data"))
    monkeypatch.delenv("IT_SUPPORT_CONFIG", raising=False)
    buf = io.StringIO()
    with redirect_stdout(buf):
        try:
            cli.main(list(argv))
            code = 0
        except SystemExit as e:
            code = int(e.code or 0)
    return code, buf.getvalue()


def test_cli_add_token_list_revoke(monkeypatch, tmp_path, capsys):
    code, out = _cli(monkeypatch, tmp_path, "operators", "add", "--name", "Ivan Operator", "--label", "first")
    assert code == 0
    token = next(l.split()[1] for l in out.splitlines() if l.startswith("token ") and not l.startswith("token id"))
    oid = out.split()[1]
    uuid.UUID(oid)
    tid1 = next(l.split()[2] for l in out.splitlines() if l.startswith("token id"))
    code, out2 = _cli(monkeypatch, tmp_path, "operators", "token", "--operator", oid, "--label", "second")
    assert code == 0 and "its_" in out2
    token2 = next(l.split()[1] for l in out2.splitlines() if l.startswith("token ") and not l.startswith("token id"))
    code, listing = _cli(monkeypatch, tmp_path, "operators", "list")
    assert code == 0 and oid in listing and "Ivan Operator" in listing and "first" in listing and "second" in listing
    assert token not in listing and token2 not in listing and "its_" not in listing
    store = AuthStore(tmp_path / "cli-data" / "auth.sqlite3")
    try:
        assert store.lookup(token).user_id == oid and store.lookup(token2).user_id == oid
        code, out3 = _cli(monkeypatch, tmp_path, "operators", "revoke", "--token-id", tid1)
        assert code == 0 and "revoked" in out3 and store.lookup(token) is None and store.lookup(token2) is not None
        code, _ = _cli(monkeypatch, tmp_path, "operators", "revoke", "--operator", oid)
        assert code == 0 and store.lookup(token2) is None
    finally:
        store.close()
    assert "DISABLED" in _cli(monkeypatch, tmp_path, "operators", "list")[1]
    assert _cli(monkeypatch, tmp_path, "operators", "revoke", "--token-id", "nope")[0] == 1
    assert _cli(monkeypatch, tmp_path, "operators", "token", "--operator", oid)[0] == 1     # disabled: no new token
    capsys.readouterr()


def test_cli_revoke_needs_exactly_one_target(monkeypatch, tmp_path, capsys):
    assert _cli(monkeypatch, tmp_path, "operators", "revoke")[0] == 2
    assert _cli(monkeypatch, tmp_path, "operators", "revoke", "--token-id", "a", "--operator", "b")[0] == 2
    assert _cli(monkeypatch, tmp_path, "operators", "add")[0] == 2
    capsys.readouterr()
