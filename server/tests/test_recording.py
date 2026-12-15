# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Forced recording with the REAL ffmpeg Recorder (skipped where ffmpeg is absent; the Docker image has it).
The canvas is composed from SCREEN_TILE JPEGs and written as Matroska/MJPEG; ffprobe must accept the file."""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from it_support import frames
from conftest import new_daemon, run
from fake_daemon import jpeg
from it_support.recorder import Recorder, RecorderError

pytestmark = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg/ffprobe not installed")


def probe(path: Path) -> dict:
    out = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
                          "stream=codec_name,width,height,nb_read_frames", "-of", "json", str(path)], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)["streams"][0]


def tile(x, y, w, h, color, sw=640, sh=360, monitor=0, seq=1, flags=3):
    return frames.Tile(flags, monitor, seq, x, y, w, h, sw, sh, jpeg(w, h, color))


def test_recorder_writes_a_valid_mkv_and_serves_snapshots(tmp_path):
    rec = Recorder(tmp_path / "d" / "s.mkv", interval=0.1, keepalive=0.3)
    rec.start(0)
    assert rec.snapshot() is None
    rec.feed(tile(0, 0, 320, 180, (255, 0, 0)))
    rec.feed(tile(320, 180, 320, 180, (0, 255, 0)))
    rec.feed(tile(0, 0, 64, 64, (0, 0, 255), monitor=1))  # another monitor: ignored
    time.sleep(0.6)
    jpg, w, h = rec.snapshot()
    assert (w, h) == (640, 360) and jpg[:2] == b"\xff\xd8"
    rec.feed(tile(0, 180, 320, 180, (255, 255, 0)))
    time.sleep(0.5)
    rec.stop()
    assert rec.failed is None and rec.frames_written >= 2
    s = probe(tmp_path / "d" / "s.mkv")
    assert s["codec_name"] == "mjpeg" and (s["width"], s["height"]) == (640, 360) and int(s["nb_read_frames"]) >= 2
    rec.stop()  # idempotent


def test_resolution_change_keeps_the_frame_size(tmp_path):
    rec = Recorder(tmp_path / "s.mkv", interval=0.1, keepalive=0.2)
    rec.start(0)
    rec.feed(tile(0, 0, 640, 360, (9, 9, 9)))
    time.sleep(0.4)
    rec.feed(tile(0, 0, 800, 600, (90, 9, 9), sw=800, sh=600))
    time.sleep(0.5)
    rec.stop()
    assert rec.failed is None
    s = probe(tmp_path / "s.mkv")
    assert (s["width"], s["height"]) == (640, 360)


def test_monitor_switch_starts_a_new_canvas(tmp_path):
    rec = Recorder(tmp_path / "s.mkv", interval=0.1)
    rec.start(0)
    rec.feed(tile(0, 0, 640, 360, (9, 9, 9)))
    time.sleep(0.3)
    rec.set_monitor(1)
    time.sleep(0.2)
    assert rec.snapshot() is None
    rec.feed(tile(0, 0, 800, 600, (90, 9, 9), sw=800, sh=600, monitor=1))
    time.sleep(0.3)
    assert rec.snapshot()[1:] == (800, 600)
    rec.stop()


def test_recorder_fails_closed_on_low_disk(tmp_path):
    rec = Recorder(tmp_path / "s.mkv", interval=0.1, min_free_mb=10 ** 9)
    rec.start(0)
    rec.feed(tile(0, 0, 640, 360, (1, 2, 3)))
    time.sleep(0.5)
    assert rec.failed == "disk_full"
    with pytest.raises(RecorderError):
        rec.feed(tile(0, 0, 8, 8, (1, 1, 1)))
    rec.stop()


def test_recorder_notices_a_dead_ffmpeg(tmp_path):
    rec = Recorder(tmp_path / "s.mkv", interval=0.1)
    rec.start(0)
    rec.feed(tile(0, 0, 640, 360, (1, 2, 3)))
    time.sleep(0.4)
    rec._proc.kill()
    time.sleep(0.5)
    assert rec.failed in ("ffmpeg_exited", "recorder_write_failed")
    rec.stop()


def test_recorder_overflow_fails_closed(tmp_path, monkeypatch):
    from it_support import recorder as R
    monkeypatch.setattr(R, "QUEUE_MAX", 5)
    rec = R.Recorder(tmp_path / "s.mkv", interval=5.0)
    rec._q = R.queue.Queue(maxsize=5)
    rec.start(0)
    rec._stop.set()  # park the worker so the queue fills
    rec._thread.join(3)
    with pytest.raises(RecorderError):
        for _ in range(10):
            rec.feed(tile(0, 0, 8, 8, (1, 1, 1)))
    assert rec.failed == "recorder_overflow"
    rec.stop()


def test_killed_ffmpeg_leaves_a_readable_truncated_file(tmp_path):
    """Relay crash mid-session: the mkv tail is truncated, the file is still playable up to there."""
    # the MJPEG demuxer emits a frame when it sees the NEXT one, so a still screen needs the keepalive frames
    rec = Recorder(tmp_path / "s.mkv", interval=0.1, keepalive=0.2)
    rec.start(0)
    rec.feed(tile(0, 0, 640, 360, (1, 2, 3)))
    time.sleep(1.0)
    rec._proc.kill()
    rec.stop()
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", "-of", "json", str(tmp_path / "s.mkv")], capture_output=True, text=True)
    assert out.returncode == 0 and "mjpeg" in out.stdout


# ---------------------------------------------------------------- end to end through the relay

def test_session_recording_end_to_end_with_ffprobe(env_factory):
    env = env_factory(fake_recorder=False, settings={"recorder_interval_s": 0.1, "recorder_keepalive_s": 0.3})

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "record me"})
        assert not r["isError"], r["text"]
        sid = r["data"]["session_id"]
        await d.wait_for(lambda: d.frames_sent >= 4, 8)
        await asyncio.sleep(0.6)
        cl = await env.tool("support_session_close", {"session_id": sid})
        path = env.root / cl["data"]["recording_path"]
        assert path.is_file() and path.stat().st_size > 1000
        s = probe(path)
        assert s["codec_name"] == "mjpeg" and (s["width"], s["height"]) == (640, 360) and int(s["nb_read_frames"]) >= 1
        rec = await env.tool("support_recordings", {"pc": pc_id})
        assert rec["data"]["recordings"][0]["session_id"] == sid
        await d.close()
    run(go())


def test_ffmpeg_dying_mid_session_ends_it(env_factory):
    env = env_factory(fake_recorder=False, settings={"recorder_interval_s": 0.1})

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "ffmpeg dies"})
        sid = r["data"]["session_id"]
        await d.wait_for(lambda: d.frames_sent >= 2, 8)
        env.relay.sessions.get(sid).recorder._proc.kill()
        for _ in range(100):
            if env.relay.sessions.get(sid).state == "ended":
                break
            await asyncio.sleep(0.05)
        assert env.relay.sessions.get(sid).end_reason == "recorder_failed"
        await d.close()
    run(go())
