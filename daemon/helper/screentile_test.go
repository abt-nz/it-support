// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"bytes"
	"testing"
)

func TestScreenTileRoundTrip(t *testing.T) {
	h := ScreenTileHeader{
		Flags:   TileFlagKeyframe | TileFlagEndOfFrame,
		Monitor: 1,
		Seq:     0xDEADBEEF,
		X:       64, Y: 128,
		W: 64, H: 32,
		ScreenW: 1920, ScreenH: 1080,
	}
	jpeg := []byte{0xFF, 0xD8, 0x01, 0x02, 0x03, 0xFF, 0xD9}

	frame := EncodeScreenTile(h, jpeg)
	if len(frame) != screenTileHeaderLen+len(jpeg) {
		t.Fatalf("frame length = %d, want %d", len(frame), screenTileHeaderLen+len(jpeg))
	}
	if frame[0] != 0x01 {
		t.Fatalf("frame[0] = 0x%02x, want 0x01", frame[0])
	}

	got, body, err := DecodeScreenTile(frame)
	if err != nil {
		t.Fatalf("decode error: %v", err)
	}
	if got != h {
		t.Fatalf("decoded header = %+v, want %+v", got, h)
	}
	if !bytes.Equal(body, jpeg) {
		t.Fatalf("decoded body = %v, want %v", body, jpeg)
	}
}

func TestScreenTileFlagBits(t *testing.T) {
	h := ScreenTileHeader{Flags: TileFlagKeyframe}
	frame := EncodeScreenTile(h, nil)
	got, _, err := DecodeScreenTile(frame)
	if err != nil {
		t.Fatalf("decode error: %v", err)
	}
	if got.Flags&TileFlagKeyframe == 0 {
		t.Fatalf("keyframe bit lost")
	}
	if got.Flags&TileFlagEndOfFrame != 0 {
		t.Fatalf("end-of-frame bit set unexpectedly")
	}
}

func TestDecodeScreenTile_TooShort(t *testing.T) {
	if _, _, err := DecodeScreenTile(make([]byte, 5)); err == nil {
		t.Fatalf("expected error for short frame")
	}
}

func TestDecodeScreenTile_WrongType(t *testing.T) {
	frame := make([]byte, screenTileHeaderLen)
	frame[0] = 0x02
	if _, _, err := DecodeScreenTile(frame); err == nil {
		t.Fatalf("expected error for wrong type byte")
	}
}
