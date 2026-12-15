// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"bytes"
	"testing"
)

func TestChunkRoundTrip(t *testing.T) {
	var tid [16]byte
	for i := range tid {
		tid[i] = byte(i)
	}
	h := ChunkHeader{Flags: ChunkFlagLast, TransferID: tid, Offset: 131072}
	data := bytes.Repeat([]byte{0xAB}, 1024)

	frame, err := EncodeChunk(h, data)
	if err != nil {
		t.Fatalf("encode error: %v", err)
	}
	if frame[0] != 0x02 {
		t.Fatalf("frame[0] = 0x%02x, want 0x02", frame[0])
	}

	got, body, err := DecodeChunk(frame)
	if err != nil {
		t.Fatalf("decode error: %v", err)
	}
	if got != h {
		t.Fatalf("decoded header = %+v, want %+v", got, h)
	}
	if !bytes.Equal(body, data) {
		t.Fatalf("decoded body mismatch")
	}
}

func TestEncodeChunk_TooLarge(t *testing.T) {
	data := make([]byte, ChunkMaxPayload+1)
	if _, err := EncodeChunk(ChunkHeader{}, data); err == nil {
		t.Fatalf("expected error for oversized payload")
	}
}

func TestDecodeChunk_TooShort(t *testing.T) {
	if _, _, err := DecodeChunk(make([]byte, 10)); err == nil {
		t.Fatalf("expected error for short frame")
	}
}
