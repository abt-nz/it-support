# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Request bodies read under a size limit and a time limit."""
from __future__ import annotations

import asyncio
import json
from typing import Any

from starlette.requests import Request

CLOSE = {"Connection": "close"}  # for an answer sent with the rest of the body unread (408, 413, 503)
BODY_DEADLINE_S = 30.0  # for the whole body, not between its pieces


class BodyTooLarge(Exception):
    """The body is over the limit."""


class BodyTimeout(Exception):
    """The body did not arrive within BODY_DEADLINE_S."""


class BadContentLength(ValueError):
    """The Content-Length header is not a number."""


def declared_length(request: Request, limit: int) -> int:
    """Content-Length (0 when there is none), judged before a byte is read."""
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        raise BadContentLength("bad Content-Length") from None
    if declared > limit:
        raise BodyTooLarge
    return declared


async def read_limited(request: Request, limit: int) -> bytes:
    """The body, at most ``limit`` bytes: judged on Content-Length before a byte is read, and again while it streams in (reading
    stops at the first chunk over the limit). The whole body has BODY_DEADLINE_S to arrive."""
    declared_length(request, limit)
    chunks: list[bytes] = []
    size = 0
    deadline = asyncio.timeout(BODY_DEADLINE_S)
    try:
        async with deadline:
            async for chunk in request.stream():
                size += len(chunk)
                if size > limit:
                    raise BodyTooLarge
                chunks.append(chunk)
    except TimeoutError:
        if not deadline.expired():  # somebody else's timeout
            raise
        raise BodyTimeout from None
    return b"".join(chunks)


def json_object(raw: bytes) -> dict[str, Any] | None:
    """The JSON object in ``raw``; None for anything else, also for JSON nested too deeply to parse."""
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None
