// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"image"
	"image/color"
	"math"
	"strings"
)

// Look of the SYSTEM helper's consent dialog and indicator: the parts that need no Windows (colours, line
// wrapping, the marks on the buttons), so they are unit tested on any host. look_windows.go applies them.

type rgb struct{ R, G, B uint8 }

// helperColors: System means "use system colours only" (all rgb fields are zero and must not be used).
type helperColors struct {
	System                                             bool
	IndicatorBg, IndicatorText, Countdown, Allow, Deny rgb
}

// colorsFor returns our colours, or the request for system colours when Windows high contrast is on. The
// indicator background is dark enough for white text and for the blue badge to stay visible on it.
func colorsFor(highContrast bool) helperColors {
	if highContrast {
		return helperColors{System: true}
	}
	return helperColors{
		IndicatorBg:   rgb{0x0b, 0x24, 0x47},
		IndicatorText: rgb{0xff, 0xff, 0xff},
		Countdown:     rgb{0x5f, 0x5f, 0x5f},
		Allow:         rgb{0x1e, 0x7e, 0x34},
		Deny:          rgb{0xc6, 0x28, 0x28},
	}
}

// Sizes of the two windows in logical (96 dpi) pixels.
const (
	indicatorMarginH  = 8
	indicatorMarginV  = 4
	indicatorSpacing  = 3  // between the text row and the Abort button
	indicatorRowGap   = 6  // between the badge, the text and the spacer
	indicatorTextMin  = 26 // two text lines: the window with one ordinary name keeps its size
	indicatorIconSize = 24
	consentMargin     = 8
	consentSpacing    = 4
	markSize          = 16
	consentButtonW    = 150
	wrapSlack         = 2
	// frameWidth is what the window frame takes of the outer width.
	frameWidth = 16
)

// wrapText breaks text into lines no wider than width as measure sees them: at spaces, and between runes for a
// word that is wider than a whole line (at least one rune per line). No text is ever dropped. "" gives [""].
func wrapText(text string, width int, measure func(string) int) []string {
	text = strings.ReplaceAll(strings.ReplaceAll(text, "\r\n", "\n"), "\r", "\n")
	var out []string
	for _, line := range strings.Split(text, "\n") {
		cur := ""
		for _, word := range strings.Fields(line) {
			next := word
			if cur != "" {
				next = cur + " " + word
			}
			if measure(next) <= width {
				cur = next
				continue
			}
			if cur != "" {
				out = append(out, cur)
			}
			rest := []rune(word)
			for measure(string(rest)) > width && len(rest) > 1 {
				n := 1
				for n+1 < len(rest) && measure(string(rest[:n+1])) <= width {
					n++
				}
				out = append(out, string(rest[:n]))
				rest = rest[n:]
			}
			cur = string(rest)
		}
		out = append(out, cur)
	}
	return out
}

// wrapLines wraps every paragraph on its own and concatenates them, order kept.
func wrapLines(paras []string, width int, measure func(string) int) []string {
	var out []string
	for _, p := range paras {
		out = append(out, wrapText(p, width, measure)...)
	}
	return out
}

// fitWidth returns the first of widths (narrowest first) at which the content is no higher than workH. Widths
// above workW are skipped; when none fits, the widest that is left (at least widths[0]).
func fitWidth(widths []int, workW, workH int, height func(width int) int) int {
	best := widths[0]
	for _, w := range widths {
		if w > workW {
			continue
		}
		if height(w) <= workH {
			return w
		}
		best = w
	}
	return best
}

// markImage draws the check mark (check) or the cross, n x n px in colour c, transparent around it and
// antialiased by the distance to the strokes.
func markImage(n int, check bool, c rgb) *image.NRGBA {
	type seg struct{ x1, y1, x2, y2 float64 } // in fractions of n
	segs := []seg{{0.22, 0.22, 0.78, 0.78}, {0.78, 0.22, 0.22, 0.78}}
	if check {
		segs = []seg{{0.14, 0.54, 0.40, 0.78}, {0.40, 0.78, 0.86, 0.24}}
	}
	img := image.NewNRGBA(image.Rect(0, 0, n, n))
	size := float64(n)
	half := size * 0.09
	for y := 0; y < n; y++ {
		for x := 0; x < n; x++ {
			px, py := float64(x)+0.5, float64(y)+0.5
			d := math.MaxFloat64
			for _, s := range segs {
				ax, ay, dx, dy := s.x1*size, s.y1*size, (s.x2-s.x1)*size, (s.y2-s.y1)*size
				t := math.Max(0, math.Min(1, ((px-ax)*dx+(py-ay)*dy)/(dx*dx+dy*dy)))
				d = math.Min(d, math.Hypot(px-ax-t*dx, py-ay-t*dy))
			}
			if a := math.Max(0, math.Min(1, half+0.5-d)); a > 0 {
				img.SetNRGBA(x, y, color.NRGBA{R: c.R, G: c.G, B: c.B, A: uint8(a*255 + 0.5)})
			}
		}
	}
	return img
}
