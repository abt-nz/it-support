# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Regenerates tests/vectors/*.json (deterministic). The Go tests read the same files for parity.
Run (from server/): PYTHONPATH=src python tests/gen_vectors.py"""
from __future__ import annotations

import base64
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat  # noqa: E402

from it_support import frames, picture_late, screen_errors  # noqa: E402
from it_support.pop import pop_message  # noqa: E402


def pop_vectors() -> dict:
    seed = bytes(range(32))
    sk = Ed25519PrivateKey.from_private_bytes(seed)
    nonce = bytes(range(100, 132))
    cases = []
    for pc_id, project in (("pc_abcdefghijklmnopqrstuvwxyz", "1901"), ("pc_234567abcdefghijklmnopqrst", "0")):
        msg = pop_message(nonce, pc_id, project)
        cases.append({"pc_id": pc_id, "project_num": project, "message_hex": msg.hex(), "sig_b64": base64.b64encode(sk.sign(msg)).decode()})
    return {
        "doc": "PoP v1: sig = ed25519(seed) over 'abt-support-pop-v1:' || nonce || utf8(pc_id) || 0x0A || utf8(project_num)",
        "seed_hex": seed.hex(),
        "pubkey_b64": base64.b64encode(sk.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode(),
        "nonce_b64": base64.b64encode(nonce).decode(),
        "cases": cases,
    }


def frame_vectors() -> dict:
    tile = frames.encode_tile(frames.Tile(3, 1, 0x01020304, 1, 2, 64, 64, 1920, 1080, b"\xff\xd8\xff\xd9"))
    tile_stream = frames.encode_tile(frames.Tile(3, 1, 0x01020304, 1, 2, 64, 64, 1920, 1080, b"\xff\xd8\xff\xd9", 7))
    tid = "00112233-4455-6677-8899-aabbccddeeff"
    chunk = frames.encode_chunk(tid, 262144, b"abc", True)
    return {
        "doc": "big-endian binary frames, PROTOCOL.md section B",
        "screen_tile": {"flags": 3, "monitor": 1, "seq": 0x01020304, "x": 1, "y": 2, "w": 64, "h": 64, "screen_w": 1920, "screen_h": 1080,
                        "jpeg_hex": "ffd8ffd9", "frame_hex": tile.hex()},
        "screen_tile_stream": {"flags": 3, "monitor": 1, "stream": 7, "seq": 0x01020304, "x": 1, "y": 2, "w": 64, "h": 64, "screen_w": 1920,
                               "screen_h": 1080, "jpeg_hex": "ffd8ffd9", "frame_hex": tile_stream.hex()},
        "chunk": {"transfer_id": tid, "offset": 262144, "last": True, "data_hex": b"abc".hex(), "frame_hex": chunk.hex()},
    }


def screen_error_vectors() -> dict:
    return {
        "doc": "D->R screen_error: the codes, the steps of each and the largest errno, PROTOCOL.md section A",
        "errno_max": screen_errors.ERRNO_MAX,
        "steps": {code: list(steps) for code, steps in screen_errors.STEPS.items()},
    }


def picture_late_vectors() -> dict:
    def message(**change) -> dict:
        m = {"t": picture_late.FEATURE, "session_id": "s_0123456789abcdef0123", "age_ms": 12400, "dropped": 3, **change}
        return {k: v for k, v in m.items() if v is not ...}

    accepted = {
        "late": {},
        "just_late": {"age_ms": 5001, "dropped": 0},
        "over": {"age_ms": 0},
        "largest": {"age_ms": picture_late.AGE_MAX_MS, "dropped": picture_late.DROPPED_MAX},
    }
    refused = {}
    for field, top in (("age_ms", picture_late.AGE_MAX_MS), ("dropped", picture_late.DROPPED_MAX)):
        for name, value in (("missing", ...), ("null", None), ("bool", True), ("float", 1.5), ("whole_float", 5001.0),
                            ("string", "5001"), ("list", [5001]), ("negative", -1), ("too_large", top + 1)):
            refused[f"{field}_{name}"] = {field: value}
    return {
        "doc": "D->R picture_late: reports the relay takes and reports it refuses, PROTOCOL.md section A",
        "age_max_ms": picture_late.AGE_MAX_MS,
        "dropped_max": picture_late.DROPPED_MAX,
        "accepted": [{"name": name, "message": message(**change)} for name, change in accepted.items()],
        "refused": [{"name": name, "message": message(**change)} for name, change in refused.items()],
    }


def main() -> None:
    (HERE / "vectors").mkdir(exist_ok=True)
    (HERE / "vectors" / "pop_v1.json").write_text(json.dumps(pop_vectors(), indent=2) + "\n")
    (HERE / "vectors" / "frames_v1.json").write_text(json.dumps(frame_vectors(), indent=2) + "\n")
    (HERE / "vectors" / "screen_errors_v1.json").write_text(json.dumps(screen_error_vectors(), indent=2) + "\n")
    (HERE / "vectors" / "picture_late_v1.json").write_text(json.dumps(picture_late_vectors(), indent=2) + "\n")


if __name__ == "__main__":
    main()
