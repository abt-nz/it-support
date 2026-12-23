# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Pure units: PoP vectors, binary frames, key chords, grid, MSI version, sqlite state."""
from __future__ import annotations

import base64
import json
import struct
import uuid
import zlib
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent

pytest.importorskip("cryptography")
pytest.importorskip("PIL")

from it_support import frames  # noqa: E402
import gen_vectors  # noqa: E402
from it_support import grid  # noqa: E402
from it_support import keys  # noqa: E402
from it_support.msi import msi_release_ab  # noqa: E402
from it_support.pop import PC_ID_RE, pop_message, verify_pop  # noqa: E402
from it_support.state import Store, new_pc_id, pcid8, safe_name  # noqa: E402


def test_pop_vectors_are_committed_and_verify():
    on_disk = json.loads((HERE / "vectors" / "pop_v1.json").read_text())
    assert on_disk == gen_vectors.pop_vectors(), "vectors drifted: run tests/gen_vectors.py (the daemon tests read the same file)"
    nonce = base64.b64decode(on_disk["nonce_b64"])
    for c in on_disk["cases"]:
        assert pop_message(nonce, c["pc_id"], c["project_num"]).hex() == c["message_hex"]
        assert c["message_hex"].startswith(b"abt-support-pop-v1:".hex())
        assert PC_ID_RE.match(c["pc_id"])
        assert verify_pop(on_disk["pubkey_b64"], c["sig_b64"], nonce, c["pc_id"], c["project_num"])
        assert not verify_pop(on_disk["pubkey_b64"], c["sig_b64"], nonce, c["pc_id"], c["project_num"] + "1")
        assert not verify_pop(on_disk["pubkey_b64"], c["sig_b64"], b"x" * 32, c["pc_id"], c["project_num"])
        assert not verify_pop("bad", c["sig_b64"], nonce, c["pc_id"], c["project_num"])
        assert not verify_pop(on_disk["pubkey_b64"], "bad", nonce, c["pc_id"], c["project_num"])


def test_workstation_domain_is_separated():
    assert pop_message(b"n" * 32, "pc_x", "1").startswith(b"abt-support-pop-v1:")


def test_frame_vectors_and_roundtrip():
    on_disk = json.loads((HERE / "vectors" / "frames_v1.json").read_text())
    assert on_disk == gen_vectors.frame_vectors()
    t = on_disk["screen_tile"]
    raw = bytes.fromhex(t["frame_hex"])
    assert len(raw) == 20 + 4 and raw[0] == 1
    dec = frames.decode_tile(raw)
    assert (dec.flags, dec.monitor, dec.seq, dec.x, dec.y, dec.w, dec.h, dec.screen_w, dec.screen_h) == (3, 1, 0x01020304, 1, 2, 64, 64, 1920, 1080)
    assert dec.keyframe and dec.eof and dec.jpeg == bytes.fromhex(t["jpeg_hex"])
    assert frames.encode_tile(dec) == raw
    c = on_disk["chunk"]
    craw = bytes.fromhex(c["frame_hex"])
    assert len(craw) == 28 + 3 and craw[0] == 2
    cd = frames.decode_chunk(craw)
    assert cd.last and cd.offset == 262144 and cd.data == b"abc" and cd.transfer_uuid == c["transfer_id"]
    assert cd.transfer_id == uuid.UUID(c["transfer_id"]).bytes


def test_frame_errors():
    with pytest.raises(frames.FrameError):
        frames.decode_tile(b"\x02" + bytes(30))
    with pytest.raises(frames.FrameError):
        frames.decode_tile(b"\x01" * 5)
    with pytest.raises(frames.FrameError):
        frames.decode_chunk(b"\x01" + bytes(40))
    with pytest.raises(frames.FrameError):
        frames.encode_chunk(str(uuid.uuid4()), 0, bytes(frames.CHUNK_MAX + 1), False)
    with pytest.raises(frames.FrameError):
        frames.decode_chunk(struct.pack(frames.CHUNK_FMT, 2, 0, 0, bytes(16), 0) + bytes(frames.CHUNK_MAX + 1))
    assert frames.kind(b"") == -1


def test_key_chords():
    ev = keys.chords_to_events("ctrl+c")
    assert [(e["code"], e["down"]) for e in ev] == [("ControlLeft", True), ("KeyC", True), ("KeyC", False), ("ControlLeft", False)]
    assert keys.chords_to_events("f5 enter 7 win+left")[0] == {"k": "key", "code": "F5", "down": True}
    assert [e["code"] for e in keys.chords_to_events(["alt+f4"]) if e["down"]] == ["AltLeft", "F4"]
    for bad in ("", "ctrl+alt+del", "ctrl+alt+delete", "bogus", "f13", "+", []):
        with pytest.raises(keys.KeyError_):
            keys.chords_to_events(bad)


