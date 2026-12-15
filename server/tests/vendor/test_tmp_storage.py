# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Tests for ``save_tmp_bytes`` + ``TMP_PREFIX`` cross-user check.

Host-side, no FastAPI. Mirrors the test layout of ``test_user_scope.py``.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from it_support._vendor.user_scope import (  # noqa: E402
    INBOX_PREFIX,
    TMP_PREFIX,
    USER_SCOPED_PREFIXES,
    enforce_user_scoped_prefix,
    save_tmp_bytes,
)


_UID_A = "4b045fdf-f700-48da-b3b6-c8bdf4ec51ed"
_UID_B = "11111111-2222-3333-4444-555555555555"


def _caller(headers: dict[str, str]) -> dict[str, str | None]:
    """The caller's identity as keyword arguments (instance, user_id); a missing key is None."""
    return {"instance": headers.get("X-It-Support-Instance"), "user_id": headers.get("X-It-Support-User-Id")}


# --------- TMP_PREFIX is registered as user-scoped ---------------------------


def test_tmp_prefix_is_registered():
    assert TMP_PREFIX == ("storage", "tmp")
    assert TMP_PREFIX in USER_SCOPED_PREFIXES


# --------- save_tmp_bytes — happy path -------------------------------


def test_save_tmp_bytes_writes_to_per_user_slot(tmp_path: Path):
    req = _caller({"X-It-Support-Instance": "1002", "X-It-Support-User-Id": _UID_A})
    written = save_tmp_bytes(
        content=b"%PDF-1.7\nhello",
        ext="pdf",
        **req,
        projects_root=tmp_path,
    )
    rel = written.relative_to(tmp_path / "1002")
    assert rel.parts[0:2] == TMP_PREFIX
    assert rel.parts[2] == _UID_A
    assert rel.suffix == ".pdf"
    assert len(rel.parts[3]) == 32 + 4  # uuid4().hex + ".pdf"
    assert written.read_bytes() == b"%PDF-1.7\nhello"


def test_save_tmp_bytes_accepts_dot_prefixed_ext(tmp_path: Path):
    req = _caller({"X-It-Support-Instance": "7", "X-It-Support-User-Id": _UID_A})
    written = save_tmp_bytes(
        content=b"data",
        ext=".docx",
        **req,
        projects_root=tmp_path,
    )
    assert written.suffix == ".docx"


# --------- save_tmp_bytes — input validation -------------------------


def test_save_rejects_missing_project_num(tmp_path: Path):
    req = _caller({"X-It-Support-User-Id": _UID_A})
    with pytest.raises(ValueError, match="instance"):
        save_tmp_bytes(content=b"x", ext="pdf", **req, projects_root=tmp_path)


def test_save_rejects_non_numeric_project_num(tmp_path: Path):
    req = _caller({"X-It-Support-Instance": "1002a", "X-It-Support-User-Id": _UID_A})
    with pytest.raises(ValueError, match="instance"):
        save_tmp_bytes(content=b"x", ext="pdf", **req, projects_root=tmp_path)


def test_save_rejects_missing_user_id(tmp_path: Path):
    req = _caller({"X-It-Support-Instance": "1002"})
    with pytest.raises(ValueError, match="user_id"):
        save_tmp_bytes(content=b"x", ext="pdf", **req, projects_root=tmp_path)


def test_save_rejects_bad_user_uuid(tmp_path: Path):
    req = _caller({"X-It-Support-Instance": "1002", "X-It-Support-User-Id": "not-a-uuid"})
    with pytest.raises(ValueError, match="user_id"):
        save_tmp_bytes(content=b"x", ext="pdf", **req, projects_root=tmp_path)


def test_save_rejects_empty_ext(tmp_path: Path):
    req = _caller({"X-It-Support-Instance": "1002", "X-It-Support-User-Id": _UID_A})
    with pytest.raises(ValueError, match="ext"):
        save_tmp_bytes(content=b"x", ext="", **req, projects_root=tmp_path)


def test_save_rejects_non_alnum_ext(tmp_path: Path):
    req = _caller({"X-It-Support-Instance": "1002", "X-It-Support-User-Id": _UID_A})
    with pytest.raises(ValueError, match="ext"):
        save_tmp_bytes(content=b"x", ext="p.d", **req, projects_root=tmp_path)


def test_save_rejects_ext_outside_allowlist(tmp_path: Path):
    req = _caller({"X-It-Support-Instance": "1002", "X-It-Support-User-Id": _UID_A})
    with pytest.raises(ValueError, match="allowlist"):
        save_tmp_bytes(
            content=b"#!/bin/sh\nrm -rf /",
            ext="sh",
            **req,
            projects_root=tmp_path,
        )


def test_save_honours_custom_allowlist(tmp_path: Path):
    req = _caller({"X-It-Support-Instance": "1002", "X-It-Support-User-Id": _UID_A})
    written = save_tmp_bytes(
        content=b"foo",
        ext="bar",
        **req,
        projects_root=tmp_path,
        allowlist=frozenset({"bar"}),
    )
    assert written.suffix == ".bar"


# --------- TMP_PREFIX cross-user enforcement --------------------------------


def test_cross_user_tmp_path_rejected_under_inbox_prefix_call(tmp_path: Path):
    """A reader called with prefix=INBOX must still reject paths that
    cross into another user's TMP slot — same guarantee as for OUTBOX."""
    other_user_file = tmp_path / "storage" / "tmp" / _UID_B / "leaked.pdf"
    other_user_file.parent.mkdir(parents=True)
    other_user_file.write_bytes(b"%PDF-1.4")
    req = _caller({"X-It-Support-User-Id": _UID_A})
    with pytest.raises(ValueError, match="outside operator"):
        enforce_user_scoped_prefix(
            other_user_file, tmp_path, req["user_id"], prefix=INBOX_PREFIX
        )


def test_same_user_tmp_path_passes_under_inbox_prefix_call(tmp_path: Path):
    own_file = tmp_path / "storage" / "tmp" / _UID_A / "own.pdf"
    own_file.parent.mkdir(parents=True)
    own_file.write_bytes(b"%PDF-1.4")
    req = _caller({"X-It-Support-User-Id": _UID_A})
    enforce_user_scoped_prefix(own_file, tmp_path, req["user_id"], prefix=INBOX_PREFIX)


def test_tmp_path_no_user_segment_rejected(tmp_path: Path):
    """`storage/tmp/<file>` (no user segment) is malformed; with
    USER_SCOPED_PREFIXES registering ("storage","tmp") the cross-check
    rejects it because the user-id segment is missing."""
    bare = tmp_path / "storage" / "tmp" / "loose.pdf"
    bare.parent.mkdir(parents=True)
    bare.write_bytes(b"%PDF-1.4")
    req = _caller({"X-It-Support-User-Id": _UID_A})
    # Path has user-id segment "loose.pdf" which != caller UUID → rejected.
    with pytest.raises(ValueError, match="outside operator"):
        enforce_user_scoped_prefix(bare, tmp_path, req["user_id"], prefix=INBOX_PREFIX)
