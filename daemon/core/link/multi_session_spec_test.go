// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"bytes"
	"sync/atomic"
	"testing"
)

// Parallel sessions (feature "multi_session"; PROTOCOL.md §B): SCREEN_TILE header byte 3 is the stream number of
// the support session the tile belongs to (0 = none). The link only carries it: SendBinary rewrites the seq
// (bytes 4..7) and nothing else.

func TestMultiSessionFeatureName(t *testing.T) {
	if FeatureMultiSession != "multi_session" {
		t.Fatalf("FeatureMultiSession = %q", FeatureMultiSession)
	}
	if ctContains(DefaultFeatures, FeatureMultiSession) {
		t.Fatal("multi_session is in DefaultFeatures: only the installed service with a TargetLauncher lists it")
	}
}

func TestTileStreamEncodeDecodeRoundTrip(t *testing.T) {
	for _, s := range []byte{0, 1, 2, 7, 128, 255} {
		in := Tile{Flags: TileFlagKeyframe | TileFlagEndOfFrame, Monitor: 1, Stream: s, Seq: 0x01020304, X: 1, Y: 2, W: 64, H: 64,
			ScreenW: 1920, ScreenH: 1080, JPEG: []byte{0xff, 0xd8, 0xff, 0xd9}}
		raw := EncodeTile(in)
		if raw[3] != s {
			t.Fatalf("stream %d: header byte 3 = %d", s, raw[3])
		}
		if raw[1] != in.Flags || raw[2] != 1 {
			t.Fatalf("stream %d disturbed flags/monitor: %x", s, raw[:4])
		}
		out, err := DecodeTile(raw)
		if err != nil {
			t.Fatal(err)
		}
		if out.Stream != s || out.Monitor != 1 || out.Seq != in.Seq || out.W != 64 || !bytes.Equal(out.JPEG, in.JPEG) {
			t.Fatalf("round trip: %+v", out)
		}
	}
	// a zero value is byte 3 = 0, as before
	if raw := EncodeTile(Tile{}); raw[3] != 0 {
		t.Fatalf("zero tile byte 3 = %d", raw[3])
	}
}

func TestTileStreamParityVectors(t *testing.T) {
	var v struct {
		Old struct {
			FrameHex string `json:"frame_hex"`
		} `json:"screen_tile"`
		S struct {
			Flags    byte   `json:"flags"`
			Monitor  byte   `json:"monitor"`
			Stream   byte   `json:"stream"`
			Seq      uint32 `json:"seq"`
			X, Y     uint16
			W, H     uint16
			ScreenW  uint16 `json:"screen_w"`
			ScreenH  uint16 `json:"screen_h"`
			JPEGHex  string `json:"jpeg_hex"`
			FrameHex string `json:"frame_hex"`
		} `json:"screen_tile_stream"`
	}
	readVector(t, "frames_v1.json", &v)
	s := v.S
	if s.FrameHex == "" {
		t.Fatal("frames_v1.json has no screen_tile_stream vector")
	}
	if s.Stream != 7 {
		t.Fatalf("vector stream = %d, want 7", s.Stream)
	}
	tile := Tile{Flags: s.Flags, Monitor: s.Monitor, Stream: s.Stream, Seq: s.Seq, X: s.X, Y: s.Y, W: s.W, H: s.H,
		ScreenW: s.ScreenW, ScreenH: s.ScreenH, JPEG: mustHex(t, s.JPEGHex)}
	want := mustHex(t, s.FrameHex)
	if got := EncodeTile(tile); !bytes.Equal(got, want) {
		t.Fatalf("tile\n got %x\nwant %x", got, want)
	}
	back, err := DecodeTile(want)
	if err != nil {
		t.Fatal(err)
	}
	if back.Stream != 7 || back.Monitor != 1 || back.Seq != s.Seq || !back.Keyframe() || !back.EndOfFrame() || !bytes.Equal(back.JPEG, tile.JPEG) {
		t.Fatalf("decode: %+v", back)
	}
	// the earlier vector is stream 0 and still decodes
	old, err := DecodeTile(mustHex(t, v.Old.FrameHex))
	if err != nil || old.Stream != 0 {
		t.Fatalf("the old screen_tile vector: stream %d err %v", old.Stream, err)
	}
}

func TestSendBinaryKeepsTheStreamByteAndRewritesTheSeq(t *testing.T) {
	r := newFakeRelay(t)
	var key atomic.Value
	key.Store(r.installKey)
	l, err := New(testConfig(t, r, t.TempDir(), &key))
	if err != nil {
		t.Fatal(err)
	}
	h := newRecorder()
	startRun(t, l, h.handler())
	rc := r.nextConn(t)
	waitConnected(t, h)

	// two sessions interleaving on the one tunnel: streams 3 and 200, the shared window numbers them 1..4
	streams := []byte{3, 200, 3, 200}
	for _, s := range streams {
		f := EncodeTile(Tile{Stream: s, Seq: 999, W: 64, H: 64, JPEG: []byte{0xff, 0xd8}})
		SetTileFlag(f, TileFlagEndOfFrame)
		if err := l.SendBinary(f); err != nil {
			t.Fatal(err)
		}
	}
	for i, s := range streams {
		_, b := readRelay(t, rc)
		tl, err := DecodeTile(b)
		if err != nil {
			t.Fatal(err)
		}
		if tl.Stream != s || b[3] != s {
			t.Fatalf("frame %d: stream byte %d, want %d", i, b[3], s)
		}
		if tl.Seq != uint32(i+1) {
			t.Fatalf("frame %d: seq %d, want %d (rewritten on send)", i, tl.Seq, i+1)
		}
		if tl.W != 64 || tl.H != 64 || !tl.EndOfFrame() || !bytes.Equal(tl.JPEG, []byte{0xff, 0xd8}) {
			t.Fatalf("frame %d altered: %+v", i, tl)
		}
	}
}
