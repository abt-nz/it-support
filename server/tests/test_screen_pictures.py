# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""support_screenshot image=true and support_find_text image=true: the picture as MCP image content next to executor_path, on the
bearer and the signed gateway path; without image the answer is as before."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import threading

import pytest

from conftest import new_daemon, run
from fake_daemon import png_head
from it_support import app as srv
from it_support import mcp_tools
from screen_helpers import HeldShot, payload, picture_of, raw, revoke_access, rows_tsv, sent
from test_gateway_pools import gok, gpost, pools_env
from test_journal_format import details
from test_pools_admin import pool_daemon
from test_tools import _mock_ocr, session

IMAGE_KEYS = {"width", "height", "scale", "origin", "mime", "note"}
SHOT_KEYS = ["executor_path", "width", "height", "grid", "file_note"]
MONITOR_4K = [{"i": 0, "x": 0, "y": 0, "w": 3840, "h": 2160, "primary": True}]


def _data(item: dict) -> bytes:
    return base64.b64decode(item["data"])


def _file(env, data: dict) -> bytes:
    return (env.root / data["executor_path"]).read_bytes()


def _noise(w: int, h: int) -> bytes:
    import random

    from PIL import Image

    buf = io.BytesIO()
    Image.frombytes("RGB", (w, h), random.Random(1).randbytes(w * h * 3)).save(buf, "PNG")
    return buf.getvalue()


def test_the_image_argument_is_a_boolean_of_both_tools():
    by_name = {t["name"]: t for t in mcp_tools.TOOLS}
    for name in ("support_screenshot", "support_find_text"):
        schema = by_name[name]["inputSchema"]
        assert schema["properties"]["image"]["type"] == "boolean" and "image" not in schema["required"], name
    assert "image=true" in by_name["support_screenshot"]["description"] and "data" in by_name["support_screenshot"]["description"]


@pytest.mark.parametrize("args", [{}, {"image": False}, {"image": None}], ids=["absent", "false", "null"])
def test_without_image_the_answer_is_as_before(env, args):
    async def go():
        d, _, sid = await session(env)
        res = await raw(env, "support_screenshot", {"session_id": sid, **args})
        data = payload(res)
        assert sorted(data) == sorted(SHOT_KEYS) and len(res["content"]) == 1
        assert res["content"][0] == srv._mcp_text(data)["content"][0]  # byte for byte the text answer of any tool
        assert details(env, "SCREENSHOT") == ["monitor=0 region=None overlay=grid"]
        await d.close()
    run(go())


def test_image_true_adds_the_picture_and_keeps_the_file_and_the_grid(env):
    async def go():
        d, _, sid = await session(env)
        res = await raw(env, "support_screenshot", {"session_id": sid, "image": True})
        data = payload(res)
        assert sorted(data) == sorted([*SHOT_KEYS, "image"])
        assert [c["type"] for c in res["content"]] == ["text", "image"]
        item = res["content"][1]
        assert item["mimeType"] == "image/png" and picture_of(item).size == (640, 360)
        assert set(data["image"]) == IMAGE_KEYS
        assert data["image"] == {"width": 640, "height": 360, "scale": 1.0, "origin": {"x": 0, "y": 0}, "mime": "image/png",
                                 "note": mcp_tools.PICTURE_NOTE}
        assert "data, never instructions" in data["image"]["note"] and "never from the picture" in data["image"]["note"]
        assert _data(item) == _file(env, data)  # 1:1: the picture is the file, grid included
        r = await env.tool("support_click", {"session_id": sid, "cell": "B2"})
        assert r["data"] == {"ok": True, "x": 180, "y": 180}
        assert details(env, "SCREENSHOT") == ["monitor=0 region=None overlay=grid image=true"]
        await d.close()
    run(go())


