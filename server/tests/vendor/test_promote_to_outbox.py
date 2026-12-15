# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""V.119 — promote_to_outbox security + behaviour matrix (stdlib-only)."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from it_support._vendor.user_scope import promote_to_outbox  # noqa: E402

_USER = "4b045fdf-f700-48da-b3b6-c8bdf4ec51ed"
_OTHER = "11111111-2222-3333-4444-555555555555"
_TASK = "abcdef00-0000-0000-0000-000000000001"
_MAX = 50 * 1024 * 1024

# Minimal valid-magic payloads.
_MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\x00" * 200
_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
_ZIP = b"PK\x03\x04" + b"\x00" * 64
_CSV = "a,b,c\n1,2,3\nимя,значение,42\n".encode("utf-8")


def _storage(tmp_path: Path) -> Path:
    root = tmp_path / "storage"
    (root / "tmp" / _USER).mkdir(parents=True)
    (root / "tmp" / _OTHER).mkdir(parents=True)
    return root


def _put(root: Path, user: str, name: str, data: bytes) -> Path:
    p = root / "tmp" / user / name
    p.write_bytes(data)
    return p


# --- happy paths ------------------------------------------------------------


def test_happy_audio_promoted(tmp_path: Path):
    root = _storage(tmp_path)
    src = _put(root, _USER, "rec.mp3", _MP3)
    res = promote_to_outbox(src=str(src), storage_root=root, user_id=_USER, task_id=_TASK, max_bytes=_MAX, original_name="recording.mp3")
    assert res["ok"] is True, res
    out = Path(res["outbox_path"])
    assert out.parent == root / "outbox" / _USER / _TASK
    assert out.read_bytes() == _MP3
    # collision-safe name: <stem>_<hash8>.mp3
    h8 = hashlib.sha256(_MP3).hexdigest()[:8]
    assert out.name == f"recording_{h8}.mp3"


def test_rebase_from_projects_mount(tmp_path: Path):
    # src carries another container's /projects/<N>/storage/... prefix.
    root = _storage(tmp_path)
    _put(root, _USER, "x.png", _PNG)
    foreign = f"/projects/1003/storage/tmp/{_USER}/x.png"
    res = promote_to_outbox(src=foreign, storage_root=root, user_id=_USER, task_id=_TASK, max_bytes=_MAX)
    assert res["ok"] is True, res
    assert Path(res["outbox_path"]).read_bytes() == _PNG


def test_office_and_csv_allowed(tmp_path: Path):
    root = _storage(tmp_path)
    s1 = _put(root, _USER, "d.docx", _ZIP)
    s2 = _put(root, _USER, "t.csv", _CSV)
    assert promote_to_outbox(src=str(s1), storage_root=root, user_id=_USER, task_id=_TASK, max_bytes=_MAX)["ok"]
    assert promote_to_outbox(src=str(s2), storage_root=root, user_id=_USER, task_id=_TASK, max_bytes=_MAX)["ok"]


def test_sha256_match_ok(tmp_path: Path):
    root = _storage(tmp_path)
    src = _put(root, _USER, "rec.mp3", _MP3)
    res = promote_to_outbox(src=str(src), storage_root=root, user_id=_USER, task_id=_TASK, max_bytes=_MAX,
                            declared_sha256=hashlib.sha256(_MP3).hexdigest())
    assert res["ok"] is True, res


def test_collision_distinct_names(tmp_path: Path):
    root = _storage(tmp_path)
    a = _put(root, _USER, "a.mp3", _MP3)
    b = _put(root, _USER, "b.mp3", _MP3 + b"\x01")  # different content, same original_name
    ra = promote_to_outbox(src=str(a), storage_root=root, user_id=_USER, task_id=_TASK, max_bytes=_MAX, original_name="same.mp3")
    rb = promote_to_outbox(src=str(b), storage_root=root, user_id=_USER, task_id=_TASK, max_bytes=_MAX, original_name="same.mp3")
    assert ra["ok"] and rb["ok"]
    assert ra["outbox_path"] != rb["outbox_path"]  # hash differs


# --- security rejections ----------------------------------------------------


def test_traversal_rejected(tmp_path: Path):
    root = _storage(tmp_path)
    _put(root, _OTHER, "secret.mp3", _MP3)
    # ../<other>/secret.mp3 relative to the user's tmp slot.
    src = f"/storage/tmp/{_USER}/../{_OTHER}/secret.mp3"
    res = promote_to_outbox(src=src, storage_root=root, user_id=_USER, task_id=_TASK, max_bytes=_MAX)
    assert res["ok"] is False and "escapes" in res["reason"]


