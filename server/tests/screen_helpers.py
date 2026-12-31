# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Helpers of the screen tool tests (pictures, reading all text, the look after an action): the whole MCP result, the OCR slots,
held workers and the frames the PC got."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import threading

import httpx

from conftest import OP_ALICE
from test_tools import _tsv, _w

SECRET = "SECRET-ON-SCREEN"  # stands for text read from the screen: a test looks for it where it must not be


async def raw(env, name: str, args: dict, user: str = OP_ALICE, path: str = "/mcp") -> dict:
    """The whole `result` of a tools/call (env.tool gives only the first content item)."""
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(f"{env.base}{path}", headers=env.headers(user), json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
    assert r.status_code == 200, r.text
    return r.json()["result"]


def payload(res: dict) -> dict:
    """The JSON of the first content item of a successful call."""
    assert not res["isError"], res["content"][0]["text"]
    return json.loads(res["content"][0]["text"])


def picture_of(item: dict):
    """The Pillow image of an image content item."""
    from PIL import Image

    assert item["type"] == "image" and set(item) == {"type", "data", "mimeType"}, sorted(item)
    img = Image.open(io.BytesIO(base64.b64decode(item["data"], validate=True)))
    img.load()
    assert img.format == {"image/png": "PNG", "image/jpeg": "JPEG"}[item["mimeType"]]
    return img


def sent(d, kind: str) -> list[dict]:
    """The frames of one type that the PC got."""
    return [m for m in d.received if m["t"] == kind]


def rows_tsv(*texts: str) -> str:
    """One OCR line per text, one below the other, in the prepared (x2) picture of the fake 640x360 screen."""
    return _tsv(*[_w(t, 200, 100 + 60 * i, block=i + 1) for i, t in enumerate(texts)])


def tmp_files(env) -> list[str]:
    return sorted(str(p) for p in (env.root / "storage" / "tmp").rglob("*") if p.is_file())


# ------------------------------------------------------------------ OCR slots (they belong to the relay's loop)

async def take_slots(env) -> int:
    """Take every free OCR slot; returns how many."""
    async def go():
        slots, n = env.relay.ocr_slots, 0
        while not slots.locked():
            await slots.acquire()
            n += 1
        return n
    return await env.on_relay_loop(go)


async def give_slots(env, n: int) -> None:
    async def go():
        for _ in range(n):
            env.relay.ocr_slots.release()
    await env.on_relay_loop(go)


async def free_slots(env) -> int:
    n = await take_slots(env)
    await give_slots(env, n)
    return n


async def wait_free(env, n: int) -> None:
    # long on purpose: a stalled runner must not fail a test
    for _ in range(1500):
        if await free_slots(env) == n:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"OCR slots free: {await free_slots(env)}, wanted {n}")


# ------------------------------------------------------------------ held workers: set `release` in a `finally`

class BlockedOcr:
    """run_tesseract that answers only once `release` is set."""

    def __init__(self, monkeypatch, answer: str) -> None:
        from it_support import findtext

        self.answer, self.calls = answer, []
        self.started, self.release = threading.Event(), threading.Event()
        monkeypatch.setattr(findtext, "run_tesseract", self)

    def __call__(self, *a, **k) -> str:
        self.calls.append(a)
        self.started.set()
        self.release.wait(10)
        return self.answer


class HeldShot:
    """ops.screenshot that takes the picture from the PC and hands it over only once `release` is set."""

    def __init__(self, monkeypatch) -> None:
        from it_support import ops

        real = ops.screenshot
        self.taken, self.release = threading.Event(), threading.Event()

        async def held(s, monitor):
            out = await real(s, monitor)
            self.taken.set()
            while not self.release.is_set():
                await asyncio.sleep(0.01)
            return out
        monkeypatch.setattr(ops, "screenshot", held)


def revoke_access(env, monkeypatch, *, broken: bool = False) -> None:
    """The bearer credential stops being good (``broken``: the auth store fails instead). The watchdog's own sweep of revoked
    operators is switched off, so that only the check of the waiting call can see it."""
    async def no_sweep(_s):
        return None

    def live(*_a, **_k):
        if broken:
            raise RuntimeError("db down")
        return False
    monkeypatch.setattr(env.relay.sessions, "_drop_revoked", no_sweep)
    monkeypatch.setattr(env.relay.auth, "credential_live", live)
