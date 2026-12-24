# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The conversation id of a support request: one Windows account of one PC, with the company and the full name typed there.

PROTOCOL.md "Support requests (PC user <-> support)", https://abt.nz/it-support/en/docs/notifications/ "Support bot". The id is derived (not stored as a secret)
and stable across restarts. The same person on two PCs has two ids, and so has an account whose user types another name or company. The PC id is bound to the
device key of the PC; the SID is reported by the PC's service; company and full name are typed by the user. This module imports nothing from the
package, so `state.py` can use it for the upgrade step."""
from __future__ import annotations

import hashlib
import re
import unicodedata

CONVERSATION_RE = re.compile(r"cv_[0-9a-f]{20}")  # use with fullmatch


def normalize(s: str) -> str:
    """NFKC, case-folded, `ё` = `е`, every whitespace run collapsed to one space, trimmed."""
    s = unicodedata.normalize("NFKC", s or "")
    s = s.casefold()
    s = s.replace("ё", "е")  # after casefold, so "Ё" is covered
    return " ".join(s.split())


def _digest(*parts: str) -> str:
    return "cv_" + hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:20]


def conversation_id(pc_id: str, user_sid: str, company: str, full_name: str) -> str:
    """`cv_` + the first 20 hex characters of sha256(PC id 0x1f SID 0x1f company 0x1f full name); company and name are normalised, the PC id and the
    SID are taken as stored. An empty company (an old daemon) is a key of its own."""
    return _digest(pc_id, user_sid, normalize(company), normalize(full_name))


def old_conversation_id(company: str, full_name: str) -> str:
    """The id of earlier releases, a hash of the normalised company and full name only. Used by the upgrade step in `state.py`, for rows that have no id yet."""
    return _digest(normalize(company), normalize(full_name))