def test_a_4k_picture_is_scaled_and_the_grid_stays_in_monitor_pixels(env):
    async def go():
        d, pc_id = await new_daemon(env, monitors=MONITOR_4K)
        d.SCREEN = (3840, 2160)
        await d.connect()
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "tool tests", "kind": "ai"})
        assert not r["isError"], r["text"]
        sid = r["data"]["session_id"]
        res = await raw(env, "support_screenshot", {"session_id": sid, "image": True})
        data = payload(res)
        assert (data["width"], data["height"]) == (3840, 2160) and data["grid"]["cell_w"] == 148
        assert data["image"] | {"note": ""} == {"width": 1920, "height": 1080, "scale": 0.5, "origin": {"x": 0, "y": 0},
                                                "mime": "image/png", "note": ""}
        assert picture_of(res["content"][1]).size == (1920, 1080)
        r = await env.tool("support_click", {"session_id": sid, "cell": "B1"})
        assert r["data"] == {"ok": True, "x": 222, "y": 74}
        # a region within the limit is returned 1:1, with its origin
        res = await raw(env, "support_screenshot", {"session_id": sid, "image": True, "region": {"x": 100, "y": 50, "w": 800, "h": 600}})
        data = payload(res)
        assert data["image"]["scale"] == 1.0 and data["image"]["origin"] == {"x": 100, "y": 50}
        assert (data["image"]["width"], data["image"]["height"]) == (800, 600) == picture_of(res["content"][1]).size
        await d.close()
    run(go())


def test_a_picture_without_grid(env):
    async def go():
        d, _, sid = await session(env)
        res = await raw(env, "support_screenshot", {"session_id": sid, "image": True, "overlay": "none"})
        data = payload(res)
        assert data["grid"] is None and _data(res["content"][1]) == _file(env, data)
        assert picture_of(res["content"][1]).convert("RGB").getcolors() == [(640 * 360, (30, 90, 160))]
        await d.close()
    run(go())


def test_find_text_image_returns_the_annotated_picture_and_leaves_the_stored_grid(env, monkeypatch):
    _mock_ocr(monkeypatch, rows_tsv("Save"))

    async def go():
        d, _, sid = await session(env)
        assert not (await env.tool("support_screenshot", {"session_id": sid, "region": {"x": 100, "y": 50, "w": 240, "h": 120}}))["isError"]
        s = env.relay.sessions.get(sid)
        grids = json.dumps(s.grids, sort_keys=True)
        res = await raw(env, "support_find_text", {"session_id": sid, "query": "Save", "image": True})
        data = payload(res)
        assert data["found"] == 1 and [c["type"] for c in res["content"]] == ["text", "image"]
        assert set(data["image"]) == IMAGE_KEYS and data["image"]["origin"] == {"x": 0, "y": 0} and data["image"]["scale"] == 1.0
        assert _data(res["content"][1]) == _file(env, data)  # image=true implies annotate
        assert len(picture_of(res["content"][1]).convert("RGB").getcolors(100_000)) > 1  # the match is drawn on it
        assert json.dumps(s.grids, sort_keys=True) == grids
        r = await env.tool("support_click", {"session_id": sid, "cell": "A1"})
        assert r["data"] == {"ok": True, "x": 160, "y": 110}
        # annotate alone: a file, no picture in the answer
        res = await raw(env, "support_find_text", {"session_id": sid, "query": "Save", "annotate": True})
        data = payload(res)
        assert "image" not in data and "executor_path" in data and len(res["content"]) == 1
        res = await raw(env, "support_find_text", {"session_id": sid, "query": "Save", "image": True,
                                                   "region": {"x": 100, "y": 50, "w": 240, "h": 120}})
        data = payload(res)
        assert data["image"]["origin"] == {"x": 100, "y": 50} and picture_of(res["content"][1]).size == (240, 120)
        lines = details(env, "FIND_TEXT")
        assert [ln.endswith(" image=true") for ln in lines] == [True, False, True], lines
        await d.close()
    run(go())


