// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"bytes"
	"image"
	"image/color"
	"image/png"
	"os"
	"path/filepath"
	"testing"
)

// The relay accepts only JPEG for screen tiles and only PNG for screenshots. This test pins the
// signatures of what the encoders here produce. With IT_SUPPORT_TEST_PICTURE_DIR set it also writes
// the pictures there: the relay's tests read them (server/tests/test_recorder_limits.py).
func TestPictureFormats(t *testing.T) {
	img := image.NewRGBA(image.Rect(0, 0, 640, 360))
	for y := 0; y < 360; y++ {
		for x := 0; x < 640; x++ {
			img.SetRGBA(x, y, color.RGBA{R: uint8(80 + x%160), G: uint8(80 + y%160), B: 120, A: 255})
		}
	}
	delta, err := EncodeTileJPEG(img, image.Rect(64, 192, 128, 256), 60)
	if err != nil {
		t.Fatalf("encode tile: %v", err)
	}
	strip, err := EncodeTileJPEG(img, image.Rect(0, 0, 640, 128), 60)
	if err != nil {
		t.Fatalf("encode strip: %v", err)
	}
	var shot bytes.Buffer
	if err := png.Encode(&shot, img); err != nil {
		t.Fatalf("encode screenshot: %v", err)
	}
	for name, data := range map[string][]byte{"tile": delta, "strip": strip} {
		if !bytes.HasPrefix(data, []byte{0xFF, 0xD8, 0xFF}) {
			t.Fatalf("%s: not a JPEG signature", name)
		}
	}
	if !bytes.HasPrefix(shot.Bytes(), []byte("\x89PNG\r\n\x1a\n")) {
		t.Fatalf("screenshot: not a PNG signature")
	}
	dir := os.Getenv("IT_SUPPORT_TEST_PICTURE_DIR")
	if dir == "" {
		return
	}
	for name, data := range map[string][]byte{"tile.jpg": delta, "strip.jpg": strip, "screen.png": shot.Bytes()} {
		if err := os.WriteFile(filepath.Join(dir, name), data, 0o600); err != nil {
			t.Fatalf("write %s: %v", name, err)
		}
	}
}
