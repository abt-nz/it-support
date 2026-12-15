// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"image"
	"image/color"
	"testing"
)

func solidRGBA(w, h int, c color.RGBA) *image.RGBA {
	img := image.NewRGBA(image.Rect(0, 0, w, h))
	for y := 0; y < h; y++ {
		for x := 0; x < w; x++ {
			img.SetRGBA(x, y, c)
		}
	}
	return img
}

func TestDiffTiles_NilPrevIsKeyframe(t *testing.T) {
	cur := solidRGBA(128, 128, color.RGBA{A: 255})
	tiles := DiffTiles(nil, cur, 64)
	if len(tiles) != 4 { // 128/64 = 2x2
		t.Fatalf("got %d tiles, want 4", len(tiles))
	}
}

func TestDiffTiles_IdenticalFramesEmpty(t *testing.T) {
	a := solidRGBA(128, 128, color.RGBA{R: 10, A: 255})
	b := solidRGBA(128, 128, color.RGBA{R: 10, A: 255})
	tiles := DiffTiles(a, b, 64)
	if len(tiles) != 0 {
		t.Fatalf("got %d tiles, want 0 for identical frames", len(tiles))
	}
}

func TestDiffTiles_SinglePixelChangeOneTile(t *testing.T) {
	a := solidRGBA(128, 128, color.RGBA{A: 255})
	b := solidRGBA(128, 128, color.RGBA{A: 255})
	b.SetRGBA(70, 70, color.RGBA{R: 255, A: 255}) // inside tile (1,1): x,y in [64,128)

	tiles := DiffTiles(a, b, 64)
	if len(tiles) != 1 {
		t.Fatalf("got %d tiles, want 1, tiles=%v", len(tiles), tiles)
	}
	want := image.Rect(64, 64, 128, 128)
	if tiles[0] != want {
		t.Fatalf("changed tile = %v, want %v", tiles[0], want)
	}
}

func TestDiffTiles_EdgeTilesClipped(t *testing.T) {
	// 100x100 with tileSize 64: tiles at x=0 (w=64) and x=64 (w=36); same for y.
	cur := solidRGBA(100, 100, color.RGBA{A: 255})
	tiles := DiffTiles(nil, cur, 64)
	if len(tiles) != 4 {
		t.Fatalf("got %d tiles, want 4", len(tiles))
	}
	foundClipped := false
	for _, r := range tiles {
		if r.Dx() == 36 || r.Dy() == 36 {
			foundClipped = true
		}
		if r.Dx() > 64 || r.Dy() > 64 {
			t.Fatalf("tile %v exceeds tileSize", r)
		}
	}
	if !foundClipped {
		t.Fatalf("expected at least one clipped edge tile, got %v", tiles)
	}
}

func TestDiffTiles_DifferentBoundsForcesFullDiff(t *testing.T) {
	a := solidRGBA(64, 64, color.RGBA{A: 255})
	b := solidRGBA(128, 128, color.RGBA{A: 255})
	tiles := DiffTiles(a, b, 64)
	if len(tiles) != 4 {
		t.Fatalf("got %d tiles, want 4 (full resend on resize)", len(tiles))
	}
}
