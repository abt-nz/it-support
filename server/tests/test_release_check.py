# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The relay checks the signed release before it hands out installers (setting release_pubkeys): manifest.sig over the exact
bytes of manifest.json and the sha256 of the real exe. Stand-in wixl as in test_msi_build.py; no wixl needed."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import itertools
import json
import logging
import os
import stat
import threading
import types

import httpx
import pytest

from conftest import fake_exe, new_daemon, run
from fake_daemon import new_key, pub_b64
from it_support import dist as dist_module
from it_support.config import Settings
from it_support.dist import Dist
from it_support.msi import MsiError
from test_msi_build import FAKE_WIXL

RELEASE_KEY, NEXT_KEY, OTHER_KEY = new_key(), new_key(), new_key()
VERSION = "261101-202611131600-abc1234"  # new enough for quick support
NEW_VERSION = "261101-202612011200-def5678"
EXE = fake_exe(body=b"release-exe-body" * 200)
CHANGED_EXE = EXE.replace(b"release-exe-body", b"changed-exe-body")  # the same size
NEW_EXE = fake_exe("26.12.1.1", b"next-exe-body" * 200)
KEY = "0123456789abcdef" * 4  # an install key
NAME = "it-support.exe"

# The stand-in of test_msi_build.py, which also keeps a copy of the exe that it finds in the build folder.
WIXL = FAKE_WIXL.replace('out=""; prev=""', 'cp -f "$bin/$exe" "$FAKE_WIXL_LOG.exe"\nout=""; prev=""')

_MTIMES = itertools.count(1_700_000_000_000_000_000, 1_000_000_000)


# ------------------------------------------------------------------ the dist dir

def stamp(path) -> None:
    """A new mtime for every write: no test depends on the clock of the file system."""
    ns = next(_MTIMES)
    os.utime(path, ns=(ns, ns))


