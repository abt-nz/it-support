# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Background exec jobs on the relay (PROTOCOL.md §A "Background jobs", §H `support_exec background=true`).

A job is one command the PC's agent runs under the session while the AI keeps working. It lives and dies with its session and with the
AI place that started it (the indicator on the PC names that AI). The relay keeps the registry (by id, by session), journals every
start, kill and end, fetches the final output when the PC reports the end, and publishes `it-support://job/<id>` so a subscribed MCP
client hears about it. Output and everything else that comes from the PC reaches the model wrapped as untrusted, never in a push.
What a job may take is bounded: how often its stall report is fetched, the space of its pictures, the fetch of its final output, and
its run time by the relay's own clock.

Jobs do not outlive the session, so nothing is replayed across a tunnel loss: the session end marks every running job `killed` (the PC
was told to stop) or `lost` (the tunnel is gone: nothing can be confirmed)."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import shutil
import struct
import time
import uuid
from pathlib import Path
from typing import Any, TYPE_CHECKING

from . import mcp_push
from . import ops
from . import storage
from . import wsl
from ._vendor.untrusted import new_marker_id, wrap_untrusted
from .auth import Operator
from .journal import JournalError, quote_value
from .recorder import MPIXEL, reserve_mb
from .sessions import Participant, Session, SessionError
from .tunnel import TunnelClosed

if TYPE_CHECKING:  # pragma: no cover
    from .tunnel import Tunnel

URI_PREFIX = "it-support://job/"
CAPABILITY = "support"
RETENTION_S = 3600.0  # a finished job stays readable this long
MAX_FINISHED_PER_OPERATOR = 50
MAX_CAPTURE_BYTES = 2 << 20  # final output kept per stream, in the stream's own (raw) bytes
PAGE_BYTES = 262144  # one job_output page
TAIL_BYTES = 2048  # raw bytes of each stream that support_job_status carries
TAIL_S = 5.0  # both tails are read within this
COMMAND_SHORT = 80  # characters of a job's command in the documents about it
COMMAND_LONG = 500  # support_job_status with command=true
TAIL_MIN_S = 0.2  # with less time than this left in the call the PC is not asked
TAIL_PAGES = 3  # a held page ends where its segment ends: the window may need another one
RESOURCE_HEAD_BYTES = 16384  # what a resource read carries of each stream: the head ...
RESOURCE_TAIL_BYTES = 8192  # ... and the tail when the output is longer
KILL_GRACE_S = 15.0  # a killed job whose PC never reports the end is marked killed after this
STARTED_SLACK_S = 2.0  # how far the PC's `started_at` may lie outside the job_start exchange
LOST_END_REASONS = {"tunnel_lost", "tunnel_replaced", "relay_restart"}  # the PC could not be told to stop
FINAL_STATES = ("exited", "timed_out", "killed", "lost")
PUSH_EVENT = {"exited": "finished", "timed_out": "timed_out", "killed": "killed", "lost": "killed"}
STALL_FETCH_GRACE_S = 45.0  # the final output waits this long for a stall report still being fetched
STALL_REPORT_TIMEOUT_S = 20.0
MAX_STALL_SHOTS = 2
MAX_SHOT_ERROR = 800  # the PC's reason (300) and the relay's for each picture
STALL_REPORT_EVERY_S = 30.0  # a job's stall reports are fetched at most this often; only the newest waits
MAX_STALL_SEQ = 999_999  # what SHOT_URI_RE can address
FINISHED_SHOTS_BYTES = 64 << 20  # the pictures of a PC's finished jobs, over all its sessions
MAX_OUTPUT_PAGES = 32  # per stream, of the final output
OUTPUT_FETCH_S = 120.0  # the final output, both streams together
JOB_DEADLINE_SLACK_S = 120.0  # this long after timeout_s the relay ends the job itself
DEADLINE_REASON = "deadline"  # JOB_KILL reason= and the job_kill reason
KILL_SEND_S = 8.0  # how long an unasked job_kill waits for its answer
SHOT_URI_RE = re.compile(r"^it-support://job/(j_[0-9a-f]{16})/stall/(\d{1,6})/shot/(\d{1,2})\.png$")


class JobError(ops.OpError):
    """A refusal the model should read (busy, unsupported, ...); app.py maps OpError to a tool error."""


def _cut_start(b: bytes) -> int:
    n = 0
    while n < 3 and n < len(b) and (b[n] & 0xC0) == 0x80:  # a continuation byte: the rune began before this slice
        n += 1
    return n


def _cut_end(b: bytes) -> int:
    """Length of ``b`` without a trailing incomplete UTF-8 sequence."""
    for i in range(1, min(4, len(b)) + 1):
        c = b[-i]
        if c & 0xC0 == 0x80:
            continue
        need = 1 if c < 0x80 else 2 if c >> 5 == 0b110 else 3 if c >> 4 == 0b1110 else 4 if c >> 3 == 0b11110 else 1
        return len(b) if need <= i else len(b) - i
    return len(b)


def _tail_error(exc: Exception) -> str:
    """``<code>: <what>`` for the stream whose tail could not be read; text of the PC stays marked (agent_message)."""
    if isinstance(exc, TimeoutError) or (isinstance(exc, ops.OpError) and str(exc).startswith("timeout")):
        return "timeout: the PC did not answer in time; use support_job_output"
    if ops.pc_lost(exc):
        return "pc_offline: the PC went offline"
    if isinstance(exc, SessionError):
        return f"{exc.code}: {exc.agent_message}"
    text = exc.agent_message if isinstance(exc, ops.OpError) else "bad job_output from the PC"
    return text if re.match(r"[a-z0-9_]+(:|$)", text) else f"pc_error: {text}"


