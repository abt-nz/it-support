# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Quick support (PROTOCOL.md "Quick support"): a one-shot, no-install session through a per-ticket EXE.

Covers the relay side end to end against the real app (conftest) and the fake daemon: ticket issue, `GET /dist/quick`, the
`/enroll` quick branch, the auto-open as the issuer, the webhook notice, the forced consent mode, exec rights and the end of life
(every end revokes the PC row and kicks the tunnel 4403)."""
from __future__ import annotations

import asyncio
import gc
import hashlib
import json
import re
import socket
import struct
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import Request
from fastapi.responses import JSONResponse

import conftest
from it_support import app as srv
from it_support import notify as notify_mod
from it_support import quick
from it_support.notify import Notifier, sign
from it_support.config import QUICK_MIN_RELEASE
from conftest import OP_ALICE, OP_BOB, OP_EVE, PROJECT_NUM, fake_exe, read_journal, run
from fake_daemon import FakeDaemon, Rejected, new_key, pub_b64
from it_support.state import is_quick

OK_VERSION = "261101-202611131600-abc1234"      # == QUICK_MIN_RELEASE
OLD_VERSION = "261101-202611131511-abc1234"     # the release published when quick mode was designed: must be refused
EXE = fake_exe(body=b"quick-exe-body" * 200)
ALICE = conftest.MEMBERS[OP_ALICE]


# ------------------------------------------------------------------ harness

def publish(env, version: str = OK_VERSION, exe: bytes = EXE) -> str:
    """Publish a manifest with one windows/amd64 artifact; returns its file name."""
    (env.dist / "it-support.exe").write_bytes(exe)
    (env.dist / "manifest.json").write_text(json.dumps({"version": version, "artifacts": [
        {"file": "it-support.exe", "sha256": hashlib.sha256(exe).hexdigest(), "os": "windows", "arch": "amd64", "size": len(exe)}]}))
    return "it-support.exe"


def add_notify_route(env, status: int = 200) -> list[dict]:
    """The fake webhook gets `/notify`; every call is recorded, `env.hook.state.notify_status` picks the answer.
    A non-empty `env.hook.state.notify_script` (a list of statuses) answers request by request first, whatever the timing."""
    calls: list[dict] = []
    env.hook.state.notify_status = status
    env.hook.state.notify_script = []

    @env.hook.post("/notify")
    async def notify(request: Request):
        raw = await request.body()
        calls.append({"body": json.loads(raw), "raw": raw, "headers": dict(request.headers)})
        scripted = env.hook.state.notify_script
        return JSONResponse({"ok": True}, status_code=scripted.pop(0) if scripted else env.hook.state.notify_status)

    return calls


@pytest.fixture()
def qenv(env_factory):
    """A relay with a quick-capable release published and the webhook's notify route; `.notes` = recorded notify calls."""
    e = env_factory(settings={"idle_s": 1200.0})
    publish(e)
    e.notes = add_notify_route(e)
    return e


def ticket_of(url: str) -> str:
    m = re.search(r"/dist/quick\?k=([A-Za-z0-9_-]+)$", url)
    assert m, url
    return m.group(1)


async def issue(env, user=OP_ALICE, **args) -> dict:
    r = await env.tool("support_quick_link", {"purpose": "fix the printer", **args}, user=user)
    assert not r["isError"], r["text"]
    return r["data"]


async def enroll_quick(env, ticket: str, *, hostname: str = "WIN-CLIENT", pubkey: str | None = None, **extra) -> httpx.Response:
    async with httpx.AsyncClient() as c:
        return await c.post(f"{env.base}/enroll", json={
            "quick_ticket": ticket, "hostname": hostname, "os": {"name": "windows", "build": "22631"},
            "daemon_pubkey": pubkey or pub_b64(new_key()), "daemon_version": "261101-test", **extra})


async def launch(env, *, user=OP_ALICE, connect=True, hostname="WIN-CLIENT", dkw=None, **args):
    """issue -> enroll -> (connect). Returns (daemon, pc_id, link_data). The relay opens the session by itself after connect."""
    data = await issue(env, user=user, **args)
    sk = new_key()
    r = await enroll_quick(env, ticket_of(data["download_url"]), hostname=hostname, pubkey=pub_b64(sk))
    assert r.status_code == 200, r.text
    pc_id = r.json()["pc_id"]
    d = FakeDaemon(f"{env.ws_base}/tunnel", pc_id, sk, PROJECT_NUM, hostname=hostname, **(dkw or {}))
    if connect:
        await d.connect()
    return d, pc_id, data


async def until(pred, timeout=30.0):
    # long on purpose: a stalled runner must not fail a test
    end = asyncio.get_running_loop().time() + timeout
    while not pred():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.03)


def row(env, pc_id):
    return env.relay.store.pc(pc_id)


def journal_of(env, pc_id) -> str:
    pc = row(env, pc_id)
    return "\n".join(read_journal(env.relay.journal, pc["name"], pc_id))


async def live_session(env, pc_id):
    """Wait until the auto-open produced an active session on the PC; return it."""
    await until(lambda: env.relay.sessions.for_pc(pc_id) is not None and env.relay.sessions.for_pc(pc_id).state == "active")
    return env.relay.sessions.for_pc(pc_id)


def parse_trailer(blob: bytes):
    assert blob.endswith(quick.TRAILER_MAGIC)
    (n,) = struct.unpack("<I", blob[-12:-8])
    return json.loads(blob[-12 - n:-12]), n


async def journal_has(env, pc_id, *needles: str, timeout=30.0) -> str:
    """The journal is written after the row is revoked (by the relay thread), so a client that sees `revoked` may not see the
    line yet: wait, bounded, until every needle is in the journal; returns the journal."""
    # long on purpose: a stalled runner must not fail a test
    await until(lambda: all(n in journal_of(env, pc_id) for n in needles), timeout)
    return journal_of(env, pc_id)


def assert_ended(env, pc_id, *, reason: str | None = None, timeout=30.0):
    """Sync (callers are many): polls the journal for QUICK_END (and the reason) for up to `timeout` s, then asserts."""
    # long on purpose: a stalled runner must not fail a test
    assert row(env, pc_id)["state"] == "revoked"
    end = time.monotonic() + timeout
    while True:
        j = journal_of(env, pc_id)
        if "QUICK_END" in j and (reason is None or f"reason={reason}" in j) or time.monotonic() > end:
            break
        time.sleep(0.03)
    assert "QUICK_END" in j and (reason is None or f"reason={reason}" in j), j


# ------------------------------------------------------------------ unit: release stamp, trailer, notice text

@pytest.mark.parametrize("version,stamp", [
    ("261101-202611131600-abc1234", "202611131600"), ("261101-202611131511-abc", "202611131511"),
    ("261101-20261113-abc", "202611130000"), ("261101-20261113160000-abc", "202611131600"),
    ("261101-test", None), ("261101", None), ("", None), ("a-b-c", None), ("261101-2026111316-abc", None)])
def test_release_stamp(version, stamp):
    assert quick.release_stamp(version) == stamp


def test_min_release_constant():
    assert QUICK_MIN_RELEASE == "202611131600"


