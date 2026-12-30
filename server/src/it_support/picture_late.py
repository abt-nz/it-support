# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""A screen picture that waits on the PC (PROTOCOL.md section A, D->R `picture_late`): the feature, the limits and the check of a
report. Nothing the PC words itself is taken: two whole numbers."""
from __future__ import annotations

from typing import Any

FEATURE = "picture_late"  # hello feature of a program that can report
EXPIRY_S = 10.0  # no report for this long: the picture is not late any more
AGE_MAX_MS = 86_400_000  # one day; an older picture is refused
DROPPED_MAX = 0xFFFFFFFF


def parse(m: dict[str, Any]) -> tuple[int, int] | None:
    """`(age_ms, dropped)` of a report (age 0: no longer late), or None when one of the two is missing, is not a whole number or is out
    of range."""
    age_ms, dropped = m.get("age_ms"), m.get("dropped")
    if type(age_ms) is not int or not 0 <= age_ms <= AGE_MAX_MS:  # type(): a bool is not a number
        return None
    if type(dropped) is not int or not 0 <= dropped <= DROPPED_MAX:
        return None
    return age_ms, dropped
