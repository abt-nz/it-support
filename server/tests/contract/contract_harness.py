# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Black-box harness for the Support relay: a real uvicorn relay, operators with bearer tokens, a fake daemon (PROTOCOL.md §A-§D, §H, §I).

Only the public app factory and Settings are used. ffmpeg and wixl are replaced by tiny scripts so the host needs neither.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import socket
import stat
import struct
import threading
import time
import uuid
from pathlib import Path

import pytest

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from websockets.sync.client import connect  # noqa: E402

from it_support import app as srv  # noqa: E402
from it_support.auth import AuthStore  # noqa: E402
from it_support.cli import server_config  # noqa: E402
from it_support.config import Settings  # noqa: E402

PROJECT = "1901"
OP1 = "11111111-1111-4111-8111-111111111111"
OP2 = "22222222-2222-4222-8222-222222222222"
STRANGER = "99999999-9999-4999-8999-999999999999"
NAMES = {OP1: "Ivan Operator", OP2: "Petr Second"}


class _Server:
    """uvicorn in a thread on a socket that is bound already, so no one else can take the port in between."""

    def __init__(self, app, sock):
        self.sock = sock
        self.server = uvicorn.Server(server_config(app, log_level="error"))
        self.thread = threading.Thread(target=lambda: self.server.run(sockets=[sock]), daemon=True)

    def start(self):
        self.thread.start()
        t0 = time.time()
        while not self.server.started:
            if not self.thread.is_alive() and not self.server.started:
                raise RuntimeError("uvicorn did not start: the server thread ended")
            if time.time() - t0 > 20:
                raise RuntimeError("uvicorn did not start")
            time.sleep(0.02)

    def stop(self):
        self.server.should_exit = True
        if self.thread.ident is not None:  # it was started
            self.thread.join(timeout=10)
        self.sock.close()  # uvicorn does not close it when its start fails


def _script(path: Path, body: str) -> str:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


class Relay:
    def __init__(self, tmp: Path, **overrides):
        self.srv = None
        self.sock = socket.socket()
        try:
            self.sock.bind(("127.0.0.1", 0))
            self.port = self.sock.getsockname()[1]
            self._start(tmp, overrides)
        except BaseException:
            if self.srv:
                self.srv.stop()
            self.sock.close()
            raise

    def _start(self, tmp: Path, overrides: dict):
        self.tmp = tmp
        self.root = tmp / "proj"
        (self.root / "storage").mkdir(parents=True)
        self.data = tmp / "data"
        self.data.mkdir()
        self.dist = tmp / "dist"
        self.dist.mkdir()
        self.viewer = tmp / "viewer"
        self.viewer.mkdir()
        (self.viewer / "index.html").write_text("<html>viewer</html>")
        self.wxs = tmp / "support.wxs"
        self.wxs.write_text("<Wix/>")
        self.wixl_source = tmp / "wixl.source"
        exe = self.dist / "it-support.exe"
        # a VERSIONINFO header: the MSI builder refuses an exe without a file version (msi.pe_file_version)
        exe.write_bytes(b"MZfake-binary" + "VS_VERSION_INFO\0".encode("utf-16-le") + b"\0\0"
                        + struct.pack("<4I", 0xFEEF04BD, 0x10000, 26 << 16 | 11, 10 << 16 | 1718))
        manifest = {"version": "1.0.0", "artifacts": [{"os": "windows", "arch": "amd64", "file": "it-support.exe",
                    "sha256": hashlib.sha256(exe.read_bytes()).hexdigest(), "size": exe.stat().st_size}]}
        (self.dist / "manifest.json").write_text(json.dumps(manifest))
        (self.dist / "manifest.sig").write_text(base64.b64encode(b"\0" * 64).decode())
        self.manifest = manifest
        ffmpeg = _script(tmp / "ffmpeg", 'for a; do last="$a"; done\ncat > "$last"\n')
        wixl = _script(tmp / "wixl", f'for a; do last="$a"; done\ncp "$last" {self.wixl_source}\nwhile [ $# -gt 0 ]; do case "$1" in -o|--output) o="$2";; esac; shift; done\n'
                                     '[ -n "$o" ] && echo MSI > "$o"\nexit 0\n')
        kw = dict(instance_id=PROJECT, storage_dir=self.root / "storage", data_dir=self.data, dist_dir=self.dist,
                  viewer_dir=self.viewer, wxs_path=self.wxs, public_url=f"http://127.0.0.1:{self.port}/support",
                  ffmpeg=ffmpeg, wixl=wixl, consent_timeout_s=1.5,
                  open_wait_s=6.0, recorder_interval_s=0.1, recorder_keepalive_s=0.3, stream_start_s=5.0,
                  op_timeout_s=5.0, hello_timeout_s=3.0, proof_timeout_s=2.0, watchdog_s=0.3)
        kw.update(overrides)
        self.settings = Settings(**kw)
        auth = AuthStore(self.data / "auth.sqlite3")
        self.tokens = {}
        for uid, name in NAMES.items():
            auth.create_operator(name, operator_id=uid)
            self.tokens[uid] = auth.create_token(uid, "contract")[1]
        auth.close()
        self.app = srv.create_app(settings=self.settings)
        self.srv = _Server(self.app, self.sock)
        self.srv.start()
        self.http = httpx.Client(base_url=f"http://127.0.0.1:{self.port}", timeout=30)
        self._rpc = 0
        self.install_key = None

    @property
    def storage(self) -> Path:
        return self.root / "storage"

    def ws_url(self, path="/tunnel"):
        return f"ws://127.0.0.1:{self.port}{path}"

    def raw_mcp(self, name, args, user=OP1):
        self._rpc += 1
        h = {"Authorization": "Bearer " + self.tokens.get(user, "its_" + "x" * 43)} if user else {}
        return self.http.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": self._rpc, "method": "tools/call",
                                                       "params": {"name": name, "arguments": args}})

    def mcp(self, name, args=None, user=OP1):
        """Returns (is_error, parsed-or-text)."""
        r = self.raw_mcp(name, args or {}, user)
        j = r.json()
        if "error" in j:
            return True, j["error"]
        res = j["result"]
        text = "".join(c.get("text", "") for c in res.get("content", []))
        try:
            data = json.loads(text)
        except ValueError:
            data = text
        return bool(res.get("isError")), data

    def mcp_ok(self, name, args=None, user=OP1):
        err, data = self.mcp(name, args, user)
        assert not err, f"{name} failed: {data}"
        return data

    def get_install_key(self):
        if self.install_key:
            return self.install_key
        link = self.mcp_ok("support_installer_link", {})
        url = link["msi_url"]
        r = self.http.get(url.replace(self.settings.public_url, "", 1) if url.startswith(self.settings.public_url) else url)
        assert r.status_code == 200, (r.status_code, r.text)
        source = self.wixl_source.read_text()  # wixl's last argument: the key is defined there
        found = re.search(r'<\?define InstallKey = "([A-Za-z0-9_-]+)"\?>', source)
        assert found, source
        self.install_key = found.group(1)
        return self.install_key

    def close(self):
        self.http.close()
        self.srv.stop()


