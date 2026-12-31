# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Remote input that Windows does not take (PROTOCOL.md section A, D->R `input_failed`): the feature, the words and the check of a
report. Nothing the PC words itself is taken: a word of each list and two whole numbers."""
from __future__ import annotations

from typing import Any

from .input_guard import BY, COUNT_MAX
from .screen_errors import ERRNO_MAX

FEATURE = "input_failed"  # hello feature of a program that reports input that was not entered
KINDS = ("text", "key", "button", "wheel", "move")


def parse(m: dict[str, Any]) -> dict[str, Any] | None:
    """`{kind, by, count, errno}` of a report, or None when one of the four is missing, not of the lists or out of range."""
    kind, by, count, errno = m.get("kind"), m.get("by"), m.get("count"), m.get("errno")
    if kind not in KINDS or by not in BY:  # tuples: a list or an object is compared, not hashed
        return None
    if type(count) is not int or not 0 <= count <= COUNT_MAX:  # type(): a bool is not a number
        return None
    if type(errno) is not int or not 0 <= errno <= ERRNO_MAX:
        return None
    return {"kind": kind, "by": by, "count": count, "errno": errno}
