# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Spec tests: bearer tokens identify the operator on /mcp; the auth store keeps no plaintext; the operators CLI."""
from __future__ import annotations

import io
import re
import uuid
from contextlib import redirect_stdout

import httpx
import pytest

from conftest import OP_ALICE, OP_BOB, new_daemon, run
from it_support import cli
from it_support.auth import AuthStore

BODY = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}


def post(env, headers: dict) -> httpx.Response:
    with httpx.Client(timeout=10) as c:
        return c.post(f"{env.base}/mcp", headers={"Content-Type": "application/json", **headers}, json=BODY)


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def assert_401(r: httpx.Response) -> None:
    assert r.status_code == 401, r.text
    assert r.headers["www-authenticate"].startswith("Bearer")


def cli_run(monkeypatch, data_dir, *argv: str) -> tuple[int, str]:
    monkeypatch.setenv("IT_SUPPORT_DATA_DIR", str(data_dir))
    buf = io.StringIO()
    code = 0
    with redirect_stdout(buf):
        try:
            cli.main(list(argv))
        except SystemExit as exc:
            code = exc.code or 0
    return code, buf.getvalue()


# -- /mcp bearer
def test_valid_token_authenticates(env):
    assert post(env, bearer(env.token_for(OP_ALICE))).status_code == 200


def test_token_prefix(env):
    assert env.token_for(OP_ALICE).startswith("its_")


def test_wrong_token_401(env):
    env.token_for(OP_ALICE)
    assert_401(post(env, bearer("its_" + "z" * 43)))
    assert_401(post(env, bearer("garbage")))


def test_missing_header_401(env):
    assert_401(post(env, {}))


def test_empty_bearer_401(env):
    assert_401(post(env, {"Authorization": "Bearer"}))


def test_revoked_token_401(env):
    tok = env.token_for(OP_ALICE)
    assert post(env, bearer(tok)).status_code == 200
    (tid,) = [t["id"] for o in env.relay.auth.list_operators() if o["id"] == OP_ALICE for t in o["tokens"]]
    assert env.relay.auth.revoke_token(tid)
    assert_401(post(env, bearer(tok)))


def test_disabled_operator_401(env):
    tok = env.token_for(OP_BOB)
    assert post(env, bearer(tok)).status_code == 200
    assert env.relay.auth.disable_operator(OP_BOB)
    assert_401(post(env, bearer(tok)))


def test_user_id_header_alone_grants_nothing(env):
    assert_401(post(env, {"X-It-Support-User-Id": OP_ALICE}))
    env.token_for(OP_ALICE)
    assert_401(post(env, {"X-It-Support-User-Id": OP_ALICE}))
    assert_401(post(env, {"X-It-Support-User-Id": str(uuid.uuid4()), **bearer("its_" + "q" * 43)}))


def test_header_does_not_override_token_identity(env):
    """A valid Bob token with Alice's X-It-Support-User-Id must still be Bob."""
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        tok = env.token_for(OP_BOB)
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(f"{env.base}/mcp", headers={**bearer(tok), "X-It-Support-User-Id": OP_ALICE, "Content-Type": "application/json"}, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "support_session_open", "arguments": {"pc": pc_id, "purpose": "who am i"}}})
        text = r.json()["result"]["content"][0]["text"]
        assert "Bob" in text and "Алиса" not in text
    run(go())


def test_identity_reaches_tool_layer_and_operators_are_distinct(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        a = await env.tool("support_session_open", {"pc": pc_id, "purpose": "step3 identity"}, user=OP_ALICE)
        assert not a["isError"], a["text"]
        assert "Алиса Админова" in [p["name"] for p in a["data"]["participants"]]
        assert "Алиса Админова" in env.journal()
        b = await env.tool("support_session_open", {"pc": pc_id, "purpose": "step3 identity"}, user=OP_BOB)
        assert not b["isError"], b["text"]
        assert sorted(p["name"] for p in b["data"]["participants"]) == sorted(["Алиса Админова", "Bob"])
    run(go())
    assert env.token_for(OP_ALICE) != env.token_for(OP_BOB)


# -- store
def test_no_plaintext_token_in_db_bytes(tmp_path):
    path = tmp_path / "d" / "auth.sqlite3"
    s = AuthStore(path)
    op = s.create_operator("Ivan")
    toks = [s.create_token(op.user_id, "x")[1] for _ in range(3)]
    assert len(set(toks)) == 3 and all(t.startswith("its_") for t in toks)
    s.close()
    blob = b"".join(p.read_bytes() for p in path.parent.glob("auth.sqlite3*"))
    for t in toks:
        assert t.encode() not in blob and t[4:].encode() not in blob


def test_two_operators_distinct_identities(tmp_path):
    s = AuthStore(tmp_path / "auth.sqlite3")
    a, b = s.create_operator("A"), s.create_operator("B")
    ta, tb = s.create_token(a.user_id)[1], s.create_token(b.user_id)[1]
    assert a.user_id != b.user_id and s.lookup(ta) == a and s.lookup(tb) == b
    s.close()


# -- CLI
def test_cli_add_list_revoke(env_factory, monkeypatch, tmp_path):
    e = env_factory()
    data = e.settings.data_dir
    code, out = cli_run(monkeypatch, data, "operators", "add", "--name", "Cli Op")
    assert code == 0
    token = re.search(r"its_[A-Za-z0-9_-]+", out).group(0)
    assert post(e, bearer(token)).status_code == 200
    code, listing = cli_run(monkeypatch, data, "operators", "list")
    assert code == 0 and "Cli Op" in listing and token not in listing and token[4:] not in listing
    tid = re.search(r"token id (\S+)", out).group(1)
    code, _ = cli_run(monkeypatch, data, "operators", "revoke", "--token-id", tid)
    assert code == 0
    assert_401(post(e, bearer(token)))
