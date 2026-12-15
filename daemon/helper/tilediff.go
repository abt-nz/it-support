// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"bytes"
	"image"
)

// DiffTiles splits cur's bounds into tileSize×tileSize tiles (the last
// column/row of tiles is clipped to the image, so an 1920x1080 screen with
// tileSize=64 yields 30x17 full tiles plus a clipped last row/column: 1080 =
// 16*64 + 56) and returns the ones that changed against prev. A nil prev
// means "no previous frame" — every tile is returned, which the caller
// should encode with TileFlagKeyframe set.
//
// Pure image-buffer comparison, no GDI involved, so it is unit-tested
// without a Windows host.
func DiffTiles(prev, cur *image.RGBA, tileSize int) []image.Rectangle {
	if tileSize <= 0 {
		tileSize = 64
	}
	b := cur.Bounds()
	var tiles []image.Rectangle
	for y := b.Min.Y; y < b.Max.Y; y += tileSize {
		h := tileSize
		if y+h > b.Max.Y {
			h = b.Max.Y - y
		}
		for x := b.Min.X; x < b.Max.X; x += tileSize {
			w := tileSize
			if x+w > b.Max.X {
				w = b.Max.X - x
			}
			rect := image.Rect(x, y, x+w, y+h)
			if prev == nil || !tileEqual(prev, cur, rect) {
				tiles = append(tiles, rect)
			}
		}
	}
	return tiles
}

func tileEqual(prev, cur *image.RGBA, rect image.Rectangle) bool {
	if prev.Bounds() != cur.Bounds() {
		return false
	}
	rowBytes := (rect.Max.X - rect.Min.X) * 4
	for y := rect.Min.Y; y < rect.Max.Y; y++ {
		po := prev.PixOffset(rect.Min.X, y)
		co := cur.PixOffset(rect.Min.X, y)
		if !bytes.Equal(prev.Pix[po:po+rowBytes], cur.Pix[co:co+rowBytes]) {
			return false
		}
	}
	return true
}

// KeyframeStrips splits b into full-width horizontal strips stripH tall (the
// last one clipped). A keyframe sends the whole screen anyway, so strips cost
// far fewer encodes and headers than 64x64 tiles.
func KeyframeStrips(b image.Rectangle, stripH int) []image.Rectangle {
	if stripH <= 0 {
		stripH = 128
	}
	var strips []image.Rectangle
	for y := b.Min.Y; y < b.Max.Y; y += stripH {
		h := min(stripH, b.Max.Y-y)
		strips = append(strips, image.Rect(b.Min.X, y, b.Max.X, y+h))
	}
	return strips
}