def test_grid_cells():
    g = grid.make_grid(1920, 1080)
    assert g == {"cols": 16, "rows": 9, "cell_w": 120, "cell_h": 120}
    assert grid.make_grid(7680, 4320)["cols"] <= 26
    assert grid.col_label(0) == "A" and grid.col_label(25) == "Z" and grid.col_label(26) == "AA"
    assert grid.cell_center("A1", g) == (60, 60)
    assert grid.cell_center("c7", g) == (2 * 120 + 60, 6 * 120 + 60)
    assert grid.cell_center("P9", g, (100, 50)) == (100 + 15 * 120 + 60, 50 + 8 * 120 + 60)
    for bad in ("Q1", "A0", "A10", "11", "", "A-1", "AAA1"):
        with pytest.raises(ValueError):
            grid.cell_center(bad, g)


def test_msi_release_ab():
    assert msi_release_ab("261101-20261110-abc1234") == (26, 11)
    assert msi_release_ab("3.4.5") == (3, 4)
    assert msi_release_ab("weird") == (1, 0) and msi_release_ab("") == (1, 0)


def test_msi_product_version_grows_strictly(tmp_path):
    s = Store(tmp_path / "v.sqlite3")
    seen = []
    for ab in [(26, 11), (26, 11), (26, 11), (26, 12), (1, 0), (26, 12)]:  # same-day rebuilds, key rotation, a lower release
        seen.append(tuple(int(x) for x in s.next_msi_version(*ab).split(".")))
    assert seen == sorted(seen) and len(set(seen)) == len(seen)
    assert seen[0] == (26, 11, 1) and seen[2] == (26, 11, 3) and seen[3] == (26, 12, 4)
    assert seen[4][:2] == (26, 12)  # never lower than an earlier build, or Windows Installer sees a downgrade
    s.close()
    s2 = Store(tmp_path / "v.sqlite3")
    assert s2.next_msi_version(26, 12) == "26.12.7"  # the counter survives a relay restart
    s2._set_meta("msi_build", "65535")
    with pytest.raises(ValueError):
        s2.next_msi_version(26, 12)


def test_enroll_refuses_a_different_pubkey_for_an_active_pc(tmp_path):
    s = Store(tmp_path / "e.sqlite3")
    kw = dict(machine_id="m", hostname="H", os_info={}, version="v", ip="1.1.1.1")
    pc, err = s.enroll(pubkey="key-A", **kw)
    assert err is None
    assert s.enroll(pubkey="key-A", **kw) == (pc, None)  # the same device key: idempotent
    assert s.enroll(pubkey="key-B", **kw) == (pc, "pc_exists")
    assert s.pc(pc)["pubkey"] == "key-A"  # nothing was replaced
    s.revoke(pc)
    assert s.enroll(pubkey="key-B", **kw) == (pc, "revoked")
    s.rotate_key()
    assert s.enroll(pubkey="key-B", **kw) == (pc, None) and s.pc(pc)["pubkey"] == "key-B"  # the operator removed it: a new key is fine


def test_safe_name_and_ids():
    assert safe_name("..\\evil/../x") == "evil_.._x" or "/" not in safe_name("..\\evil/../x")
    assert safe_name("") == "pc" and safe_name("....") == "pc" and safe_name("ПК-01") != ""
    assert safe_name("a" * 100) == "a" * 40
    pid = new_pc_id()
    assert PC_ID_RE.match(pid) and len(pcid8(pid)) == 8


def test_store_key_rotation_and_tickets(tmp_path):
    s = Store(tmp_path / "x.sqlite3")
    key = s.install_key()
    assert len(key) == 64 and s.key_ok(key) and not s.key_ok(key[:-1] + ("1" if key[-1] == "0" else "0")) and not s.key_ok(None)
    t = s.ticket_issue(60)
    assert s.ticket_valid(t) and s.ticket_consume(t) and not s.ticket_consume(t) and not s.ticket_valid(t)
    t2 = s.ticket_issue(60)
    assert s.rotate_key() == 2 and not s.key_ok(key) and not s.ticket_valid(t2) and not s.ticket_consume(t2)
    t3 = s.ticket_issue(-1)
    assert not s.ticket_valid(t3)
    # the state survives a reopen (relay restart): same key, same PCs
    pc, err = s.enroll(machine_id="m", hostname="H", os_info={}, pubkey="k", version="v", ip="1.1.1.1")
    s.close()
    s2 = Store(tmp_path / "x.sqlite3")
    assert s2.install_key() != key and s2.key_version() == 2 and s2.pc(pc)["hostname"] == "H"