def test_trailer_roundtrip_and_size_cap():
    t = quick.build_trailer(enroll_url="https://x/support", ticket="tk", project_num="1901", operator="Алиса")
    doc, n = parse_trailer(b"MZ-exe" + t)
    assert doc == {"v": 1, "enroll_url": "https://x/support", "ticket": "tk", "project_num": "1901", "operator": "Алиса"}
    assert n <= quick.TRAILER_MAX and t.endswith(b"ABTQK1\0\0")
    with pytest.raises(ValueError):
        quick.build_trailer(enroll_url="https://x", ticket="t", project_num="1", operator="я" * 3000)


# The same bytes are parsed by the daemon's Go test (core/quick/trailer_relay_vector_test.go, relayTrailerHex).
RELAY_TRAILER_HEX = ("7b2276223a312c22656e726f6c6c5f75726c223a2268747470733a2f2f737570706f72742e6578616d706c652e636f6d2f737570706f7274222c227469636b6574223a22546b2d5f61626331323358595a222c2270726f6a6563745f6e756d223a2231393031222c226f70657261746f72223a22d090d0bbd0b8d181d0b020d090d0b4d0bcd0b8d0bdd0bed0b2d0b0227d91000000414254514b310000")


def test_trailer_bytes_match_the_vector_the_go_daemon_parses():
    t = quick.build_trailer(enroll_url="https://support.example.com/support", ticket="Tk-_abc123XYZ", project_num="1901", operator="Алиса Админова")
    assert t.hex() == RELAY_TRAILER_HEX


def test_notice_text_sanitises_pc_text_and_is_capped():
    t = quick.notice_text(host="evil](http://x) <b>", user="u`ser*", ip="1.2.3.4", elevated=True, purpose="why [x](http://y)",
                          session_id="s1", kind="manual", link_markdown="[Open](http://v/view#k=1)")
    assert t.count("](") == 1 and "<" not in t and "`" not in t and "*" not in t   # only our own link survives
    u = quick.notice_text(host="a_b\\c", user="x_y", ip="1.1.1.1", elevated=False, purpose="p", session_id="s", kind="manual", link_markdown="L")
    assert "abc" in u and "xy" in u and "\\" not in u.split(". Purpose")[0] and "_" not in u.split(". Purpose")[0]
    assert "running as administrator" in t and "s1" in t and "manual" in t
    big = quick.notice_text(host="h", user=None, ip="1.1.1.1", elevated=False, purpose="p" * 5000, session_id="s", kind="ai", link_markdown="L")
    assert len(big) <= quick.NOTIFY_TEXT_MAX


# ------------------------------------------------------------------ support_quick_link: issue

def test_link_is_bound_to_the_issuer(qenv):
    async def go():
        d = await issue(qenv)
        assert d["download_url"].startswith(f"{qenv.base}/dist/quick?k=") and d["operator"] == ALICE
        t = ticket_of(d["download_url"])
        h = hashlib.sha256(t.encode()).hexdigest()
        assert d["quick_id"] == h[:8] and t not in json.dumps({k: v for k, v in d.items() if k != "download_url"})
        with qenv.relay.store._lock:
            r = dict(qenv.relay.store._db.execute("SELECT * FROM quick_tickets").fetchone())
        assert r["ticket_hash"] == h and r["issuer_id"] == OP_ALICE and r["issuer_name"] == ALICE and r["kind"] == "manual"
        assert r["purpose"] == "fix the printer" and r["used_at"] is None and r["downloads"] == 0
        assert t not in json.dumps(r)                         # stored hashed
        assert abs((r["expires_at"] - r["created_at"]) - 24 * 3600) < 5   # 24 h TTL
    run(go())


def test_pending_cap_is_five_per_issuer(qenv):
    async def go():
        urls = [(await issue(qenv))["download_url"] for _ in range(5)]
        r = await qenv.tool("support_quick_link", {"purpose": "sixth one"})
        assert r["isError"] and "quick_limit" in r["text"]
        other = await qenv.tool("support_quick_link", {"purpose": "bob's own"}, user=OP_BOB)   # per issuer, not global
        assert not other["isError"], other["text"]
        # a spent ticket no longer counts
        assert qenv.relay.store.quick_consume(ticket_of(urls[0])) is not None
        assert not (await qenv.tool("support_quick_link", {"purpose": "after one was spent"}))["isError"]
        assert (await qenv.tool("support_quick_link", {"purpose": "and again"}))["isError"]
        # an expired ticket does not count either
        with qenv.relay.store._lock:
            qenv.relay.store._db.execute("UPDATE quick_tickets SET expires_at=? WHERE issuer_id=?", (time.time() - 1, OP_ALICE))
        assert not (await qenv.tool("support_quick_link", {"purpose": "all expired"}))["isError"]
    run(go())


def test_link_argument_validation(qenv):
    async def go():
        for args in ({"purpose": "ab"}, {"purpose": "   "}, {}, {"purpose": "fine purpose", "kind": "robot"}):
            r = await qenv.tool("support_quick_link", args)
            assert r["isError"], args
        assert not (await qenv.tool("support_quick_link", {"purpose": "fine purpose", "kind": "ai"}))["isError"]
        r = await qenv.tool("support_quick_link", {"purpose": "not a member"}, user=OP_EVE)
        assert r["isError"]
        with qenv.relay.store._lock:
            assert qenv.relay.store._db.execute("SELECT COUNT(*) FROM quick_tickets WHERE issuer_id=?", (OP_EVE,)).fetchone()[0] == 0
    run(go())


def test_link_not_configured_without_public_url(env_factory):
    e = env_factory(settings={"public_url": ""})
    publish(e)

    async def go():
        r = await e.tool("support_quick_link", {"purpose": "no public url"})
        assert r["isError"] and "not_configured" in r["text"]
    run(go())


@pytest.mark.parametrize("version,ok", [
    (OLD_VERSION, False),                         # the published release at design time
    ("261101-202611131559-abc1234", False),       # one minute before the gate
    ("261101-202611131600-abc1234", True),        # exactly the gate
    ("261101-202611131601-abc1234", True),
    ("261101-20261114-abc1234", True),
    ("261101-20261113-abc1234", False),           # date-only stamp = 00:00, before 16:00
    ("261101-new", False),                        # unparseable
])
def test_release_gate(env_factory, version, ok):
    e = env_factory()
    publish(e, version)

    async def go():
        r = await e.tool("support_quick_link", {"purpose": "gate check"})
        assert r["isError"] is (not ok), r["text"]
        if not ok:
            assert "quick_unavailable" in r["text"]
            with e.relay.store._lock:
                assert e.relay.store._db.execute("SELECT COUNT(*) FROM quick_tickets").fetchone()[0] == 0   # no ticket is minted
    run(go())


def test_release_gate_without_a_published_release(env_factory):
    e = env_factory()

    async def go():
        r = await e.tool("support_quick_link", {"purpose": "nothing published"})
        assert r["isError"] and "quick_unavailable" in r["text"]
    run(go())


# ------------------------------------------------------------------ GET /dist/quick