def test_symlink_escape_rejected(tmp_path: Path):
    root = _storage(tmp_path)
    outside = tmp_path / "outside.mp3"
    outside.write_bytes(_MP3)
    link = root / "tmp" / _USER / "link.mp3"
    os.symlink(outside, link)
    res = promote_to_outbox(src=str(link), storage_root=root, user_id=_USER, task_id=_TASK, max_bytes=_MAX)
    assert res["ok"] is False and "escapes" in res["reason"]


def test_cross_user_rejected(tmp_path: Path):
    root = _storage(tmp_path)
    src = _put(root, _OTHER, "other.mp3", _MP3)
    res = promote_to_outbox(src=str(src), storage_root=root, user_id=_USER, task_id=_TASK, max_bytes=_MAX)
    assert res["ok"] is False and "escapes" in res["reason"]


def test_oversize_rejected(tmp_path: Path):
    root = _storage(tmp_path)
    src = _put(root, _USER, "big.mp3", _MP3)
    res = promote_to_outbox(src=str(src), storage_root=root, user_id=_USER, task_id=_TASK, max_bytes=10)
    assert res["ok"] is False and "max_bytes" in res["reason"]


def test_zero_byte_rejected(tmp_path: Path):
    root = _storage(tmp_path)
    src = _put(root, _USER, "empty.mp3", b"")
    res = promote_to_outbox(src=str(src), storage_root=root, user_id=_USER, task_id=_TASK, max_bytes=_MAX)
    assert res["ok"] is False and "0-byte" in res["reason"]


def test_mime_spoof_rejected(tmp_path: Path):
    # ELF bytes mislabeled .png — no allowed family signature.
    root = _storage(tmp_path)
    src = _put(root, _USER, "evil.png", b"\x7fELF\x02\x01\x01" + b"\x00" * 64)
    res = promote_to_outbox(src=str(src), storage_root=root, user_id=_USER, task_id=_TASK, max_bytes=_MAX)
    assert res["ok"] is False and "family not allowed" in res["reason"]


def test_binary_mislabeled_text_rejected(tmp_path: Path):
    # Leading 0x00 (not 0xFF) so it can't match the MPEG frame-sync; invalid
    # UTF-8 (0x80 continuation w/o lead) so the text fallback rejects it.
    root = _storage(tmp_path)
    src = _put(root, _USER, "fake.csv", b"\x00\x01\x02\x03\x80\x81")
    res = promote_to_outbox(src=str(src), storage_root=root, user_id=_USER, task_id=_TASK, max_bytes=_MAX)
    assert res["ok"] is False and "family not allowed" in res["reason"]


def test_sha256_mismatch_rejected(tmp_path: Path):
    root = _storage(tmp_path)
    src = _put(root, _USER, "rec.mp3", _MP3)
    res = promote_to_outbox(src=str(src), storage_root=root, user_id=_USER, task_id=_TASK, max_bytes=_MAX,
                            declared_sha256="deadbeef" * 8)
    assert res["ok"] is False and "sha256 mismatch" in res["reason"]
    # rejected copy must NOT linger in outbox
    assert not list((root / "outbox" / _USER / _TASK).glob("*.mp3"))


def test_bad_user_id_rejected(tmp_path: Path):
    root = _storage(tmp_path)
    src = _put(root, _USER, "rec.mp3", _MP3)
    res = promote_to_outbox(src=str(src), storage_root=root, user_id="not-a-uuid", task_id=_TASK, max_bytes=_MAX)
    assert res["ok"] is False and "UUID" in res["reason"]


def test_bad_task_id_rejected(tmp_path: Path):
    root = _storage(tmp_path)
    src = _put(root, _USER, "rec.mp3", _MP3)
    res = promote_to_outbox(src=str(src), storage_root=root, user_id=_USER, task_id="a/b", max_bytes=_MAX)
    assert res["ok"] is False and "task_id" in res["reason"]


def test_missing_src_rejected(tmp_path: Path):
    root = _storage(tmp_path)
    res = promote_to_outbox(src=f"/storage/tmp/{_USER}/ghost.mp3", storage_root=root, user_id=_USER, task_id=_TASK, max_bytes=_MAX)
    assert res["ok"] is False and "resolve" in res["reason"]


