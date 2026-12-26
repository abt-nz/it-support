# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Text a PC supplies, as agents see it: what it reports about itself (host name, user, logins, `os`, program version; PROTOCOL.md
"Names a PC reports") and the text of its errors ("Errors and result fields of session tools").
Pure: the only import from the package is the vendored wrapper."""
from __future__ import annotations

import json
import re
from typing import Any

from ._vendor.untrusted import new_marker_id, wrap_untrusted

CAPABILITY = "support"
# The codes an `error` of the PC's program starts with (daemon/core/ops, daemon/core/session), and the relay's own `bad_answer`.
ERROR_CODES = frozenset({
    "access_denied", "bad_answer", "bad_request", "busy", "denied", "desktop_unknown", "exec_error", "exists", "failed", "helper_failed", "helper_lost",
    "io_error", "is_a_directory", "no_session", "no_user", "not_a_file", "not_active", "not_found", "path_redirected", "screenshot_failed", "session_ended",
    "sha256_mismatch", "timeout", "too_large", "unsupported"})
ERROR_TEXT_MAX = 300  # characters of the PC's part of an error
_NAME_RE = re.compile(r"[A-Za-z0-9._$@\\-]{1,64}")  # always with fullmatch: `$` would accept a trailing newline
_OS_RE = re.compile(r"[A-Za-z0-9._-]{0,64}")
_VERSION_RE = re.compile(r"[A-Za-z0-9._+-]{0,64}")
_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_TAG_RE = re.compile(r"</?untrusted:")
_TEXT_PAIR_RE = re.compile(r'<untrusted:(?P<cap>[^\s>\\"]+) id="(?P<id>[^">\\]*)">\n(?P<body>.*)\n</untrusted:(?P=cap) id="(?P=id)">', re.DOTALL)
# the same pair as it reads inside a JSON string: \" and \n written out
_JSON_PAIR_RE = re.compile(r'<untrusted:(?P<cap>[^\s>\\"]+) id=\\"(?P<id>[^">\\]*)\\">\\n(?P<body>.*)\\n</untrusted:(?P=cap) id=\\"(?P=id)\\">', re.DOTALL)


def shown_name(value: Any, mid: str, cap: int = 80) -> str | None:
    """A host name, user name or login for an agent, judged as received: plain when it has the shape of a name, else cleaned, cut to
    ``cap`` and wrapped as untrusted. None stays None."""
    if value is None:
        return None
    if isinstance(value, str) and _NAME_RE.fullmatch(value):
        return value
    text = _CTRL.sub(" ", str(value))[:cap].strip()
    return wrap_untrusted(CAPABILITY, text, marker_id=mid) if text else ""


def marked(text: str, mid: str | None = None) -> str:
    """``text`` of a PC for an agent: wrapped as untrusted, under a fresh marker id without ``mid``. Empty stays empty."""
    return wrap_untrusted(CAPABILITY, text, marker_id=mid or new_marker_id()) if text else ""


def agent_error(value: Any) -> str:
    """The `error` of a PC for an agent. "<code>: <detail>" or "<code>" with a code of ERROR_CODES: the code is plain, the detail marked.
    Anything else is "pc_error: <marked whole text>". The text is cut before it is wrapped, so the wrapper is always whole."""
    if isinstance(value, str):
        code, _, detail = value.partition(":")
        if code in ERROR_CODES:
            detail = detail.removeprefix(" ")[:ERROR_TEXT_MAX]
            return f"{code}: {marked(detail)}" if detail else code
    return "pc_error: " + marked(str(value)[:ERROR_TEXT_MAX])


def clean_os(raw: Any) -> dict[str, str]:
    """The `os` of a PC: only `name` and `build`; a value that is not a short string of the fixed characters is empty."""
    if not isinstance(raw, dict):
        return {}
    return {k: raw[k] if isinstance(raw[k], str) and _OS_RE.fullmatch(raw[k]) else "" for k in ("name", "build") if k in raw}


def clean_version(raw: Any) -> str:
    """The program version a PC reports, or empty when it is not a short string of the fixed characters."""
    return raw if isinstance(raw, str) and _VERSION_RE.fullmatch(raw) else ""


def unwrap_user(value: Any) -> Any:
    """An argument that is a wrapped name, copied back by an agent as text or as it reads in JSON: its body. A value without a
    wrapper tag stays as it is; a tag anywhere else is a ValueError."""
    if not isinstance(value, str) or not _TAG_RE.search(value):
        return value
    text = value.strip()
    if m := _TEXT_PAIR_RE.fullmatch(text):
        body = m["body"]
    elif m := _JSON_PAIR_RE.fullmatch(text):
        body = json.loads(f'"{m["body"]}"')  # a JSONDecodeError is a ValueError
    else:
        raise ValueError("a wrapper tag in the value")
    if _TAG_RE.search(body):
        raise ValueError("a wrapper tag in the value")
    return body
