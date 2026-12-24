# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Text a PC reports about itself (host name, user, logins, `os`, program version), as agents see it (PROTOCOL.md "Names a PC reports").
Pure: the only import from the package is the vendored wrapper."""
from __future__ import annotations

import json
import re
from typing import Any

from ._vendor.untrusted import wrap_untrusted

CAPABILITY = "support"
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
