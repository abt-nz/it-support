# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""storage/files (the content-addressed store) is closed to every tool.

Covers the shared choke point: ``enforce_user_scoped_prefix`` refuses any
resolved path under ``storage/files/`` whatever ``prefix`` / ``must_be_under_prefix``
say, ``file_map_allows`` is the (closed) hook, ``promote_to_outbox`` /
``adopt_outbox_file`` refuse a source under it.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from it_support._vendor import user_scope

UID = "4b045fdf-f700-48da-b3b6-c8bdf4ec51ed"
SHA = "0" * 64
REQ = UID  # the caller, passed directly
# The refusal text of the NEW checks. Asserting it (not just ``storage/files``,
# which main's older messages also contain - via the echoed path / the prefix
# name) makes every refusal test fail on origin/main.
DENIED = "not accessible"
PROMOTE_REASON = "src is under storage/files"
ALL_PREFIXES = [
    user_scope.INBOX_PREFIX,
    user_scope.OUTBOX_PREFIX,
    user_scope.TMP_PREFIX,
    user_scope.FILES_PREFIX,
    user_scope.DOC_TEMPLATES_PREFIX,
]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    r = tmp_path / "1001"
    (r / "storage" / "inbox" / UID).mkdir(parents=True)
    (r / "storage" / "tmp" / UID).mkdir(parents=True)
    (r / "storage" / "outbox" / UID).mkdir(parents=True)
    (r / "storage" / "files" / "ab" / "cd").mkdir(parents=True)
    (r / "storage" / "files" / ".staging").mkdir()
    (r / "storage" / "files" / "ab" / "cd" / f"{SHA}.pdf").write_bytes(b"%PDF-1.4")
    (r / "storage" / "files" / ".staging" / "x.part").write_bytes(b"part")
    (r / "storage" / "inbox" / UID / "link.pdf").symlink_to(
        r / "storage" / "files" / "ab" / "cd" / f"{SHA}.pdf"
    )
    return r.resolve()


def _blob(root: Path) -> Path:
    return root / "storage" / "files" / "ab" / "cd" / f"{SHA}.pdf"


@pytest.mark.parametrize("prefix", ALL_PREFIXES)
@pytest.mark.parametrize("strict", [False, True])
def test_files_refused_under_any_prefix(root, prefix, strict):
    with pytest.raises(ValueError, match=DENIED):
        user_scope.enforce_user_scoped_prefix(
            _blob(root), root, REQ, prefix=prefix, must_be_under_prefix=strict,
        )


@pytest.mark.parametrize("rel", [
    ("storage", "files", ".staging", "x.part"),   # staging
    ("storage", "files"),                         # the directory itself
    ("storage", "files", "ab"),                   # an interior directory
])
def test_staging_and_dir_refused(root, rel):
    with pytest.raises(ValueError, match=DENIED):
        user_scope.enforce_user_scoped_prefix(
            root.joinpath(*rel), root, REQ, prefix=user_scope.INBOX_PREFIX
        )


def test_symlink_in_inbox_judged_by_target(root):
    resolved = (root / "storage" / "inbox" / UID / "link.pdf").resolve()
    with pytest.raises(ValueError, match=DENIED):
        user_scope.enforce_user_scoped_prefix(
            resolved, root, REQ, prefix=user_scope.INBOX_PREFIX
        )


def test_dotdot_unresolved_path_refused(root):
    sneaky = root / "storage" / "inbox" / UID / ".." / ".." / "files" / "ab" / "cd" / f"{SHA}.pdf"
    with pytest.raises(ValueError, match=DENIED):
        user_scope.enforce_user_scoped_prefix(
            sneaky, root, REQ, prefix=user_scope.INBOX_PREFIX
        )


def test_case_and_unicode_aliases_refused(root):
    for alias in ("Files", "FILES"):
        with pytest.raises(ValueError, match=DENIED):
            user_scope.enforce_user_scoped_prefix(
                root / "storage" / alias / "ab" / "x.pdf", root, REQ,
                prefix=user_scope.INBOX_PREFIX,
            )


def test_inbox_tmp_outbox_still_allowed(root):
    for prefix, sub in ((user_scope.INBOX_PREFIX, "inbox"), (user_scope.TMP_PREFIX, "tmp"),
                        (user_scope.OUTBOX_PREFIX, "outbox")):
        p = root / "storage" / sub / UID / "ok.pdf"
        p.write_bytes(b"%PDF-1.4")
        user_scope.enforce_user_scoped_prefix(
            p, root, REQ, prefix=prefix,
            require_task_id=False, must_be_under_prefix=True,
        )


def test_doc_templates_path_not_confused_with_files(root):
    p = root / "storage" / "doc_templates" / "q" / "files" / "t.docx"
    p.parent.mkdir(parents=True)
    p.write_bytes(b"x")
    user_scope.enforce_user_scoped_prefix(p, root, REQ, prefix=user_scope.INBOX_PREFIX)


def test_file_map_hook_closed(root):
    assert user_scope.file_map_allows(REQ, _blob(root)) is False
    assert user_scope.file_map_allows(None, root / "storage" / "files") is False


def test_file_map_hook_is_the_only_door(root, monkeypatch):
    monkeypatch.setattr(user_scope, "file_map_allows", lambda user_id, resolved: True)
    user_scope.enforce_files_prefix_denied(_blob(root), root, REQ)  # the plug-in point


