# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Tests for the canonical user-scope enforcer.

Host-side.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from it_support._vendor.user_scope import (  # noqa: E402
    DOC_TEMPLATES_PREFIX,
    INBOX_PREFIX,
    OUTBOX_PREFIX,
    READABLE_PREFIXES,
    TMP_PREFIX,
    USER_SCOPED_PREFIXES,
    enforce_user_scoped_prefix,
    under_readable_prefix,
)


_UID_A = "4b045fdf-f700-48da-b3b6-c8bdf4ec51ed"
_UID_B = "11111111-2222-3333-4444-555555555555"
_TASK_X = "abcdef00-0000-0000-0000-000000000001"


# ----------------- INBOX -----------------


def test_non_inbox_path_unaffected(tmp_path: Path):
    resolved = tmp_path / "runtime" / "config.json"
    resolved.parent.mkdir(parents=True)
    resolved.write_text("{}")
    enforce_user_scoped_prefix(
        resolved, tmp_path, None, prefix=INBOX_PREFIX
    )


def test_inbox_missing_user_id_rejected(tmp_path: Path):
    inbox_file = tmp_path / "storage" / "inbox" / _UID_A / "doc.pdf"
    inbox_file.parent.mkdir(parents=True)
    inbox_file.write_bytes(b"%PDF-1.4")
    with pytest.raises(ValueError, match="user id is required"):
        enforce_user_scoped_prefix(
            inbox_file, tmp_path, None, prefix=INBOX_PREFIX
        )


def test_inbox_matching_user_accepted(tmp_path: Path):
    inbox_file = tmp_path / "storage" / "inbox" / _UID_A / "doc.pdf"
    inbox_file.parent.mkdir(parents=True)
    inbox_file.write_bytes(b"%PDF-1.4")
    enforce_user_scoped_prefix(
        inbox_file,
        tmp_path,
        _UID_A,
        prefix=INBOX_PREFIX,
    )


def test_inbox_mismatched_user_rejected(tmp_path: Path):
    inbox_file = tmp_path / "storage" / "inbox" / _UID_A / "doc.pdf"
    inbox_file.parent.mkdir(parents=True)
    inbox_file.write_bytes(b"%PDF-1.4")
    with pytest.raises(ValueError, match="outside operator storage/inbox scope"):
        enforce_user_scoped_prefix(
            inbox_file,
            tmp_path,
            _UID_B,
            prefix=INBOX_PREFIX,
        )


def test_inbox_invalid_uuid_user_id_rejected(tmp_path: Path):
    inbox_file = tmp_path / "storage" / "inbox" / _UID_A / "doc.pdf"
    inbox_file.parent.mkdir(parents=True)
    inbox_file.write_bytes(b"%PDF-1.4")
    with pytest.raises(ValueError, match="not a valid UUID"):
        enforce_user_scoped_prefix(
            inbox_file,
            tmp_path,
            "not-a-uuid",
            prefix=INBOX_PREFIX,
        )


def test_inbox_path_without_user_segment_rejected(tmp_path: Path):
    bare = tmp_path / "storage" / "inbox" / "leak.pdf"
    bare.parent.mkdir(parents=True)
    bare.write_bytes(b"%PDF-1.4")
    with pytest.raises(ValueError, match="outside operator storage/inbox scope"):
        enforce_user_scoped_prefix(
            bare,
            tmp_path,
            _UID_A,
            prefix=INBOX_PREFIX,
        )


# ----------------- OUTBOX -----------------


def test_non_outbox_path_unaffected(tmp_path: Path):
    other = tmp_path / "runtime" / "scratch.txt"
    other.parent.mkdir(parents=True)
    other.write_text("noop")
    enforce_user_scoped_prefix(
        other,
        tmp_path,
        None,
        prefix=OUTBOX_PREFIX,
        require_task_id=True,
    )


def test_outbox_missing_user_id_rejected(tmp_path: Path):
    target = tmp_path / "storage" / "outbox" / _UID_A / _TASK_X / "deck.pptx"
    target.parent.mkdir(parents=True)
    target.touch()
    with pytest.raises(ValueError, match="user id is required"):
        enforce_user_scoped_prefix(
            target, tmp_path, None, prefix=OUTBOX_PREFIX,
            require_task_id=True,
        )


def test_outbox_matching_user_and_task_accepted(tmp_path: Path):
    target = tmp_path / "storage" / "outbox" / _UID_A / _TASK_X / "deck.pptx"
    target.parent.mkdir(parents=True)
    target.touch()
    enforce_user_scoped_prefix(
        target,
        tmp_path,
        _UID_A,
        prefix=OUTBOX_PREFIX,
        require_task_id=True,
    )


def test_outbox_mismatched_user_rejected(tmp_path: Path):
    target = tmp_path / "storage" / "outbox" / _UID_A / _TASK_X / "deck.pptx"
    target.parent.mkdir(parents=True)
    target.touch()
    with pytest.raises(ValueError, match="outside operator storage/outbox scope"):
        enforce_user_scoped_prefix(
            target,
            tmp_path,
            _UID_B,
            prefix=OUTBOX_PREFIX,
            require_task_id=True,
        )