def put(path, data: bytes) -> None:
    """Replace a file the way tools/publish.sh does: write a temporary file, then rename."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    stamp(tmp)
    os.replace(tmp, path)


def overwrite(path, data: bytes) -> None:
    """Change a file in place (the same inode)."""
    path.write_bytes(data)
    stamp(path)


def signature(env, sk) -> bytes:
    return base64.b64encode(sk.sign((env.dist / "manifest.json").read_bytes()))


def sign(env, sk=RELEASE_KEY) -> None:
    put(env.dist / "manifest.sig", signature(env, sk))


def put_manifest(env, version: str, exe: bytes) -> None:
    put(env.dist / "manifest.json", json.dumps({"version": version, "artifacts": [
        {"os": "windows", "arch": "amd64", "file": NAME, "sha256": hashlib.sha256(exe).hexdigest(), "size": len(exe)}]}).encode())


def publish(env, version: str = VERSION, exe: bytes = EXE, sk=RELEASE_KEY) -> None:
    """The exe, then manifest.json, then manifest.sig. `sk=None` leaves manifest.sig as it is."""
    put(env.dist / NAME, exe)
    put_manifest(env, version, exe)
    if sk is not None:
        sign(env, sk)


def no_signature(env):
    (env.dist / "manifest.sig").unlink()


def malformed_signature(env):
    put(env.dist / "manifest.sig", b"not a signature !!!")


def wrong_key(env):
    sign(env, OTHER_KEY)


def changed_exe(env):
    assert len(CHANGED_EXE) == len(EXE) and CHANGED_EXE != EXE
    overwrite(env.dist / NAME, CHANGED_EXE)


def missing_exe(env):
    (env.dist / NAME).unlink()


BREAKERS = [no_signature, malformed_signature, wrong_key, changed_exe, missing_exe]


def offer(version: str = VERSION, exe: bytes = EXE) -> dict:
    return {"version": version, "sha256": hashlib.sha256(exe).hexdigest()}


# ------------------------------------------------------------------ Dist

@pytest.fixture()
def release(tmp_path):
    """A published and signed release, without a relay."""
    d = tmp_path / "dist"
    d.mkdir()
    env = types.SimpleNamespace(dist=d, tmp=tmp_path)
    publish(env)
    return env


def checking(env, *keys) -> Dist:
    return Dist(env.dist, [k.public_key() for k in keys or (RELEASE_KEY,)])


def assert_refused(dist: Dist, env) -> None:
    why = dist.refusal()
    assert isinstance(why, str) and why.strip(), why
    assert str(env.tmp) not in why and "\n" not in why, why
    assert dist.update_for("261101-test") is None


def test_a_signed_release_passes(release):
    dist = checking(release)
    assert dist.refusal() is None
    assert dist.update_for("261101-test") == offer()
    assert dist.update_for(VERSION) is None


def test_whitespace_around_the_signature_is_tolerated(release):
    put(release.dist / "manifest.sig", b" \r\n\t" + signature(release, RELEASE_KEY) + b"  \r\n")
    assert checking(release).refusal() is None


@pytest.mark.parametrize("signer", [RELEASE_KEY, NEXT_KEY], ids=["first", "second"])
def test_a_signature_by_either_of_two_keys_counts(release, signer):
    sign(release, signer)
    dist = checking(release, RELEASE_KEY, NEXT_KEY)
    assert dist.refusal() is None and dist.update_for("261101-test") == offer()


@pytest.mark.parametrize("breaker", BREAKERS, ids=lambda f: f.__name__)
def test_a_release_that_changes_after_it_passed_is_refused(release, breaker):
    dist = checking(release)
    assert dist.refusal() is None
    breaker(release)
    assert_refused(dist, release)


@pytest.mark.parametrize("make", [
    lambda env: b"",
    lambda env: base64.b64encode(base64.b64decode(signature(env, RELEASE_KEY))[:63]),
    lambda env: base64.b64encode(base64.b64decode(signature(env, RELEASE_KEY)) + b"\0"),
    lambda env: base64.b64decode(signature(env, RELEASE_KEY)),  # the 64 raw bytes, not base64 text
    lambda env: b"\xff\xfe" + signature(env, RELEASE_KEY),
    lambda env: base64.b64encode(RELEASE_KEY.sign((env.dist / "manifest.json").read_bytes() + b"\n")),  # other bytes
], ids=["empty", "63-bytes", "65-bytes", "raw", "not-ascii", "other-bytes"])
def test_a_signature_that_is_not_right_is_refused(release, make):
    put(release.dist / "manifest.sig", make(release))
    assert_refused(checking(release), release)


def test_a_change_of_the_exe_that_keeps_its_size_and_mtime_is_seen(release):
    dist = checking(release)
    assert dist.refusal() is None
    path = release.dist / NAME
    before = os.stat(path)
    path.write_bytes(CHANGED_EXE)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    while os.stat(path).st_ctime_ns == before.st_ctime_ns:  # the clock of the file system is coarse
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = os.stat(path)
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (before.st_ino, before.st_size, before.st_mtime_ns)
    assert_refused(dist, release)


def test_the_right_signature_alone_ends_the_refusal(release):
    """tools/publish.sh moves manifest.json and then manifest.sig."""
    dist = checking(release)
    assert dist.refusal() is None
    publish(release, NEW_VERSION, NEW_EXE, sk=None)
    assert_refused(dist, release)
    manifest = os.stat(release.dist / "manifest.json")
    sign(release)
    assert os.stat(release.dist / "manifest.json").st_mtime_ns == manifest.st_mtime_ns
    assert dist.refusal() is None and dist.update_for("261101-test") == offer(NEW_VERSION, NEW_EXE)


def count_hashed(monkeypatch) -> list[int]:
    """The sizes of everything that is fed to sha256 from now on."""
    fed = []

    class Counting:
        def __init__(self, h):
            self.h = h

        def update(self, data):
            fed.append(memoryview(data).nbytes)
            self.h.update(data)

        def __getattr__(self, name):
            return getattr(self.h, name)

    real_sha256, real_new = hashlib.sha256, hashlib.new

    def counted(make, args, kwargs, data):
        h = Counting(make(*args, **kwargs))
        if data:
            h.update(data)
        return h

    monkeypatch.setattr(hashlib, "sha256", lambda data=b"", **kw: counted(real_sha256, (), kw, data))
    monkeypatch.setattr(hashlib, "new", lambda name, data=b"", **kw: counted(real_new, (name,), kw, data))
    if hasattr(dist_module, "sha256"):  # imported by name
        monkeypatch.setattr(dist_module, "sha256", hashlib.sha256)
    return fed


def test_the_exe_is_not_hashed_again_while_it_is_the_same_file(release, monkeypatch):
    big = fake_exe(body=b"x" * (1 << 20))
    publish(release, exe=big)
    expected = offer(exe=big)  # before the patches: only what Dist hashes is counted
    fed = count_hashed(monkeypatch)
    dist = checking(release)
    assert dist.update_for("261101-test") == expected
    first = sum(fed)
    assert first >= len(big)
    for _ in range(20):
        assert dist.refusal() is None and dist.update_for("261101-test") == expected
    assert sum(fed) - first < len(big)


def test_an_exe_over_the_size_limit_is_refused(release, monkeypatch):
    monkeypatch.setattr(dist_module, "MAX_EXE_BYTES", len(EXE))
    assert checking(release).refusal() is None
    monkeypatch.setattr(dist_module, "MAX_EXE_BYTES", len(EXE) - 1)
    dist = checking(release)
    assert dist.refusal() == "the published exe is too large"
    assert_refused(dist, release)


@pytest.mark.parametrize("name", ["manifest.json", "manifest.sig"])
def test_a_symlinked_manifest_or_signature_works(release, name):
    target = release.tmp / name
    os.replace(release.dist / name, target)
    (release.dist / name).symlink_to(target)
    assert checking(release).update_for("261101-test") == offer()


@pytest.mark.parametrize("name,limit", [("manifest.json", "MAX_MANIFEST_BYTES"), ("manifest.sig", "MAX_SIGNATURE_BYTES")])
def test_a_manifest_or_signature_over_the_size_limit_is_refused(release, monkeypatch, name, limit):
    size = (release.dist / name).stat().st_size
    monkeypatch.setattr(dist_module, limit, size)
    assert checking(release).refusal() is None
    monkeypatch.setattr(dist_module, limit, size - 1)
    assert_refused(checking(release), release)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFOs here")
@pytest.mark.parametrize("name", [NAME, "manifest.json", "manifest.sig"])
def test_a_fifo_at_a_release_name_is_refused_without_blocking(release, name):
    (release.dist / name).unlink()
    os.mkfifo(release.dist / name)
    dist, answers = checking(release), []
    worker = threading.Thread(target=lambda: answers.append((dist.refusal(), dist.update_for("261101-test"))), daemon=True)
    worker.start()
    worker.join(10)
    assert not worker.is_alive()
    assert answers and answers[0][0] and answers[0][1] is None


@pytest.mark.parametrize("error", [OSError, MemoryError, RuntimeError])
def test_an_unexpected_error_means_no_update(release, monkeypatch, caplog, error):
    dist = checking(release)

    def broken(*args):
        raise error(str(release.dist / NAME))

    monkeypatch.setattr(dist, "_read_exe", broken)
    with caplog.at_level(logging.WARNING):
        assert dist.update_for("261101-test") is None
    texts = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(texts) == 1 and error.__name__ in texts[0] and str(release.tmp) not in texts[0], texts
    assert_refused(dist, release)


def test_a_cancellation_is_not_swallowed(release, monkeypatch):
    dist = checking(release)

    def cancelled(*args):
        raise asyncio.CancelledError

    monkeypatch.setattr(dist, "_read_exe", cancelled)
    for call in (dist.refusal, lambda: dist.update_for("261101-test")):
        with pytest.raises(asyncio.CancelledError):
            call()


def test_bytes_that_do_not_match_are_not_kept(release):
    """The new exe is there before its manifest."""
    dist = checking(release)
    assert dist.refusal() is None
    put(release.dist / NAME, NEW_EXE)
    assert_refused(dist, release)
    assert dist._exe[1:] == (hashlib.sha256(NEW_EXE).hexdigest(), None)
    put_manifest(release, NEW_VERSION, NEW_EXE)  # the exe is the same file as before
    sign(release)
    assert dist.update_for("261101-test") == offer(NEW_VERSION, NEW_EXE)
    assert dist._exe[2] == NEW_EXE


def test_an_exe_that_does_not_match_is_hashed_once(release, monkeypatch):
    dist = checking(release)
    changed_exe(release)
    fed = count_hashed(monkeypatch)
    for _ in range(20):
        assert dist.update_for("261101-test") is None
    assert sum(fed) == len(CHANGED_EXE)


@pytest.mark.parametrize("field,value", [
    ("file", 1), ("file", None), ("sha256", int("1" * 64)), ("sha256", None),
    ("file", NAME + "\n"), ("sha256", "a" * 64 + "\n"),
], ids=["file-number", "file-null", "sha-number", "sha-null", "file-newline", "sha-newline"])
def test_a_manifest_entry_with_a_bad_file_or_sha256_is_dropped(release, field, value):
    entry = {"os": "windows", "arch": "amd64", "file": NAME, "sha256": "a" * 64}
    put(release.dist / "manifest.json", json.dumps({"version": VERSION, "artifacts": [{**entry, field: value}]}).encode())
    assert Dist(release.dist).artifact() is None


def test_without_keys_nothing_is_checked(release):
    no_signature(release)
    changed_exe(release)
    for dist in (Dist(release.dist), Dist(release.dist, ())):
        assert dist.refusal() is None
        assert dist.update_for("261101-test") == offer()


# ------------------------------------------------------------------ Settings

def _key(sk=None) -> str:
    return pub_b64(sk or new_key())


def test_release_pubkeys_is_empty_by_default():
    assert Settings().release_pubkeys == "" and Settings.from_env({}).release_pubkeys == ""


def test_one_or_two_release_pubkeys_are_accepted(tmp_path):
    a, b = _key(RELEASE_KEY), _key(NEXT_KEY)
    assert Settings.from_env({"IT_SUPPORT_RELEASE_PUBKEYS": a}).release_pubkeys == a
    two = Settings.from_env({"IT_SUPPORT_RELEASE_PUBKEYS": f" {a} , {b} "}).release_pubkeys
    assert [p.strip() for p in two.split(",")] == [a, b]
    f = tmp_path / "c.toml"
    f.write_text(f'release_pubkeys = "{a}"\n')
    assert Settings.from_env({"IT_SUPPORT_CONFIG": str(f)}).release_pubkeys == a


@pytest.mark.parametrize("value", [
    "secret-not*base64!",
    base64.b64encode(b"k" * 31).decode(),
    base64.b64encode(b"k" * 33).decode(),
    ",".join((_key(RELEASE_KEY), _key(NEXT_KEY), _key(OTHER_KEY))),
    f"{_key(RELEASE_KEY)},secret-not*base64!",
], ids=["not-base64", "31-bytes", "33-bytes", "three-keys", "one-good-one-bad"])
def test_bad_release_pubkeys_name_the_setting_and_not_the_value(tmp_path, value):
    f = tmp_path / "c.toml"
    f.write_text(f'release_pubkeys = "{value}"\n')
    for environ in ({"IT_SUPPORT_RELEASE_PUBKEYS": value}, {"IT_SUPPORT_CONFIG": str(f)}):
        with pytest.raises(ValueError) as refused:
            Settings.from_env(environ)
        text = str(refused.value)
        assert "release_pubkeys (IT_SUPPORT_RELEASE_PUBKEYS)" in text, text
        assert not [part for part in value.split(",") if part in text], "the message repeats the value"


# ------------------------------------------------------------------ the MSI

def stand_in(tmp_path, monkeypatch):
    """The stand-in wixl, a support.wxs and the log: (wixl, wxs, log)."""
    assert WIXL != FAKE_WIXL
    wixl = tmp_path / "fake-wixl"
    wixl.write_text(WIXL)
    wixl.chmod(wixl.stat().st_mode | stat.S_IEXEC)
    wxs = tmp_path / "support.wxs"
    wxs.write_text("<Wix/>")
    log = tmp_path / "wixl.log"
    monkeypatch.setenv("FAKE_WIXL_LOG", str(log))
    monkeypatch.delenv("FAKE_WIXL_HANG", raising=False)
    monkeypatch.delenv("FAKE_WIXL_ERR_PAD", raising=False)
    return wixl, wxs, log


def seen_exe(log) -> bytes:
    """The exe that wixl found in its build folder."""
    return log.with_name(log.name + ".exe").read_bytes()


@pytest.fixture()
def bare(release, monkeypatch):
    """The release plus a way to make a MsiBuilder for it with the stand-in wixl."""
    from it_support.msi import MsiBuilder

    wixl, wxs, log = stand_in(release.tmp, monkeypatch)

    def builder(*keys, **kw):
        dist = Dist(release.dist, [k.public_key() for k in keys])
        return MsiBuilder(release.tmp / "data", wxs, str(wixl), dist, **kw)

    release.builder, release.log = builder, log
    return release


def build(builder):
    return run(builder.build(KEY, 1, "https://relay.invalid/support"))


def test_with_keys_no_published_release_is_refused_by_the_build(bare):
    (bare.dist / "manifest.json").unlink()
    builder = bare.builder(RELEASE_KEY)
    assert builder.available() is None  # release() says it
    with pytest.raises(MsiError, match="no release is published"):
        build(builder)
    assert "no release is published" in bare.builder().available()  # without keys, as before


def new_release(env):
    publish(env, NEW_VERSION, NEW_EXE)


@pytest.mark.parametrize("change", [changed_exe, missing_exe, new_release], ids=lambda f: f.__name__)
def test_wixl_gets_the_checked_bytes_whatever_happens_to_the_published_file(bare, monkeypatch, change):
    real = asyncio.create_subprocess_exec

    async def spawn(*args, **kwargs):
        change(bare)  # after the check, before wixl reads anything
        return await real(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    assert build(bare.builder(RELEASE_KEY)).is_file()
    assert seen_exe(bare.log) == EXE
    assert "FileVersion=26.11.10.1718" in bare.log.read_text().splitlines()


@pytest.mark.parametrize("change", [changed_exe, new_release], ids=lambda f: f.__name__)
def test_a_change_in_the_middle_of_a_build_never_gets_into_the_msi(bare, change):
    from it_support.msi import MsiError

    def next_version(a, b):
        change(bare)
        return f"{a}.{b}.1"

    try:
        build(bare.builder(RELEASE_KEY, next_version=next_version))
    except MsiError:
        assert not bare.log.exists()  # a refusal is fine: wixl did not run
    else:
        assert seen_exe(bare.log) == EXE


def test_an_msi_cached_without_the_check_is_not_used_with_it(bare):
    changed_exe(bare)  # nobody looks while the check is off
    build(bare.builder())
    assert seen_exe(bare.log) == CHANGED_EXE
    bare.log.unlink()
    overwrite(bare.dist / NAME, EXE)
    build(bare.builder(RELEASE_KEY))
    assert bare.log.exists(), "the MSI built without the check was served"
    assert seen_exe(bare.log) == EXE


# ------------------------------------------------------------------ the relay

@pytest.fixture()
def relay(env_factory, tmp_path, monkeypatch):
    """Make a relay with the stand-in wixl and a published release; `keys=""` leaves the setting unset."""
    wixl, wxs, log = stand_in(tmp_path, monkeypatch)

    def make(keys: str = pub_b64(RELEASE_KEY), sk=RELEASE_KEY):
        settings = {"wxs_path": wxs, "wixl": str(wixl), **({"release_pubkeys": keys} if keys else {})}
        env = env_factory(settings=settings)
        env.log = log
        publish(env, sk=sk)
        return env

    return make


async def get(url: str, **kw) -> httpx.Response:
    async with httpx.AsyncClient(timeout=30) as c:
        return await c.get(url, **kw)


async def quick_link(env) -> str:
    r = await env.tool("support_quick_link", {"purpose": "fix the printer"})
    assert not r["isError"], r["text"]
    return r["data"]["download_url"]


async def installer_link(env, **args) -> str:
    r = await env.tool("support_installer_link", args)
    assert not r["isError"], r["text"]
    return r["data"]["msi_url"]


async def offered(env):
    """welcome.update of a new PC."""
    d, _ = await new_daemon(env)
    update = (await d.connect())["update"]
    await d.close()
    return update


def quick_rows(env) -> list[int]:
    """The download count of every quick ticket."""
    with env.relay.store._lock:
        return [r[0] for r in env.relay.store._db.execute("SELECT downloads FROM quick_tickets")]


async def assert_handed_out(env, exe: bytes = EXE, version: str = VERSION) -> None:
    res = await get(await installer_link(env))
    assert res.status_code == 200 and res.content == b"MSI\n", res.text
    res = await get(await quick_link(env))
    assert res.status_code == 200 and res.content.startswith(exe)
    assert await offered(env) == offer(version, exe)


def release_warnings(caplog) -> list[str]:
    texts = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    return [t for t in texts if "release_pubkeys" in t or "IT_SUPPORT_RELEASE_PUBKEYS" in t]


def test_a_relay_with_two_keys_hands_out_a_signed_release(relay, caplog):
    with caplog.at_level(logging.WARNING):
        env = relay(keys=f" {pub_b64(NEXT_KEY)} , {pub_b64(RELEASE_KEY)} ")  # signed by the second one

        async def go():
            assert env.relay.dist.refusal() is None
            await assert_handed_out(env)
            assert seen_exe(env.log) == EXE
            sign(env, NEXT_KEY)
            assert env.relay.dist.refusal() is None and await offered(env) == offer()
        run(go())
    assert not release_warnings(caplog)


def test_an_empty_setting_works_as_before_and_warns_once_at_start(relay, caplog):
    from it_support.msi import uploads_folder

    with caplog.at_level(logging.WARNING):
        env = relay(keys="", sk=None)
        assert not (env.dist / "manifest.sig").exists()
        at_start = release_warnings(caplog)

        async def go():
            await assert_handed_out(env)
            await assert_handed_out(env)
        run(go())
    assert len(at_start) == 1 and "check" in at_start[0].lower(), at_start
    assert release_warnings(caplog) == at_start
    # the name of the cached MSI is the one of a relay without this setting
    b = env.settings.brand
    brand_key = "|".join((b.product, b.manufacturer, b.service, b.exe, b.upgrade_code, b.registry_subkey, *b.component_guids,
                          uploads_folder(b.product)))
    key_fp = hashlib.sha256(env.relay.store.install_key().encode()).hexdigest()[:8]
    wxs_sha = hashlib.sha256(env.settings.wxs_path.read_bytes()).hexdigest()
    tag = hashlib.sha256(f"{env.base}|{VERSION}|{offer()['sha256']}|{wxs_sha}|{brand_key}|{key_fp}".encode()).hexdigest()[:16]
    assert [p.name for p in (env.settings.data_dir / "msi").glob("*.msi")] == [f"1-{tag}.msi"]


@pytest.mark.parametrize("breaker", BREAKERS, ids=lambda f: f.__name__)
def test_a_release_that_fails_the_check_is_not_handed_out(relay, breaker):
    env = relay()

    async def go():
        await installer_link(env)  # an MSI of the good release is in the cache
        quick_url = await quick_link(env)
        ticket = env.relay.store.ticket_issue(600)
        msi_url = f"{env.base}/dist/installer?k={ticket}"
        breaker(env)

        why = env.relay.dist.refusal()
        assert why and str(env.tmp) not in why, why
        r = await env.tool("support_installer_link", {})
        assert r["isError"] and "installer_unavailable: " in r["text"] and why in r["text"], r["text"]
        r = await env.tool("support_quick_link", {"purpose": "fix the printer"})
        assert r["isError"] and "quick_unavailable: " in r["text"] and why in r["text"], r["text"]
        assert quick_rows(env) == [0]  # no new ticket

        res = await get(msi_url)
        assert res.status_code == 503 and res.json() == {"error": "installer_unavailable"}, res.text
        assert env.relay.store.ticket_valid(ticket)
        res = await get(quick_url)
        assert res.status_code == 503 and res.json() == {"error": "quick_unavailable"}
        assert quick_rows(env) == [0]  # no download counted
        assert await offered(env) is None

        # the agent's own routes go on as before
        res = await get(f"{env.base}/dist/manifest.json")
        assert res.status_code == 200 and res.content == (env.dist / "manifest.json").read_bytes()
        sig, exe = env.dist / "manifest.sig", env.dist / NAME
        res = await get(f"{env.base}/dist/manifest.sig")
        assert (res.status_code == 200 and res.content == sig.read_bytes()) if sig.exists() else res.status_code == 404
        res = await get(f"{env.base}/dist/file", params={"name": NAME, "v": offer()["sha256"]})
        assert (res.status_code == 200 and res.content == exe.read_bytes()) if exe.exists() else res.status_code == 404

        publish(env)  # repaired: the same ticket and the same link work
        res = await get(msi_url)
        assert res.status_code == 200 and res.content == b"MSI\n", res.text
        res = await get(quick_url)
        assert res.status_code == 200 and res.content.startswith(EXE)
    run(go())


def test_a_refused_release_does_not_rotate_the_install_key(relay):
    env = relay()

    async def go():
        key, version = env.relay.store.install_key(), env.relay.store.key_version()
        ticket = env.relay.store.ticket_issue(600)
        wrong_key(env)
        r = await env.tool("support_installer_link", {"rotate_key": True})
        assert r["isError"] and "installer_unavailable: " in r["text"], r["text"]
        assert (env.relay.store.install_key(), env.relay.store.key_version()) == (key, version)
        assert env.relay.store.ticket_valid(ticket) and not env.log.exists()
        sign(env)
        await installer_link(env, rotate_key=True)
        assert env.relay.store.key_version() == version + 1 and env.relay.store.install_key() != key
    run(go())


def test_a_publish_between_manifest_and_signature_passes_by_itself(relay):
    env = relay()

    async def go():
        await assert_handed_out(env)
        publish(env, NEW_VERSION, NEW_EXE, sk=None)  # the old signature is still there
        r = await env.tool("support_installer_link", {})
        assert r["isError"] and "installer_unavailable: " in r["text"], r["text"]
        assert await offered(env) is None
        sign(env)
        await assert_handed_out(env, NEW_EXE, NEW_VERSION)
        assert seen_exe(env.log) == NEW_EXE
    run(go())


@pytest.mark.parametrize("change", [changed_exe, new_release], ids=lambda f: f.__name__)
def test_the_quick_exe_is_made_of_the_checked_bytes(relay, monkeypatch, change):
    env = relay()

    async def go():
        url = await quick_link(env)
        real = env.relay.store.quick_count_download

        def count(*args):
            change(env)  # after the check, before the answer is sent
            return real(*args)

        monkeypatch.setattr(env.relay.store, "quick_count_download", count)
        res = await get(url)
        assert res.status_code == 200, res.text
        assert res.content.startswith(EXE)
        assert int(res.headers["content-length"]) == len(res.content)
    run(go())
