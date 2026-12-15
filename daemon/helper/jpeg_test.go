// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"bytes"
	"image"
	"image/color"
	"image/jpeg"
	"testing"
)

func TestEncodeTileJPEG_RoundTrip(t *testing.T) {
	img := solidRGBA(128, 128, color.RGBA{R: 200, G: 50, B: 10, A: 255})
	rect := image.Rect(64, 0, 128, 64)

	data, err := EncodeTileJPEG(img, rect, 80)
	if err != nil {
		t.Fatalf("encode error: %v", err)
	}
	if len(data) == 0 {
		t.Fatalf("empty JPEG output")
	}
	// JPEG magic (SOI marker).
	if !bytes.HasPrefix(data, []byte{0xFF, 0xD8}) {
		t.Fatalf("missing JPEG SOI marker")
	}

	decoded, err := jpeg.Decode(bytes.NewReader(data))
	if err != nil {
		t.Fatalf("decode error: %v", err)
	}
	b := decoded.Bounds()
	if b.Dx() != 64 || b.Dy() != 64 {
		t.Fatalf("decoded size = %dx%d, want 64x64", b.Dx(), b.Dy())
	}
}

func TestEncodeTileJPEG_QualityClamped(t *testing.T) {
	img := solidRGBA(64, 64, color.RGBA{A: 255})
	rect := image.Rect(0, 0, 64, 64)
	if _, err := EncodeTileJPEG(img, rect, 0); err != nil {
		t.Fatalf("quality=0 should clamp, not error: %v", err)
	}
	if _, err := EncodeTileJPEG(img, rect, 1000); err != nil {
		t.Fatalf("quality=1000 should clamp, not error: %v", err)
	}
}
