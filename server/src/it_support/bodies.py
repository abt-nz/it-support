# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Request bodies read under a size limit."""
from __future__ import annotations

import json
from typing import Any

from starlette.requests import Request

CLOSE = {"Connection": "close"}  # for every 413: the rest of the body is not read


class BodyTooLarge(Exception):
    """The body is over the limit."""


class BadContentLength(ValueError):
    """The Content-Length header is not a number."""


async def read_limited(request: Request, limit: int) -> bytes:
    """The body, at most ``limit`` bytes: judged on Content-Length before a byte is read, and again while it streams in (reading
    stops at the first chunk over the limit)."""
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        raise BadContentLength("bad Content-Length") from None
    if declared > limit:
        raise BodyTooLarge
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise BodyTooLarge
        chunks.append(chunk)
    return b"".join(chunks)


def json_object(raw: bytes) -> dict[str, Any] | None:
    """The JSON object in ``raw``; None for anything else, also for JSON nested too deeply to parse."""
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None