# --- promote_to_outbox / adopt_outbox_file -------------------------------

def _storage(root: Path) -> Path:
    return root / "storage"


def _no_outbox_writes(root: Path) -> bool:
    return not any(p.is_file() for p in (root / "storage" / "outbox").rglob("*"))


@pytest.mark.parametrize("src", [
    f"storage/files/ab/cd/{SHA}.pdf",
    f"/projects/1001/storage/files/ab/cd/{SHA}.pdf",
    f"storage/tmp/{UID}/../../files/ab/cd/{SHA}.pdf",
    "storage/files/.staging/x.part",
])
def test_promote_refuses_files_source(root, src):
    res = user_scope.promote_to_outbox(
        src=src, storage_root=_storage(root), user_id=UID, task_id="t1", max_bytes=10**6,
    )
    assert res["ok"] is False
    assert PROMOTE_REASON in res["reason"], res
    assert _no_outbox_writes(root)


def test_promote_refuses_symlink_into_files(root):
    (root / "storage" / "tmp" / UID / "link.pdf").symlink_to(_blob(root))
    res = user_scope.promote_to_outbox(
        src=f"storage/tmp/{UID}/link.pdf", storage_root=_storage(root),
        user_id=UID, task_id="t1", max_bytes=10**6,
    )
    assert res["ok"] is False
    assert PROMOTE_REASON in res["reason"], res
    assert _no_outbox_writes(root)


def test_adopt_refuses_files_source_and_symlink(root):
    (root / "storage" / "outbox" / UID / "link.pdf").symlink_to(_blob(root))
    for src in (f"storage/files/ab/cd/{SHA}.pdf", f"storage/outbox/{UID}/link.pdf"):
        res = user_scope.adopt_outbox_file(
            src=src, storage_root=_storage(root), user_id=UID, max_bytes=10**6,
        )
        assert res["ok"] is False
        assert PROMOTE_REASON in res["reason"], res


def test_promote_still_works_for_tmp_file(root):
    f = root / "storage" / "tmp" / UID / "report.pdf"
    f.write_bytes(b"%PDF-1.4 hello")
    res = user_scope.promote_to_outbox(
        src=f"/projects/1001/storage/tmp/{UID}/report.pdf", storage_root=_storage(root),
        user_id=UID, task_id="t1", max_bytes=10**6,
    )
    assert res["ok"] is True, res


# --- extra edge cases  --------------

@pytest.mark.parametrize("name", ["files2", "filesx", "file", "myfiles"])
def test_sibling_names_not_confused_with_files(root, name):
    d = root / "storage" / "inbox" / UID / name
    d.mkdir()
    p = d / "a.pdf"
    p.write_bytes(b"x")
    user_scope.enforce_user_scoped_prefix(p, root, REQ, prefix=user_scope.INBOX_PREFIX)


def test_files_dir_inside_user_slot_allowed(root):
    p = root / "storage" / "inbox" / UID / "files" / "a.pdf"
    p.parent.mkdir()
    p.write_bytes(b"x")
    user_scope.enforce_user_scoped_prefix(p, root, REQ, prefix=user_scope.INBOX_PREFIX)


def test_enforce_files_prefix_denied_direct(root):
    for rel in (("storage", "files"), ("storage", "files", ".staging", "x.part"),
                ("storage", "FILES", "ab")):
        with pytest.raises(ValueError, match=DENIED):
            user_scope.enforce_files_prefix_denied(root.joinpath(*rel), root, REQ)
    ok = root / "storage" / "inbox" / UID / "ok.pdf"
    assert user_scope.enforce_files_prefix_denied(ok, root, REQ) is None


def test_enforce_files_prefix_denied_outside_root_silent(root, tmp_path):
    assert user_scope.enforce_files_prefix_denied(tmp_path / "elsewhere" / "x", root, REQ) is None


def test_unicode_normalisation_alias_refused(root):
    # NFD-decomposed spelling of an ASCII name is identical; fullwidth is not
    # an alias on a case-sensitive fs, but a combining-form 'files' must not
    # let a real files/ path through when NFC-equal.
    import unicodedata
    name = unicodedata.normalize("NFD", "files")
    with pytest.raises(ValueError, match=DENIED):
        user_scope.enforce_user_scoped_prefix(
            root / "storage" / name / "ab" / "x.pdf", root, REQ,
            prefix=user_scope.INBOX_PREFIX,
        )


def test_files_prefix_not_in_scoped_or_readable_lists():
    assert user_scope.FILES_PREFIX == ("storage", "files")
    assert "FILES_PREFIX" in user_scope.__all__
    assert user_scope.FILES_PREFIX not in user_scope.USER_SCOPED_PREFIXES
    assert user_scope.FILES_PREFIX not in user_scope.READABLE_PREFIXES


def test_promote_nested_storage_marker_refused(root):
    # a second ``storage/`` marker inside the user's slot: the LAST marker wins
    # (``_rel_under_storage``), so the tail is ``files/ab/cd/<sha>.pdf`` - main
    # judges it only as "escapes the tmp slot"; the new check names the store.
    res = user_scope.promote_to_outbox(
        src=f"storage/tmp/{UID}/storage/files/ab/cd/{SHA}.pdf", storage_root=_storage(root),
        user_id=UID, task_id="t1", max_bytes=10**6,
    )
    assert res["ok"] is False
    assert PROMOTE_REASON in res["reason"], res
    assert _no_outbox_writes(root)