class Daemon:
    """A fake PC speaking §A."""

    def __init__(self, relay: Relay, name="PC-ALPHA", machine=None):
        self.relay = relay
        self.name = name
        self.machine = machine or str(uuid.uuid4())
        self.key = Ed25519PrivateKey.generate()
        self.pub = self.key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        self.pc_id = None
        self.ws = None
        self.version = "0.0.1"
        self.msgs = []
        self.binary = []
        self.consent = "granted"  # granted | timeout (no answer) | any error code from §A
        self.close_code = None
        self.stop = False
        self.stream = True
        self.seq = 0
        self.file_body = b"remote file bytes"
        self.puts = []
        self.exec_result = {"exit_code": 0, "stdout": "hi", "stderr": "", "truncated": False, "duration_ms": 5}

    def enroll(self, key=None, expect=200):
        r = self.relay.http.post("/enroll", json={"install_key": key or self.relay.get_install_key(), "machine_id": self.machine,
                                                  "hostname": self.name, "os": {"name": "windows", "build": "22631"},
                                                  "daemon_pubkey": base64.b64encode(self.pub).decode(),
                                                  "daemon_version": self.version})
        assert r.status_code == expect, (r.status_code, r.text)
        if expect == 200:
            self.pc_id = r.json()["pc_id"]
        return r

    def sign(self, nonce: bytes, pc_id=None, project=PROJECT, key=None):
        data = b"abt-support-pop-v1:" + nonce + (pc_id or self.pc_id).encode() + b"\n" + project.encode()
        return base64.b64encode((key or self.key).sign(data)).decode()

    def hello(self, pc_id=None):
        return {"t": "hello", "proto": 1, "pc_id": pc_id or self.pc_id, "daemon_version": self.version, "hostname": self.name,
                "os": {"name": "windows", "build": "22631"}, "user": {"name": "alice"},
                "monitors": [{"i": 0, "x": 0, "y": 0, "w": 1920, "h": 1080, "primary": True}],
                "features": ["exec", "screen", "input", "files", "clipboard"]}

    def handshake(self, sig_key=None, pc_id=None, project=PROJECT):
        """Returns (ws, message after the proof) ; for unknown pc the message after hello."""
        ws = connect(self.relay.ws_url(), max_size=None, open_timeout=10)
        ws.send(json.dumps(self.hello(pc_id)))
        m = json.loads(ws.recv(timeout=10))
        if m["t"] != "challenge":
            return ws, m
        nonce = base64.b64decode(m["nonce"])
        ws.send(json.dumps({"t": "proof", "sig": self.sign(nonce, pc_id, project=project, key=sig_key)}))
        return ws, json.loads(ws.recv(timeout=10))

    def connect(self):
        ws, m = self.handshake()
        assert m["t"] == "welcome", m
        self.welcome = m
        self.ws = ws
        threading.Thread(target=self._read, args=(ws,), daemon=True).start()
        return m

    def _send(self, obj):
        try:
            self.ws.send(json.dumps(obj))
        except Exception:
            pass

    def _read(self, ws):
        try:
            while not self.stop:
                try:
                    raw = ws.recv(timeout=0.5)
                except TimeoutError:
                    continue
                if isinstance(raw, bytes):
                    self.binary.append(raw)
                    continue
                m = json.loads(raw)
                self.msgs.append(m)
                t = m.get("t")
                if t == "ping":
                    self._send({"t": "pong", "ts": m.get("ts")})
                elif t == "session_start":
                    self._on_start(m)
                elif t == "exec":
                    self._send({"t": "res", "id": m["id"], "ok": True, **self.exec_result})
                elif t == "clip_get":
                    self._send({"t": "res", "id": m["id"], "ok": True, "text": "clip-text"})
                elif t == "clip_set":
                    self._send({"t": "res", "id": m["id"], "ok": True, "confirmed": True})
                elif t == "file_list":
                    self._send({"t": "res", "id": m["id"], "ok": True, "entries": [{"name": "a.txt", "dir": False, "size": 1, "mtime": 0}]})
                elif t == "file_get":
                    body = self.file_body
                    import hashlib as _h
                    self._send({"t": "res", "id": m["id"], "ok": True, "size": len(body), "sha256": _h.sha256(body).hexdigest()})
                    tid = uuid.UUID(m["transfer_id"]).bytes
                    self.ws.send(struct.pack(">BBH16sQ", 2, 1, 0, tid, 0) + body)
                elif t == "file_put":
                    self.puts.append(m)
                    self._send({"t": "res", "id": m["id"], "ok": True, "path": m["path"]})
                elif t == "screen_config" and self.stream:
                    self.seq += 1
                    self.ws.send(self.tile(self.seq))
        except Exception as e:
            self.close_code = getattr(getattr(e, "rcvd", None), "code", None)
        finally:
            if self.close_code is None:
                rc = getattr(ws, "close_code", None)
                self.close_code = rc

    def _on_start(self, m):
        c = self.consent
        if c == "timeout":
            return
        if c == "granted":
            self._send({"t": "res", "id": m["id"], "ok": True, "consent": "granted" if m["mode"] == "ask" else "not_required"})
        else:
            self._send({"t": "res", "id": m["id"], "ok": False, "error": c})

    @staticmethod
    def tile(seq=1, keyframe=True, w=64, h=64):
        import io
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (w, h), (10, 120, 200)).save(buf, "JPEG")
        hdr = struct.pack(">BBBBIHHHHHH", 1, 3 if keyframe else 2, 0, 0, seq, 0, 0, w, h, 1920, 1080)
        return hdr + buf.getvalue()

    def wait_msg(self, t, timeout=10):
        t0 = time.time()
        while time.time() - t0 < timeout:
            for m in list(self.msgs):
                if m.get("t") == t:
                    return m
            time.sleep(0.02)
        raise AssertionError(f"no {t} in {[m.get('t') for m in self.msgs]}")

    def wait_closed(self, timeout=10):
        t0 = time.time()
        while time.time() - t0 < timeout:
            if self.close_code is not None:
                return self.close_code
            time.sleep(0.05)
        raise AssertionError("not closed")

    def close(self):
        self.stop = True
        try:
            if self.ws:
                self.ws.close()
        except Exception:
            pass


@pytest.fixture
def relay(tmp_path):
    r = Relay(tmp_path)
    yield r
    r.close()


@pytest.fixture
def make_relay(tmp_path):
    made = []

    def f(**kw):
        sub = tmp_path / f"r{len(made)}"
        sub.mkdir()
        r = Relay(sub, **kw)
        made.append(r)
        return r

    yield f
    for r in made:
        r.close()


@pytest.fixture
def daemon(relay):
    d = Daemon(relay)
    d.enroll()
    yield d
    d.close()


@pytest.fixture
def online(daemon):
    daemon.connect()
    return daemon