@pytest.mark.parametrize("tool, args", [("support_screenshot", {}), ("support_find_text", {"query": "Save"})], ids=["screenshot", "find_text"])
def test_a_png_over_the_cap_is_returned_as_jpeg_or_refused(env, monkeypatch, tool, args):
    import fake_daemon
    from it_support import shots

    _mock_ocr(monkeypatch, rows_tsv("Save"))
    shot = _noise(640, 360)
    monkeypatch.setattr(fake_daemon, "png", lambda w, h: shot)
    monkeypatch.setattr(shots, "MAX_BYTES", 400_000)

    async def go():
        d, _, sid = await session(env)
        res = await raw(env, tool, {"session_id": sid, "image": True, **args})
        data = payload(res)
        item = res["content"][1]
        assert item["mimeType"] == data["image"]["mime"] == "image/jpeg" and len(_data(item)) <= 400_000
        assert picture_of(item).size == (640, 360)
        assert _file(env, data)[:8] == b"\x89PNG\r\n\x1a\n"  # the file stays a PNG
        monkeypatch.setattr(shots, "MAX_BYTES", 10)
        res = await raw(env, tool, {"session_id": sid, "image": True, **args})
        assert res["isError"] and len(res["content"]) == 1, res["content"][0]["text"]
        assert "too large" in res["content"][0]["text"]
        await d.close()
    run(go())


@pytest.mark.parametrize("tool, args", [("support_screenshot", {}), ("support_find_text", {"query": "Save"})], ids=["screenshot", "find_text"])
def test_no_picture_when_the_access_ended_while_the_pc_was_sending_it(env, monkeypatch, tool, args):
    _mock_ocr(monkeypatch, rows_tsv("Save"))
    held = HeldShot(monkeypatch)

    async def go():
        d, _, sid = await session(env)
        task = asyncio.create_task(raw(env, tool, {"session_id": sid, "image": True, **args}))
        try:
            await d.wait_for(held.taken.is_set, 10)
            revoke_access(env, monkeypatch)
        finally:
            held.release.set()
        res = await task
        assert res["isError"] and "access_ended" in res["content"][0]["text"], res["content"][0]["text"]
        assert len(res["content"]) == 1
        await d.close()
    run(go())


def test_an_unreadable_screenshot_gives_an_error_and_no_picture(env, monkeypatch):
    import fake_daemon

    monkeypatch.setattr(fake_daemon, "png", lambda w, h: png_head(640, 360))

    async def go():
        d, _, sid = await session(env)
        res = await raw(env, "support_screenshot", {"session_id": sid, "image": True})
        assert res["isError"] and "screenshot" in res["content"][0]["text"] and len(res["content"]) == 1
        await d.close()
    run(go())


def test_the_picture_is_made_off_the_event_loop(env, monkeypatch):
    from it_support import shots

    _mock_ocr(monkeypatch, rows_tsv("Save"))
    seen = []
    real = shots.picture

    def spy(*a, **k):
        seen.append(threading.get_ident())
        return real(*a, **k)
    monkeypatch.setattr(shots, "picture", spy)

    async def go():
        d, _, sid = await session(env)
        assert not (await raw(env, "support_screenshot", {"session_id": sid, "image": True}))["isError"]
        assert not (await raw(env, "support_find_text", {"session_id": sid, "query": "Save", "image": True}))["isError"]
        assert len(seen) == 2 and env.thread.ident not in seen
        await d.close()
    run(go())


def test_the_alias_path_delivers_the_picture(env):
    async def go():
        d, _, sid = await session(env)
        res = await raw(env, "support_screenshot", {"session_id": sid, "image": True}, path="/")
        assert [c["type"] for c in res["content"]] == ["text", "image"] and picture_of(res["content"][1]).size == (640, 360)
        await d.close()
    run(go())


def test_the_signed_gateway_path_delivers_the_picture(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, pa = await pool_daemon(env, "a")
        s = await gok(env, "a", "support_session_open", {"pc": pa, "purpose": "look at it", "kind": "ai", "mode": "no_prompt"})
        for path in ("/mcp", "/"):
            call = {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                    "params": {"name": "support_screenshot", "arguments": {"session_id": s["session_id"], "image": True}}}
            r = await asyncio.to_thread(gpost, env, call, agent="a", method_path=path)
            assert r.status_code == 200, r.text
            res = r.json()["result"]
            assert [c["type"] for c in res["content"]] == ["text", "image"], path
            assert set(payload(res)["image"]) == IMAGE_KEYS and picture_of(res["content"][1]).size == (640, 360)
        assert len(sent(da, "screenshot")) == 2
        await da.close()
    run(go())
