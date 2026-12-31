# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Remote input and the PC's own windows (PROTOCOL.md section A, D->R `input_refused`): the feature, the words, the limit and the check
of a report. Nothing the PC words itself is taken: a word of each list and a whole number."""
from __future__ import annotations

from typing import Any

FEATURE = "input_guard"  # hello feature of a program that keeps remote input off its own windows
WINDOWS = ("prompt", "indicator")
BY = ("viewer", "agent")
COUNT_MAX = 1_000_000


def parse(m: dict[str, Any]) -> dict[str, Any] | None:
    """`{window, by, count}` of a report, or None when one of the three is missing, not of the lists or out of range."""
    window, by, count = m.get("window"), m.get("by"), m.get("count")
    if window not in WINDOWS or by not in BY:
        return None
    if type(count) is not int or not 1 <= count <= COUNT_MAX:  # type(): a bool is not a number
        return None
    return {"window": window, "by": by, "count": count}
