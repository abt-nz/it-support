# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""A Python fake of the PC daemon (PROTOCOL.md §A/§B): dials the relay, answers the handshake with a real ed25519
proof, and behaves like the real daemon service for session/stream/exec/files/clipboard. Used by the relay's tests.

Several operators on one PC (feature ``multi_operator``, on by default; pass ``features=`` without it for an old daemon): the
daemon keeps ``operators`` (pid, name, kind), takes up to ``MAX_OPERATORS`` through ``session_join`` (``join_consent`` decides
the answer, default = ``consent``) and drops one through ``session_leave``. ``joins`` / ``leaves`` record the requests.

Background jobs (feature ``jobs``, on by default): ``job_script`` decides what the next ``job_start`` does: ``{"stdout", "stderr", "exit_code",
"delay", "hold", "event"}``. ``hold`` keeps it running until ``job_kill`` (or the owner leaves); otherwise after ``delay`` seconds the fake emits
the ``job_event`` (``event``: exited | timed_out, default exited). A callable gets the job_start message and returns such a dict. ``job_requests``
records every job_* request, ``jobs`` holds the table (at most ``MAX_JOBS`` running).

Stalls (feature ``job_stall``, NOT in the default features: pass ``features=DEFAULT_FEATURES + ["job_stall"]``): ``await stall_job(job_id, ...)``
makes the running job stall: it stores a report and PNG pictures under the next ``stall_seq`` and emits the ``job_event stalled``;
``resume_job`` emits ``resumed``. ``job_report`` and ``job_shot`` are served from what is stored (a replaced stall is ``not_found``);
``job_report_fail`` / ``job_shot_fail`` make them answer an error. ``job_report_gate`` / ``job_shot_gate`` (an asyncio.Event) hold the answer back
until it is set (``job_shot_gate_index``: only for that picture); ``stall_job(..., seq=N)`` picks the stall number; ``png_head`` builds a picture that
is a PNG header only.

``exec_result`` is the res fields of the next ``exec``; a callable gets the message and gives them (None: no answer; may be async).

Protected upload folder: an ``exec`` as system whose command prints ``@@PF1@@`` is the preparation. It is recorded in ``folder_execs``; ``folder_gate`` (an
asyncio.Event) holds its answer back; ``folder_result`` (res fields, or a callable taking the message) replaces the answer, which by default is the two
result lines of a good folder built from ``folder_programs``, ``folder_attrs`` and ``folder_sddl`` (Program Files, root, session folder).

Output: ``stdout`` / ``stderr`` of the script are str or bytes. ``job_output`` pages them like the real agent: the first and the last ``HEAD_TAIL``
bytes, pages cut at rune boundaries, one U+FFFD per byte that is not UTF-8 (``to_text``). ``job_output_hook(request, fields)`` returns the answer
fields to send instead (None: no answer; may be async). ``mute_kill``: ``job_kill`` is only recorded.

File download: ``file_get_script`` changes how a ``file_get`` of a known path is answered. ``{"res": {...}}`` overrides ``size`` / ``sha256`` of the res (None: the field is
omitted); ``{"chunks": [(offset, data, last), ...]}`` sends exactly these chunks, all BEFORE the res, instead of the file's own ones after it ([]: none).

Support requests (feature ``support_requests``, NOT in the default features: pass ``features=DEFAULT_FEATURES + ["support_requests"]``): the fake plays
the service side of the tray chat. ``await request_msg(sid, text, ...)`` sends a ``request_msg`` and returns the ``request_ack``; ``await request_sync(sid)``
returns the ``request_thread``; ``await request_shown(sid, request_id, upto)`` sends ``request_shown``. An R->D ``request_reply`` is answered
``res {ok, shown: tray_hosts}`` (``tray_hosts`` = 1 by default, 0 = nobody to show it; ``reply_ok=False`` answers ``bad_request``) and recorded in
``replies``; ``request_states`` records the ``request_state`` frames.