def test_outbox_two_segment_layout_rejected(tmp_path: Path):
    # /storage/outbox/<uid>/file.pptx — no task subdir. The helper treats
    # "file.pptx" as the task_id segment and complains there's no filename
    # after it. Either way the layout is rejected and the operator sees a
    # clear "<task_id>/ must include a filename" guidance message.
    bad = tmp_path / "storage" / "outbox" / _UID_A / "deck.pptx"
    bad.parent.mkdir(parents=True)
    bad.touch()
    with pytest.raises(ValueError, match="must include a filename"):
        enforce_user_scoped_prefix(
            bad,
            tmp_path,
            _UID_A,
            prefix=OUTBOX_PREFIX,
            require_task_id=True,
        )


def test_outbox_missing_filename_rejected(tmp_path: Path):
    # /storage/outbox/<uid>/<task>/  resolves to the task dir, not a file.
    bad_dir = tmp_path / "storage" / "outbox" / _UID_A / _TASK_X
    bad_dir.mkdir(parents=True)
    with pytest.raises(ValueError, match="must include a filename"):
        enforce_user_scoped_prefix(
            bad_dir,
            tmp_path,
            _UID_A,
            prefix=OUTBOX_PREFIX,
            require_task_id=True,
        )


def test_outbox_without_require_task_id_skips_check(tmp_path: Path):
    # When require_task_id=False, /storage/outbox/<uid>/file.pptx is accepted.
    target = tmp_path / "storage" / "outbox" / _UID_A / "deck.pptx"
    target.parent.mkdir(parents=True)
    target.touch()
    enforce_user_scoped_prefix(
        target,
        tmp_path,
        _UID_A,
        prefix=OUTBOX_PREFIX,
        require_task_id=False,
    )


# ----------------- must_be_under_prefix (write-path semantics) -----------------


def test_must_be_under_prefix_rejects_non_outbox(tmp_path: Path):
    # Path inside the project root but not under outbox/ is rejected.
    bad = tmp_path / "storage" / "inbox" / _UID_A / "deck.pptx"
    bad.parent.mkdir(parents=True)
    bad.touch()
    with pytest.raises(ValueError, match="outside operator storage/outbox scope"):
        enforce_user_scoped_prefix(
            bad,
            tmp_path,
            _UID_A,
            prefix=OUTBOX_PREFIX,
            must_be_under_prefix=True,
        )


def test_must_be_under_prefix_rejects_outside_project_root(tmp_path: Path):
    # Path outside project root is rejected with a clear message.
    other = tmp_path.parent / "elsewhere" / "deck.pptx"
    other.parent.mkdir(parents=True)
    other.touch()
    with pytest.raises(ValueError, match="outside project root"):
        enforce_user_scoped_prefix(
            other,
            tmp_path,
            _UID_A,
            prefix=OUTBOX_PREFIX,
            must_be_under_prefix=True,
        )


def test_must_be_under_prefix_accepts_canonical_outbox(tmp_path: Path):
    target = tmp_path / "storage" / "outbox" / _UID_A / _TASK_X / "deck.pptx"
    target.parent.mkdir(parents=True)
    target.touch()
    enforce_user_scoped_prefix(
        target,
        tmp_path,
        _UID_A,
        prefix=OUTBOX_PREFIX,
        require_task_id=True,
        must_be_under_prefix=True,
    )


# ----------------- S3 cross-user leak guard  -----------------
#
# A reader called with ``prefix=INBOX_PREFIX, must_be_under_prefix=False``
# previously fell through *unconditionally* for any non-inbox path —
# including ``storage/outbox/<other_user>/...``. Adding writer tools to
# pdf_executor turned that fall-through into a cross-user exfiltration
# vector (operator A reads operator B's outbox PDF, re-renders into their
# own outbox, downloads via Telegram).
#
# The fix: when the path doesn't match the caller's nominal prefix but
# DOES land under another user-scoped prefix (currently INBOX or OUTBOX),
# enforce the user_id match anyway. Paths under platform-shared dirs
# (runtime/, templates/, etc.) still fall through.


def test_reader_rejects_other_users_outbox(tmp_path: Path):
    """The headline S3 case: read tool called with prefix=INBOX must
    not silently let through a path under another operator's outbox.
    """
    other_outbox = tmp_path / "storage" / "outbox" / _UID_B / _TASK_X / "secret.pdf"
    other_outbox.parent.mkdir(parents=True)
    other_outbox.write_bytes(b"%PDF-1.4")
    with pytest.raises(ValueError, match="outside operator storage/outbox scope"):
        enforce_user_scoped_prefix(
            other_outbox,
            tmp_path,
            _UID_A,
            prefix=INBOX_PREFIX,
        )


