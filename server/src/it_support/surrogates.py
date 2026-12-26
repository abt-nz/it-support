# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Surrogate code points (U+D800..U+DFFF) in text from JSON: `json.loads` lets a lone one through, UTF-8 cannot encode it.
Pure: no imports from the package (tunnel.py and requests.py import this module)."""
from __future__ import annotations

import re
from typing import Any

_SURROGATE = re.compile(r"[\ud800-\udfff]")


def has_surrogate(s: str) -> bool:
    return _SURROGATE.search(s) is not None


def may_hold_surrogate(raw: str) -> bool:
    """A cheap prefilter on raw JSON text: False means that nothing decoded from it holds a surrogate."""
    return "\\ud" in raw or "\\uD" in raw


def replace_surrogates(obj: Any) -> Any:
    """A copy of a decoded JSON value in which every surrogate code point in every string (dict keys included) is U+FFFD.
    Iterative: any nesting that `json.loads` accepted is fine."""
    todo: list[tuple[Any, Any]] = []

    def copy(v: Any) -> Any:
        if isinstance(v, str):
            return _SURROGATE.sub("\ufffd", v)
        if isinstance(v, (dict, list)):
            out: Any = type(v)()
            todo.append((v, out))  # filled by the loop below
            return out
        return v

    result = copy(obj)
    while todo:
        src, out = todo.pop()
        if isinstance(src, dict):
            for k, v in src.items():
                out[copy(k)] = copy(v)
        else:
            out.extend(copy(v) for v in src)
    return result
