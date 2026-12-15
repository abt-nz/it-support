# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""``remap_storage_root_path``: the absolute spelling
``/storage/<...>`` maps to the relative ``storage/<...>``.
Only an ABSOLUTE path whose FIRST segment is exactly ``storage`` matches; the
caller still joins to project_root and runs resolve+_inside+scope checks.
"""
from __future__ import annotations


import pytest

from it_support._vendor.user_scope import remap_storage_root_path  # noqa: E402

_REL = "storage/outbox/u/t/f_edited.xlsx"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("/storage/outbox/u/t/f_edited.xlsx", _REL),
        ("/storage/inbox/u/f.pdf", "storage/inbox/u/f.pdf"),
        ("  /storage/outbox/u/t/f.xlsx  ", "storage/outbox/u/t/f.xlsx"),
        ("/storage/outbox/u/t/Счёт № 47.pdf", "storage/outbox/u/t/Счёт № 47.pdf"),
        # unchanged: relative, other roots, near-misses
        (_REL, _REL),
        ("/home/u/storage/outbox/u/t/f.xlsx", "/home/u/storage/outbox/u/t/f.xlsx"),
        ("/srv/app/storage/x", "/srv/app/storage/x"),
        ("/storagefoo/x", "/storagefoo/x"),
        ("/storage", "/storage"),
        ("/data/storage/x", "/data/storage/x"),
        ("storage", "storage"),
        ("", ""),
    ],
)
def test_remap_table(raw: str, expected: str):
    assert remap_storage_root_path(raw) == expected


def test_remap_bare_mount_root_with_slash_gains_no_reach():
    assert remap_storage_root_path("/storage/") in ("/storage/", "storage/")


def test_remap_none_is_safe():
    assert remap_storage_root_path(None) in (None, "")  # type: ignore[arg-type]


def test_remap_does_not_strip_dotdot():
    # traversal is the caller's resolve()+_inside job; the helper must not
    # normalise it away (that would hide the escape from the guard).
    assert remap_storage_root_path("/storage/../etc/passwd") == "storage/../etc/passwd"


def test_remap_double_slash_never_matches_other_root():
    assert remap_storage_root_path("//storage/x") in ("//storage/x", "storage/x")