def test_download_streams_manifest_exe_plus_trailer(qenv):
    async def go():
        d = await issue(qenv)
        t = ticket_of(d["download_url"])
        async with httpx.AsyncClient() as c:
            r = await c.get(d["download_url"])
        assert r.status_code == 200, r.text
        assert r.content.startswith(EXE) and len(r.content) > len(EXE)
        doc, n = parse_trailer(r.content)
        assert r.content[len(EXE):-12 - n] == b""          # exe bytes unchanged, nothing between exe and trailer
        assert doc == {"v": 1, "enroll_url": qenv.settings.public_url, "ticket": t, "project_num": PROJECT_NUM, "operator": ALICE}
        assert int(r.headers["content-length"]) == len(r.content)
        assert r.headers["cache-control"] == "no-store" and "it-support-quick-1901.exe" in r.headers["content-disposition"]
        # a download does not spend the ticket: enroll still works afterwards
        assert (await enroll_quick(qenv, t)).status_code == 200
    run(go())


def test_download_file_name_follows_the_brand_exe(env_factory):
    e = env_factory(settings={"idle_s": 1200.0, "brand_exe": "acme-help.exe"})
    publish(e)
    e.notes = add_notify_route(e)

    async def go():
        d = await issue(e)
        async with httpx.AsyncClient() as c:
            r = await c.get(d["download_url"])
        assert r.status_code == 200 and 'filename="acme-help-quick-1901.exe"' in r.headers["content-disposition"]
    run(go())


def test_an_interrupted_download_closes_its_file(env_factory, monkeypatch):
    e = env_factory(settings={"idle_s": 1200.0})
    publish(e, exe=fake_exe(body=b"quick" * (5 * 1024 * 1024)))  # far more than the socket buffers take
    e.notes = add_notify_route(e)
    opened = []

    def noting(path, *args, **kwargs):
        f = open(path, *args, **kwargs)
        if str(path).endswith("it-support.exe"):
            opened.append(f)  # kept here: only a close closes it
        return f

    monkeypatch.setattr(srv, "open", noting, raising=False)

    async def go():
        d = await issue(e)
        target = d["download_url"][len(e.base):]
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            s.settimeout(10)
            s.connect(("127.0.0.1", e.port))
            s.sendall(f"GET {target} HTTP/1.1\r\nHost: relay\r\n\r\n".encode())
            assert s.recv(1000).startswith(b"HTTP/1.1 200")
            assert len(opened) == 1 and not opened[0].closed, "the download is over already"
        await until(lambda: opened[0].closed, 10)
        async with httpx.AsyncClient(timeout=30) as c:  # and after a whole download
            assert (await c.get(d["download_url"])).status_code == 200
        await until(lambda: len(opened) == 2 and opened[1].closed, 10)

    gc.disable()  # the file must be closed by the answer's end, not by a collection that happens to run
    try:
        run(go())
    finally:
        gc.enable()


def test_download_is_capped_at_three(qenv):
    async def go():
        d = await issue(qenv)
        async with httpx.AsyncClient() as c:
            codes = [(await c.get(d["download_url"])).status_code for _ in range(4)]
        assert codes == [200, 200, 200, 403]
        # the cap is on downloads only: the ticket still enrolls
        assert (await enroll_quick(qenv, ticket_of(d["download_url"]))).status_code == 200
    run(go())


def test_download_refused_after_enroll_and_after_expiry(qenv):
    async def go():
        d1, d2 = await issue(qenv), await issue(qenv)
        assert (await enroll_quick(qenv, ticket_of(d1["download_url"]))).status_code == 200
        with qenv.relay.store._lock:
            qenv.relay.store._db.execute("UPDATE quick_tickets SET expires_at=? WHERE ticket_hash=?", (time.time() - 1, hashlib.sha256(ticket_of(d2["download_url"]).encode()).hexdigest()))
        async with httpx.AsyncClient() as c:
            assert (await c.get(d1["download_url"])).status_code == 403      # spent at enroll
            assert (await c.get(d2["download_url"])).status_code == 403      # expired
    run(go())


def test_download_bad_ticket_is_403_and_rate_limited(qenv):
    async def go():
        async with httpx.AsyncClient() as c:
            for bad in ("bogus", "", "x" * 300):
                res = await c.get(f"{qenv.base}/dist/quick", params={"k": bad})
                assert res.status_code == 403 and res.json() == {"error": "bad_ticket"} and res.headers["cache-control"] == "no-store"
            assert (await c.get(f"{qenv.base}/dist/quick")).status_code == 403
            assert (await c.get(f"{qenv.base}/dist/quick?k=nope")).status_code == 403       # 5th bad hit (limit 5 / 10 min)
            d = await issue(qenv)
            blocked = await c.get(d["download_url"])                                         # even a good ticket from that IP
            assert blocked.status_code == 429 and blocked.headers["retry-after"] == "60"
    run(go())


def test_download_refused_while_the_release_is_too_old(qenv):
    async def go():
        d = await issue(qenv)
        publish(qenv, OLD_VERSION, exe=fake_exe(body=b"old"))       # rollback after the link was issued
        async with httpx.AsyncClient() as c:
            res = await c.get(d["download_url"])
        assert res.status_code == 503 and res.json() == {"error": "quick_unavailable"}
        with qenv.relay.store._lock:
            assert qenv.relay.store._db.execute("SELECT downloads FROM quick_tickets").fetchone()[0] == 0   # a refused download is not counted
    run(go())


# ------------------------------------------------------------------ POST /enroll with quick_ticket

def test_quick_enroll_consumes_the_ticket_once(qenv):
    async def go():
        d = await issue(qenv)
        t = ticket_of(d["download_url"])
        r = await enroll_quick(qenv, t, hostname="WIN-CLIENT")
        assert r.status_code == 200
        b = r.json()
        assert b["quick"] is True and b["project_num"] == PROJECT_NUM and b["ws_url"].startswith("ws") and b["heartbeat_s"] == int(qenv.settings.heartbeat_s)
        pc = row(qenv, b["pc_id"])
        assert pc["machine_id"].startswith("quick:") and is_quick(pc) and pc["state"] == "active"
        assert pc["machine_id"] == "quick:" + hashlib.sha256(t.encode()).hexdigest()[:32]
        assert pc["name"] == "quick-WIN-CLIENT" and pc["hostname"] == "WIN-CLIENT"
        j = journal_of(qenv, b["pc_id"])
        assert "QUICK_ENROLL" in j and f"issuer={OP_ALICE}" in j and f"quick_id={d['quick_id']}" in j and "hostname=WIN-CLIENT" in j
        assert t not in j                                                                  # the ticket is never journaled
        again = await enroll_quick(qenv, t)
        assert again.status_code == 403 and again.json() == {"error": "bad_ticket"}
        assert len([p for p in qenv.relay.store.pcs() if is_quick(p)]) == 1
    run(go())


def test_quick_enroll_bad_ticket_is_403_and_rate_limited(qenv):
    async def go():
        for _ in range(5):
            assert (await enroll_quick(qenv, "bogus")).status_code == 403
        d = await issue(qenv)
        # the limiter is per IP and shared with the install-key path: the sixth attempt is refused before the ticket is looked at
        res = await enroll_quick(qenv, ticket_of(d["download_url"]))
        assert res.status_code == 429, res.text
        assert qenv.relay.store.quick_valid_for_download(ticket_of(d["download_url"]), 3) is not None   # not burned
    run(go())