Target user (feature ``target_user``, NOT in the default features: pass ``features=DEFAULT_FEATURES + ["target_user"]``; the relay's targets.py): ``win_users=[...]``
(entries as parse_win_users takes them: win_session, sid, login, state, console) goes into the hello; ``await send_win_users(list)`` sends a ``win_users`` snapshot.
Every ``session_start`` is recorded in ``starts`` (``starts[-1].get("target")`` is what the relay asked for). The ok answer carries ``target``: ``start_target`` =
"echo" (default: the requested target looked up in ``win_users``, else the first active user, else win_session 1 with no user), a dict (sent as is) or None
(omitted). ``start_error={"error": ..., "reason": ...}`` answers a session_start refusal (once; then it is cleared). ``join_consent="busy_other_user"`` refuses a join.

Logon screen (feature ``logon_screen``, with ``target_user``; pass ``features=DEFAULT_FEATURES + ["target_user", "logon_screen"]``): ``start_screen`` ("logon" | "locked" |
"desktop") is the ``screen`` of the ok answer (None: omitted); ``await send_session_target(target, screen)`` sends a ``session_target`` (relay: targets.py / sessions.py).

Parallel sessions (feature ``multi_session``, with ``target_user``; NOT in the default features: pass ``features=DEFAULT_FEATURES + ["target_user", "multi_session"]``): the fake keeps
``sessions`` {session_id: FakeSess(operators, stream, target, win_session, alive)} and serves every session_* / job_* / screen_config request of ANY of them (joins, leaves, stops,
jobs and the stream are per session; a session_start whose echoed win_session already has a live session is refused ``busy``). ``session_id`` / ``operators`` keep meaning "the
last started live session" for older tests. ``starts[i].get("stream")`` is the stream the relay allocated; the stream loop writes it into tile header byte 3.
``await send_tile(session_id=None, stream=None, ...)`` sends one tile with an explicit byte 3; ``await send_monitors(session_id, list)`` sends a ``monitors`` frame
(session_id None: omitted); ``acks_seen`` records the ``screen_ack`` frames; ``await end_session(by, session_id=None)`` ends one session.

Uploads: a ``file_put`` without ``path`` (feature ``upload_desktop``, NOT in the default features) is written to ``desktop`` + ``name``; ``put_error={"error": ...,
"real_path": ...}`` is the answer to every complete ``file_put``.

Place of the indicator (feature ``indicator_place``, NOT in the default features: the fake is an old PC there): every ``indicator_place`` is recorded in ``places``;
``place_result`` is the res fields of the answer (default ``{"result": "moved"}``); a callable gets the message and gives them (None: no answer; may be async).

Paste (feature ``paste_text``, NOT in the default features: the fake is an old PC there): every ``paste_text`` is recorded in ``pastes``;
``paste_result`` is the res fields of the answer (default ``{"clipboard": "restored"}``; ``reader: "unverified"`` beside it: the text was only handed over; ``clipboard_retry: "pending"`` beside ``not_restored``: the PC goes on trying to put it back); a callable
gets the message and gives them (None: no answer; may be async).

Clipboard: ``clipboard`` is its text. ``clip_set_result`` is the res fields of the answer to ``clip_set`` (default ``{"confirmed": True}``; ``{}``: an older program that does not
confirm), ``clip_get_result`` those of ``clip_get`` (default None: ``{"text": clipboard}``). A refusal is ``{"ok": False, "error": ...}``; only an ok ``clip_set`` changes
``clipboard``. A callable gets the message and gives the fields (None: no answer; may be async).

Folder listings: ``file_list`` of a path in ``missing_folders`` answers ``not_found``; ``list_errors`` {path: error} answers that error instead (None: no answer);
``list_gate`` (an asyncio.Event) holds every answer back until it is set.

Remote input and our own windows (feature ``input_guard``, NOT in the default features): ``await send_input_refused(window, by, count, session_id=None)``
sends an ``input_refused`` report. ``join_gate`` (an asyncio.Event) holds the answer of a ``session_join`` back until it is set: each join waits for the
gate that stood when it arrived; ``joins`` has it at once, and ``join_consent`` is read when the gate opens. ``start_gate`` is its twin for
``session_start``: ``starts`` has the request at once, and ``consent`` / ``start_error`` are read when the gate opens.

Input that Windows did not take (feature ``input_failed``, NOT in the default features): ``await send_input_failed(kind, by, count, errno,
session_id=None)`` sends an ``input_failed`` report."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import io
import json
import re
import struct
import uuid
from typing import Any

import websockets
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from PIL import Image

from it_support import frames
from it_support.pop import pop_message


def new_key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


def pub_b64(sk: Ed25519PrivateKey) -> str:
    return base64.b64encode(sk.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode()


def jpeg(w: int, h: int, color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "JPEG", quality=60)
    return buf.getvalue()


def png(w: int, h: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (30, 90, 160)).save(buf, "PNG")
    return buf.getvalue()


def png_head(w: int, h: int, pad: int = 0) -> bytes:
    """A PNG signature and IHDR with these sizes, then ``pad`` bytes: 33 + pad bytes, no picture data."""
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", w, h) + b"\x08\x02\x00\x00\x00" + bytes(4 + pad)


HEAD_TAIL = 1 << 20  # the agent keeps this much of the start and of the end of each output stream
_UNDECODABLE = {c: 0xFFFD for c in range(0xDC80, 0xDD00)}


def to_text(raw: bytes) -> str:
    """Raw output as the agent sends it: one U+FFFD for every byte that is not part of valid UTF-8 (Python's "replace" merges some)."""
    return raw.decode("utf-8", "surrogateescape").translate(_UNDECODABLE)


def _cut_rune(b: bytes) -> int:
    """Length of ``b`` without an incomplete rune at its end."""
    for i in range(len(b) - 1, max(-1, len(b) - 4), -1):
        lead = b[i]
        if lead & 0xC0 == 0x80:
            continue
        need = 2 if 0xC2 <= lead <= 0xDF else 3 if 0xE0 <= lead <= 0xEF else 4 if 0xF0 <= lead <= 0xF4 else 1
        rest = b[i + 1:]
        return i if len(rest) + 1 < need and all(c & 0xC0 == 0x80 for c in rest) else len(b)
    return len(b)


def output_page(raw: bytes, offset: int, max_bytes: int) -> dict:
    """One job_output page of a stream, as the agent reads its head and tail buffers."""
    total, off, gap = len(raw), max(0, offset), False
    if off >= total:
        return {"data": "", "offset": total, "next_offset": total, "total": total, "gap": False}
    head = min(total, HEAD_TAIL)
    if off < head:
        data = raw[off:min(off + max_bytes, head)]
    else:
        tail = max(HEAD_TAIL, total - HEAD_TAIL)
        if off < tail:
            off, gap = tail, True
        data = raw[off:off + max_bytes]
    start = 0
    if off > 0:
        while start < min(len(data), 3) and data[start] & 0xC0 == 0x80:
            start += 1
    data, off = data[start:], off + start
    if off + len(data) < total:
        data = data[:_cut_rune(data) or len(data)]
    return {"data": to_text(data), "offset": off, "next_offset": off + len(data), "total": total, "gap": gap}


class Rejected(Exception):
    def __init__(self, reason: str, code: int | None) -> None:
        super().__init__(f"{reason} ({code})")
        self.reason, self.code = reason, code


class FakeSess:
    """One session of a multi_session fake daemon."""

    def __init__(self, session_id: str, stream: int, target: dict | None, operators: list[dict]) -> None:
        self.session_id, self.stream, self.target, self.operators = session_id, stream, target, operators
        self.win_session = (target or {}).get("win_session")
        self.alive = True
        self.cfg: dict | None = None
        self.task: asyncio.Task | None = None


STOCK_PROGRAMS_SDDL = ("O:S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464G:S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
                       "D:PAI(A;;FA;;;S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464)(A;CIIO;GA;;;S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464)"
                       "(A;;0x1301bf;;;SY)(A;OICIIO;GA;;;SY)(A;;0x1301bf;;;BA)(A;OICIIO;GA;;;BA)(A;;0x1200a9;;;BU)(A;OICIIO;GXGR;;;BU)(A;OICIIO;GA;;;CO)"
                       "(A;;0x1200a9;;;AC)(A;OICIIO;GXGR;;;AC)(A;;0x1200a9;;;S-1-15-2-2)(A;OICIIO;GXGR;;;S-1-15-2-2)")
CLOSED_FOLDER_SDDL = "O:BAG:SYD:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"


def folder_names(m: dict) -> dict:
    """The relay's names in the first line of the preparation command: {rn, tn, sn, live}."""
    first = m["command"].split("\n", 1)[0]
    out: dict = dict(re.findall(r"\$(rn|tn|sn)='([^']*)'", first))
    out["live"] = re.findall(r"'([^']*)'", re.search(r"\$live=@\(([^)]*)\)", first).group(1))
    return out


DEFAULT_FEATURES = ["exec", "screen", "input", "files", "clipboard", "multi_operator", "jobs"]


class FakeDaemon:
    SCREEN = (640, 360)
    MAX_OPERATORS = 3
    MAX_JOBS = 4

    def __init__(self, ws_url: str, pc_id: str, sk: Ed25519PrivateKey, project_num: str, *, hostname: str = "WIN-TEST",
                 version: str = "261101-test", consent: str = "grant", features: list[str] | None = None,
                 user: str | None = "alice", fps_cap: float = 20.0, monitors: list[dict] | None = None,
                 join_consent: str | None = None, win_users: list[dict] | None = None, quick: bool = False) -> None:
        self.ws_url, self.pc_id, self.sk, self.project_num = ws_url, pc_id, sk, project_num
        self.hostname, self.version, self.consent, self.user = hostname, version, consent, user
        self.features = features if features is not None else list(DEFAULT_FEATURES)
        self.join_consent = join_consent if join_consent is not None else consent
        self.operators: list[dict] = []  # [{pid, name, kind}] of the running session
        self.joins: list[dict] = []
        self.quick = quick  # a quick-mode daemon: every joiner is asked unless it is an operator already in the session
        self.join_delay = 0.0  # seconds before a join is answered
        self.join_gate: asyncio.Event | None = None
        self.start_gate: asyncio.Event | None = None  # the twin of join_gate for session_start
        self.join_prompts = 0  # joins that asked the PC user
        self.leaves: list[dict] = []
        self.monitors = monitors or [{"i": 0, "x": 0, "y": 0, "w": self.SCREEN[0], "h": self.SCREEN[1], "primary": True}]
        self.fps_cap = fps_cap
        self.ws: Any = None
        self.welcome: dict | None = None
        self.close_code: int | None = None
        self.received: list[dict] = []
        self.inputs: list[dict] = []
        self.screen_configs: list[dict] = []
        self.session_id: str | None = None
        self.stopped_by_relay: list[dict] = []
        self.clipboard = "clip-from-pc"
        self.clip_set_result: Any = {"confirmed": True}
        self.clip_get_result: Any = None
        self.files: dict[str, bytes] = {"C:\\data\\report.txt": b"hello report"}
        self.missing_folders: set[str] = set()
        self.list_errors: dict[str, str | None] = {}
        self.list_gate: asyncio.Event | None = None
        self.uploads: dict[str, dict] = {}
        self.file_get_script: dict = {}
        self.jobs: dict[str, dict] = {}
        self.job_requests: list[dict] = []
        self.job_script: Any = {}
        self.job_report_fail: str | None = None
        self.job_shot_fail: str | None = None
        self.job_report_gate: asyncio.Event | None = None
        self.job_shot_gate: asyncio.Event | None = None
        self.job_shot_gate_index: int | None = None
        self.job_output_hook: Any = None
        self.mute_kill = False
        self._later_tasks: set[asyncio.Task] = set()
        self.exec_result: Any = {"exit_code": 0, "stdout": "ok\n", "stderr": "", "truncated": False, "duration_ms": 7}
        self.places: list[dict] = []  # indicator_place requests
        self.place_result: Any = {"result": "moved"}
        self.pastes: list[dict] = []  # paste_text requests
        self.paste_result: Any = {"clipboard": "restored"}
        self.folder_execs: list[dict] = []  # the preparations of a protected upload folder
        self.folder_gate: asyncio.Event | None = None
        self.folder_result: Any = None
        self.folder_programs = "C:\\Program Files"
        self.folder_attrs = [16, 16, 16]
        self.folder_sddl = [STOCK_PROGRAMS_SDDL, CLOSED_FOLDER_SDDL, CLOSED_FOLDER_SDDL]
        self.desktop = "C:\\Users\\alice\\Desktop"
        self.desktop_result: dict | None = None
        self.put_error: dict | None = None  # the answer to every complete file_put: {"error": ..., "real_path"?: ...}
        self.frames_sent = 0
        self.stream_enabled = True
        self.stream_allowed = True
        self._kf_pending = True
        self._unacked = 0
        self._ack = asyncio.Event()
        self._stream: asyncio.Task | None = None
        self._reader: asyncio.Task | None = None
        self.closed = asyncio.Event()
        self.acks: dict[str, dict] = {}  # cmid -> request_ack
        self.threads: list[dict] = []  # request_thread frames, oldest first
        self.replies: list[dict] = []  # request_reply frames
        self.request_states: list[dict] = []
        self.tray_hosts = 1
        self.reply_ok = True
        self.welcome_features: list[str] = []
        self.win_users = win_users
        self.starts: list[dict] = []
        self.start_target: Any = "echo"
        self.start_error: dict | None = None
        self.join_error: dict | None = None  # the next session_join is refused with these fields ({error, detail?}), once
        self.start_screen: str | None = None  # logon_screen: the `screen` of the ok answer (None: omitted)
        self.sessions: dict[str, FakeSess] = {}  # multi_session only: every live session
        self.acks_seen: list[dict] = []  # screen_ack frames received

    @property
    def multi(self) -> bool:
        return "multi_session" in self.features

    def live_sessions(self) -> list[FakeSess]:
        return [s for s in self.sessions.values() if s.alive]

    def _fs(self, session_id: Any) -> FakeSess | None:
        s = self.sessions.get(session_id) if isinstance(session_id, str) else None
        return s if s is not None and s.alive else None

    def _retarget_last(self) -> None:
        """After a session ended: session_id / operators point at the newest live session (or nothing)."""
        live = self.live_sessions()
        self.session_id = live[-1].session_id if live else None
        self.operators = live[-1].operators if live else []

    # -- connect
    async def connect(self, *, bad_sig: bool = False, hello_extra: dict | None = None) -> dict:
        self.ws = await websockets.connect(self.ws_url, max_size=None)
        hello = {"t": "hello", "proto": 1, "pc_id": self.pc_id, "daemon_version": self.version, "hostname": self.hostname,
                 "os": {"name": "windows", "build": "22631"}, "user": {"name": self.user} if self.user else {"name": None},
                 "monitors": self.monitors, "features": self.features,
                 **({"win_users": self.win_users} if self.win_users is not None and "target_user" in self.features else {}), **(hello_extra or {})}
        await self.ws.send(json.dumps(hello))
        try:
            msg = json.loads(await self.ws.recv())
            if msg["t"] == "reject":
                raise Rejected(msg["reason"], await self._code())
            assert msg["t"] == "challenge", msg
            nonce = base64.b64decode(msg["nonce"])
            sig = self.sk.sign(pop_message(nonce, self.pc_id, self.project_num))
            if bad_sig:
                sig = bytes(64)
            await self.ws.send(json.dumps({"t": "proof", "sig": base64.b64encode(sig).decode()}))
            msg = json.loads(await self.ws.recv())
            if msg["t"] == "reject":
                raise Rejected(msg["reason"], await self._code())
            assert msg["t"] == "welcome", msg
        except websockets.ConnectionClosed:
            raise Rejected("closed", await self._code()) from None
        self.welcome = msg
        self.welcome_features = list(msg.get("features") or [])
        self._reader = asyncio.create_task(self._read_loop())
        return msg

    async def _code(self) -> int | None:
        try:
            await asyncio.wait_for(self.ws.wait_closed(), 2)
        except asyncio.TimeoutError:
            return None
        self.close_code = self.ws.close_code
        return self.close_code

    def _later(self, coro: Any) -> None:
        """An answer that waits runs in its own task: the receive loop goes on."""
        task = asyncio.create_task(coro)
        self._later_tasks.add(task)
        task.add_done_callback(self._later_tasks.discard)

    async def _gated(self, gate: asyncio.Event | None, answer: Any) -> None:
        if gate is None:
            await answer()
            return

        async def wait() -> None:
            await gate.wait()
            await answer()
        self._later(wait())

    async def close(self) -> None:
        for task in list(self._later_tasks):
            task.cancel()
        if self._stream:
            self._stream.cancel()
        for s in self.sessions.values():
            if s.task:
                s.task.cancel()
        if self.ws is not None:
            await self.ws.close()
        if self._reader:
            try:
                await asyncio.wait_for(self._reader, 3)
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    # -- loop
    async def _read_loop(self) -> None:
        try:
            async for raw in self.ws:
                if isinstance(raw, bytes):
                    await self._on_binary(raw)
                else:
                    await self._on_json(json.loads(raw))
        except websockets.ConnectionClosed:
            pass
        finally:
            self.close_code = self.ws.close_code
            self.closed.set()
            if self._stream:
                self._stream.cancel()
            for s in self.sessions.values():
                if s.task:
                    s.task.cancel()

    async def send(self, obj: dict) -> None:
        await self.ws.send(json.dumps(obj))

    async def _res(self, req: dict, ok: bool = True, **fields: Any) -> None:
        await self.send({"t": "res", "id": req["id"], "ok": ok, **fields})

    async def _on_json(self, m: dict) -> None:
        self.received.append(m)
        t = m["t"]
        if t == "ping":
            await self.send({"t": "pong", "ts": m["ts"]})
        elif t == "reject":
            pass
        elif t == "session_start":
            self.starts.append(m)
            await self._gated(self.start_gate, lambda: self._session_start(m))
        elif t == "session_join":
            self.joins.append(m)
            await self._gated(self.join_gate, lambda: self._session_join(m))
        elif t == "session_leave":
            self.leaves.append(m)
            fs = self._fs(m.get("session_id")) if self.multi else None
            if fs is not None:
                fs.operators[:] = [o for o in fs.operators if o["pid"] != m.get("participant_id")]
            elif not self.multi:
                self.operators = [o for o in self.operators if o["pid"] != m.get("participant_id")]
            for job in list(self.jobs.values()):  # the real daemon also kills the leaving place's jobs
                if job["state"] == "running" and job["req"].get("participant_id") == m.get("participant_id"):
                    await self._job_end(job, "killed", reason="owner_left")
            await self._res(m)
        elif t == "session_stop" and self.multi:
            self.stopped_by_relay.append(m)
            fs = self._fs(m.get("session_id"))
            if fs is not None:
                fs.alive = False
                fs.operators.clear()
                if fs.task:
                    fs.task.cancel()
                for job in self.jobs.values():
                    if job["state"] == "running" and job["req"].get("session_id") == fs.session_id:
                        job["state"] = "killed"
                        job["end"].set()
                self._retarget_last()
        elif t == "session_stop":
            self.stopped_by_relay.append(m)
            for job in self.jobs.values():  # the session context ends every job (no events: the relay ends its side itself)
                if job["state"] == "running":
                    job["state"] = "killed"
                    job["end"].set()
            self.operators = []
            self.session_id = None
            self.stream_enabled = False
        elif t == "screen_config" and self.multi:
            self.screen_configs.append(m)
            fs = self._fs(m.get("session_id"))
            if fs is not None:
                fs.cfg = m
                self._kf_pending = self._kf_pending or bool(m.get("keyframe"))
                if self.stream_allowed and (fs.task is None or fs.task.done()):
                    fs.task = asyncio.create_task(self._stream_loop(fs.session_id))
        elif t == "screen_config":
            self.screen_configs.append(m)
            self._kf_pending = self._kf_pending or bool(m.get("keyframe"))
            if self.stream_allowed and (self._stream is None or self._stream.done()):
                self._stream = asyncio.create_task(self._stream_loop(m["session_id"]))
        elif t == "screen_ack":
            self.acks_seen.append(m)
            self._unacked = max(0, self._unacked - 1)
            self._ack.set()
        elif t == "input":
            self.inputs.extend(m["ev"])
        elif t == "exec":
            self.last_exec = m
            if m["run_as"] == "system" and "@@PF1@@" in m["command"]:
                await self._prepare_folder(m)
            elif not (m["run_as"] == "user" and "Desktop" in m["command"]):
                if callable(self.exec_result):
                    self._later(self._exec_called(m))
                else:
                    await self._res(m, **self.exec_result)
            elif self.desktop_result is not None:  # a test's own answer to the Desktop lookup
                await self._res(m, **self.desktop_result)
            else:
                await self._res(m, exit_code=0, stdout=self.desktop + "\r\n", stderr="", truncated=False, duration_ms=3)
        elif t in ("job_start", "job_status", "job_output", "job_kill", "job_release", "job_report", "job_shot"):
            self.job_requests.append(m)
            await getattr(self, "_" + t)(m)
        elif t == "request_ack":
            self.acks[m.get("cmid")] = m
        elif t == "request_thread":
            self.threads.append(m)
        elif t == "request_reply":
            self.replies.append(m)
            if self.reply_ok:
                await self._res(m, shown=self.tray_hosts)
            else:
                await self._res(m, ok=False, error="bad_request")
        elif t == "request_state":
            self.request_states.append(m)
        elif t == "screenshot":
            data = png(*self.SCREEN)
            await self._res(m, w=self.SCREEN[0], h=self.SCREEN[1], size=len(data), sha256=hashlib.sha256(data).hexdigest())
            await self._send_chunks(m["transfer_id"], data)
        elif t == "file_list":
            await self._gated(self.list_gate, lambda: self._file_list(m))
        elif t == "file_put":
            self.uploads[m["transfer_id"]] = {"req": m, "buf": bytearray(), "next": 0}
        elif t == "file_get":
            data = self.files.get(m["path"])
            if data is None:
                await self._res(m, ok=False, error="not_found: no such file")
            else:
                fields = {"size": len(data), "sha256": hashlib.sha256(data).hexdigest(), **self.file_get_script.get("res", {})}
                chunks = self.file_get_script.get("chunks")
                for offset, part, last in chunks or []:
                    await self.ws.send(frames.encode_chunk(m["transfer_id"], offset, part, last))
                await self._res(m, **{k: v for k, v in fields.items() if v is not None})
                if chunks is None:
                    await self._send_chunks(m["transfer_id"], data)
        elif t == "clip_get":
            await self._clip_answer(m, {"text": self.clipboard} if self.clip_get_result is None else self.clip_get_result)
        elif t == "clip_set":
            await self._clip_answer(m, self.clip_set_result)
        elif t == "indicator_place":
            self.places.append(m)
            if callable(self.place_result):
                self._later(self._place_called(m))
            else:
                await self._res(m, **self.place_result)
        elif t == "paste_text":
            self.pastes.append(m)
            if callable(self.paste_result):
                self._later(self._paste_called(m))
            else:
                await self._res(m, **self.paste_result)

    async def _file_list(self, m: dict) -> None:
        path = m.get("path")
        if path in self.list_errors:
            if self.list_errors[path] is not None:
                await self._res(m, ok=False, error=self.list_errors[path])
        elif path in self.missing_folders:
            await self._res(m, ok=False, error="not_found: The system cannot find the path specified.")
        else:
            await self._res(m, entries=[{"name": "report.txt", "dir": False, "size": 12, "mtime": 1700000000},
                                        {"name": "sub", "dir": True, "size": 0, "mtime": 1700000001}])

    async def _place_called(self, m: dict) -> None:
        """``place_result`` as a callable: like ``exec_result``."""
        out = self.place_result(m)
        if inspect.isawaitable(out):
            out = await out
        if out is not None:
            await self._res(m, **out)

    async def _clip_answer(self, m: dict, result: Any) -> None:
        if callable(result):
            self._later(self._clip_called(m, result))
        else:
            await self._clip_res(m, result)

    async def _clip_called(self, m: dict, result: Any) -> None:
        """``clip_set_result`` / ``clip_get_result`` as a callable: like ``exec_result``."""
        out = result(m)
        if inspect.isawaitable(out):
            out = await out
        if out is not None:
            await self._clip_res(m, out)

    async def _clip_res(self, m: dict, fields: dict) -> None:
        if m["t"] == "clip_set" and fields.get("ok", True):
            self.clipboard = m["text"]
        await self._res(m, **fields)

    async def _paste_called(self, m: dict) -> None:
        """``paste_result`` as a callable: like ``exec_result``."""
        out = self.paste_result(m)
        if inspect.isawaitable(out):
            out = await out
        if out is not None:
            await self._res(m, **out)

    async def _exec_called(self, m: dict) -> None:
        """``exec_result`` as a callable: it takes the message and gives the res fields, or None (the PC does not answer); may be async."""
        out = self.exec_result(m)
        if inspect.isawaitable(out):
            out = await out
        if out is not None:
            await self._res(m, **out)

    # -- the protected upload folder
    def folder_answer(self, removed: str = "") -> dict:
        """The res fields of a preparation that went well."""
        parts = "|".join(f"{a}|{s}" for a, s in zip(self.folder_attrs, self.folder_sddl))
        return {"exit_code": 0, "stdout": f"@@PF1@@ok|FullLanguage|{self.folder_programs}|{parts}@@\r\n@@PF2@@{removed}@@\r\n", "stderr": "",
                "truncated": False, "duration_ms": 900}

    async def _prepare_folder(self, m: dict) -> None:
        self.folder_execs.append(m)

        async def answer() -> None:
            result = self.folder_result
            if callable(result):
                result = result(m)
            await self._res(m, **(self.folder_answer() if result is None else result))
        await self._gated(self.folder_gate, answer)

    # -- support requests (the service side of the tray chat)
    async def request_msg(self, sid: str, text: str, *, login: str = "WIN-TEST\\alice", full_name: str | None = "Alice A.", cmid: str | None = None,
                          timeout: float = 5.0, **extra: Any) -> dict:
        """Send one ``request_msg`` and return its ``request_ack`` (the frame as received)."""
        cmid = cmid or str(uuid.uuid4())
        self.acks.pop(cmid, None)
        await self.send({"t": "request_msg", "cmid": cmid, "user": {"sid": sid, "login": login}, "full_name": full_name, "text": text, "at": "2026-01-01T00:00:00Z", **extra})
        await self.wait_for(lambda: cmid in self.acks, timeout)
        return self.acks[cmid]

    async def request_sync(self, sid: str, *, login: str = "WIN-TEST\\alice", timeout: float = 5.0) -> dict:
        n = len(self.threads)
        await self.send({"t": "request_sync", "user": {"sid": sid, "login": login}})
        await self.wait_for(lambda: len(self.threads) > n, timeout)
        return self.threads[-1]

    async def request_shown(self, sid: str, request_id: str, upto: int) -> None:
        await self.send({"t": "request_shown", "user": {"sid": sid}, "request_id": request_id, "upto_msg_id": upto})

    # -- background jobs
    def _running_jobs(self) -> list[dict]:
        return [j for j in self.jobs.values() if j["state"] == "running"]

    async def _job_start(self, m: dict) -> None:
        if "jobs" not in self.features:
            await self._res(m, ok=False, error="unsupported: job_start")
            return
        fs = self._fs(m.get("session_id")) if self.multi else None
        ops = fs.operators if fs is not None else self.operators
        if (fs is None if self.multi else m.get("session_id") != self.session_id) or not any(o["pid"] == m.get("participant_id") for o in ops):
            await self._res(m, ok=False, error="bad_request: participant_id is not connected to this session")
            return
        if len(self._running_jobs()) >= self.MAX_JOBS:
            await self._res(m, ok=False, error="busy: too many running jobs in this session")
            return
        script = self.job_script(m) if callable(self.job_script) else dict(self.job_script)
        job = {"id": m["job_id"], "req": m, "script": script, "state": "running", "exit_code": None, "reason": None, "end": asyncio.Event(),
               "started": asyncio.get_running_loop().time(), "pid": 4200 + len(self.jobs)}
        for stream in ("stdout", "stderr"):
            out = script.get(stream, "")
            job[stream] = out if isinstance(out, bytes) else str(out).encode()
        self.jobs[m["job_id"]] = job
        await self._res(m, pid=job["pid"], started_at=1700000000)
        job["task"] = asyncio.create_task(self._job_run(job))

    async def _job_run(self, job: dict) -> None:
        script = job["script"]
        if script.get("hold"):
            await job["end"].wait()
            return
        await asyncio.sleep(float(script.get("delay", 0.05)))
        if job["state"] == "running":
            event = script.get("event", "exited")
            await self._job_end(job, event, exit_code=script.get("exit_code", 0) if event == "exited" else None)

    async def _job_end(self, job: dict, event: str, *, exit_code: int | None = None, reason: str | None = None) -> None:
        job["state"], job["exit_code"], job["reason"] = event, exit_code, reason
        job["end"].set()
        ev: dict[str, Any] = {"t": "job_event", "session_id": job["req"]["session_id"], "job_id": job["id"], "seq": 1, "event": event,
                              "duration_ms": 12, "stdout_total": len(job["stdout"]), "stderr_total": len(job["stderr"]), "truncated": False, "at": 1700000001}
        if exit_code is not None:
            ev["exit_code"] = exit_code
        if reason:
            ev["reason"] = reason
        if job["script"].get("no_event"):
            return
        await self.send(ev)

    # -- stalls
    async def stall_job(self, job_id: str, *, windows: list[dict] | None = None, shots: list[bytes] | None = None, report_extra: dict | None = None,
                        event_extra: dict | None = None, seq: int | None = None) -> int:
        """The job stalls: store the report and pictures, emit the stalled event; returns the stall_seq."""
        job = self.jobs[job_id]
        seq = job.get("stall_seq", 0) + 1 if seq is None else seq
        job["stall_seq"] = seq
        windows = windows if windows is not None else [
            {"pid": 4242, "station": "WinSta0", "desktop": "Default", "title": "Setup - Contoso", "class": "#32770", "rect": [10, 20, 400, 300], "visible": True,
             "controls": [{"class": "Static", "text": "Click Next to continue", "id": 65535}, {"class": "Button", "text": "&Next >", "id": 1}]}]
        pngs = shots if shots is not None else [png(40, 30)]
        report = {"stall_seq": seq, "at": 1700000100, "idle_s": 61,
                  "processes": [{"pid": 4242, "ppid": 4200, "image": "C:\\Windows\\System32\\msiexec.exe", "session_id": 1, "cpu_ms": 120, "alive": True}],
                  "desktops": [{"station": "WinSta0", "desktop": "Default", "session_id": 1}],
                  "windows": windows,
                  "shots": [{"index": i, "station": "WinSta0", "desktop": "Default", "w": 40, "h": 30, "size": len(b), "sha256": hashlib.sha256(b).hexdigest()}
                            for i, b in enumerate(pngs)]}
        report.update(report_extra or {})
        job["stall"] = {"seq": seq, "report": report, "pngs": pngs}
        ev = {"t": "job_event", "session_id": job["req"]["session_id"], "job_id": job_id, "seq": 10 + seq, "event": "stalled", "stall_seq": seq,
              "windows": len(windows), "idle_s": 61, "at": 1700000100}
        ev.update(event_extra or {})
        await self.send(ev)
        return seq

    async def resume_job(self, job_id: str) -> None:
        job = self.jobs[job_id]
        await self.send({"t": "job_event", "session_id": job["req"]["session_id"], "job_id": job_id, "seq": 20 + job.get("stall_seq", 0), "event": "resumed",
                         "stall_seq": job.get("stall_seq", 0), "at": 1700000200})

    async def _job_report(self, m: dict) -> None:
        job = self._job_of(m)
        if self.job_report_fail:
            fields = {"ok": False, "error": self.job_report_fail}
        elif job is None or not job.get("stall") or job["stall"]["seq"] != m.get("stall_seq"):
            fields = {"ok": False, "error": "not_found: no such stall report (it was replaced or there was none)"}
        else:
            fields = {"report": job["stall"]["report"]}

        async def answer() -> None:
            await self._res(m, **fields)
        await self._gated(self.job_report_gate, answer)

    async def _job_shot(self, m: dict) -> None:
        job = self._job_of(m)
        st = job.get("stall") if job else None
        data, error = None, self.job_shot_fail
        if not error:
            if not st or st["seq"] != m.get("stall_seq") or not isinstance(m.get("index"), int) or not 0 <= m["index"] < len(st["pngs"]):
                error = "not_found: no such stall picture (it was replaced or there was none)"
            else:
                data = st["pngs"][m["index"]]

        async def answer() -> None:
            if data is None:
                await self._res(m, ok=False, error=error)
                return
            await self._res(m, w=40, h=30, size=len(data), sha256=hashlib.sha256(data).hexdigest())
            await self._send_chunks(m["transfer_id"], data)
        gated = self.job_shot_gate_index is None or m.get("index") == self.job_shot_gate_index
        await self._gated(self.job_shot_gate if gated else None, answer)

    def _job_of(self, m: dict) -> dict | None:
        if self.multi:
            job = self.jobs.get(m.get("job_id"))
            return job if job is not None and self._fs(m.get("session_id")) is not None and job["req"].get("session_id") == m.get("session_id") else None
        return self.jobs.get(m.get("job_id")) if m.get("session_id") == self.session_id else None

    async def _job_status(self, m: dict) -> None:
        job = self._job_of(m)
        if job is None:
            await self._res(m, ok=False, error="not_found: no such job")
            return
        extra = {"exit_code": job["exit_code"]} if job["exit_code"] is not None else {}
        await self._res(m, state=job["state"], pid=job["pid"], duration_ms=12, stdout_total=len(job["stdout"]), stderr_total=len(job["stderr"]),
                        truncated=False, **extra)

    async def _job_output(self, m: dict) -> None:
        job = self._job_of(m)
        if job is None:
            await self._res(m, ok=False, error="not_found: no such job")
            return
        if m.get("stream") not in ("stdout", "stderr"):
            await self._res(m, ok=False, error="bad_request: stream must be stdout or stderr")
            return
        fields = output_page(job[m["stream"]], int(m.get("offset") or 0), int(m.get("max_bytes") or 65536))
        fields["eof"] = job["state"] != "running" and fields["next_offset"] >= fields["total"]
        hook = self.job_output_hook
        if hook is None:
            await self._res(m, **fields)
            return

        async def hooked() -> None:
            out = hook(m, fields)
            if inspect.isawaitable(out):
                out = await out
            if out is not None:
                await self._res(m, **out)
        self._later(hooked())

    async def _job_kill(self, m: dict) -> None:
        if self.mute_kill:
            return
        job = self._job_of(m)
        if job is not None and job["state"] == "running":
            await self._res(m)
            await self._job_end(job, "killed", reason=str(m.get("reason") or ""))
            return
        await self._res(m)

    async def _job_release(self, m: dict) -> None:
        job = self._job_of(m)
        if job is not None and job["state"] != "running":
            self.jobs.pop(job["id"], None)
        await self._res(m)

    async def send_session_target(self, target: dict | None, screen: Any, session_id: str | None = None) -> None:
        """A D->R ``session_target`` (feature ``logon_screen``): where the helper is now (``target`` None: omitted) and what it shows."""
        msg: dict = {"t": "session_target", "session_id": session_id or self.session_id, "screen": screen}
        if target is not None:
            msg["target"] = target
        await self.send(msg)

    async def send_input_refused(self, window: str = "prompt", by: str = "agent", count: int = 1, session_id: str | None = None) -> None:
        """A D->R ``input_refused`` (feature ``input_guard``): the PC dropped remote input on its own windows."""
        await self.send({"t": "input_refused", "session_id": session_id or self.session_id, "window": window, "by": by, "count": count})

    async def send_input_failed(self, kind: str = "text", by: str = "agent", count: int = 1, errno: int = 5,
                                session_id: str | None = None) -> None:
        """A D->R ``input_failed`` (feature ``input_failed``): Windows did not take remote input."""
        await self.send({"t": "input_failed", "session_id": session_id or self.session_id, "kind": kind, "by": by, "count": count,
                         "errno": errno})

    async def send_win_users(self, users: list) -> None:
        """A ``win_users`` snapshot (also remembered as the fake's own list)."""
        self.win_users = users
        await self.send({"t": "win_users", "users": users})

    def _echo_target(self, m: dict) -> dict:
        want = m.get("target") if isinstance(m.get("target"), dict) else None
        users = self.win_users or []
        if want is not None:
            u = next((x for x in users if x.get("win_session") == want.get("win_session")), None) \
                or next((x for x in users if x.get("sid") == want.get("sid")), None)
            return {"win_session": want.get("win_session") or (u or {}).get("win_session") or 1,
                    "sid": want.get("sid") or (u or {}).get("sid") or None, "login": (u or {}).get("login")}
        u = next((x for x in users if x.get("state") == "active"), None)
        return {"win_session": u["win_session"], "sid": u["sid"], "login": u["login"]} if u else {"win_session": 1, "sid": None, "login": None}

    def _start_res_extra(self, m: dict) -> dict:
        if "target_user" not in self.features or self.start_target is None:
            return {"screen": self.start_screen} if self.start_screen is not None and "logon_screen" in self.features else {}
        out = {"target": self._echo_target(m) if self.start_target == "echo" else self.start_target}
        if self.start_screen is not None and "logon_screen" in self.features:
            out["screen"] = self.start_screen
        return out

    async def _session_start(self, m: dict) -> None:
        if self.start_error is not None:
            err, self.start_error = self.start_error, None
            await self._res(m, ok=False, **err)
            return
        if self.consent == "timeout":
            return  # never answers: the relay's own wait runs out
        if self.consent in ("denied", "no_user", "busy", "helper_failed", "helper_blocked", "timeout_err"):
            extra = {"detail": "svchost: start helper: helper_blocked: Access is denied.\nforged | line\x07" + "x" * 400} if self.consent == "helper_blocked" else {}
            await self._res(m, ok=False, error="timeout" if self.consent == "timeout_err" else self.consent, **extra)
            return
        extra = self._start_res_extra(m)
        if self.multi:
            tgt = extra.get("target") if isinstance(extra.get("target"), dict) else None
            win = (tgt or {}).get("win_session")
            if win is not None and any(s.win_session == win for s in self.live_sessions()):
                await self._res(m, ok=False, error="busy", detail=f"windows session {win} already has a support session")
                return
            fs = FakeSess(m["session_id"], int(m.get("stream") or 0), tgt,
                          [{"pid": m.get("participant_id"), "name": m["operator"]["name"], "kind": m["kind"]}])
            self.sessions[fs.session_id] = fs
            self.session_id, self.operators = fs.session_id, fs.operators
        else:
            self.session_id = m["session_id"]
            self.operators = [{"pid": m.get("participant_id"), "name": m["operator"]["name"], "kind": m["kind"]}]
        self.stream_enabled = True
        if self.consent == "omit":  # a daemon that says ok but carries no consent value
            await self._res(m, **extra)
        elif self.consent in ("granted", "not_required", "bogus"):  # that value whatever the mode asked for
            await self._res(m, consent=self.consent, **extra)
        else:
            await self._res(m, consent="granted" if m["mode"] == "ask" else "not_required", **extra)

    async def _session_join(self, m: dict) -> None:
        if self.join_delay:
            await asyncio.sleep(self.join_delay)
        if self.join_consent == "timeout":
            return  # never answers
        if self.join_error is not None:
            err, self.join_error = self.join_error, None
            await self._res(m, ok=False, **err)
            return
        fs = self._fs(m.get("session_id")) if self.multi else None
        ops = fs.operators if fs is not None else self.operators
        if (fs is None if self.multi else m.get("session_id") != self.session_id) or "multi_operator" not in self.features:
            await self._res(m, ok=False, error="busy")
            return
        if len(ops) >= self.MAX_OPERATORS:
            await self._res(m, ok=False, error="busy")
            return
        if self.join_consent in ("denied", "no_user", "busy", "helper_failed", "helper_blocked", "timeout_err", "busy_other_user"):
            await self._res(m, ok=False, error="timeout" if self.join_consent == "timeout_err" else self.join_consent)
            return
        mode = m["mode"]
        if self.quick and not (mode == "no_prompt" and any(o["name"] == m["operator"]["name"] for o in ops)):
            mode = "ask"
        if mode == "ask":
            self.join_prompts += 1
        m = {**m, "mode": mode}
        ops.append({"pid": m.get("participant_id"), "name": m["operator"]["name"], "kind": m["kind"]})
        if self.join_consent == "omit":
            await self._res(m)
        elif self.join_consent in ("granted", "not_required", "bogus"):
            await self._res(m, consent=self.join_consent)
        else:
            await self._res(m, consent="granted" if m["mode"] == "ask" else "not_required")

    async def _on_binary(self, raw: bytes) -> None:
        if frames.kind(raw) != frames.T_CHUNK:
            return
        ch = frames.decode_chunk(raw)
        up = self.uploads.get(ch.transfer_uuid)
        if up is None:
            return
        assert ch.offset == up["next"], "out of order chunk"
        up["buf"].extend(ch.data)
        up["next"] += len(ch.data)
        if ch.last:
            req, data = up["req"], bytes(up["buf"])
            ok = hashlib.sha256(data).hexdigest() == req["sha256"] and len(data) == req["size"]
            path = req.get("path") or self.desktop + "\\" + req["name"]  # no path: the Desktop (feature upload_desktop)
            if ok and self.put_error is not None:
                await self._res(req, ok=False, **self.put_error)
            elif ok and path in self.files and not req.get("overwrite"):
                await self._res(req, ok=False, error="exists: file exists")
            elif ok:
                self.files[path] = data
                await self._res(req, path=path)
            else:
                await self._res(req, ok=False, error="sha256 mismatch")

    async def _send_chunks(self, transfer_id: str, data: bytes) -> None:
        off = 0
        if not data:
            await self.ws.send(frames.encode_chunk(transfer_id, 0, b"", True))
            return
        while off < len(data):
            part = data[off:off + frames.CHUNK_MAX]
            await self.ws.send(frames.encode_chunk(transfer_id, off, part, off + len(part) >= len(data)))
            off += len(part)

    async def send_tile(self, session_id: str | None = None, *, stream: int | None = None, flags: int = 3, monitor: int = 0, seq: int = 1,
                        x: int = 0, y: int = 0, w: int = 64, h: int = 64, color: tuple[int, int, int] = (200, 40, 40)) -> None:
        """One tile with an explicit stream byte (header byte 3): `stream`, else the stream of `session_id`, else 0."""
        if stream is None:
            fs = self.sessions.get(session_id) if session_id else None
            stream = fs.stream if fs is not None else 0
        await self.ws.send(frames.encode_tile(frames.Tile(flags, monitor, seq, x, y, w, h, self.SCREEN[0], self.SCREEN[1], jpeg(w, h, color), stream)))

    async def send_monitors(self, session_id: str | None, monitors: list[dict]) -> None:
        await self.send({"t": "monitors", **({"session_id": session_id} if session_id is not None else {}), "list": monitors})

    async def _stream_loop(self, session_id: str) -> None:
        w, h = self.SCREEN
        seq = 0
        colors = [(200, 40, 40), (40, 200, 40), (40, 40, 200), (200, 200, 40)]
        fs = self.sessions.get(session_id) if self.multi else None
        try:
            while (fs.alive if fs is not None else self.stream_enabled):
                cfg = fs.cfg if fs is not None else self.screen_configs[-1]
                interval = 1.0 / min(float(cfg["fps_max"]), self.fps_cap)
                while self._unacked >= 4:
                    self._ack.clear()
                    await asyncio.wait_for(self._ack.wait(), 5)
                seq += 1
                keyframe, self._kf_pending = self._kf_pending, False
                col = colors[seq % 4]
                for idx, (x, y) in enumerate(((0, 0), (w // 2, 0), (0, h // 2), (w // 2, h // 2))):
                    flags = (1 if keyframe else 0) | (2 if idx == 3 else 0)
                    await self.ws.send(frames.encode_tile(frames.Tile(flags, cfg["monitor"], seq, x, y, w // 2, h // 2, w, h, jpeg(w // 2, h // 2, col), fs.stream if fs is not None else 0)))
                self._unacked += 1
                self.frames_sent = seq
                await asyncio.sleep(interval)
        except (asyncio.CancelledError, asyncio.TimeoutError, websockets.ConnectionClosed):
            return

    async def end_session(self, by: str = "client_abort", session_id: str | None = None, *, detail: Any = None) -> None:
        extra = {} if detail is None else {"detail": detail}
        if self.multi:
            sid = session_id or self.session_id
            fs = self._fs(sid)
            if fs is not None:
                fs.alive = False
                fs.operators.clear()
                if fs.task:
                    fs.task.cancel()
            self._retarget_last()
            await self.send({"t": "session_ended", "session_id": sid, "by": by, "at": 1700000000, **extra})
            return
        sid = self.session_id
        self.session_id = None
        self.stream_enabled = False
        await self.send({"t": "session_ended", "session_id": sid, "by": by, "at": 1700000000, **extra})

    async def wait_for(self, predicate, timeout: float = 30.0) -> None:
        # long on purpose: a stalled runner must not fail a test
        end = asyncio.get_running_loop().time() + timeout
        while not predicate():
            if asyncio.get_running_loop().time() > end:
                raise AssertionError("condition not reached")
            await asyncio.sleep(0.02)
