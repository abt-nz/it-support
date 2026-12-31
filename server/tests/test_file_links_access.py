# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Whose a file link is: the owner's access is checked when the link is used and before an upload is saved, and one caller's
slot, links and limit are not another's."""
from __future__ import annotations

import asyncio
import json
import os
import re

import httpx
import pytest

from conftest import OP_ALICE, OP_BOB, run
from it_support import storage
from test_file_links import (HEX, TOOL, answer, audit_on, done_events, drop, get, link, own_file, put, refused, rows,
                             send_rest, sha, spent, started_download, started_upload, up, upload_dirs)
from test_gateway_pools import USER1, USER2, g, gok, gpost, pools_env, rpc
from test_oauth import get_tokens
from test_pools_admin import aadm
from test_prelogin_raw import until
from test_review_nits_16 import audit_events

MIB = 1 << 20


# ------------------------------------------------------------------ helpers

def call_with(env, token: str, **args) -> dict:
    """The tool called with this bearer token."""
    r = httpx.post(f"{env.base}/mcp", headers={"Authorization": f"Bearer {token}"}, timeout=20, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": TOOL, "arguments": args}})
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    text = res["content"][0]["text"]
    return {"isError": res["isError"], "text": text, "data": None if res["isError"] else json.loads(text)}


def url_with(env, token: str, **args) -> str:
    r = call_with(env, token, **args)
    assert not r["isError"], r["text"]
    return r["data"]["url"]


def both_links(env, token: str) -> tuple[str, str]:
    """An upload link and a download link of OP_ALICE, made with this token."""
    path, _ = own_file(env, "f.bin", b"saved")
    return url_with(env, token, direction="upload", name="f.bin"), url_with(env, token, direction="download", executor_path=path)


def new_token(env, user: str = OP_ALICE) -> tuple[str, str]:
    env.token_for(user)  # the operator exists
    return env.relay.auth.create_token(user, "for links")


async def all_refused(env, upload: str, download: str) -> None:
    refused(await put(upload, b"x"), 403, "access_ended")
    refused(await get(download), 403, "access_ended")
    assert not spent(env, upload) and not spent(env, download) and upload_dirs(env) == []


async def upload_ended_midway(env, url: str, end) -> None:
    """Send half of an upload, call `await end()`, send the rest: the body is read, then nothing is kept."""
    body = os.urandom(100_000)
    reader, writer = await started_upload(env, url, len(body))
    try:
        await send_rest(writer, body[:50_000])
        await end()
        await send_rest(writer, body[50_000:])
        status, headers, raw = await answer(reader)
    finally:
        drop(writer)
    assert status == 403 and json.loads(raw) == {"error": "access_ended"}, (status, raw)
    assert headers.get("connection") == "close" and headers["cache-control"] == "no-store"
    assert spent(env, url)
    await until(lambda: not upload_dirs(env))
    await until(lambda: env.relay.file_links.running == {})


# ------------------------------------------------------------------ a bearer operator

@pytest.mark.parametrize("how", ["token-revoked", "operator-disabled"])
def test_access_ended_after_the_link_was_made(env, how):
    async def go():
        tid, token = new_token(env)
        upload, download = both_links(env, token)
        _, other = new_token(env)
        others_upload, others_download = both_links(env, other)
        if how == "token-revoked":
            assert env.relay.auth.revoke_token(tid)
            await all_refused(env, upload, download)
            assert (await put(others_upload, b"x")).status_code == 200  # another token of the same operator
            assert (await get(others_download)).status_code == 200
        else:
            assert env.relay.auth.disable_operator(OP_ALICE)
            await all_refused(env, upload, download)
            await all_refused(env, others_upload, others_download)
    run(go())


@pytest.mark.parametrize("how", ["grant", "source-token"])
def test_a_link_of_an_oauth_grant(env, how):
    async def go():
        _client, tokens = get_tokens(env)
        upload, download = both_links(env, tokens["access_token"])
        before = url_with(env, tokens["access_token"], direction="upload", name="before")
        assert (await put(before, b"x")).status_code == 200
        [grant] = env.relay.auth.list_grants()
        if how == "grant":
            assert env.relay.auth.revoke_grant(grant["id"])
        else:
            assert env.relay.auth.revoke_token(grant["source_token_id"])
        refused(await put(upload, b"x"), 403, "access_ended")
        refused(await get(download), 403, "access_ended")
        assert not spent(env, upload) and not spent(env, download) and len(upload_dirs(env)) == 1
    run(go())


@pytest.mark.parametrize("how", ["token-revoked", "operator-disabled"])
def test_access_ended_while_the_body_is_on_its_way(env, caplog, how):
    audit_on(caplog)

    async def go():
        tid, token = new_token(env)
        url = url_with(env, token, direction="upload", name="f.bin")

        async def end():
            assert env.relay.auth.revoke_token(tid) if how == "token-revoked" else env.relay.auth.disable_operator(OP_ALICE)
        await upload_ended_midway(env, url, end)
        done = (await done_events(caplog))[0]
        assert done["result"] == "access_ended" and not done.get("sha256") and not done.get("path")
    run(go())


def test_a_download_that_runs_goes_on(env, caplog):
    audit_on(caplog)

    async def go():
        data = os.urandom(16 * MIB)
        path, _ = own_file(env, "big.bin", data)
        tid, token = new_token(env)
        url = url_with(env, token, direction="download", executor_path=path)
        reader, writer, headers = await started_download(env, url)
        try:
            assert env.relay.auth.revoke_token(tid)
            got = await asyncio.wait_for(reader.readexactly(int(headers["content-length"])), 60)
        finally:
            drop(writer)
        assert got == data
        [done] = await done_events(caplog)
        assert done["result"] == "ok" and done["sha256"] == sha(data)
    run(go())


def test_an_access_that_cannot_be_checked(env, monkeypatch):
    async def go():
        _, token = new_token(env)
        upload, download = both_links(env, token)

        def fail(*a, **k):
            raise RuntimeError("the store is gone")
        with monkeypatch.context() as patch:
            patch.setattr(env.relay.auth, "credential_live", fail)
            for r in (await put(upload, b"x"), await get(download)):
                refused(r, 503, "unavailable")
                assert r.headers["retry-after"] == "60"
        assert not spent(env, upload) and not spent(env, download) and upload_dirs(env) == []
        assert (await put(upload, b"x")).status_code == 200
        assert (await get(download)).status_code == 200
    run(go())


def test_an_access_that_cannot_be_checked_before_saving(env, monkeypatch):
    async def go():
        _, token = new_token(env)
        url = url_with(env, token, direction="upload", name="f.bin")

        def fail(*a, **k):
            raise RuntimeError("the store is gone")
        reader, writer = await started_upload(env, url, 10)
        try:
            with monkeypatch.context() as patch:
                patch.setattr(env.relay.auth, "credential_live", fail)
                await send_rest(writer, b"0123456789")
                status, _, raw = await answer(reader)
        finally:
            drop(writer)
        assert status == 503 and json.loads(raw) == {"error": "unavailable"}, (status, raw)
        assert spent(env, url)
        await until(lambda: not upload_dirs(env))
    run(go())


# ------------------------------------------------------------------ a gateway principal

async def gurl(env, agent: str = "a", user: str = USER1, **args) -> str:
    return (await gok(env, agent, TOOL, args, user=user))["url"]


async def gboth(env, agent: str = "a") -> tuple[str, str]:
    path, _ = own_file(env, "f.bin", b"saved", user=USER1, agent=agent)
    return (await gurl(env, agent, direction="upload", name="f.bin"),
            await gurl(env, agent, direction="download", executor_path=path))


def test_a_gateway_principal_has_its_own_slot(env_factory, caplog):
    env = pools_env(env_factory)
    audit_on(caplog)

    async def go():
        issued = await gok(env, "a", TOOL, {"direction": "upload", "name": "f.bin"})
        r = await put(issued["url"], b"from agent a")
        assert r.status_code == 200, r.text
        path = r.json()["executor_path"]
        assert re.fullmatch(rf"storage/tmp/{USER1}/support/agent=a/upload-[0-9a-f]{{32}}/f\.bin", path)
        assert (env.root / path).read_bytes() == b"from agent a"
        fetched = await get(await gurl(env, direction="download", executor_path=path))
        assert fetched.status_code == 200 and fetched.content == b"from agent a"
        await done_events(caplog, 2)
        for name in ("file_link_issued", "file_link_used", "file_link_done"):
            events = audit_events(caplog, name)
            assert len(events) == 2 and all((e["user"], e["agent_id"]) == (USER1, "a") for e in events), events
    run(go())


ENDINGS = {
    "pool-suspended": ("/admin/pools/a/suspend", {"reason": "abuse"}),
    "pool-closed": ("/admin/pools/a/close", {"reason": "gone"}),
    "principal-ended": ("/admin/principals/end", {"user_id": USER1, "agent_id": "a"}),
    "ended-in-every-pool": ("/admin/principals/end", {"user_id": USER1, "agent_id": None}),
}


async def end_access(env, how: str) -> None:
    path, body = ENDINGS[how]
    r = await aadm(env, "POST", path, body)
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("how", ENDINGS)
def test_the_end_of_a_gateway_principals_access(env_factory, how):
    env = pools_env(env_factory)

    async def go():
        upload, download = await gboth(env)
        other = await gurl(env, "b", direction="upload", name="f.bin")
        await end_access(env, how)
        await all_refused(env, upload, download)
        r = await put(other, b"x")
        if how == "ended-in-every-pool":
            refused(r, 403, "access_ended")
        else:
            assert r.status_code == 200, r.text  # agent b of the same user
        if how in ("principal-ended", "ended-in-every-pool"):
            await asyncio.sleep(1.01)  # a token's iat is whole seconds: the next call's must be of a later second than the end
            upload, download = await gboth(env)
            assert (await put(upload, b"y")).status_code == 200  # a link made after the end works
            assert (await get(download)).content == b"saved"
    run(go())


@pytest.mark.parametrize("how", ENDINGS)
def test_the_end_of_a_gateway_principals_access_during_an_upload(env_factory, how):
    env = pools_env(env_factory)

    async def go():
        url = await gurl(env, direction="upload", name="f.bin")

        async def end():
            await end_access(env, how)
        await upload_ended_midway(env, url, end)
    run(go())


@pytest.mark.parametrize("method", ["pool_is_active", "principal_ended_since"])
def test_a_gateway_access_that_cannot_be_checked(env_factory, monkeypatch, method):
    env = pools_env(env_factory)

    async def go():
        upload, download = await gboth(env)

        def fail(*a, **k):
            raise RuntimeError("the store is gone")
        with monkeypatch.context() as patch:
            patch.setattr(env.relay.store, method, fail)
            refused(await put(upload, b"x"), 503, "unavailable")
            refused(await get(download), 503, "unavailable")
        assert not spent(env, upload) and not spent(env, download) and upload_dirs(env) == []
        assert (await put(upload, b"x")).status_code == 200
    run(go())


def test_access_that_ends_while_a_download_link_is_being_made(env_factory, monkeypatch):
    env = pools_env(env_factory)

    async def go():
        path, _ = own_file(env, "f", b"a", user=USER1, agent="a")
        real = storage.saved_file

        def ended_meanwhile(*args, **kw):
            env.relay.store.principal_end_mark(USER1, "a")  # principals/end arrives while the relay looks at the file
            return real(*args, **kw)
        monkeypatch.setattr(storage, "saved_file", ended_meanwhile)
        r = await g(env, "a", TOOL, {"direction": "download", "executor_path": path})
        assert r["isError"] and "principal_ended" in r["text"], r["text"]
        assert rows(env) == 0
    run(go())


# ------------------------------------------------------------------ foreign slots

def test_no_caller_gets_the_file_of_another_slot(env_factory):
    env = pools_env(env_factory)
    env.relay.auth.create_operator("the same user as a bearer", operator_id=USER1)
    _, bearer = env.relay.auth.create_token(USER1, "links")

    async def go():
        files = {
            "a": own_file(env, "f", b"a", user=USER1, agent="a")[0],
            "b": own_file(env, "f", b"b", user=USER1, agent="b")[0],
            "bearer": own_file(env, "f", b"bearer", user=USER1)[0],
            "other-user": own_file(env, "f", b"other", user=USER2, agent="a")[0],
        }
        for name, path in files.items():
            r = await g(env, "a", TOOL, {"direction": "download", "executor_path": path})
            if name == "a":
                assert not r["isError"], r["text"]
                assert (await get(r["data"]["url"])).content == b"a"
            else:
                assert r["isError"] and "path_not_allowed" in r["text"], (name, r["text"])
            r = call_with(env, bearer, direction="download", executor_path=path)
            if name == "bearer":
                assert not r["isError"], r["text"]
                assert (await get(r["data"]["url"])).content == b"bearer"
            else:
                assert r["isError"] and "path_not_allowed" in r["text"], (name, r["text"])
        assert rows(env) == 2
    run(go())


def test_a_link_in_the_own_slot_to_a_foreign_file_gets_nothing(env_factory):
    env = pools_env(env_factory)

    async def go():
        theirs, disk = own_file(env, "f", b"theirs", user=USER1, agent="b", directory=f"upload-{HEX}")
        mine, _ = own_file(env, "f", b"mine", user=USER1, agent="a")
        base = env.root / mine.rsplit("/", 2)[0]
        os.symlink(disk, base / ("s_" + "a" * 20) / "stolen")
        os.symlink(disk.parent, base / "s_stolen")
        for leaf in (f"s_{'a' * 20}/stolen", "s_stolen/f"):
            r = await g(env, "a", TOOL, {"direction": "download", "executor_path": f"{mine.rsplit('/', 2)[0]}/{leaf}"})
            assert r["isError"] and "not_found" in r["text"], (leaf, r["text"])
    run(go())


def test_the_limit_is_per_caller_and_agent(env_factory):
    env = pools_env(env_factory)
    env.relay.auth.create_operator("the same user as a bearer", operator_id=USER1)
    _, bearer = env.relay.auth.create_token(USER1, "links")

    async def go():
        for i in range(5):
            await gurl(env, "a", direction="upload", name=f"f{i}")
        r = await g(env, "a", TOOL, {"direction": "upload", "name": "f"})
        assert r["isError"] and "link_limit" in r["text"], r["text"]
        await gurl(env, "b", direction="upload", name="f")  # the same user through another agent
        await gurl(env, "a", user=USER2, direction="upload", name="f")
        for i in range(5):
            url_with(env, bearer, direction="upload", name=f"f{i}")  # and as a bearer operator
        r = call_with(env, bearer, direction="upload", name="f")
        assert r["isError"] and "link_limit" in r["text"], r["text"]
    run(go())


def test_switched_off_for_a_gateway_principal(env_factory):
    env = pools_env(env_factory, file_links=False)

    async def go():
        r = await asyncio.to_thread(gpost, env, rpc("tools/list"), agent="a")
        listed = r.json()["result"]["tools"]
        assert listed and TOOL not in json.dumps(listed)
        got = await g(env, "a", TOOL, {"direction": "upload", "name": "f"})
        assert got["isError"] and f"unknown tool: {TOOL}" in got["text"], got["text"]
    run(go())


def test_two_operators_share_nothing(env):
    async def go():
        path, _ = own_file(env, "f", b"alice")
        _, bob = new_token(env, OP_BOB)
        r = call_with(env, bob, direction="download", executor_path=path)
        assert r["isError"] and "path_not_allowed" in r["text"], r["text"]
        assert (await up(env, b"alice too")).status_code == 200
        assert (await link(env, direction="download", executor_path=path))["name"] == "f"
    run(go())
