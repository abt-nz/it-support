// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"bytes"
	"image"
	"image/jpeg"
)

// EncodeTileJPEG crops img to rect and JPEG-encodes it at the given quality
// (1-100, per §A `screen_config.quality`). Pure stdlib image/jpeg work, no
// GDI involved, so it is unit-tested without a Windows host.
func EncodeTileJPEG(img *image.RGBA, rect image.Rectangle, quality int) ([]byte, error) {
	if quality < 1 {
		quality = 1
	}
	if quality > 100 {
		quality = 100
	}
	sub := img.SubImage(rect)
	var buf bytes.Buffer
	if err := jpeg.Encode(&buf, sub, &jpeg.Options{Quality: quality}); err != nil {
		return nil, err
	}
	return buf.Bytes(), nil
}