def test_recorder_fails_closed_on_a_tile_that_claims_a_huge_screen():
    from PIL import Image

    from fake_daemon import jpeg
    from it_support.recorder import Recorder

    def tile(sw, sh, monitor=0):
        return frames.Tile(flags=1, monitor=monitor, seq=1, x=0, y=0, w=16, h=16, screen_w=sw, screen_h=sh, jpeg=jpeg(16, 16, (10, 20, 30)))

    rec = Recorder(Path("/nonexistent/x.mkv"), monitor_dims=lambda m: (640, 360))
    rec._apply(Image, ("tile", tile(640, 360)))
    assert rec.failed is None and rec._canvas is not None and rec._canvas.size == (640, 360)
    rec._apply(Image, ("tile", tile(65535, 65535)))
    assert rec.failed == "recorder_bad_screen_size" and rec._canvas.size == (640, 360)  # nothing was allocated
    # without a known monitor size the global cap still applies
    rec2 = Recorder(Path("/nonexistent/y.mkv"))
    rec2._apply(Image, ("tile", tile(20000, 100)))
    assert rec2.failed == "recorder_bad_screen_size" and rec2._canvas is None


def test_grid_refuses_an_oversized_png_before_decoding():
    from fake_daemon import png

    with pytest.raises(ValueError):
        grid.crop_and_overlay(png(2000, 1000), None, "grid", limit=(640, 360))
    out, w, h, g, _ = grid.crop_and_overlay(png(640, 360), None, "grid", limit=(640, 360))
    assert (w, h) == (640, 360) and g is not None


def _png_header_only(w: int, h: int) -> bytes:
    """A PNG that claims w x h and carries no pixels: enough to read its size, nothing to decode."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(b"")) + chunk(b"IEND", b"")


def test_grid_refuses_a_screenshot_over_the_pixel_cap():
    from fake_daemon import png

    with pytest.raises(ValueError, match="over the limit"):
        grid.crop_and_overlay(png(200, 100), None, "grid", max_pixels=200 * 100 - 1)
    _out, w, h, _g, _ = grid.crop_and_overlay(png(200, 100), None, "grid", max_pixels=200 * 100)
    assert (w, h) == (200, 100)
    with pytest.raises(ValueError, match="over the limit"):  # the default is the cap of a monitor
        grid.crop_and_overlay(_png_header_only(8000, 5001), None, "none")


def test_only_png_is_read_as_a_screenshot():
    from PIL import UnidentifiedImageError

    from fake_daemon import jpeg

    with pytest.raises(UnidentifiedImageError):
        grid.crop_and_overlay(jpeg(64, 64, (1, 2, 3)), None, "grid")


def test_find_text_and_its_picture_have_the_same_pixel_cap():
    from fake_daemon import png
    from it_support import findtext

    shot = png(200, 100)
    with pytest.raises(ValueError, match="over the limit"):
        findtext.prepare(shot, None, max_pixels=1000)
    with pytest.raises(ValueError, match="over the limit"):
        findtext.annotate(shot, None, None, [], max_pixels=1000)
    with pytest.raises(ValueError, match="over the limit"):
        findtext.find_text(shot, "save", "eng", max_pixels=1000, run=lambda *a, **k: "")


def test_is_jpeg_looks_at_the_signature():
    from fake_daemon import jpeg, png

    assert frames.is_jpeg(jpeg(8, 8, (1, 2, 3))) and frames.is_jpeg(b"\xff\xd8\xff\xe0")
    for other in (png(8, 8), b"GIF89a", b"", b"\xff\xd8", b"\xff\xd8\x00\x00", b" \xff\xd8\xff"):
        assert not frames.is_jpeg(other), other[:4]


def test_open_wait_derived_from_consent_timeout(monkeypatch):
    from it_support.config import Settings
    for k in ("IT_SUPPORT_OPEN_WAIT_S", "IT_SUPPORT_CONSENT_TIMEOUT_S"):
        monkeypatch.delenv(k, raising=False)
    assert Settings.from_env().open_wait_s == 90.0
    monkeypatch.setenv("IT_SUPPORT_CONSENT_TIMEOUT_S", "100")
    assert Settings.from_env().open_wait_s == 130.0
    monkeypatch.setenv("IT_SUPPORT_OPEN_WAIT_S", "121")  # explicit override above consent + 20
    assert Settings.from_env().open_wait_s == 121.0


def test_open_wait_override_too_small_refused(monkeypatch):
    import pytest
    from it_support.config import Settings
    monkeypatch.setenv("IT_SUPPORT_CONSENT_TIMEOUT_S", "60")
    monkeypatch.setenv("IT_SUPPORT_OPEN_WAIT_S", "80")  # == consent + 20: refused
    with pytest.raises(ValueError, match="IT_SUPPORT_OPEN_WAIT_S"):
        Settings.from_env()
