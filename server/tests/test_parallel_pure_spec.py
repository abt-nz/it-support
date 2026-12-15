# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Parallel sessions (feature `multi_session`), the pure parts, written from the spec of PR2:
`targets.place` (join / new / refuse among a PC's running sessions), `targets.sessions_json`, the stream numbers (`tunnel.next_stream`)
and the SCREEN_TILE stream byte (header byte 3) with its shared vector `screen_tile_stream`."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip("cryptography")
pytest.importorskip("PIL")

from it_support import frames, targets  # noqa: E402
from it_support.targets import Target, TargetError  # noqa: E402
from it_support import tunnel  # noqa: E402

HERE = Path(__file__).resolve().parent

SID_A = "S-1-5-21-1-1-1-1001"
SID_B = "S-1-5-21-1-1-1-1002"
RUN_A = {"win_session": 2, "sid": SID_A, "login": "EXAMPLE\\a"}
RUN_B = {"win_session": 3, "sid": SID_B, "login": "EXAMPLE\\b"}
RUN_A2 = {"win_session": 4, "sid": SID_A, "login": "EXAMPLE\\a"}  # the same user in a second Windows session


def spec_a(**kw):
    return Target(sid=SID_A, label="A", **kw)


def spec_b(**kw):
    return Target(sid=SID_B, label="B", **kw)


# ------------------------------------------------------------------ place()

@pytest.mark.parametrize("spec", [None, spec_a()])
@pytest.mark.parametrize("multi", [True, False])
def test_place_with_nothing_running_is_a_new_session(spec, multi):
    assert targets.place(spec, [], multi) is None


@pytest.mark.parametrize("multi", [True, False])
def test_place_untargeted_with_one_running_session_joins_it_whoever_it_is(multi):
    assert targets.place(None, [RUN_B], multi) == 0
    assert targets.place(None, [None], multi) == 0  # a session with no known target too


@pytest.mark.parametrize("multi", [True, False])
def test_place_untargeted_with_several_running_is_target_required(multi):
    with pytest.raises(TargetError) as e:
        targets.place(None, [RUN_A, RUN_B], multi)
    assert e.value.code == "target_required"


def test_place_spec_matching_one_of_two_gives_its_index():
    assert targets.place(spec_a(), [RUN_A, RUN_B], True) == 0
    assert targets.place(spec_b(), [RUN_A, RUN_B], True) == 1
    assert targets.place(Target(login="EXAMPLE\\b", label="b"), [RUN_A, RUN_B], True) == 1
    assert targets.place(Target(login="b", label="b"), [RUN_A, RUN_B], True) == 1


def test_place_a_spec_matching_two_sessions_is_target_ambiguous():
    # one SID logged on in two Windows sessions, both with a support session
    with pytest.raises(TargetError) as e:
        targets.place(spec_a(), [RUN_A, RUN_A2], True)
    assert e.value.code == "target_ambiguous"
    with pytest.raises(TargetError) as e:
        targets.place(spec_a(), [RUN_A, RUN_B, RUN_A2], False)
    assert e.value.code == "target_ambiguous"


def test_place_win_session_picks_the_matching_one_only():
    assert targets.place(spec_a(win_session=4), [RUN_A, RUN_A2], True) == 1
    assert targets.place(spec_a(win_session=2), [RUN_A, RUN_A2], True) == 0
    assert targets.place(Target(win_session=3, label="ws3"), [RUN_A, RUN_B], True) == 1


def test_place_no_hit_on_a_multi_session_tunnel_is_a_new_parallel_session():
    assert targets.place(spec_b(), [RUN_A], True) is None
    assert targets.place(spec_a(win_session=9), [RUN_A], True) is None  # right user, another Windows session


def test_place_no_hit_without_multi_session_is_busy_other_user():
    with pytest.raises(TargetError) as e:
        targets.place(spec_b(), [RUN_A], False)
    assert e.value.code == "busy_other_user"


@pytest.mark.parametrize("multi", [True, False])
def test_place_a_running_session_without_a_target_never_matches_a_spec(multi):
    for spec in (spec_a(), Target(login="EXAMPLE\\a", label="a"), Target(win_session=2, label="ws2")):
        if multi:
            assert targets.place(spec, [None], True) is None
        else:
            with pytest.raises(TargetError) as e:
                targets.place(spec, [None], False)
            assert e.value.code == "busy_other_user"


def test_place_unknown_entry_does_not_hide_a_real_hit():
    assert targets.place(spec_b(), [None, RUN_B], True) == 1


def test_place_does_not_mutate_its_inputs():
    running = [dict(RUN_A), dict(RUN_B)]
    before = json.dumps(running)
    targets.place(spec_b(), running, True)
    assert json.dumps(running) == before


# ------------------------------------------------------------------ sessions_json()

def test_sessions_json_shape_is_compact_unicode_and_ordered():
    items = [
        {"session_id": "s_1", "state": "active", "login": "EXAMPLE\\a", "sid": SID_A, "win_session": 2, "operators": ["Алиса", "Bob"]},
        {"session_id": "s_2", "state": "pending_consent", "login": None, "sid": None, "win_session": 3, "operators": []},
    ]
    out = targets.sessions_json(items)
    assert " " not in out.replace("Алиса", "").replace("Bob", "")  # compact separators
    assert "Алиса" in out  # not escaped
    parsed = json.loads(out)
    assert [p["session_id"] for p in parsed] == ["s_1", "s_2"]
    assert set(parsed[0]) == {"session_id", "state", "login", "sid", "win_session", "operators"}
    assert parsed[0]["operators"] == ["Алиса", "Bob"] and parsed[0]["win_session"] == 2 and parsed[0]["sid"] == SID_A
    assert parsed[1]["login"] is None and parsed[1]["sid"] is None and parsed[1]["operators"] == []


def test_sessions_json_empty_is_an_empty_list():
    assert targets.sessions_json([]) == "[]"


def test_multi_session_constant():
    assert targets.MULTI_SESSION == "multi_session"


# ------------------------------------------------------------------ stream numbers

def test_next_stream_starts_at_one_and_is_round_robin():
    assert tunnel.next_stream(0, set()) == 1
    assert tunnel.next_stream(1, set()) == 2
    assert tunnel.next_stream(254, set()) == 255


def test_next_stream_wraps_255_to_1_and_never_returns_zero():
    assert tunnel.next_stream(255, set()) == 1
    n, seen = 0, []
    for _ in range(600):
        n = tunnel.next_stream(n, set())
        seen.append(n)
    assert 0 not in seen and min(seen) == 1 and max(seen) == 255
    assert seen[:3] == [1, 2, 3] and seen[254] == 255 and seen[255] == 1


def test_next_stream_skips_the_numbers_in_use():
    assert tunnel.next_stream(0, {1, 2}) == 3
    assert tunnel.next_stream(254, {255}) == 1
    assert tunnel.next_stream(254, {255, 1, 2}) == 3
    assert tunnel.next_stream(5, {6}) == 7


def test_next_stream_accepts_a_dict_of_used_streams():
    assert tunnel.next_stream(0, {1: object(), 2: object()}) == 3


def test_next_stream_all_used_is_a_value_error():
    with pytest.raises(ValueError):
        tunnel.next_stream(0, set(range(1, 256)))
    assert tunnel.next_stream(0, set(range(1, 255))) == 255  # one free number is enough


def test_a_number_is_not_reused_right_after_it_was_released():
    n = tunnel.next_stream(0, set())  # 1, allocated and released at once
    assert tunnel.next_stream(n, set()) == 2


# ------------------------------------------------------------------ SCREEN_TILE stream byte

EXPECTED_STREAM_FRAME = "0103010701020304000100020040004007800438ffd8ffd9"


def test_tile_stream_vector_is_committed_and_matches_the_spec_byte_for_byte():
    on_disk = json.loads((HERE / "vectors" / "frames_v1.json").read_text())
    v = on_disk["screen_tile_stream"]
    assert v == {"flags": 3, "monitor": 1, "stream": 7, "seq": 16909060, "x": 1, "y": 2, "w": 64, "h": 64, "screen_w": 1920,
                 "screen_h": 1080, "jpeg_hex": "ffd8ffd9", "frame_hex": EXPECTED_STREAM_FRAME}
    raw = bytes.fromhex(v["frame_hex"])
    assert len(raw) == 24 and raw[0] == 1 and raw[3] == 7
    dec = frames.decode_tile(raw)
    assert (dec.flags, dec.monitor, dec.stream, dec.seq, dec.x, dec.y, dec.w, dec.h, dec.screen_w, dec.screen_h) == (3, 1, 7, 0x01020304, 1, 2, 64, 64, 1920, 1080)
    assert dec.jpeg == bytes.fromhex(v["jpeg_hex"])
    assert frames.encode_tile(dec) == raw


def test_the_old_tile_vector_is_unchanged_and_decodes_with_stream_zero():
    on_disk = json.loads((HERE / "vectors" / "frames_v1.json").read_text())
    t = on_disk["screen_tile"]
    assert "stream" not in t
    raw = bytes.fromhex(t["frame_hex"])
    assert raw[3] == 0
    dec = frames.decode_tile(raw)
    assert dec.stream == 0
    assert frames.encode_tile(dec) == raw


@pytest.mark.parametrize("stream", [0, 1, 7, 128, 255])
def test_encode_decode_roundtrips_the_stream(stream):
    t = frames.Tile(3, 1, 99, 4, 5, 6, 7, 800, 600, b"\xff\xd8\xff\xd9", stream)
    raw = frames.encode_tile(t)
    assert raw[3] == stream
    assert frames.decode_tile(raw).stream == stream


def test_tile_stream_is_the_last_field_and_defaults_to_zero():
    t = frames.Tile(3, 1, 99, 4, 5, 6, 7, 800, 600, b"\xff\xd8\xff\xd9")
    assert t.stream == 0 and frames.encode_tile(t)[3] == 0
    names = list(frames.Tile.__dataclass_fields__)
    assert names[-1] == "stream"


def test_the_stream_byte_changes_nothing_else_in_the_header():
    a = frames.encode_tile(frames.Tile(3, 1, 99, 4, 5, 6, 7, 800, 600, b"\xff\xd8\xff\xd9", 0))
    b = frames.encode_tile(frames.Tile(3, 1, 99, 4, 5, 6, 7, 800, 600, b"\xff\xd8\xff\xd9", 200))
    assert a[:3] == b[:3] and a[4:] == b[4:] and a[3] == 0 and b[3] == 200