def test_quick_enroll_malformed_body_does_not_burn_the_ticket(qenv):
    async def go():
        t = ticket_of((await issue(qenv))["download_url"])
        async with httpx.AsyncClient() as c:
            for body in ({"quick_ticket": t, "hostname": "", "daemon_pubkey": pub_b64(new_key())},
                         {"quick_ticket": t, "hostname": "H", "daemon_pubkey": "not-a-key"},
                         {"quick_ticket": t, "hostname": "H"},
                         {"quick_ticket": 5, "hostname": "H", "daemon_pubkey": pub_b64(new_key())}):
                assert (await c.post(f"{qenv.base}/enroll", json=body)).status_code == 400, body
        assert (await enroll_quick(qenv, t)).status_code == 200
    run(go())


def test_quick_enroll_needs_no_machine_id_and_no_install_key(qenv):
    async def go():
        t = ticket_of((await issue(qenv))["download_url"])
        r = await enroll_quick(qenv, t)                       # the body has neither machine_id nor install_key
        assert r.status_code == 200 and "install_key" not in r.text
    run(go())


def test_install_key_path_is_unchanged(qenv):
    async def go():
        sk = new_key()
        r = await qenv.enroll(machine_id="real-machine-1", hostname="WIN-REAL", pubkey=pub_b64(sk))
        assert r.status_code == 200 and "quick" not in r.json()
        pc = row(qenv, r.json()["pc_id"])
        assert not is_quick(pc) and pc["machine_id"] == "real-machine-1" and pc["name"] == "WIN-REAL"
        # re-enroll of the same machine keeps its pc_id (not consumed, not quick)
        again = await qenv.enroll(machine_id="real-machine-1", hostname="WIN-REAL", pubkey=pub_b64(sk))
        assert again.status_code == 200 and again.json()["pc_id"] == r.json()["pc_id"]
        bad = await qenv.enroll(machine_id="m2", pubkey=pub_b64(new_key()), key="wrong")
        assert bad.status_code == 403
        # a quick ticket is not an install key
        t = ticket_of((await issue(qenv))["download_url"])
        assert (await qenv.enroll(machine_id="m3", pubkey=pub_b64(new_key()), key=t)).status_code == 403
        assert qenv.relay.store.quick_valid_for_download(t, 3) is not None
    run(go())


def test_quick_pc_reenroll_with_the_install_key_cannot_be_a_quick_pc(qenv):
    """A regular enroll must not be able to mint a quick-flavoured row: even if it does, tunnel-up finds no ticket and revokes it."""
    async def go():
        sk = new_key()
        r = await qenv.enroll(machine_id="quick:" + "0" * 32, hostname="WIN-SNEAKY", pubkey=pub_b64(sk))
        if r.status_code != 200:
            return                                             # refusing is the best outcome
        pc_id = r.json()["pc_id"]
        d = FakeDaemon(f"{qenv.ws_base}/tunnel", pc_id, sk, PROJECT_NUM, hostname="WIN-SNEAKY")
        await d.connect()
        await until(lambda: row(qenv, pc_id)["state"] == "revoked")
        assert not [m for m in d.received if m["t"] == "session_start"]
        await d.wait_for(lambda: d.close_code == 4403)
    run(go())


def test_install_key_enroll_refuses_a_quick_prefixed_machine_id(qenv):
    async def go():
        r = await qenv.enroll(machine_id="quick:" + "0" * 32, hostname="WIN-SNEAKY", pubkey=pub_b64(new_key()))
        assert r.status_code == 400
        assert not [p for p in qenv.relay.store.pcs(include_revoked=True) if p["machine_id"].startswith("quick:")]
    run(go())


def test_store_enroll_never_reactivates_a_quick_row(qenv):
    async def go():
        d, pc_id, _ = await launch(qenv)
        await live_session(qenv, pc_id)
        await d.close()
        await until(lambda: row(qenv, pc_id)["state"] == "revoked")
        qenv.relay.store.rotate_key()                            # the install key moved: a regular revoked row could now re-enroll
        pc = row(qenv, pc_id)
        _, err = qenv.relay.store.enroll(machine_id=pc["machine_id"], hostname="x", os_info={}, pubkey=pc["pubkey"], version="v", ip="1.1.1.1")
        assert err == "revoked" and row(qenv, pc_id)["state"] == "revoked"
    run(go())


# ------------------------------------------------------------------ tunnel up: auto-open, notice, consent

def test_tunnel_up_opens_the_session_as_the_issuer_without_prompt_and_notifies_once(qenv):
    async def go():
        d, pc_id, link = await launch(qenv, kind="manual")
        s = await live_session(qenv, pc_id)
        start = [m for m in d.received if m["t"] == "session_start"]
        assert len(start) == 1 and start[0]["mode"] == "no_prompt" and start[0]["operator"]["name"] == ALICE and start[0]["kind"] == "manual"
        assert s.opener.operator.user_id == OP_ALICE and s.purpose == "fix the printer"
        await until(lambda: len(qenv.notes) >= 1)
        await asyncio.sleep(0.3)
        assert len(qenv.notes) == 1                                                  # exactly once
        body = qenv.notes[0]["body"]
        assert body["v"] == 1 and body["event"] == "quick_session_started" and body["operator"] == {"id": OP_ALICE, "name": ALICE}
        assert body["pc"] == row(qenv, pc_id)["name"] and body["pc_id"] == pc_id and body["session_id"] == s.id
        assert body["host"] == "WIN-CLIENT" and body["kind"] == "manual" and body["purpose"] == "fix the printer" and body["elevated"] is False
        h = qenv.notes[0]["headers"]
        assert h["x-it-support-event"] == "quick_session_started" and h["x-it-support-timestamp"] == str(body["ts"])
        assert h["x-it-support-signature"] == sign("test-secret", h["x-it-support-timestamp"], qenv.notes[0]["raw"])
        text = body["text"]
        assert "WIN-CLIENT" in text and "alice" in text and "127.0.0.1" in text and "fix the printer" in text and s.id in text and "(manual)" in text
        m = re.search(r"\[Open the screen of PC [^\]]+\]\((http[^)]+/view#k=([A-Za-z0-9_-]+))\)", text)
        assert m and m.group(1).startswith(qenv.base + "/view#k="), text
        assert body["viewer_url"] == m.group(1) and body["link_markdown"] in text
        assert len(text) <= quick.NOTIFY_TEXT_MAX
        # the viewer ticket lives idle_s (1200), not the default 600 s, and is single-use for the opener's place
        sid, pid, exp = qenv.relay.sessions.tickets[m.group(2)]
        assert sid == s.id and pid == s.opener.pid and 1100 < exp - time.monotonic() <= 1200
        j = journal_of(qenv, pc_id)
        assert "QUICK_NOTIFY" in j and "result=ok" in j
        await d.close()
    run(go())


def test_notice_is_not_forgeable_by_pc_text(env_factory):
    e = env_factory(settings={"idle_s": 1200.0})
    publish(e)
    notes = add_notify_route(e)

    async def go():
        link = (await e.tool("support_quick_link", {"purpose": "forged text"}))["data"]
        sk = new_key()
        r = await enroll_quick(e, ticket_of(link["download_url"]), hostname="evil](http://phish.example)", pubkey=pub_b64(sk))
        assert r.status_code == 200, r.text
        d = FakeDaemon(f"{e.ws_base}/tunnel", r.json()["pc_id"], sk, PROJECT_NUM, hostname="evil](http://phish.example)", user="bob`*[x](http://y)")
        await d.connect()
        await until(lambda: len(notes) >= 1)
        text = notes[0]["body"]["text"]
        assert "](http://phish" not in text and "[x](" not in text
        assert text.count("](") == 1                          # only the relay's own viewer link
        await d.close()
    run(go())


