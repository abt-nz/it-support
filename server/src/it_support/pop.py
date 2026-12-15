# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Proof of possession (PROTOCOL.md §A handshake). Signed bytes:
``"abt-support-pop-v1:" || nonce || utf8(pc_id) || 0x0A || utf8(project_num)``."""
from __future__ import annotations

import base64
import binascii
import re

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

POP_PREFIX = b"abt-support-pop-v1:"
PC_ID_RE = re.compile(r"^pc_[a-z2-7]{26}$")


def pop_message(nonce: bytes, pc_id: str, project_num: str) -> bytes:
    return POP_PREFIX + nonce + pc_id.encode("utf-8") + b"\n" + project_num.encode("utf-8")


def b64d(value: str, *, length: int | None = None) -> bytes:
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError, TypeError):
        raise ValueError("invalid base64") from None
    if length is not None and len(raw) != length:
        raise ValueError("invalid length")
    return raw


def verify_pop(pubkey_b64: str, sig_b64: str, nonce: bytes, pc_id: str, project_num: str) -> bool:
    try:
        pub = Ed25519PublicKey.from_public_bytes(b64d(pubkey_b64, length=32))
        sig = b64d(sig_b64, length=64)
    except ValueError:
        return False
    try:
        pub.verify(sig, pop_message(nonce, pc_id, project_num))
    except InvalidSignature:
        return False
    return True