class Captured:
    """The final output of one stream as the relay fetched it: segments (start offset, bytes) in the PC's absolute byte offsets. A
    stream longer than the PC's cap has a head and a tail with a gap between. A byte that is not UTF-8 arrives as U+FFFD (3 bytes) and
    is stored as the one byte 0xFF, which decodes to U+FFFD again: a segment is as long as the raw range it stands for."""

    def __init__(self) -> None:
        self.segments: list[tuple[int, bytes]] = []
        self.total = 0
        self.total_known = False  # the PC gave ``total`` (in the job event or a page): without that 0 means unknown

    def add(self, start: int, text: str, span: int | None = None) -> None:
        """``span``: the raw length of ``text`` by its offsets. Each replaced byte adds 2 to the encoded length."""
        b = text.encode("utf-8")
        if span is not None:
            b = b.replace(b"\xef\xbf\xbd", b"\xff", max(0, (len(b) - span) // 2))[:span]
        if b:
            self.segments.append((start, b))

    def held(self) -> int:
        return sum(len(b) for _, b in self.segments)

    def text(self) -> str:
        return b"".join(b for _, b in self.segments).decode("utf-8", "replace")

    def head(self, n: int) -> str:
        if not self.segments:
            return ""
        b = self.segments[0][1][:n]
        return b[:_cut_end(b) if len(self.segments[0][1]) > n else len(b)].decode("utf-8", "replace")

    def tail(self, n: int) -> str:
        if not self.segments:
            return ""
        b = self.segments[-1][1]
        if len(b) > n:
            b = b[-n:]
            b = b[_cut_start(b):]
        return b.decode("utf-8", "replace")

    def read(self, offset: int, max_bytes: int) -> dict[str, Any]:
        offset = max(0, offset)
        if offset >= self.total:
            return {"data": "", "offset": self.total, "next_offset": self.total, "total": self.total, "gap": False, "eof": True}
        gap = False
        for start, b in self.segments:
            end = start + len(b)
            if offset < start:  # inside the dropped middle: continue at the next held byte
                offset, gap = start, True
            if start <= offset < end:
                chunk = b[offset - start:offset - start + max_bytes]
                skip = _cut_start(chunk) if offset > start else 0
                chunk = chunk[skip:]
                if offset - start + skip + len(chunk) < len(b):
                    keep = _cut_end(chunk)
                    chunk = chunk[:keep] if keep else chunk
                off = offset + skip
                nxt = off + len(chunk)
                return {"data": chunk.decode("utf-8", "replace"), "offset": off, "next_offset": nxt, "total": self.total, "gap": gap,
                        "eof": nxt >= self.total}
        # past every held segment but short of the total: the rest was not fetched
        return {"data": "", "offset": self.total, "next_offset": self.total, "total": self.total, "gap": True, "eof": True}


class Job:
    def owned_by(self, op: Operator) -> bool:
        """The job's owner principal (user, agent) is ``op`` (a bearer operator never owns a gateway principal's job, nor the reverse)."""
        return self.owner_user_id == op.user_id and self.owner_agent_id == op.agent_id

    def __init__(self, job_id: str, s: Session, owner: Participant, command: str, shell: str, run_as: str, timeout_s: int) -> None:
        self.job_id = job_id
        self.session_id, self.pc_id, self.pc_name = s.id, s.pc_id, s.pc_name
        self.owner_pid, self.owner_user_id, self.owner_name = owner.pid, owner.operator.user_id, owner.operator.name
        self.owner_agent_id = owner.operator.agent_id  # "" = a bearer operator; with the user it is the owner principal
        self.command, self.shell, self.run_as, self.timeout_s = command, shell, run_as, timeout_s  # what the agent asked for
        self.sent: ops.Sent | None = None  # what goes to the PC where that differs (shell=wsl)
        self.wsl_mark = ""  # shell=wsl: the nonce of the call's failure lines (wsl.failure)
        self.created = time.time()
        self.started_at: float | None = None
        self.pid: int | None = None
        self.starting = True  # job_start is in flight
        self.state = "running"  # running | exited | timed_out | killed | lost
        self.exit_code: int | None = None
        self.end_reason: str | None = None  # timeout | operator | owner_left | session_ended | None (a normal exit)
        self.session_end_reason: str | None = None
        self.kill_requested: str | None = None
        self.ended_at: float | None = None
        self.duration_ms: int | None = None
        self.stdout, self.stderr = Captured(), Captured()
        self.truncated = False
        self.output_available = False
        self.fetch_error: str | None = None  # why the final output is not whole, for the journal
        self.output_error: str | None = None  # the same for agents: what the PC supplied is marked (pcnames)
        self.live_totals = (0, 0)  # the last usable stdout_total, stderr_total a job_status of the running job gave
        self.live_ok = True  # the last job_status asked of the PC was answered: without it the totals may be old
        self.finalizing = False
        # stall detection (PROTOCOL.md §A job_event stalled / job_report / job_shot)
        self.stall_detection = "job_stall" in s.tunnel.features
        self.stall_seen = 0  # the highest stall_seq the PC sent
        self.resumed_seen = 0  # the highest stall_seq that resumed
        self.resumed_at: float | None = None
        # the latest stall: {seq, at, report, shots:[{..., png, path, not_saved}], error, removed, resumed}
        self.stall: dict[str, Any] | None = None
        self.stall_history: list[dict[str, Any]] = []  # {event: stalled|resumed, stall_seq, at}
        self.stall_task: asyncio.Task | None = None
        self.stall_pending: int | None = None  # the newest stall_seq not handled yet
        self.stall_arrived = 0.0  # when the event of the newest stall_seq arrived
        self.stall_next = 0.0  # monotonic: the earliest start of the next report
        self.stall_timer: asyncio.TimerHandle | None = None
        self.deadline: float | None = None  # monotonic: when the relay ends the job itself
        self.done = asyncio.Event()
        self._changed_ev = asyncio.Event()

    @property
    def uri(self) -> str:
        return URI_PREFIX + self.job_id

    @property
    def wsl_error(self) -> str:
        """A code of wsl.CODES when WSL did not run the script of this ended job, else ""."""
        return "" if self.running else wsl.failure(self.stdout.head(200), self.wsl_mark)

    @property
    def running(self) -> bool:
        return self.state == "running"

    @property
    def stalled(self) -> bool:
        """A stall is open: reported and not resumed."""
        return self.stall is not None and self.stall["seq"] > self.resumed_seen

    def changed(self) -> None:
        """Wake every long-poll waiter (a state change, here: the end)."""
        old, self._changed_ev = self._changed_ev, asyncio.Event()
        old.set()

    async def wait_change(self, timeout: float) -> None:
        ev = self._changed_ev
        try:
            await asyncio.wait_for(ev.wait(), timeout)
        except asyncio.TimeoutError:
            pass


def _iso(ts: float | None) -> str | None:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)) if ts else None


def _plain(text: Any, limit: int) -> str:
    return "".join(c if c.isprintable() else " " for c in str(text or ""))[:limit]


def _hex64(v: Any) -> str:
    """A sha256 hex digest from the PC, or "" (it goes into the resource unwrapped, so nothing else may pass)."""
    s = v.lower() if isinstance(v, str) else ""
    return s if len(s) == 64 and all(c in "0123456789abcdef" for c in s) else ""


def _int(v: Any, default: int = 0, lo: int = -(2 ** 31), hi: int = 2 ** 31) -> int:
    return max(lo, min(hi, v)) if isinstance(v, int) and not isinstance(v, bool) else default


def _count(v: Any, default: int | None) -> int | None:
    """A count or a duration from the PC: a non-negative integer (a bool is not one), else ``default``."""
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else default


def _page(res: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    """One job_output answer for a request of ``max_bytes``: the offsets span at most that, and the text holds at most 3 bytes per raw
    byte (a byte that is not UTF-8 is U+FFFD)."""
    data, off, nxt, total = res.get("data"), res.get("offset"), res.get("next_offset"), res.get("total")
    ok = isinstance(data, str) and all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in (off, nxt, total))
    if ok:
        span = nxt - off
        ok = 0 <= span <= max_bytes and len(data) <= 3 * span and len(data.encode("utf-8")) <= 3 * span
    if not ok:
        raise JobError("bad job_output from the PC")
    return {"data": data, "offset": off, "next_offset": nxt, "total": total, "gap": bool(res.get("gap")), "eof": bool(res.get("eof"))}


