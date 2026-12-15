# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""V.342 — adopt_outbox_file security + behaviour matrix (stdlib-only).

Sibling of ``test_promote_to_outbox``: same fixtures, same verdict contract.
This door serves the file an MCP writer ALREADY placed in the operator's
outbox (``outbox.auto_outbox_path``) — no copy, operator-scoped, not
task-scoped.
"""
from __future__ import annotations

from pathlib import Path

from it_support._vendor.user_scope import adopt_outbox_file, claims_outbox_scope  # noqa: E402

_USER = "4b045fdf-f700-48da-b3b6-c8bdf4ec51ed"
_OTHER = "11111111-2222-3333-4444-555555555555"
_TASK = "abcdef00-0000-0000-0000-000000000001"
_MAX = 50 * 1024 * 1024

_PDF = b"%PDF-1.7\n" + b"\x00" * 200
_ZIP = b"PK\x03\x04" + b"\x00" * 64


def _storage(tmp_path: Path) -> Path:
    root = tmp_path / "storage"
    (root / "outbox" / _USER / _TASK).mkdir(parents=True)
    (root / "outbox" / _OTHER / _TASK).mkdir(parents=True)
    (root / "tmp" / _USER).mkdir(parents=True)
    return root


def _put(root: Path, user: str, name: str, data: bytes, *, task: str = _TASK) -> Path:
    p = root / "outbox" / user / task / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


# --- routing predicate ------------------------------------------------------


def test_claims_outbox_scope_recognises_both_mount_forms():
    assert claims_outbox_scope(f"storage/outbox/{_USER}/{_TASK}/a.pdf")
    assert claims_outbox_scope(f"/projects/1002/storage/outbox/{_USER}/{_TASK}/a.pdf")


def test_claims_outbox_scope_false_for_tmp_and_prose():
    assert not claims_outbox_scope(f"/storage/tmp/{_USER}/a.pdf")
    assert not claims_outbox_scope("/etc/passwd")
    assert not claims_outbox_scope("")


# --- happy paths ------------------------------------------------------------


def test_happy_pdf_adopted_in_place(tmp_path: Path):
    root = _storage(tmp_path)
    src = _put(root, _USER, "invoice_3.pdf", _PDF)
    res = adopt_outbox_file(src=str(src), storage_root=root, user_id=_USER, max_bytes=_MAX)
    assert res["ok"] is True, res
    assert res["outbox_path"] == str(src)          # no second copy
    assert len(list((root / "outbox" / _USER / _TASK).iterdir())) == 1


def test_storage_relative_form_rebases_onto_storage_root(tmp_path: Path):
    root = _storage(tmp_path)
    _put(root, _USER, "invoice_3.pdf", _PDF)
    res = adopt_outbox_file(
        src=f"/projects/1002/storage/outbox/{_USER}/{_TASK}/invoice_3.pdf",
        storage_root=root, user_id=_USER, max_bytes=_MAX,
    )
    assert res["ok"] is True, res


def test_another_task_of_the_same_operator_is_accepted(tmp_path: Path):
    # Operator-scoped, NOT task-scoped: the outbox <task> segment is whatever
    # X-It-Support-Task-Id the writing MCP saw, and that header carries two id
    # namespaces (see the docstring / tool_memory._outbox_path_in_scope).
    root = _storage(tmp_path)
    src = _put(root, _USER, "older.pdf", _PDF, task="99999999-0000-0000-0000-000000000009")
    assert adopt_outbox_file(src=str(src), storage_root=root, user_id=_USER, max_bytes=_MAX)["ok"]


# --- refusals ---------------------------------------------------------------


def test_cross_user_outbox_rejected(tmp_path: Path):
    root = _storage(tmp_path)
    src = _put(root, _OTHER, "secret.pdf", _PDF)
    res = adopt_outbox_file(src=str(src), storage_root=root, user_id=_USER, max_bytes=_MAX)
    assert res["ok"] is False and "escapes the operator's outbox" in res["reason"]


def test_traversal_out_of_outbox_rejected(tmp_path: Path):
    root = _storage(tmp_path)
    (root / "tmp" / _USER / "loot.pdf").write_bytes(_PDF)
    res = adopt_outbox_file(
        src=f"storage/outbox/{_USER}/{_TASK}/../../../tmp/{_USER}/loot.pdf",
        storage_root=root, user_id=_USER, max_bytes=_MAX,
    )
    assert res["ok"] is False and "escapes the operator's outbox" in res["reason"]


def test_symlink_out_of_outbox_rejected(tmp_path: Path):
    root = _storage(tmp_path)
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(_PDF)
    link = root / "outbox" / _USER / _TASK / "link.pdf"
    link.symlink_to(outside)
    res = adopt_outbox_file(src=str(link), storage_root=root, user_id=_USER, max_bytes=_MAX)
    assert res["ok"] is False and "escapes the operator's outbox" in res["reason"]


def test_file_directly_under_user_dir_rejected_for_depth(tmp_path: Path):
    root = _storage(tmp_path)
    src = root / "outbox" / _USER / "loose.pdf"
    src.write_bytes(_PDF)
    res = adopt_outbox_file(src=str(src), storage_root=root, user_id=_USER, max_bytes=_MAX)
    assert res["ok"] is False and "<user>/<task>/<file>" in res["reason"]


def test_missing_file_rejected(tmp_path: Path):
    root = _storage(tmp_path)
    res = adopt_outbox_file(
        src=f"storage/outbox/{_USER}/{_TASK}/nope.pdf",
        storage_root=root, user_id=_USER, max_bytes=_MAX,
    )
    assert res["ok"] is False and "does not resolve" in res["reason"]


def test_directory_rejected(tmp_path: Path):
    root = _storage(tmp_path)
    d = root / "outbox" / _USER / _TASK / "sub"
    d.mkdir()
    res = adopt_outbox_file(src=str(d), storage_root=root, user_id=_USER, max_bytes=_MAX)
    assert res["ok"] is False and "regular file" in res["reason"]


def test_zero_byte_rejected(tmp_path: Path):
    root = _storage(tmp_path)
    src = _put(root, _USER, "empty.pdf", b"")
    res = adopt_outbox_file(src=str(src), storage_root=root, user_id=_USER, max_bytes=_MAX)
    assert res["ok"] is False and "0-byte" in res["reason"]


def test_oversize_rejected(tmp_path: Path):
    root = _storage(tmp_path)
    src = _put(root, _USER, "big.pdf", _PDF)
    res = adopt_outbox_file(src=str(src), storage_root=root, user_id=_USER, max_bytes=16)
    assert res["ok"] is False and "max_bytes" in res["reason"]


def test_extension_spoof_rejected(tmp_path: Path):
    # Same media policy as the promote door: ZIP bytes named .pdf are refused.
    root = _storage(tmp_path)
    src = _put(root, _USER, "report.pdf", _ZIP)
    res = adopt_outbox_file(src=str(src), storage_root=root, user_id=_USER, max_bytes=_MAX)
    assert res["ok"] is False and "does not match extension" in res["reason"]


def test_non_canonical_user_id_rejected(tmp_path: Path):
    root = _storage(tmp_path)
    src = _put(root, _USER, "invoice_3.pdf", _PDF)
    res = adopt_outbox_file(src=str(src), storage_root=root, user_id="not-a-uuid", max_bytes=_MAX)
    assert res["ok"] is False and "canonical UUID" in res["reason"]


def test_no_storage_marker_rejected(tmp_path: Path):
    root = _storage(tmp_path)
    res = adopt_outbox_file(src="/etc/passwd", storage_root=root, user_id=_USER, max_bytes=_MAX)
    assert res["ok"] is False and "not a storage path" in res["reason"]
