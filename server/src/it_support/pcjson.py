# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The input step for JSON from a PC (PROTOCOL.md "JSON from a PC"): the size is judged before parsing, nesting deeper than MAX_DEPTH
is refused, and NaN, infinities and integers outside signed 64 bit become null. Surrogates are not touched (surrogates.py).
Pure: no imports from the package (tunnel.py, uia.py, app.py and mcp_tools.py import this module)."""
from __future__ import annotations

import json
import math
from typing import Any

MAX_DEPTH = 32  # nested objects and arrays; the top one counts as 1
MAX_MESSAGE = 256 * 1024  # characters of one message after login; a larger answer is taken only while a request is pending (tunnel.py)
_INT_MIN, _INT_MAX = -(2 ** 63), 2 ** 63 - 1


class Refused(ValueError):
    """``reason``: too_large | too_deep | not_json. ``message``: the parsed top-level object when it is known, else None."""

    def __init__(self, reason: str, message: dict[str, Any] | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.message = message


def _long_int(digits: str) -> int | None:
    return int(digits) if len(digits) <= 20 else None  # longer is outside 64 bit whatever it is


def read(text: str | bytes, limit: int | None = None) -> Any:
    """The value of ``text`` with the numbers replaced as above; ``Refused`` otherwise. ``limit`` is in ``len(text)`` units."""
    if limit is not None and len(text) > limit:
        raise Refused("too_large")
    try:
        try:
            value = json.loads(text)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise
        except ValueError:  # an integer with more digits than Python converts
            value = json.loads(text, parse_int=_long_int)
    except RecursionError:
        raise Refused("too_deep") from None
    except ValueError:
        raise Refused("not_json") from None
    # Iterative and in place: strings stay as they are and nothing is copied. One iterator per open container, so the memory of the walk
    # grows with the depth, not with the number of containers. The box, at level 0, lets a bare number be replaced too.
    box = [value]
    stack: list[tuple[Any, Any]] = [(box, enumerate(box))]
    while stack:
        node, items = stack[-1]
        for key, v in items:
            kind = type(v)
            if kind is str:
                continue
            if kind is dict or kind is list:
                if len(stack) > MAX_DEPTH:  # the level of `v`
                    raise Refused("too_deep", value if type(value) is dict else None)
                stack.append((v, iter(v.items()) if kind is dict else enumerate(v)))
                break  # into `v`; this iterator goes on afterwards
            if (kind is float and not math.isfinite(v)) or (kind is int and not _INT_MIN <= v <= _INT_MAX):
                node[key] = None
        else:
            stack.pop()
    return box[0]