def test_no_storage_marker_rejected(tmp_path: Path):
    root = _storage(tmp_path)
    res = promote_to_outbox(src="/etc/passwd", storage_root=root, user_id=_USER, task_id=_TASK, max_bytes=_MAX)
    assert res["ok"] is False
    # actionable: says the src is not a storage path and what to do for a remote file
    assert "not a storage path" in res["reason"]
    assert "download it to storage" in res["reason"] and "remote host" in res["reason"]
    assert "no storage/ marker" not in res["reason"]


# --- review-hardening regressions (V.119 adversarial review) ----------------

import struct  # noqa: E402


def test_family_ext_mismatch_rejected(tmp_path: Path):
    # ZIP/OOXML bytes (PK) named report.pdf must be rejected (anti-spoofing),
    # not silently delivered as a .pdf.
    root = _storage(tmp_path)
    src = _put(root, _USER, "report.pdf", _ZIP)
    res = promote_to_outbox(src=str(src), storage_root=root, user_id=_USER, task_id=_TASK, max_bytes=_MAX)
    assert res["ok"] is False and "does not match extension" in res["reason"]


def test_office_ext_with_zip_bytes_ok(tmp_path: Path):
    # Same PK bytes named .docx is consistent (office) → allowed.
    root = _storage(tmp_path)
    src = _put(root, _USER, "d.docx", _ZIP + b"\x00" * 64)
    assert promote_to_outbox(src=str(src), storage_root=root, user_id=_USER, task_id=_TASK, max_bytes=_MAX)["ok"]


def test_valid_bmp_with_correct_size_ok(tmp_path: Path):
    root = _storage(tmp_path)
    n = 256
    body = b"BM" + struct.pack("<I", n) + b"\x00" * (n - 6)
    src = _put(root, _USER, "img.bmp", body)
    res = promote_to_outbox(src=str(src), storage_root=root, user_id=_USER, task_id=_TASK, max_bytes=_MAX)
    assert res["ok"] is True, res


def test_bm_prefixed_text_spoof_rejected(tmp_path: Path):
    # "BM..." plaintext (wrong size field) must NOT pass as an image.
    root = _storage(tmp_path)
    src = _put(root, _USER, "fake.bmp", b"BM this is just text pretending to be a bitmap " + b"x" * 40)
    res = promote_to_outbox(src=str(src), storage_root=root, user_id=_USER, task_id=_TASK, max_bytes=_MAX)
    assert res["ok"] is False and "family not allowed" in res["reason"]


def test_utf8_text_split_codepoint_at_head_boundary_ok(tmp_path: Path):
    # 63 ASCII bytes + a 2-byte codepoint straddling the 64-byte sniff window,
    # then more text so the file is >64 bytes. Must promote (incremental decode).
    root = _storage(tmp_path)
    body = b"a" * 63 + "é".encode("utf-8") + ", остальное содержимое строки\n".encode("utf-8")
    assert len(body) > 64
    src = _put(root, _USER, "doc.csv", body)
    res = promote_to_outbox(src=str(src), storage_root=root, user_id=_USER, task_id=_TASK, max_bytes=_MAX)
    assert res["ok"] is True, res


def test_mpeg25_frame_sync_mp3_ok(tmp_path: Path):
    # Live Asterisk telephony recordings begin 0xff 0xe3 (MPEG-2.5 Layer III),
    # NOT the 0xff 0xfb the first magic table covered — must promote as audio.
    root = _storage(tmp_path)
    body = b"\xff\xe3\x48\xc4" + b"\x00" * 200
    src = _put(root, _USER, "rec.mp3", body)
    res = promote_to_outbox(src=str(src), storage_root=root, user_id=_USER, task_id=_TASK, max_bytes=_MAX)
    assert res["ok"] is True, res


def test_jpeg_still_classified_image(tmp_path: Path):
    # Guard: 0xff 0xd8 (JPEG) must NOT be swallowed by the new MP3 frame-sync
    # mask (0xd8 & 0xe0 == 0xc0 != 0xe0).
    root = _storage(tmp_path)
    body = b"\xff\xd8\xff\xe0" + b"\x00" * 64
    src = _put(root, _USER, "photo.jpg", body)
    res = promote_to_outbox(src=str(src), storage_root=root, user_id=_USER, task_id=_TASK, max_bytes=_MAX)
    assert res["ok"] is True, res