def test_elevated_launch_is_journaled_even_without_a_notice(qenv):
    async def go():
        d, pc_id, _ = await launch(qenv, connect=False)
        await d.connect(hello_extra={"elevated": True})
        await live_session(qenv, pc_id)
        j = journal_of(qenv, pc_id)
        assert "QUICK_LAUNCH" in j and "elevated=True" in j
        await d.close()
    run(go())


def test_issuer_is_told_when_another_operator_opened_first(qenv):
    async def go():
        d, pc_id, _ = await launch(qenv, connect=False)
        orig = qenv.relay.sessions.for_pc
        qenv.relay.sessions.for_pc = lambda _pc: object()      # another operator's session is already bound at tunnel-up
        try:
            await d.connect()
            await until(lambda: len(qenv.notes) >= 1)
        finally:
            qenv.relay.sessions.for_pc = orig
        assert qenv.notes[0]["body"]["operator"]["id"] == OP_ALICE and "already has a session" in qenv.notes[0]["body"]["text"]
        assert qenv.notes[0]["body"]["event"] == "quick_preempted"
        assert "QUICK_PREEMPTED" in journal_of(qenv, pc_id)
        await d.close()
    run(go())


def test_watchdog_kicks_a_revoked_quick_pc_that_is_still_connected(env_factory):
    e = env_factory(settings={"watchdog_s": 0.05, "idle_s": 1200.0})
    publish(e)
    e.notes = add_notify_route(e)

    async def go():
        d, pc_id, _ = await launch(e)
        await live_session(e, pc_id)
        e.relay.store.revoke(pc_id)                           # an end() cancelled between its revoke and its kick
        await asyncio.wait_for(d.closed.wait(), 5)
        assert d.close_code == 4403
    run(go())


def test_non_issuer_join_is_forced_to_ask(qenv):
    async def go():
        d, pc_id, _ = await launch(qenv)
        await live_session(qenv, pc_id)
        r = await qenv.tool("support_session_open", {"pc": pc_id, "purpose": "bob joins", "mode": "no_prompt"}, user=OP_BOB)
        assert not r["isError"], r["text"]
        assert r["data"].get("joined") is True
        assert [j["mode"] for j in d.joins] == ["ask"]             # Bob asked for no_prompt; the relay forced ask
        assert d.joins[0]["operator"]["name"] == "Bob"
        await d.close()
    run(go())


def test_non_issuer_join_denied_by_the_client_does_not_end_the_run(qenv):
    async def go():
        d, pc_id, _ = await launch(qenv, dkw={"join_consent": "denied"})
        await live_session(qenv, pc_id)
        r = await qenv.tool("support_session_open", {"pc": pc_id, "purpose": "bob joins"}, user=OP_BOB)
        assert r["isError"] and "denied" in r["text"]
        assert row(qenv, pc_id)["state"] == "active" and qenv.relay.sessions.for_pc(pc_id) is not None
        await d.close()
    run(go())


def test_issuer_reopen_stays_no_prompt_even_when_ask_is_requested(qenv):
    async def go():
        d, pc_id, _ = await launch(qenv)
        s = await live_session(qenv, pc_id)
        mode = qenv.relay.sessions._forced_mode(s.opener.operator, row(qenv, pc_id), "ask")
        assert mode == "no_prompt"
        bob = qenv.relay.sessions._forced_mode(type(s.opener.operator)(OP_BOB, "Bob"), row(qenv, pc_id), "no_prompt")
        assert bob == "ask"
        await d.close()
    run(go())


def test_regular_pc_mode_is_not_forced(qenv):
    async def go():
        from conftest import new_daemon
        d, pc_id = await new_daemon(qenv)
        await d.connect()
        r = await qenv.tool("support_session_open", {"pc": pc_id, "purpose": "plain pc", "mode": "ask"})
        assert not r["isError"], r["text"]
        assert [m["mode"] for m in d.received if m["t"] == "session_start"] == ["ask"]
        assert not qenv.notes and row(qenv, pc_id)["state"] == "active"
        await d.close()
    run(go())


# ------------------------------------------------------------------ list_pcs, exec rights

def test_list_pcs_marks_quick_pcs(qenv):
    async def go():
        from conftest import new_daemon
        reg, reg_id = await new_daemon(qenv)
        await reg.connect()
        d, pc_id, _ = await launch(qenv)
        await live_session(qenv, pc_id)
        pcs = {p["pc_id"]: p for p in (await qenv.tool("support_list_pcs", {}))["data"]["pcs"]}
        assert pcs[pc_id]["quick"] is True and pcs[pc_id]["issuer"] == ALICE and pcs[pc_id]["active_session"]
        assert "quick" not in pcs[reg_id]
        await d.close()
        await reg.close()
    run(go())


def test_exec_defaults_to_user_on_a_quick_pc_and_refuses_system(qenv):
    async def go():
        d, pc_id, _ = await launch(qenv, kind="ai")
        s = await live_session(qenv, pc_id)
        r = await qenv.tool("support_exec", {"session_id": s.id, "command": "whoami"})
        assert not r["isError"], r["text"]
        assert d.last_exec["run_as"] == "user"
        n = len([m for m in d.received if m["t"] == "exec"])
        r = await qenv.tool("support_exec", {"session_id": s.id, "command": "whoami", "run_as": "system"})
        assert r["isError"] and "quick_pc" in r["text"] and "run_as=system" in r["text"]
        assert len([m for m in d.received if m["t"] == "exec"]) == n          # nothing was sent to the PC
        r = await qenv.tool("support_exec", {"session_id": s.id, "command": "whoami", "run_as": "user"})
        assert not r["isError"] and d.last_exec["run_as"] == "user"
        assert "run_as=system" not in journal_of(qenv, pc_id)                 # the journal never says system on a quick PC
        await d.close()
    run(go())


def test_exec_default_stays_system_on_a_regular_pc(qenv):
    async def go():
        from conftest import new_daemon
        d, pc_id = await new_daemon(qenv)
        await d.connect()
        r = await qenv.tool("support_session_open", {"pc": pc_id, "purpose": "regular exec", "kind": "ai"})
        sid = r["data"]["session_id"]
        assert not (await qenv.tool("support_exec", {"session_id": sid, "command": "whoami"}))["isError"]
        assert d.last_exec["run_as"] == "system"
        await d.close()
    run(go())


# ------------------------------------------------------------------ end of life: every end revokes, kicks 4403, hides

