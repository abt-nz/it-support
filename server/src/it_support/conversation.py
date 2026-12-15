# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The conversation id of a support request: one person, keyed by (company, full name).

PROTOCOL.md "Support requests (PC user <-> support)", https://abt.nz/it-support/en/docs/notifications/ "Support bot". The id is derived (not stored as a secret):
the same normalised company and name give the same id on every restart and on every PC. This module imports nothing from the
package, so `state.py` can use it for the migration backfill."""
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


def conversation_id(company: str, full_name: str) -> str:
    """`cv_` + the first 20 hex characters of sha256(company 0x1f full name), both normalised. An empty company (an old daemon) is a key of its own."""
    key = normalize(company) + "\x1f" + normalize(full_name)
    return "cv_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:20]