def _png_size(b: bytes) -> tuple[int, int] | None:
    """(width, height) by the first 24 bytes (signature, IHDR); the body is not decoded."""
    if len(b) < 24 or b[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR":
        return None
    w, h = struct.unpack(">II", b[16:24])
    return (w, h) if w and h else None


def _add_reason(text: str, reason: str) -> str:
    """``shot_error`` with one more reason of the relay: what the PC said stays, a reason is named once."""
    if reason in text:
        return text
    return (f"{text}; {reason}" if text else reason)[:MAX_SHOT_ERROR]


def _clean_report(rep: dict[str, Any], seq: int) -> dict[str, Any] | None:
    """Re-validate a stall report from the PC: types, counts and string lengths are bounded here again (the PC is not trusted), text is
    reduced to printable characters. The texts are still PC data: they only ever leave the relay wrapped untrusted."""
    if _int(rep.get("stall_seq"), -1) != seq:
        return None
    out: dict[str, Any] = {"stall_seq": seq, "at": _int(rep.get("at")), "idle_s": _int(rep.get("idle_s"), 0, 0)}
    procs = []
    for p in (rep.get("processes") if isinstance(rep.get("processes"), list) else [])[:64]:
        if isinstance(p, dict):
            procs.append({"pid": _int(p.get("pid")), "ppid": _int(p.get("ppid")), "image": _plain(p.get("image"), 260),
                          "session_id": _int(p.get("session_id"), -1), "cpu_ms": _int(p.get("cpu_ms"), 0, 0, 2 ** 53), "alive": bool(p.get("alive"))})
    out["processes"] = procs
    desks = []
    for d in (rep.get("desktops") if isinstance(rep.get("desktops"), list) else [])[:16]:
        if isinstance(d, dict):
            e = {"station": _plain(d.get("station"), 128), "desktop": _plain(d.get("desktop"), 128), "session_id": _int(d.get("session_id"), -1)}
            if d.get("error"):
                e["error"] = _plain(d.get("error"), 200)
            desks.append(e)
    out["desktops"] = desks
    wins = []
    for w in (rep.get("windows") if isinstance(rep.get("windows"), list) else [])[:20]:
        if not isinstance(w, dict):
            continue
        rect = w.get("rect")
        rect = [_int(x, 0, -10 ** 6, 10 ** 6) for x in rect[:4]] if isinstance(rect, list) and len(rect) == 4 else [0, 0, 0, 0]
        ctl = []
        for c in (w.get("controls") if isinstance(w.get("controls"), list) else [])[:200]:
            if isinstance(c, dict):
                ctl.append({"class": _plain(c.get("class"), 128), "text": _plain(c.get("text"), 512), "id": _int(c.get("id"))})
        wins.append({"pid": _int(w.get("pid")), "station": _plain(w.get("station"), 128), "desktop": _plain(w.get("desktop"), 128),
                     "title": _plain(w.get("title"), 512), "class": _plain(w.get("class"), 128), "rect": rect, "visible": bool(w.get("visible")),
                     "controls": ctl})
    out["windows"] = wins
    shot_error = _plain(rep.get("shot_error"), 300)
    shots: list[dict[str, Any]] = []
    for i, sh in enumerate((rep.get("shots") if isinstance(rep.get("shots"), list) else [])[:MAX_STALL_SHOTS]):
        if isinstance(sh, dict):
            index = _int(sh.get("index"), i, 0, MAX_STALL_SHOTS - 1)
            if any(x["index"] == index for x in shots):  # one URI and one file name per index
                shot_error = _add_reason(shot_error, "unavailable: two pictures with the same index")
                continue
            shots.append({"index": index, "station": _plain(sh.get("station"), 128),
                          "desktop": _plain(sh.get("desktop"), 128), "w": _int(sh.get("w"), 0, 0, 65536), "h": _int(sh.get("h"), 0, 0, 65536),
                          "size": _int(sh.get("size"), 0, 0, ops.STALL_SHOT_MAX_BYTES), "sha256": _hex64(sh.get("sha256"))})
    out["shots"] = shots
    out["shot_error"] = shot_error
    out["probe_error"] = _plain(rep.get("probe_error"), 300)
    return out


class JobManager:
    """The relay's job registry and the `it-support://job/` resource provider."""

    prefix = URI_PREFIX

    def __init__(self, relay: Any) -> None:
        self.relay = relay
        self.by_id: dict[str, Job] = {}
        self._tasks: set[asyncio.Task] = set()

    # -- registry
    @staticmethod
    def new_id() -> str:
        return "j_" + uuid.uuid4().hex[:16]

    def get(self, job_id: str) -> Job | None:
        return self.by_id.get(job_id) if isinstance(job_id, str) else None

    def of_session(self, session_id: str) -> list[Job]:
        return sorted((j for j in self.by_id.values() if j.session_id == session_id), key=lambda j: j.created)

    def running_in(self, session_id: str) -> list[Job]:
        return [j for j in self.by_id.values() if j.session_id == session_id and j.running]

    def has_running(self, pid: str) -> bool:
        """The owner of a running job is not idle (the watchdog skips it): a job over 30 min must not end the session."""
        return any(j.running and j.owner_pid == pid for j in self.by_id.values())

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def prune(self) -> None:
        """Called from the sessions watchdog: finished jobs older than the retention go, and at most 50 finished ones stay per operator."""
        now = time.time()
        finished = [j for j in self.by_id.values() if not j.running]
        for j in finished:
            if now - (j.ended_at or j.created) > RETENTION_S:
                self._forget(j)
        by_op: dict[tuple[str, str], list[Job]] = {}
        for j in self.by_id.values():
            if not j.running:
                by_op.setdefault((j.owner_user_id, j.owner_agent_id), []).append(j)
        for jobs in by_op.values():
            jobs.sort(key=lambda j: j.ended_at or j.created)
            for j in jobs[:max(0, len(jobs) - MAX_FINISHED_PER_OPERATOR)]:
                self._forget(j)

    def _forget(self, job: Job) -> None:
        """The job leaves the registry, and its picture files leave with it."""
        self.by_id.pop(job.job_id, None)
        self._drop_pending(job)
        self._drop_files(job.stall)

    # -- picture files and the space the pictures take
    def _drop_files(self, record: dict[str, Any] | None) -> None:
        if record is not None:
            self._drop_paths([x["path"] for x in record["shots"]])

    def _drop_paths(self, paths: list[str | None]) -> None:
        """Remove picture files off the loop. Never raises."""
        held = [p for p in paths if p]
        if not held:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self._unlink(held)
        else:
            self._spawn(asyncio.to_thread(self._unlink, held))

    def _unlink(self, paths: list[str]) -> None:
        for path in paths:
            if not storage.remove_tmp(self.relay.settings.storage_dir, path):
                self.relay.log.warning("job picture %s: delete failed", path)

    def _evict(self, pc_id: str) -> None:
        """The pictures of a PC's finished jobs are kept up to FINISHED_SHOTS_BYTES, on disk and in memory; a running job keeps those of
        its latest report."""
        done = sorted((j for j in self.by_id.values() if j.pc_id == pc_id and not j.running and j.stall and j.stall["shots"]),
                      key=lambda j: j.ended_at or j.created)
        held = sum(x["size"] for j in done for x in j.stall["shots"])
        for j in done:
            if held <= FINISHED_SHOTS_BYTES:
                break
            held -= sum(x["size"] for x in j.stall["shots"])
            self._drop_files(j.stall)
            j.stall["shots"] = []
            j.stall["removed"] = (f"removed: the pictures of finished jobs of a PC are kept up to {FINISHED_SHOTS_BYTES >> 20} MiB, "
                                  "the oldest go first")

    # -- access (the one rule for tools and resources: a participant of the job's session, a past one once it ended)
    def can_read(self, op: Operator, uri_or_job: str | Job) -> bool:
        job = uri_or_job if isinstance(uri_or_job, Job) else self.get(self._parse(uri_or_job)[0])
        if job is None:
            return False
        if not isinstance(uri_or_job, Job):
            shot = self._parse(uri_or_job)[1]
            if shot is not None and self._shot(job, *shot) is None:
                return False  # a picture that is not (or no longer) the latest stall's: the same answer as an unknown URI
        if not self.relay.store.pc_in_scope(op.agent_id, job.pc_id):  # a gateway principal reads the jobs of its own pool only: a foreign one is a missing one
            return False
        s = self.relay.sessions.get(job.session_id)
        if s is None:  # the ended session fell out of memory: the owner still reads its own job
            return job.owned_by(op)
        if s.state == "ended":  # only a place that was once admitted (consent given): a refused join keeps a record with state=left
            return job.owned_by(op) or any(p.consent is not None for p in s.participants.values() if p.operator.same_principal(op))
        return any(p.state == "active" for p in s.places_for(op))

    @staticmethod
    def _parse(uri: str) -> tuple[str, tuple[int, int] | None]:
        """(job_id, None) for it-support://job/<id>, (job_id, (stall_seq, index)) for a stall picture URI, ("", None) otherwise."""
        m = SHOT_URI_RE.match(uri) if isinstance(uri, str) else None
        if m:
            return m.group(1), (int(m.group(2)), int(m.group(3)))
        return JobManager._id_of(uri), None

    @staticmethod
    def _shot(job: Job, seq: int, index: int) -> dict[str, Any] | None:
        st = job.stall
        if not st or st["seq"] != seq:
            return None
        return next((x for x in st["shots"] if x["index"] == index), None)

    @staticmethod
    def _id_of(uri: str) -> str:
        if not isinstance(uri, str) or not uri.startswith(URI_PREFIX):
            return ""
        rest = uri[len(URI_PREFIX):]
        if "/" in rest or "?" in rest or "#" in rest:
            return ""
        return rest

    # -- start
    def reserve(self, s: Session, owner: Participant, command: str, shell: str, run_as: str, timeout_s: int,
                sent: ops.Sent | None = None, wsl_mark: str = "") -> Job:
        """Register a job BEFORE job_start is sent: the PC's job_event may arrive before its res is handled, and concurrent starts
        must not exceed the per-session limit."""
        s.require_active(owner)
        if "jobs" not in s.tunnel.features:
            raise JobError("unsupported: the PC's agent is too old for background jobs; update it")
        limit = self.relay.settings.job_max_per_session
        if len(self.running_in(s.id)) >= limit:
            raise JobError(f"busy: {limit} background jobs are already running in this session; wait for one or kill it (support_job_kill)")
        job = Job(self.new_id(), s, owner, command, shell, run_as, timeout_s)
        job.sent, job.wsl_mark = sent, wsl_mark
        self.by_id[job.job_id] = job
        return job

    def discard(self, job: Job) -> None:
        """A job that never started (journal or job_start failed)."""
        if job.running and job.starting:
            self._forget(job)
            job.state = "lost"
            job.end_reason = "not_started"
            job.ended_at = time.time()
            job.done.set()
            job.changed()

    def _lose_unconfirmed(self, s: Session, job: Job) -> None:
        """job_start was sent but never answered: keep the id, settle the job as lost and send a best-effort job_kill."""
        if not (job.running and job.starting):
            return
        job.state = "lost"
        job.end_reason = "start_unconfirmed"
        job.ended_at = time.time()
        self._drop_pending(job)
        self._evict(job.pc_id)
        job.done.set()
        job.changed()
        try:
            self._spawn(self._kill_quietly(s, job))
        except RuntimeError:  # no running loop (cannot happen on the tool path)
            pass

    async def _kill_quietly(self, s: Session, job: Job) -> None:
        try:
            await asyncio.wait_for(ops.job_kill(s, job.job_id, "start_unconfirmed"), KILL_SEND_S)
        except (ops.OpError, SessionError, TunnelClosed, asyncio.TimeoutError):
            pass

    async def launch(self, s: Session, job: Job, act: dict[str, Any] | None = None) -> Job:
        """Send job_start. The caller journaled `AI_EXEC phase=start` already. ``act`` = the `ai_action` keyword of the request, if any."""
        what = job.sent or ops.Sent(job.command, job.shell, job.run_as, job.timeout_s)
        sent = time.time()
        try:
            res = await ops.job_start(s, job.job_id, job.owner_pid, *what, **(act or {}))
        except BaseException as exc:
            # The request may have reached the PC (no answer in time, tunnel lost, the tool call cancelled): the process may be running there.
            # The job then stays in the registry as `lost` and the PC is told to kill it; only a refusal (or a failure before the send) drops it.
            if isinstance(exc, (asyncio.CancelledError, asyncio.TimeoutError)) or getattr(exc, "maybe_sent", False):
                self._lose_unconfirmed(s, job)
            else:
                self.discard(job)
            raise
        answered = time.time()
        job.starting = False
        job.deadline = time.monotonic() + job.timeout_s + JOB_DEADLINE_SLACK_S
        job.pid = res.get("pid") if type(res.get("pid")) is int else None
        at = res.get("started_at")  # the PC's clock: taken only when it falls between the request and its answer by the relay's
        job.started_at = float(at) if (isinstance(at, (int, float)) and not isinstance(at, bool)
                                       and sent - STARTED_SLACK_S <= at <= answered + STARTED_SLACK_S) else answered
        if job.running and (s.state == "ended" or s.tunnel.closed):
            self.kill_session(s, s.end_reason or "tunnel_lost")  # the session ended while the PC was starting it
        elif job.running and job.kill_requested:  # the owner left while the PC was starting it
            await self._send_kill(s, job, job.kill_requested)
        return job

    # -- events from the PC
    async def on_event(self, t: "Tunnel", m: dict[str, Any]) -> None:
        job = self.get(m.get("job_id"))
        if job is None or job.pc_id != t.pc_id or m.get("session_id") != job.session_id or not job.running:
            return  # unknown, another PC's, a late one, or already settled
        s = self.relay.sessions.get(job.session_id)
        if s is None or s.state == "ended" or s.tunnel is not t:
            return
        event = m.get("event")
        if event in ("exited", "timed_out", "killed") and not job.finalizing:
            job.finalizing = True
            self._drop_pending(job)
            self._spawn(self._finalize(s, job, str(event), m))
        elif event in ("stalled", "resumed") and not job.finalizing:
            seq = m.get("stall_seq")
            if not isinstance(seq, int) or isinstance(seq, bool) or not 1 <= seq <= MAX_STALL_SEQ:
                return
            if event == "stalled":
                if seq <= job.stall_seen or not job.stall_detection:
                    return
                job.stall_seen = job.stall_pending = seq  # it replaces an older one that still waits
                job.stall_arrived = time.time()
                self._next_report(s, job)
            else:  # not pushed to MCP: it is kept in the job's history and wakes a long-poll
                job.resumed_seen = max(job.resumed_seen, seq)
                job.resumed_at = time.time()
                self._note_resumed(job)

    async def _finalize(self, s: Session, job: Job, event: str, m: dict[str, Any]) -> None:
        task = job.stall_task
        if task is not None and not task.done():  # a stall report in flight is fetched before the job is released
            await asyncio.wait({task}, timeout=STALL_FETCH_GRACE_S)
            if not task.done():  # it must not compete with the output fetch; a cancelled report is not installed
                task.cancel()
                await asyncio.wait({task}, timeout=1)
        try:
            await self._fetch_output(s, job, m)
        except (ops.OpError, SessionError, TunnelClosed, asyncio.TimeoutError) as exc:
            job.fetch_error = (str(exc) or "timeout")[:200]  # never empty: that would read as a whole output
            agent = getattr(exc, "agent_message", "")  # where it differs it holds a wrapper, already bounded: not cut again
            job.output_error = agent if agent and agent != str(exc) else job.fetch_error
            if ops.pc_lost(exc):
                job.output_error = "pc_offline: the PC went offline"  # the journal keeps fetch_error
        except Exception as exc:  # noqa: BLE001
            self.relay.log.warning("job %s: final output fetch failed: %r", job.job_id, exc)
            job.fetch_error = job.output_error = "internal error"
        if not job.running:
            return  # the session ended (or the PC never answered a kill) meanwhile: settled by kill_session
        code = m.get("exit_code")
        job.state = event
        job.exit_code = code if isinstance(code, int) and not isinstance(code, bool) else None
        if event == "timed_out":
            job.end_reason = "timeout"
        elif event == "killed":  # the relay's own reason when it asked for the kill; of the PC's only session_ended is taken
            job.end_reason = job.kill_requested or ("session_ended" if m.get("reason") == "session_ended" else "killed")
        dur = m.get("duration_ms")
        job.duration_ms = dur if isinstance(dur, int) and not isinstance(dur, bool) else max(0, int((time.time() - (job.started_at or job.created)) * 1000))
        job.truncated = bool(m.get("truncated")) or job.truncated
        job.ended_at = time.time()
        job.output_available = job.fetch_error is None
        owner = s.participants.get(job.owner_pid)
        wsl_error = job.wsl_error
        try:
            out, err = job.stdout.text(), job.stderr.text()
            s.log("AI_EXEC", f"phase=end job_id={job.job_id} state={job.state} exit_code={job.exit_code} duration_ms={job.duration_ms} "
                             f"truncated={job.truncated} stdout_total={job.stdout.total} stderr_total={job.stderr.total} "
                             f"stdout_sha256={hashlib.sha256(out.encode()).hexdigest()} stderr_sha256={hashlib.sha256(err.encode()).hexdigest()} "
                             + (f"output_incomplete={job.fetch_error!r} " if job.fetch_error else "")
                             + (f"wsl_error={wsl_error} " if wsl_error else "") + f"stdout_head={out[:2048]!r}", who=owner)
        except JournalError:
            pass  # s.log already ends the session (fail closed)
        if owner is not None and owner.live:
            s.touch(owner)  # a finished job is the owner's activity (the idle clock)
        if not job.fetch_error:  # the final fetch failed (the daemon serves output only while the indicator is confirmed, e.g. not while the
            self._release_soon(s, job)  # helper respawns): the PC keeps the job (its table evicts finished ones, and goes with the session)
        self._settled(s, job)

    async def _fetch_output(self, s: Session, job: Job, m: dict[str, Any]) -> None:
        """stderr first, then stdout, both within OUTPUT_FETCH_S. What arrived stays in the job when this raises."""
        for stream, cap in (("stdout", job.stdout), ("stderr", job.stderr)):
            cap.total = _int(m.get(f"{stream}_total"), 0, 0, 2 ** 53)  # known even when nothing arrives
            cap.total_known = _count(m.get(f"{stream}_total"), None) is not None
        try:
            async with asyncio.timeout(OUTPUT_FETCH_S):
                whole = [await self._fetch_stream(s, job, "stderr", job.stderr), await self._fetch_stream(s, job, "stdout", job.stdout)]
        except TimeoutError:  # this deadline: a single unanswered request is an OpError
            raise JobError(f"timeout: final output not complete after {OUTPUT_FETCH_S:g} s") from None
        if not all(whole):
            raise JobError(f"page limit: final output not complete after {MAX_OUTPUT_PAGES} pages")

    async def _fetch_stream(self, s: Session, job: Job, stream: str, cap: Captured) -> bool:
        """Page one stream into ``cap``, at most MAX_CAPTURE_BYTES of raw bytes. False: the pages ran out."""
        offset = raw = 0
        for _ in range(MAX_OUTPUT_PAGES):
            want = min(PAGE_BYTES, MAX_CAPTURE_BYTES - raw)
            page = _page(await ops.job_output(s, job.job_id, stream, offset, want), want)
            if page["data"] and page["offset"] < offset:
                raise JobError("bad job_output from the PC")  # it would repeat what is held
            cap.total, cap.total_known = page["total"], True
            if page["gap"]:
                job.truncated = True
            if not page["data"]:
                if offset < page["next_offset"] < page["total"]:  # the agent skipped the rest of a cut rune: what follows is still there
                    offset = page["next_offset"]
                    continue
                job.truncated = job.truncated or page["offset"] < page["total"]
                return True
            span = page["next_offset"] - page["offset"]
            cap.add(page["offset"], page["data"], span)
            raw += span
            offset = page["next_offset"]
            if page["eof"] or offset >= cap.total:  # before the limit: a stream of exactly that size is whole
                return True
            if raw >= MAX_CAPTURE_BYTES:
                job.truncated = True
                return True
        return False

    def _release_soon(self, s: Session, job: Job) -> None:
        async def go() -> None:
            try:
                await asyncio.wait_for(ops.job_release(s, job.job_id), 6)
            except (ops.OpError, SessionError, TunnelClosed, asyncio.TimeoutError):
                pass
        self._spawn(go())

    def _settled(self, s: Session, job: Job) -> None:
        self._drop_pending(job)
        self._evict(job.pc_id)
        job.done.set()
        job.changed()
        try:
            self.relay.mcp_push.publish(job.uri, self._end_meta(job))
        except Exception as exc:  # noqa: BLE001 — a push must never break the session path
            self.relay.log.warning("job %s: publish failed: %r", job.job_id, exc)

    # -- the `_meta` of a job's updates, one place for the publish and for a late subscriber (`current`)
    @staticmethod
    def _end_meta(job: Job) -> dict[str, Any]:
        return {mcp_push.EVENT_META: PUSH_EVENT.get(job.state, "killed"), "it-support/session_id": job.session_id, "it-support/job_id": job.job_id}

    @staticmethod
    def _stall_meta(job: Job, seq: int) -> dict[str, Any]:
        return {mcp_push.EVENT_META: "stalled", "it-support/session_id": job.session_id, "it-support/job_id": job.job_id,
                "it-support/stall_seq": seq}

    # -- stall (a job idle for a minute with a window on screen)
    def _next_report(self, s: Session, job: Job) -> None:
        """Start the waiting stall report of the job once none is being handled and the pause since the last one is over."""
        if job.stall_pending is None or not job.running or job.finalizing or (job.stall_task is not None and not job.stall_task.done()):
            return
        wait = job.stall_next - time.monotonic()
        if wait > 0:
            if job.stall_timer is None:
                job.stall_timer = asyncio.get_running_loop().call_later(wait, self._report_due, s, job)
            return
        seq, job.stall_pending = job.stall_pending, None
        job.stall_next = time.monotonic() + STALL_REPORT_EVERY_S  # counted from the start of the handling
        job.stall_task = self._spawn(self._stall(s, job, seq, job.stall_arrived))
        job.stall_task.add_done_callback(lambda _t: self._next_report(s, job))

    def _report_due(self, s: Session, job: Job) -> None:
        job.stall_timer = None
        self._next_report(s, job)

    def _drop_pending(self, job: Job) -> None:
        job.stall_pending = None
        if job.stall_timer is not None:
            job.stall_timer.cancel()
            job.stall_timer = None

    def _note_resumed(self, job: Job) -> None:
        """One `resumed` history entry per report, always after its `stalled`."""
        st = job.stall
        if st is not None and not st["resumed"] and st["seq"] <= job.resumed_seen:
            st["resumed"] = True
            job.stall_history.append({"event": "resumed", "stall_seq": st["seq"], "at": job.resumed_at})
            del job.stall_history[:-50]
            job.changed()

    async def _stall(self, s: Session, job: Job, seq: int, arrived: float) -> None:
        """Fetch the stall report and its pictures from the PC, journal, keep them in the job, then push. One report of a job is handled
        at a time (``_next_report``). A record that is not installed in the job has its picture files removed."""
        if s.state != "active" or not job.running:
            return  # the session or the job ended meanwhile: nothing is fetched or journaled after the end
        owner = s.participants.get(job.owner_pid)
        record: dict[str, Any] = {"seq": seq, "at": arrived, "report": None, "shots": [], "error": None, "removed": "", "resumed": False}
        try:
            try:
                try:
                    raw = await asyncio.wait_for(ops.job_report(s, job.job_id, seq), STALL_REPORT_TIMEOUT_S)
                    report = _clean_report(raw, seq)
                    if report is None:
                        raise JobError("bad job_report from the PC (wrong stall_seq)")
                    record["report"] = report
                except (ops.OpError, SessionError, TunnelClosed, asyncio.TimeoutError) as exc:
                    record["error"] = (str(exc) or "timeout")[:200]
                if s.state == "ended":
                    return
                titles = hashlib.sha256("\n".join(w["title"] for w in (record["report"] or {}).get("windows", [])).encode()).hexdigest()
                s.log("JOB_STALL", f"job_id={job.job_id} stall_seq={seq} windows={len((record['report'] or {}).get('windows', []))} titles_sha256={titles}"
                      + (f" report_error={record['error']!r}" if record["error"] else ""), who=owner)
                if record["report"] is not None:
                    await self._fetch_shots(s, job, record, owner)
            except JournalError:
                return  # s.log ended the session (fail closed): nothing more is fetched
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.relay.log.warning("job %s: stall handling failed: %r", job.job_id, exc)
                record["error"] = record["error"] or "internal error"
            if self.by_id.get(job.job_id) is not job:
                return  # forgotten meanwhile
            old, job.stall = job.stall, record
            self._drop_files(old)  # the new files are written, the older ones go
            job.stall_history.append({"event": "stalled", "stall_seq": seq, "at": record["at"]})
            del job.stall_history[:-50]
            self._note_resumed(job)
            job.changed()
            if not job.running:
                self._evict(job.pc_id)  # the session ended during the fetch
                return
            try:
                self.relay.mcp_push.publish(job.uri, self._stall_meta(job, seq))
            except Exception as exc:  # noqa: BLE001 — a push must never break the session path
                self.relay.log.warning("job %s: publish failed: %r", job.job_id, exc)
        finally:
            if job.stall is not record:
                self._drop_files(record)

    async def _fetch_shots(self, s: Session, job: Job, record: dict[str, Any], owner: Participant | None) -> None:
        seq, report = record["seq"], record["report"]

        def refuse(reason: str) -> None:
            report["shot_error"] = _add_reason(report["shot_error"], reason)

        for meta in report["shots"][:MAX_STALL_SHOTS]:
            idx = meta["index"]
            if not meta["size"]:
                refuse("unavailable: the report gives no picture size")
                continue
            async with s.picture_lock:  # one picture of a session travels at a time
                if s.state != "active":
                    refuse("unavailable: the session has ended")
                    break
                s.log("SCREENSHOT", f"source=stall job_id={job.job_id} stall_seq={seq} index={idx} station={meta['station']!r} desktop={meta['desktop']!r}", who=owner)
                try:
                    png, _, _ = await ops.job_shot(s, job.job_id, seq, idx, meta["size"])
                except (ops.OpError, SessionError, TunnelClosed, asyncio.TimeoutError, ValueError, TypeError) as exc:
                    refuse("unavailable: " + (str(exc) or "timeout")[:200])
                    continue
            if meta["sha256"] and hashlib.sha256(png).hexdigest() != meta["sha256"]:
                refuse("unavailable: the picture does not match the report")
                continue
            size = _png_size(png)
            if size is None:
                refuse("unavailable: not a PNG")
                continue
            w, h = size
            if w * h > s.max_pixels:
                refuse(f"unavailable: a {w}x{h} picture is over the limit of {s.max_pixels // MPIXEL} megapixels")
                continue
            path, not_saved = await self._save(job, f"stall-{job.job_id}-{seq}-{idx}.png", png)
            record["shots"].append({**meta, "w": w, "h": h, "size": len(png), "png": png, "path": path, "not_saved": not_saved})

    async def _save(self, job: Job, name: str, png: bytes) -> tuple[str | None, str]:
        """``_write_shot`` off the loop."""
        task = self._spawn(asyncio.to_thread(self._write_shot, job, name, png))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:  # the thread goes on: what it writes is removed once it is done
            task.add_done_callback(lambda t: None if t.cancelled() else self._drop_paths([t.result()[0]]))
            raise

    def _write_shot(self, job: Job, name: str, png: bytes) -> tuple[str | None, str]:
        """Write a picture to the slot support_screenshot writes to (ocr_executor_describe_image reads it). Runs in a thread, never
        raises: (logical path, "") or (None, why it was not saved)."""
        st = self.relay.settings
        try:
            Path(st.storage_dir).mkdir(parents=True, exist_ok=True)
            free = shutil.disk_usage(st.storage_dir).free  # the disk of storage_dir: recordings may be elsewhere
        except OSError:
            return None, "not saved: the free disk space could not be measured"
        if free < reserve_mb(st.min_free_mb) << 20:
            return None, "not saved: low disk"
        try:
            return storage.write_tmp(st.storage_dir, job.owner_user_id, job.session_id, name, png, job.owner_agent_id), ""
        except (ValueError, OSError):  # StorageError is a ValueError
            return None, "not saved: the file could not be written"

    # -- ends the PC did not report
    def kill_session(self, s: Session, reason: str) -> None:
        """The session ended (any reason): every running job of it is over. Synchronous: it runs inside SessionManager.end before the
        slow steps. The PC kills them with the session (and was told session_stop); with the tunnel gone nothing is confirmed (`lost`)."""
        for job in self.running_in(s.id):
            job.state = "lost" if reason in LOST_END_REASONS else "killed"
            job.end_reason, job.session_end_reason = "session_ended", reason
            job.ended_at = time.time()
            job.duration_ms = max(0, int((job.ended_at - (job.started_at or job.created)) * 1000))
            owner = s.participants.get(job.owner_pid)
            try:
                s.log("JOB_END", f"job_id={job.job_id} reason=session_ended session_end={quote_value(reason)} state={job.state}", who=owner)
            except JournalError:
                pass
            except Exception as exc:  # noqa: BLE001 — one job's error never leaves it or the others unsettled
                self.relay.log.warning("job %s: JOB_END failed: %r", job.job_id, exc)
            self._settled(s, job)

    def check_deadlines(self) -> None:
        """Called from the sessions watchdog: a job whose end the PC has not reported in time is ended by the relay, once. It only
        starts that; nothing here waits for the PC."""
        now = time.monotonic()
        for job in list(self.by_id.values()):
            if not job.running or job.finalizing or job.deadline is None or now < job.deadline:
                continue
            s = self.relay.sessions.get(job.session_id)
            if s is None or s.state != "active":
                continue  # the end of the session settles it
            job.finalizing = True  # a later job_event is ignored: one end, one push
            self._drop_pending(job)
            self._spawn(self._overdue(s, job))

    async def _overdue(self, s: Session, job: Job) -> None:
        if not job.running:
            return  # the session ended meanwhile: nothing is journaled after the end
        try:
            s.log("JOB_KILL", f"job_id={job.job_id} by=relay reason={DEADLINE_REASON}", who=s.participants.get(job.owner_pid))
        except JournalError:
            return  # s.log ended the session, which settles the job
        try:
            await asyncio.wait_for(ops.job_kill(s, job.job_id, DEADLINE_REASON), KILL_SEND_S)
        except (ops.OpError, SessionError, TunnelClosed, asyncio.TimeoutError):
            pass
        await self._finalize(s, job, "timed_out", {})

    async def kill_for(self, s: Session, p: Participant, reason: str = "owner_left") -> None:
        """The owning place leaves while others stay: its jobs are killed (an AI-owned process must not run after the AI left)."""
        for job in [j for j in self.running_in(s.id) if j.owner_pid == p.pid]:
            await self.request_kill(s, job, by="relay", reason=reason, who=p, wait_s=0)

    async def request_kill(self, s: Session, job: Job, *, by: str, reason: str, who: Participant | None, wait_s: float = 10.0,
                           act: dict[str, Any] | None = None) -> None:
        """Journal JOB_KILL, ask the PC to kill, and wait up to ``wait_s`` for the end (the PC reports it as a job_event and the output is
        fetched). A PC that never reports it gets the job marked killed after KILL_GRACE_S."""
        if not job.running:
            return
        job.kill_requested = job.kill_requested or reason
        try:
            s.log("JOB_KILL", f"job_id={job.job_id} by={by} reason={reason}", who=who)
        except JournalError:
            return
        if not job.starting:  # a kill that waits for the start is sent by `launch`, without ``act``
            await self._send_kill(s, job, reason, act)
        if wait_s > 0 and job.running:
            try:
                await asyncio.wait_for(asyncio.shield(job.done.wait()), wait_s)
            except asyncio.TimeoutError:
                pass

    async def _send_kill(self, s: Session, job: Job, reason: str, act: dict[str, Any] | None = None) -> None:
        try:
            await asyncio.wait_for(ops.job_kill(s, job.job_id, reason, **(act or {})), KILL_SEND_S)
        except (ops.OpError, SessionError, TunnelClosed, asyncio.TimeoutError):
            pass
        self._spawn(self._kill_watch(s, job))

    async def _kill_watch(self, s: Session, job: Job) -> None:
        try:
            await asyncio.wait_for(job.done.wait(), KILL_GRACE_S)
        except asyncio.TimeoutError:
            if job.running and not job.finalizing:
                job.state, job.end_reason = "killed", job.kill_requested or "killed"
                job.ended_at = time.time()
                job.duration_ms = max(0, int((job.ended_at - (job.started_at or job.created)) * 1000))
                self._settled(s, job)

    # -- documents
    async def status(self, s: Session | None, job: Job, *, live: bool = True, op: Operator | None = None, wrap: Any = None,
                     command_chars: int = COMMAND_SHORT) -> dict[str, Any]:
        """The status document of a job. A running job asks the PC for its live totals (best effort). ``wrap`` wraps text that came from the
        PC (window titles, probe errors) as untrusted; without it that text is left out. ``op`` decides whether picture paths are given
        (the owner's: they live in the owner's storage slot). ``command`` is cut to ``command_chars``, ``command_length`` is its full length."""
        stdout_total, stderr_total, duration_ms, truncated = job.stdout.total, job.stderr.total, job.duration_ms, job.truncated
        idle_s: int | None = None
        probe_error = ""
        if job.running:
            stdout_total, stderr_total = stdout_total or job.live_totals[0], stderr_total or job.live_totals[1]
        if job.running and live and s is not None and s.state == "active" and not job.starting:
            try:
                res = await asyncio.wait_for(ops.job_status(s, job.job_id), 10)
                stdout_total, stderr_total = _count(res.get("stdout_total"), stdout_total), _count(res.get("stderr_total"), stderr_total)
                job.live_ok = True
                job.live_totals = (stdout_total, stderr_total)
                duration_ms, truncated = _count(res.get("duration_ms"), None), bool(res.get("truncated"))
                if isinstance(res.get("idle_s"), int) and not isinstance(res.get("idle_s"), bool):
                    idle_s = res["idle_s"]
                probe_error = _plain(res.get("probe_error"), 300)
            except (ops.OpError, SessionError, TunnelClosed, asyncio.TimeoutError, ValueError, TypeError):
                job.live_ok = False
        if job.running and duration_ms is None and job.started_at:
            duration_ms = max(0, int((time.time() - job.started_at) * 1000))
        doc: dict[str, Any] = {
            "job_id": job.job_id, "session_id": job.session_id, "pc": job.pc_name, "state": job.state, "exit_code": job.exit_code, "pid": job.pid,
            "started_at": _iso(job.started_at), "ended_at": _iso(job.ended_at), "duration_ms": duration_ms, "timeout_s": job.timeout_s,
            "end_reason": job.end_reason, "owner": job.owner_name, "shell": job.shell, "run_as": job.run_as,
            "command": _plain(job.command, command_chars), "command_length": len(job.command), "stdout_total": stdout_total, "stderr_total": stderr_total, "truncated": truncated,
            "output_available": job.output_available, "resource_uri": job.uri,
        }
        if job.session_end_reason:
            doc["session_end_reason"] = job.session_end_reason
        if job.output_error:
            doc["output_error"] = job.output_error
        if job.wsl_error:
            doc["wsl_error"] = job.wsl_error
        doc["stall_detection"] = job.stall_detection
        if job.stall_detection:
            doc["stalled"] = job.stalled and job.running
            if idle_s is not None:
                doc["idle_s"] = idle_s
            if probe_error and wrap is not None:
                doc["probe_error"] = wrap(probe_error)
            if job.stall is not None:
                doc["stall"] = self._stall_summary(job, op, wrap)
        return doc

    @staticmethod
    def _stall_summary(job: Job, op: Operator | None, wrap: Any) -> dict[str, Any]:
        st = job.stall or {}
        rep = st.get("report") or {}
        owner = op is not None and job.owned_by(op)
        out: dict[str, Any] = {"stall_seq": st.get("seq"), "at": _iso(st.get("at")), "idle_s": rep.get("idle_s"), "windows": len(rep.get("windows", [])),
                               "processes": len(rep.get("processes", [])), "open": job.stalled and job.running,
                               "shots": [{"index": x["index"], "width": x["w"], "height": x["h"], "size": x["size"],
                                          "uri": f"{job.uri}/stall/{st['seq']}/shot/{x['index']}.png",
                                          **({"executor_path": x["path"]} if owner and x.get("path") else {}),
                                          **({"not_saved": x["not_saved"]} if x.get("not_saved") else {})} for x in st.get("shots", [])],
                               "detail": f"resources/read {job.uri} has the windows, control texts and the pictures"}
        if out["shots"]:
            out["file_note"] = storage.FILE_NOTE
        if st.get("removed"):
            out["pictures_removed"] = st["removed"]
        if wrap is not None:
            titles = [w["title"] for w in rep.get("windows", []) if w.get("visible") and w.get("title")]
            if titles:
                out["titles"] = wrap("\n".join(titles)[:2000])
            if rep.get("shot_error"):
                out["shot_error"] = wrap(rep["shot_error"])
            if rep.get("probe_error"):
                out["probe_error"] = wrap(rep["probe_error"])
            if st.get("error"):
                out["report_error"] = wrap(str(st["error"]))
        return out

    async def read_output(self, s: Session | None, job: Job, stream: str, offset: int, max_bytes: int) -> dict[str, Any]:
        """One page of a stream. While the job runs the PC serves it; once it ended, the relay's copy (the PC released the job)."""
        if job.running:
            if s is None or s.state != "active":
                raise JobError("not_active: the session is not active; the output of a running job is read from the PC")
            res = await ops.job_output(s, job.job_id, stream, offset, max_bytes)
            return {**_page(res, max_bytes), "eof": False, "state": "running"}
        cap = job.stdout if stream == "stdout" else job.stderr
        return {**cap.read(offset, max_bytes), "state": job.state, "output_available": job.output_available}

    async def tails(self, s: Session | None, job: Job, doc: dict[str, Any], wrap: Any, seconds: float) -> dict[str, Any]:
        """The last TAIL_BYTES of stdout and of stderr for the status document ``doc``, both read at the same time within ``seconds``.
        Never raises for a stream that could not be read: that one is {tail_error}."""
        async def one(stream: str) -> dict[str, Any]:
            if job.starting:
                return {"data": "", "offset": 0, "next_offset": 0}
            try:
                try:
                    return await self._tail(s, job, stream, doc[f"{stream}_total"], wrap, seconds)
                except (ops.OpError, SessionError, TunnelClosed, TimeoutError, ValueError, TypeError):
                    if job.running:
                        raise
                    return await self._tail(s, job, stream, 0, wrap, seconds)  # it ended meanwhile: the relay's copy
            except (ops.OpError, SessionError, TunnelClosed, TimeoutError, ValueError, TypeError) as exc:
                return {"tail_error": _tail_error(exc)}

        out, err = await asyncio.gather(one("stdout"), one("stderr"))
        return {"stdout": out, "stderr": err}

    async def _tail(self, s: Session | None, job: Job, stream: str, total: int, wrap: Any, seconds: float) -> dict[str, Any]:
        """``total`` is where a running job's stream ends; an ended job's is that of the relay's copy."""
        if job.running:
            if s is None or s.state != "active":
                raise JobError("not_active: the session is not active; the output of a running job is read from the PC")
            if not job.live_ok:
                raise JobError("pc_error: the PC gave no live status, so where the output ends is not known; use support_job_output")
            if total and seconds <= TAIL_MIN_S:
                raise JobError("timeout: no time left in this call; use support_job_output")
        else:
            cap = job.stdout if stream == "stdout" else job.stderr
            total = cap.total
            if not job.output_available and not cap.held() and not (cap.total_known and not total):
                raise JobError("not_available: the relay holds no output of this job")
        if not total:
            return {"data": "", "offset": 0, "next_offset": 0}
        start = at = max(0, total - TAIL_BYTES)
        parts: list[str] = []
        left, gap = TAIL_BYTES, False
        async with asyncio.timeout(max(seconds, TAIL_MIN_S)):
            for n in range(TAIL_PAGES):
                page = await self.read_output(s, job, stream, at, left)
                if not n:
                    start = page["offset"]
                parts.append(page["data"])
                gap = gap or page["gap"]
                left -= page["next_offset"] - page["offset"]
                moved, at = page["next_offset"] > at, page["next_offset"]
                if not moved or left <= 0 or total - at < 4:  # under 4 bytes: a rune cut at the end, not another page
                    break
        if not job.running and not job.output_available and not any(parts):  # the fetch stopped before the window
            raise JobError("not_available: the end of this output was not fetched; use support_job_output from offset 0")
        out = {"data": wrap("".join(parts)), "offset": start, "next_offset": at}
        if gap:
            out["gap"] = True
        return out

    # -- resource provider (mcp_push.ResourceProvider)
    def list(self, op: Operator) -> list[dict[str, Any]]:
        out = []
        for job in sorted(self.by_id.values(), key=lambda j: j.created, reverse=True):
            if self.can_read(op, job):
                out.append({"uri": job.uri, "name": job.job_id, "mimeType": "application/json",
                            "description": f"{job.state}: {_plain(job.command, COMMAND_SHORT)}"})
        return out[:200]

    def current(self, op: Operator, uri: str) -> dict[str, Any] | None:
        """The update a new subscriber of a job is owed: its end once settled (``done``), else an open stall. While the final output is
        fetched there is none: the end is about to be published, and that is the one update."""
        job = self.get(self._id_of(uri))  # "" for a stall picture URI: pictures are never pushed
        if job is None or not self.can_read(op, job):
            return None
        if job.done.is_set():
            return self._end_meta(job)
        if job.running and not job.finalizing and job.stalled:
            return self._stall_meta(job, job.stall["seq"])
        return None

    async def read(self, op: Operator, uri: str) -> list[dict[str, Any]]:
        job_id, shot = self._parse(uri)
        job = self.get(job_id)
        if job is None or not self.can_read(op, job):
            raise mcp_push.ResourceNotFound(uri)
        if shot is not None:  # one stall picture on its own
            sh = self._shot(job, *shot)
            if sh is None:
                raise mcp_push.ResourceNotFound(uri)
            return [{"uri": uri, "mimeType": "image/png", "blob": base64.b64encode(sh["png"]).decode()}]
        s = self.relay.sessions.get(job.session_id)
        mid = new_marker_id()

        def wrap(text: str) -> str:
            return wrap_untrusted(CAPABILITY, text, marker_id=mid) if text else ""

        doc = await self.status(s, job, op=op, wrap=wrap)

        live: dict[str, str] = {}
        if job.running and s is not None and s.state == "active" and not job.starting:
            for stream in ("stdout", "stderr"):  # best effort: the head of what the PC holds so far
                try:
                    r = await asyncio.wait_for(ops.job_output(s, job.job_id, stream, 0, RESOURCE_HEAD_BYTES), 10)
                    live[stream] = _page(r, RESOURCE_HEAD_BYTES)["data"]
                except (ops.OpError, SessionError, TunnelClosed, asyncio.TimeoutError):
                    pass
        for stream, cap in (("stdout", job.stdout), ("stderr", job.stderr)):
            head = live.get(stream, cap.head(RESOURCE_HEAD_BYTES))
            doc[stream] = wrap(head)
            total = doc[f"{stream}_total"]
            # both sides in raw bytes: the head shows at most this much of the first segment
            if not job.running and total and cap.held() and cap.held() > min(RESOURCE_HEAD_BYTES, len(cap.segments[0][1])):
                doc[f"{stream}_tail"] = wrap(cap.tail(RESOURCE_TAIL_BYTES))
        doc["output_hint"] = "support_job_output pages the full output (offset, max_bytes)"
        pictures: list[dict[str, Any]] = []
        if job.stall is not None:
            doc["stall"] = self._stall_document(job, wrap)
            for x in job.stall["shots"]:  # each picture as its own image content item
                pictures.append({"uri": f"{job.uri}/stall/{job.stall['seq']}/shot/{x['index']}.png", "mimeType": "image/png",
                                 "blob": base64.b64encode(x["png"]).decode()})
        return [{"uri": job.uri, "mimeType": "application/json", "text": json.dumps(doc, ensure_ascii=False)}, *pictures]

    def _stall_document(self, job: Job, wrap: Any) -> dict[str, Any]:
        """The latest stall as the resource shows it: every text that came from the PC (titles, window and control classes, station and desktop names, control texts, process images, errors) wrapped."""
        st = job.stall or {}
        rep = st.get("report")
        doc: dict[str, Any] = {"stall_seq": st.get("seq"), "at": _iso(st.get("at")), "open": job.stalled and job.running,
                               "history": [{"event": h["event"], "stall_seq": h["stall_seq"], "at": _iso(h["at"])} for h in job.stall_history]}
        if st.get("error"):
            doc["report_error"] = wrap(str(st["error"]))
        if st.get("removed"):
            doc["pictures_removed"] = st["removed"]
        if rep is None:
            return doc
        doc["idle_s"] = rep["idle_s"]
        doc["processes"] = [{**p, "image": wrap(p["image"])} for p in rep["processes"]]
        doc["desktops"] = [{**d, "station": wrap(d["station"]), "desktop": wrap(d["desktop"]), **({"error": wrap(d["error"])} if d.get("error") else {})}
                           for d in rep["desktops"]]
        doc["windows"] = [{**w, "station": wrap(w["station"]), "desktop": wrap(w["desktop"]), "title": wrap(w["title"]), "class": wrap(w["class"]),
                           "controls": [{**c, "class": wrap(c["class"]), "text": wrap(c["text"])} for c in w["controls"]]} for w in rep["windows"]]
        doc["shots"] = [{"index": x["index"], "station": wrap(x["station"]), "desktop": wrap(x["desktop"]), "width": x["w"], "height": x["h"], "size": x["size"],
                         "sha256": x["sha256"], "uri": f"{job.uri}/stall/{st['seq']}/shot/{x['index']}.png",
                         **({"not_saved": x["not_saved"]} if x.get("not_saved") else {})} for x in st.get("shots", [])]
        if doc["shots"]:
            doc["file_note"] = storage.FILE_NOTE
        if rep.get("shot_error"):
            doc["shot_error"] = wrap(rep["shot_error"])
        if rep.get("probe_error"):
            doc["probe_error"] = wrap(rep["probe_error"])
        return doc