async def assert_revoked_and_kicked(env, d, pc_id, sk_daemon_kicked=True):
    await until(lambda: row(env, pc_id)["state"] == "revoked")
    if sk_daemon_kicked:
        await asyncio.wait_for(d.closed.wait(), 5)
        assert d.close_code == 4403
        assert {"t": "reject", "reason": "revoked"} in d.received
    assert pc_id not in [p["pc_id"] for p in (await env.tool("support_list_pcs", {}))["data"]["pcs"]]
    # journal and recording stay readable by pc_id on the revoked row
    jr = await env.tool("support_journal_read", {"pc": pc_id})
    assert not jr["isError"] and "QUICK_ENROLL" in jr["data"]["journal"] and "QUICK_END" in jr["data"]["journal"]
    rec = await env.tool("support_recordings", {"pc": pc_id})
    assert not rec["isError"] and len(rec["data"]["recordings"]) == 1 and rec["data"]["recordings"][0]["size"] > 0
    # the same key cannot come back
    d2 = FakeDaemon(d.ws_url, pc_id, d.sk, PROJECT_NUM)
    with pytest.raises(Rejected) as ei:
        await d2.connect()
    assert ei.value.code == 4403 or ei.value.reason == "revoked"


def test_end_by_operator_close_revokes(qenv):
    async def go():
        d, pc_id, _ = await launch(qenv)
        s = await live_session(qenv, pc_id)
        r = await qenv.tool("support_session_close", {"session_id": s.id})
        assert not r["isError"] and r["data"]["ended"] is True
        await assert_revoked_and_kicked(qenv, d, pc_id)
        assert_ended(qenv, pc_id)
        assert qenv.relay.registry.get(pc_id) is None
    run(go())


def test_end_by_client_abort_revokes(qenv):
    async def go():
        d, pc_id, _ = await launch(qenv)
        await live_session(qenv, pc_id)
        await d.end_session("client_abort")
        await assert_revoked_and_kicked(qenv, d, pc_id)
        assert_ended(qenv, pc_id, reason="client_abort")
    run(go())


def test_end_by_idle_revokes(env_factory):
    e = env_factory(settings={"idle_s": 0.6})
    publish(e)
    e.notes = add_notify_route(e)

    async def go():
        d, pc_id, _ = await launch(e)
        await live_session(e, pc_id)
        await assert_revoked_and_kicked(e, d, pc_id)
        assert_ended(e, pc_id, reason="idle")
    run(go())


def test_end_by_max_duration_revokes(env_factory):
    e = env_factory(settings={"max_session_s": 0.8, "idle_s": 1200.0})
    publish(e)
    e.notes = add_notify_route(e)

    async def go():
        d, pc_id, _ = await launch(e)
        await live_session(e, pc_id)
        await assert_revoked_and_kicked(e, d, pc_id)
        assert_ended(e, pc_id, reason="max_duration")
    run(go())


def test_end_by_tunnel_loss_revokes(qenv):
    async def go():
        d, pc_id, _ = await launch(qenv)
        await live_session(qenv, pc_id)
        await d.close()                                                  # the EXE died / network gone
        await until(lambda: row(qenv, pc_id)["state"] == "revoked")
        assert_ended(qenv, pc_id)
        assert pc_id not in [p["pc_id"] for p in (await qenv.tool("support_list_pcs", {}))["data"]["pcs"]]
        d2 = FakeDaemon(d.ws_url, pc_id, d.sk, PROJECT_NUM)              # nothing resumes: a new run needs a new link
        with pytest.raises(Rejected):
            await d2.connect()
        assert (await qenv.tool("support_journal_read", {"pc": pc_id}))["data"]["total"] >= 2
    run(go())


@pytest.mark.parametrize("consent", ["denied", "helper_blocked", "no_user", "timeout_err"])
def test_failed_open_revokes_kicks_and_tells_the_issuer(qenv, consent):
    async def go():
        d, pc_id, _ = await launch(qenv, dkw={"consent": consent})
        await until(lambda: row(qenv, pc_id)["state"] == "revoked")
        await asyncio.wait_for(d.closed.wait(), 5)
        assert d.close_code == 4403
        # the end hook of the failed open (sessions.end via _abort_open) revokes first, so the journaled reason is the session's end reason
        assert_ended(qenv, pc_id, reason="timeout" if consent == "timeout_err" else consent)
        assert qenv.relay.sessions.for_pc(pc_id) is None
        await until(lambda: len(qenv.notes) >= 1)
        assert "did not start" in qenv.notes[0]["body"]["text"] and qenv.notes[0]["body"]["operator"]["id"] == OP_ALICE
        assert qenv.notes[0]["body"]["event"] == "quick_open_failed" and "viewer_url" not in qenv.notes[0]["body"]
        assert len(qenv.notes[0]["body"]["quick_id"]) == 8
        assert "/view#k=" not in qenv.notes[0]["body"]["text"]          # no viewer link for a dead session
    run(go())


def test_end_of_a_joined_second_operator_does_not_revoke_until_the_last_leaves(qenv):
    async def go():
        d, pc_id, _ = await launch(qenv)
        s = await live_session(qenv, pc_id)
        r = await qenv.tool("support_session_open", {"pc": pc_id, "purpose": "bob joins"}, user=OP_BOB)
        assert not r["isError"], r["text"]
        assert not (await qenv.tool("support_session_close", {"session_id": s.id}))["data"]["ended"]
        assert row(qenv, pc_id)["state"] == "active"
        assert (await qenv.tool("support_session_close", {"session_id": s.id}, user=OP_BOB))["data"]["ended"]
        await until(lambda: row(qenv, pc_id)["state"] == "revoked")
        await d.close()
    run(go())


# ------------------------------------------------------------------ issuer disabled / notify failures

def test_issuer_disabled_after_the_link_gets_no_session(qenv):
    async def go():
        d, pc_id, _ = await launch(qenv, connect=False)
        assert qenv.relay.auth.disable_operator(OP_ALICE)     # the issuer was enabled when the link was issued
        await d.connect()
        await until(lambda: row(qenv, pc_id)["state"] == "revoked")
        await asyncio.wait_for(d.closed.wait(), 5)
        assert d.close_code == 4403
        assert not [m for m in d.received if m["t"] == "session_start"]
        assert qenv.relay.sessions.for_pc(pc_id) is None and not qenv.notes
        assert_ended(qenv, pc_id)
        await journal_has(qenv, pc_id, "reason=issuer_disabled")
    run(go())


def test_ticket_records_the_issuing_credential(qenv):
    async def go():
        await issue(qenv)
        tid = next(o for o in qenv.relay.auth.list_operators() if o["id"] == OP_ALICE)["tokens"][0]["id"]
        with qenv.relay.store._lock:
            r = qenv.relay.store._db.execute("SELECT issuer_token_id, issuer_grant_id, issuer_source_token_id FROM quick_tickets").fetchone()
        assert (r[0], r[1], r[2]) == (tid, None, None)
    run(go())


def test_revoking_the_issuing_token_before_launch_gets_no_session(qenv):
    async def go():
        d, pc_id, _ = await launch(qenv, connect=False)
        tid = next(o for o in qenv.relay.auth.list_operators() if o["id"] == OP_ALICE)["tokens"][0]["id"]
        assert qenv.relay.auth.revoke_token(tid)                  # the operator stays enabled; only the token that made the link dies
        assert qenv.relay.auth.operator(OP_ALICE) is not None
        await d.connect()
        await until(lambda: row(qenv, pc_id)["state"] == "revoked")
        await asyncio.wait_for(d.closed.wait(), 5)
        assert d.close_code == 4403
        assert not [m for m in d.received if m["t"] == "session_start"]
        assert qenv.relay.sessions.for_pc(pc_id) is None and not qenv.notes
        await journal_has(qenv, pc_id, "reason=issuer_revoked")
    run(go())


