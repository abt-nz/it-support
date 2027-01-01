// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"image"
	"image/color"
	"math"
	"strings"
	"unicode/utf8"

	"github.com/abt-nz/it-support/daemon/core/showntext"
)

// Look of the SYSTEM helper's consent dialog and indicator: the parts that need no Windows (colours, line
// wrapping, the marks on the buttons), so they are unit tested on any host. look_windows.go applies them.

type rgb struct{ R, G, B uint8 }

// helperColors: System means "use system colours only" (all rgb fields are zero and must not be used).
type helperColors struct {
	System                                             bool
	IndicatorBg, IndicatorText, Countdown, Allow, Deny rgb
	FocusFrame                                         rgb // inside the focused button, on the button's face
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
		FocusFrame:    rgb{0x0a, 0x3d, 0x91},
	}
}

// nextButton is the button that Tab, or with back Shift+Tab, moves to among n buttons. focused is the button that
// has the focus, -1 none of them.
func nextButton(n, focused int, back bool) int {
	switch {
	case focused < 0 && back:
		return n - 1
	case focused < 0:
		return 0
	case back:
		return (focused + n - 1) % n
	}
	return (focused + 1) % n
}

// The frame of the focused button, in logical (96 dpi) pixels: off the edges of the button, clear of its rounded
// corners, and so wholly on its face.
const (
	focusInset = 3
	focusThick = 2
)

// focusFrame is the frame inside a button of w x h px at dpi, as four bars: top, bottom, left and right. In a
// button too small for it they are empty.
func focusFrame(w, h, dpi int) (bars [4]image.Rectangle) {
	px := func(v int) int { return (v*dpi + 48) / 96 } // rounded as walk does it
	in, thick := px(focusInset), px(focusThick)
	if w <= 2*(in+thick) || h <= 2*(in+thick) {
		return bars
	}
	return [4]image.Rectangle{
		image.Rect(in, in, w-in, in+thick),
		image.Rect(in, h-in-thick, w-in, h-in),
		image.Rect(in, in+thick, in+thick, h-in-thick),
		image.Rect(w-in-thick, in+thick, w-in, h-in-thick),
	}
}

// Text colours of the action rows on IndicatorBg: the agent's note and the past actions. A running command and the
// newest action are IndicatorText. With system colours all rows have the system's text colour.
var (
	actionNoteColor = rgb{0xff, 0xd9, 0x8a}
	actionPastColor = rgb{0xc9, 0xd6, 0xea}
)

