# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Which paths on a PC listing and download accept (PROTOCOL.md "Local paths"): a drive letter's own, judged by the text alone, whatever
system the PC reports. The agent for Windows has the same rule (daemon/core/winfs/local.go) and also asks Windows what the drive is.
Pure."""
from __future__ import annotations

import re

REASON = "path_not_local"  # the viewer's reason code
REFUSAL = (f"{REASON}: give a local path with a drive letter, such as C:\\folder\\file; network paths, device paths and reserved device "
           "names are refused")
_DRIVE_RE = re.compile(r"[A-Za-z]:[\\/]")  # ASCII letters only: no IGNORECASE, which would let other letters in
_RESERVED = frozenset({"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {p + n for p in ("COM", "LPT") for n in "123456789¹²³"})
_ASCII_UPPER = str.maketrans("abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ")


def _reserved(component: str) -> bool:
    """A reserved Windows device name: the text before the first dot or colon, trailing spaces and dots trimmed, without case."""
    return re.split(r"[.:]", component, maxsplit=1)[0].rstrip(" .").translate(_ASCII_UPPER) in _RESERVED


def is_local(path: str) -> bool:
    """An ASCII letter, ':', a slash or backslash, and no component that is a reserved device name. Judge the exact string that is sent."""
    return bool(_DRIVE_RE.match(path)) and not any(map(_reserved, re.split(r"[\\/]", path[3:])))