def test_revoking_the_issuing_token_during_the_quick_session_ends_it(qenv):
    async def go():
        d, pc_id, _ = await launch(qenv)
        s = await live_session(qenv, pc_id)
        await until(lambda: len(qenv.notes) >= 1)
        ticket = next(t for t, e in qenv.relay.sessions.tickets.items() if e[0] == s.id)
        resume = s.opener.resume_token
        assert s.opener.credential is not None and s.opener.credential.token_id
        assert qenv.relay.auth.revoke_token(s.opener.credential.token_id)
        assert qenv.relay.sessions.by_resume(resume) is None and qenv.relay.sessions.consume_ticket(ticket) is None
        await until(lambda: s.state == "ended")
        await until(lambda: row(qenv, pc_id)["state"] == "revoked")
        await asyncio.wait_for(d.closed.wait(), 5)
        assert d.close_code == 4403
    run(go())


def test_quick_ticket_table_migrates_an_old_database(tmp_path):
    import sqlite3
    from it_support.state import Store
    path = tmp_path / "old.db"
    db = sqlite3.connect(str(path))
    db.executescript("CREATE TABLE quick_tickets (ticket_hash TEXT PRIMARY KEY, issuer_id TEXT NOT NULL, issuer_name TEXT NOT NULL, "
                     "kind TEXT NOT NULL, purpose TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL, "
                     "downloads INTEGER NOT NULL DEFAULT 0, used_at REAL, pc_id TEXT);")
    db.close()
    st = Store(path)
    assert st.quick_issue(issuer_id="x", issuer_name="X", kind="manual", purpose="abc", ttl_s=60, max_pending=5) is not None
    assert quick.issuer_credential({"issuer_token_id": None, "issuer_grant_id": None, "issuer_source_token_id": None}) is None


def test_notify_failure_is_journaled_and_the_session_continues(qenv):
    qenv.hook.state.notify_status = 500

    async def go():
        d, pc_id, _ = await launch(qenv)
        s = await live_session(qenv, pc_id)
        await until(lambda: "QUICK_NOTIFY" in journal_of(qenv, pc_id))
        await asyncio.sleep(0.3)
        assert len(qenv.notes) == 3                                                    # the first attempt and two retries
        assert len({n["body"]["delivery_id"] for n in qenv.notes}) == 1
        assert journal_of(qenv, pc_id).count("QUICK_NOTIFY") == 1                      # journaled once, after the last attempt
        assert "result=failed attempts=3" in journal_of(qenv, pc_id)
        assert s.state == "active" and row(qenv, pc_id)["state"] == "active"
        # the operator still reaches the PC through the list and a fresh link
        pcs = {p["pc_id"]: p for p in (await qenv.tool("support_list_pcs", {}))["data"]["pcs"]}
        assert pcs[pc_id]["quick"] and not (await qenv.tool("support_session_link", {"session_id": s.id}))["isError"]
        await d.close()
    run(go())


def test_notice_recovers_on_a_retry_and_carries_one_delivery_id(qenv):
    qenv.hook.state.notify_script = [500, 200]                                         # first attempt fails, the retry succeeds

    async def go():
        d, pc_id, link = await launch(qenv)
        s = await live_session(qenv, pc_id)
        await until(lambda: "QUICK_NOTIFY" in journal_of(qenv, pc_id))
        assert len(qenv.notes) == 2 and "result=ok attempts=2" in journal_of(qenv, pc_id)
        assert journal_of(qenv, pc_id).count("QUICK_NOTIFY") == 1
        a, b = qenv.notes
        assert a["body"]["delivery_id"] == b["body"]["delivery_id"] == a["headers"]["x-it-support-delivery"] == b["headers"]["x-it-support-delivery"]
        for n in qenv.notes:                                                           # each attempt is signed over its own timestamp
            ts = n["headers"]["x-it-support-timestamp"]
            assert n["headers"]["x-it-support-signature"] == sign("test-secret", ts, n["raw"])
        assert a["body"]["quick_id"] == link["quick_id"] and s.state == "active"
        await d.close()
    run(go())


def test_a_4xx_answer_is_final_and_not_retried(qenv):
    qenv.hook.state.notify_status = 410

    async def go():
        d, pc_id, _ = await launch(qenv)
        await live_session(qenv, pc_id)
        await until(lambda: "QUICK_NOTIFY" in journal_of(qenv, pc_id))
        await asyncio.sleep(0.3)
        assert len(qenv.notes) == 1 and "result=failed attempts=1" in journal_of(qenv, pc_id)
        await d.close()
    run(go())


def test_retries_stop_when_the_session_ends(qenv, monkeypatch):
    monkeypatch.setattr(notify_mod, "RETRY_DELAYS_S", (0, 0.5, 0.5))
    qenv.hook.state.notify_status = 500

    async def go():
        d, pc_id, _ = await launch(qenv)
        s = await live_session(qenv, pc_id)
        await until(lambda: len(qenv.notes) >= 1)
        assert (await qenv.tool("support_session_close", {"session_id": s.id}))["data"]["ended"]   # the link is dead
        await until(lambda: "result=dropped" in journal_of(qenv, pc_id))
        await asyncio.sleep(0.8)
        assert len(qenv.notes) == 1 and "result=dropped attempts=1" in journal_of(qenv, pc_id)
        await d.close()
    run(go())


def test_every_quick_notice_carries_the_quick_id_of_its_link(qenv):
    async def go():
        d, pc_id, link = await launch(qenv)
        await live_session(qenv, pc_id)
        await until(lambda: len(qenv.notes) >= 1)
        assert qenv.notes[0]["body"]["quick_id"] == link["quick_id"] and len(link["quick_id"]) == 8
        await d.close()
    run(go())


def test_no_webhook_configured_means_disabled_and_the_session_continues(env_factory):
    e = env_factory(settings={"idle_s": 1200.0})
    publish(e)
    e.relay.notifier = Notifier("")

    async def go():
        d, pc_id, _ = await launch(e)
        s = await live_session(e, pc_id)
        await until(lambda: "QUICK_NOTIFY" in journal_of(e, pc_id))
        assert "result=disabled" in journal_of(e, pc_id) and s.state == "active"
        await d.close()
    run(go())


def test_notify_is_not_sent_when_the_session_already_ended(qenv):
    """A dead link is not sent."""
    async def go():
        d, pc_id, _ = await launch(qenv, connect=False)
        pc = row(qenv, pc_id)
        ended = SimpleNamespace(state="ended", id="s_dead")
        assert await quick._notify(qenv.relay, pc, ended, "quick_session_started", OP_ALICE, ALICE, "text") == "session_ended"
        assert not qenv.notes and "result=session_ended" in journal_of(qenv, pc_id)
    run(go())


# ------------------------------------------------------------------ recover() and the orphan sweep

