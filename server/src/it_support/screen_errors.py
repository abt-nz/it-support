# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Why a PC sends no screen image (PROTOCOL.md section A, D->R `screen_error`): the fixed codes and their steps, the check of a
report, and the causes named at the end of a session that never got a picture. Nothing the PC words itself is taken: only a code
and a step of these lists and a number."""
from __future__ import annotations

from typing import Any

FEATURE = "screen_errors"  # hello feature of a program that can report
STEPS: dict[str, tuple[str, ...]] = {
    "monitors": ("enum", "none", "missing", "empty"),
    "desktop": ("open", "attach"),
    "capture": ("get_dc", "create_dc", "create_bitmap", "select_bitmap", "bitblt", "get_dibits", "other"),
    "encode": ("jpeg",),
}
ERRNO_MAX = 0xFFFFFFFF  # a Windows error number; 0 = not given
# `cause` of the end `no_screen_stream`
REPORTED, NONE_REPORTED, AGENT_TOO_OLD = "reported", "none_reported", "agent_too_old"


def parse(m: dict[str, Any]) -> dict[str, Any] | None:
    """`{code, step, errno}` of a report, or None when one of the three is missing or not of the lists."""
    code, step, errno = m.get("code"), m.get("step"), m.get("errno")
    if not isinstance(code, str) or not isinstance(step, str) or step not in STEPS.get(code, ()):
        return None
    if type(errno) is not int or not 0 <= errno <= ERRNO_MAX:  # type(): a bool is not a number
        return None
    return {"code": code, "step": step, "errno": errno}