def test_reader_allows_own_outbox(tmp_path: Path):
    """A reader can read its OWN outbox files (e.g. ``pdf_extract_text``
    on a previously rendered page). Same user_id, no cross-user
    concern.
    """
    own_outbox = tmp_path / "storage" / "outbox" / _UID_A / _TASK_X / "scan_p001.png"
    own_outbox.parent.mkdir(parents=True)
    own_outbox.write_bytes(b"\x89PNG")
    enforce_user_scoped_prefix(
        own_outbox,
        tmp_path,
        _UID_A,
        prefix=INBOX_PREFIX,
    )


def test_reader_rejects_other_users_inbox_via_nominal_outbox_prefix(tmp_path: Path):
    """Symmetric: a write-like helper that nominally requests OUTBOX
    scope must still reject reads cross-targeting another user's INBOX
    (defence in depth — not a current code path, but the helper should
    behave consistently).
    """
    other_inbox = tmp_path / "storage" / "inbox" / _UID_B / "private.pdf"
    other_inbox.parent.mkdir(parents=True)
    other_inbox.write_bytes(b"%PDF-1.4")
    with pytest.raises(ValueError, match="outside operator storage/inbox scope"):
        enforce_user_scoped_prefix(
            other_inbox,
            tmp_path,
            _UID_A,
            prefix=OUTBOX_PREFIX,
        )


def test_reader_rejects_outbox_access_without_user_id(tmp_path: Path):
    """Anonymous access to a user-scoped subtree (no user id
    at all) is denied. Reading user-scoped files without identity
    is never legitimate, even when the caller's nominal prefix is
    elsewhere.
    """
    any_outbox = tmp_path / "storage" / "outbox" / _UID_A / _TASK_X / "scan.png"
    any_outbox.parent.mkdir(parents=True)
    any_outbox.write_bytes(b"\x89PNG")
    with pytest.raises(ValueError, match="requires a user id"):
        enforce_user_scoped_prefix(
            any_outbox,
            tmp_path,
            None,
            prefix=INBOX_PREFIX,
        )


def test_reader_allows_platform_shared_paths(tmp_path: Path):
    """``runtime/`` / ``templates/`` and other non-user-scoped dirs
    inside the project tree stay accessible. Only the user-scoped
    prefixes get the cross-user guard.
    """
    shared = tmp_path / "runtime_dynamic" / "general_queue" / "system_prompt.md"
    shared.parent.mkdir(parents=True)
    shared.write_text("hello")
    enforce_user_scoped_prefix(
        shared,
        tmp_path,
        _UID_A,
        prefix=INBOX_PREFIX,
    )


# ----------------- doc_templates: readable, not user-scoped -----------------
#
# `storage/doc_templates/<queue>/<file>` (and `_jobs/<job_id>/<file>`) is
# owned by the agent/Job, not by the operator — there is no `<user_id>`
# segment, so it must NOT join `USER_SCOPED_PREFIXES` (that would make
# `_check_no_cross_user_scope` demand a UUID second segment and reject
# every doc-template path outright). It IS readable server-wide, so it
# joins the separate `READABLE_PREFIXES` tuple reader tools consult.


def test_user_scoped_prefixes_unchanged() -> None:
    assert USER_SCOPED_PREFIXES == (INBOX_PREFIX, OUTBOX_PREFIX, TMP_PREFIX)


def test_doc_templates_prefix_is_readable_not_user_scoped() -> None:
    assert DOC_TEMPLATES_PREFIX == ("storage", "doc_templates")
    assert DOC_TEMPLATES_PREFIX not in USER_SCOPED_PREFIXES
    assert READABLE_PREFIXES == USER_SCOPED_PREFIXES + (DOC_TEMPLATES_PREFIX,)


def test_under_readable_prefix() -> None:
    assert under_readable_prefix(("storage", "doc_templates", "q", "f.txt")) is True
    assert under_readable_prefix(("storage", "tmp", _UID_A, "a.txt")) is True
    assert under_readable_prefix(("runtime_dynamic", "q", "system_prompt.md")) is False
    assert under_readable_prefix(("storage", "doc_templatesX", "f")) is False
    assert under_readable_prefix(("storage",)) is False


def test_doc_templates_path_rejected_for_outbox_write(tmp_path: Path) -> None:
    path = tmp_path / "storage" / "doc_templates" / "q" / "f.docx"
    path.parent.mkdir(parents=True)
    path.touch()
    with pytest.raises(ValueError):
        enforce_user_scoped_prefix(
            path,
            tmp_path,
            _UID_A,
            prefix=OUTBOX_PREFIX,
            must_be_under_prefix=True,
        )


def test_doc_templates_path_passes_read_semantics(tmp_path: Path) -> None:
    """Shared: readable without a user id (no owner segment)."""
    path = tmp_path / "storage" / "doc_templates" / "q" / "f.docx"
    path.parent.mkdir(parents=True)
    path.touch()
    enforce_user_scoped_prefix(
        path,
        tmp_path,
        None,
        prefix=INBOX_PREFIX,
    )