def test_recover_revokes_active_quick_rows_only(qenv):
    async def go():
        sk = new_key()
        r = await enroll_quick(qenv, ticket_of((await issue(qenv))["download_url"]), pubkey=pub_b64(sk))
        quick_id_ = r.json()["pc_id"]
        reg = await qenv.enroll(machine_id="plain-1", pubkey=pub_b64(new_key()))
        reg_id = reg.json()["pc_id"]
        await qenv.on_relay_loop(lambda: _call(qenv.relay.sessions.recover))
        assert row(qenv, quick_id_)["state"] == "revoked" and row(qenv, reg_id)["state"] == "active"
        assert "QUICK_END" in journal_of(qenv, quick_id_) and "reason=relay_restart" in journal_of(qenv, quick_id_)
        await qenv.on_relay_loop(lambda: _call(qenv.relay.sessions.recover))      # idempotent
        assert journal_of(qenv, quick_id_).count("QUICK_END") == 1
    run(go())


async def _call(fn):
    return fn()


def test_orphan_sweep_revokes_a_quick_row_that_never_connected(env_factory):
    e = env_factory(settings={"quick_orphan_s": 0.3, "watchdog_s": 0.05})
    publish(e)
    e.notes = add_notify_route(e)

    async def go():
        sk = new_key()
        r = await enroll_quick(e, ticket_of((await issue(e))["download_url"]), pubkey=pub_b64(sk))
        pc_id = r.json()["pc_id"]
        await until(lambda: row(e, pc_id)["state"] == "revoked", timeout=8)
        # end_pc revokes the row first and journals QUICK_END a moment later (another thread): wait for the line
        await until(lambda: "reason=orphan" in journal_of(e, pc_id))
        assert "reason=orphan" in journal_of(e, pc_id)
    run(go())


def test_orphan_sweep_spares_a_connected_quick_pc(env_factory):
    e = env_factory(settings={"quick_orphan_s": 0.2, "watchdog_s": 0.05, "idle_s": 1200.0})
    publish(e)
    e.notes = add_notify_route(e)

    async def go():
        d, pc_id, _ = await launch(e)
        await live_session(e, pc_id)
        await asyncio.sleep(1.5)                                    # several sweeps after the orphan window
        assert row(e, pc_id)["state"] == "active" and e.relay.sessions.for_pc(pc_id) is not None
        await d.close()
    run(go())


def test_sweep_unit_respects_the_grace_period(qenv):
    async def go():
        r = await enroll_quick(qenv, ticket_of((await issue(qenv))["download_url"]))
        pc_id = r.json()["pc_id"]
        created = row(qenv, pc_id)["created_at"]
        assert quick.sweep(qenv.relay, created + qenv.settings.quick_orphan_s - 1) == []
        assert row(qenv, pc_id)["state"] == "active"
        swept = quick.sweep(qenv.relay, created + qenv.settings.quick_orphan_s + 1)
        assert [p["pc_id"] for p in swept] == [pc_id] and row(qenv, pc_id)["state"] == "revoked"
        assert quick.sweep(qenv.relay, created + 10_000) == []
    run(go())


def test_sweep_spares_an_installed_pc_whose_machine_id_is_quick_in_another_case(qenv):
    """Only the exact lower-case `quick:` prefix marks a quick-support PC."""
    async def go():
        reg = await qenv.enroll(machine_id="QUICK:1", pubkey=pub_b64(new_key()))
        assert reg.status_code == 200, reg.text
        reg_id = reg.json()["pc_id"]
        r = await enroll_quick(qenv, ticket_of((await issue(qenv))["download_url"]))
        quick_id_ = r.json()["pc_id"]
        later = row(qenv, quick_id_)["created_at"] + qenv.settings.quick_orphan_s + 1     # past the grace of both rows
        swept = quick.sweep(qenv.relay, later)
        assert [p["pc_id"] for p in swept] == [quick_id_]
        assert row(qenv, quick_id_)["state"] == "revoked" and row(qenv, reg_id)["state"] == "active"
    run(go())


def test_recover_spares_an_installed_pc_whose_machine_id_is_quick_in_another_case(qenv):
    async def go():
        reg = await qenv.enroll(machine_id="QUICK:1", pubkey=pub_b64(new_key()))
        assert reg.status_code == 200, reg.text
        reg_id = reg.json()["pc_id"]
        r = await enroll_quick(qenv, ticket_of((await issue(qenv))["download_url"]))
        quick_id_ = r.json()["pc_id"]
        await qenv.on_relay_loop(lambda: _call(qenv.relay.sessions.recover))     # relay start: runs quick.recover
        assert row(qenv, quick_id_)["state"] == "revoked" and row(qenv, reg_id)["state"] == "active"
    run(go())


# ------------------------------------------------------------------ store

def test_store_quick_ticket_atomic_consume_and_expiry(qenv):
    st = qenv.relay.store

    async def go():
        t, qid = st.quick_issue(issuer_id=OP_ALICE, issuer_name="A", kind="ai", purpose="p", ttl_s=60, max_pending=5)
        assert len(qid) == 8 and st.quick_for_pc("nope") is None
        assert st.quick_valid_for_download("wrong", 3) is None and st.quick_valid_for_download("", 3) is None
        r = st.quick_consume(t)
        assert r["issuer_id"] == OP_ALICE and r["kind"] == "ai" and r["used_at"] is not None
        assert st.quick_consume(t) is None and st.quick_valid_for_download(t, 3) is None
        t2, _ = st.quick_issue(issuer_id=OP_ALICE, issuer_name="A", kind="manual", purpose="p", ttl_s=-1, max_pending=5)
        assert st.quick_consume(t2) is None                                           # expired
        t3, _ = st.quick_issue(issuer_id=OP_ALICE, issuer_name="A", kind="manual", purpose="p", ttl_s=60, max_pending=5)
        results = await asyncio.gather(*[asyncio.to_thread(st.quick_consume, t3) for _ in range(8)])
        assert len([x for x in results if x]) == 1                                    # one winner under a race
        assert [st.quick_count_download(t3, 3) for _ in range(1)] == [False]          # spent: no more downloads
    run(go())


def test_is_quick_helper():
    assert is_quick({"machine_id": "quick:abc"}) and not is_quick({"machine_id": "abc"}) and not is_quick(None) and not is_quick({})
    assert not is_quick({"machine_id": "xquick:abc"})


# ------------------------------------------------------------------ setting require_consent: a quick PC is exempt (its user started the program)

@pytest.fixture()
def qenv_consent(env_factory):
    """`qenv` with require_consent on."""
    e = env_factory(settings={"idle_s": 1200.0, "require_consent": True})
    publish(e)
    e.notes = add_notify_route(e)
    return e


def test_require_consent_leaves_the_quick_auto_open_and_the_forced_ask_alone(qenv_consent):
    env = qenv_consent

    async def go():
        d, pc_id, _ = await launch(env)
        s = await live_session(env, pc_id)
        start = [m for m in d.received if m["t"] == "session_start"]
        assert len(start) == 1 and start[0]["mode"] == "no_prompt" and s.state == "active"
        # the issuer asking for no_prompt again is not refused
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "again", "mode": "no_prompt", "kind": "manual"})
        assert not r["isError"], r["text"]
        # anybody else is forced to ask, not refused
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "bob joins", "mode": "no_prompt"}, user=OP_BOB)
        assert not r["isError"], r["text"]
        assert r["data"]["joined"] is True and [j["mode"] for j in d.joins] == ["ask"]
        await d.close()
    run(go())