// Sizes of the two windows in logical (96 dpi) pixels.
const (
	indicatorMarginH  = 8
	indicatorMarginV  = 4
	indicatorSpacing  = 3  // between the text row and the Abort button
	indicatorRowGap   = 6  // between the badge, the text and the spacer
	indicatorTextMin  = 26 // two text lines: the window with one ordinary name keeps its size
	indicatorIconSize = 24
	// indicatorOperatorGap separates two operators' texts.
	indicatorOperatorGap = 6
	actionRowGap         = 1 // between two action rows
	consentMargin        = 8
	consentSpacing       = 4
	markSize             = 16
	consentButtonW       = 150
	wrapSlack            = 2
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

// wrapBalanced is wrapText with lines of similar length: as many lines, at the narrowest width that gives that
// number, so that no single word is left over on the last line. A text with a word wider than a line stays as
// wrapText breaks it.
func wrapBalanced(text string, width int, measure func(string) int) []string {
	lines := wrapText(text, width, measure)
	widest := 0
	for _, word := range strings.Fields(text) {
		widest = max(widest, measure(word))
	}
	if len(lines) < 2 || widest > width {
		return lines
	}
	lo, hi := widest, width
	for lo < hi {
		if mid := (lo + hi) / 2; len(wrapText(text, mid, measure)) > len(lines) {
			lo = mid + 1
		} else {
			hi = mid
		}
	}
	return wrapText(text, hi, measure)
}

// textWidth is the room for text, in pixels, in a window of the logical outer width: its client width, or what
// the frame leaves when client is not a usable value, less chrome logical pixels. px scales logical to pixels.
func textWidth(client, outer, chrome int, px func(int) int) int {
	if limit := px(outer - frameWidth); client <= 0 || client > limit {
		client = limit
	}
	return client - px(chrome)
}

// indicatorTextWidth is the width the indicator wraps to: beside the badge, the two gaps of the row and its margins.
func indicatorTextWidth(client int, px func(int) int) int {
	return textWidth(client, IndicatorWidth, 2*indicatorMarginH+indicatorIconSize+2*indicatorRowGap+wrapSlack, px)
}

// actionsTextWidth is the width of an action row: the indicator's width between its margins.
func actionsTextWidth(client int, px func(int) int) int {
	return textWidth(client, IndicatorWidth, 2*indicatorMarginH+wrapSlack, px)
}

// What is left of a name in a row that is too wide, at least.
const (
	rowNameMin = 6  // characters of an operator's name
	rowFileMin = 12 // characters of a file name
)

// fitRow is the text of row in at most width, as measure sees it. The operator's name is shortened first, then the
// file name, then the end of the row is cut; the count, and the closing quote of a note, stay.
func fitRow(row actionRow, width int, measure func(string) int) string {
	text, name, file := row.text, row.name, row.file
	long := func() bool { return measure(text) > width }
	runes := []rune(row.name)
	for n := utf8.RuneCountInString(row.name) - 2; n >= rowNameMin && long(); n-- {
		name = string(runes[:n]) + "…"
		text = row.render(name, file) + row.keep
	}
	for n := utf8.RuneCountInString(row.file) - 1; n >= rowFileMin && long(); n-- {
		file = showntext.Middle(row.file, n)
		text = row.render(name, file) + row.keep
	}
	for rest := []rune(strings.TrimSuffix(text, row.keep)); len(rest) > 0 && long(); {
		rest = rest[:len(rest)-1]
		text = strings.TrimRight(string(rest), " …") + "…" + row.keep
	}
	return text
}

// consentTextWidth is the width the consent prompt of the logical width outer wraps to.
func consentTextWidth(client, outer int, px func(int) int) int {
	return textWidth(client, outer, 2*consentMargin+wrapSlack, px)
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

// drawBadge paints the round "support" badge, n x n px and antialiased; the unread variant adds a red dot.
func drawBadge(n int, unread bool) *image.NRGBA {
	blue, white, red := rgb{0x1f, 0x6f, 0xd1}, rgb{0xff, 0xff, 0xff}, rgb{0xe0, 0x2b, 0x20}
	// at is the colour at a point of the 32 x 32 design; false: transparent.
	at := func(x, y float64) (rgb, bool) {
		if unread {
			if d := math.Hypot(x-24.5, y-7.5); d <= 5.5 {
				return red, true
			} else if d <= 7 {
				return white, true
			}
		}
		// a speech-bubble hint: white bars of "text" lines
		if x >= 9 && (x < 23 && y >= 11 && y < 13 || x < 20 && y >= 16 && y < 18) {
			return white, true
		}
		return blue, math.Hypot(x-16, y-16) <= 15.5
	}
	const samples = 4 // per pixel and axis
	img := image.NewNRGBA(image.Rect(0, 0, n, n))
	for y := 0; y < n; y++ {
		for x := 0; x < n; x++ {
			var r, g, b, covered int
			for i := 0; i < samples*samples; i++ {
				px := (float64(x) + (float64(i%samples)+0.5)/samples) * 32 / float64(n)
				py := (float64(y) + (float64(i/samples)+0.5)/samples) * 32 / float64(n)
				if c, ok := at(px, py); ok {
					r, g, b, covered = r+int(c.R), g+int(c.G), b+int(c.B), covered+1
				}
			}
			if covered > 0 {
				img.SetNRGBA(x, y, color.NRGBA{R: uint8(r / covered), G: uint8(g / covered), B: uint8(b / covered),
					A: uint8(covered * 255 / (samples * samples))})
			}
		}
	}
	return img
}
