// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"image"
	"math"
	"reflect"
	"strings"
	"testing"
	"unicode/utf8"
)

// runeWidth measures one unit per rune, so widths read as characters.
func runeWidth(s string) int { return utf8.RuneCountInString(s) }

// luminance is the WCAG relative luminance.
func luminance(c rgb) float64 {
	lin := func(v uint8) float64 {
		f := float64(v) / 255
		if f <= 0.03928 {
			return f / 12.92
		}
		return math.Pow((f+0.055)/1.055, 2.4)
	}
	return 0.2126*lin(c.R) + 0.7152*lin(c.G) + 0.0722*lin(c.B)
}

func contrast(a, b rgb) float64 {
	x, y := luminance(a), luminance(b)
	return (math.Max(x, y) + 0.05) / (math.Min(x, y) + 0.05)
}

func TestColorsForNormalAndHighContrast(t *testing.T) {
	want := helperColors{
		IndicatorBg:   rgb{0x0B, 0x24, 0x47},
		IndicatorText: rgb{0xFF, 0xFF, 0xFF},
		Countdown:     rgb{0x5F, 0x5F, 0x5F},
		Allow:         rgb{0x1E, 0x7E, 0x34},
		Deny:          rgb{0xC6, 0x28, 0x28},
		FocusFrame:    rgb{0x0A, 0x3D, 0x91},
	}
	got := colorsFor(false)
	if got != want {
		t.Fatalf("colorsFor(false) = %+v, want %+v", got, want)
	}
	// high contrast: no colour of ours survives, the system ones are used
	if hc := colorsFor(true); hc != (helperColors{System: true}) {
		t.Fatalf("colorsFor(true) = %+v", hc)
	}
	if r := contrast(got.IndicatorText, got.IndicatorBg); r < 7 {
		t.Errorf("indicator contrast %.1f", r)
	}
	face := rgb{0xF0, 0xF0, 0xF0} // the light dialog background
	for name, c := range map[string]rgb{"countdown": got.Countdown, "allow": got.Allow, "deny": got.Deny} {
		if r := contrast(c, face); r < 4.5 {
			t.Errorf("%s contrast on the dialog %.1f", name, r)
		}
	}
}

// The frame of the focused button is seen against the button's face: at rest, hovered, pressed and focused, on
// typical light themes.
func TestFocusFrameContrast(t *testing.T) {
	frame := colorsFor(false).FocusFrame
	for _, face := range []rgb{{0xFD, 0xFD, 0xFD}, {0xF0, 0xF0, 0xF0}, {0xE1, 0xE1, 0xE1}, {0xE5, 0xF1, 0xFB},
		{0xCC, 0xE4, 0xF7}} {
		if r := contrast(frame, face); r < 3 {
			t.Errorf("contrast of the frame on the face %v: %.1f, want at least 3", face, r)
		}
	}
}

func TestNextButton(t *testing.T) {
	for _, c := range []struct {
		n, focused int
		back       bool
		want       int
	}{
		{2, -1, false, 0}, {2, -1, true, 1}, {2, 0, false, 1}, {2, 1, false, 0}, {2, 1, true, 0}, {2, 0, true, 1},
		{1, -1, false, 0}, {1, -1, true, 0}, {1, 0, false, 0}, {1, 0, true, 0},
		{3, 2, false, 0}, {3, 0, true, 2}, {3, 2, true, 1},
	} {
		if got := nextButton(c.n, c.focused, c.back); got != c.want {
			t.Errorf("nextButton(%d, %d, %v) = %d, want %d", c.n, c.focused, c.back, got, c.want)
		}
	}
}

func TestFocusFrame(t *testing.T) {
	for _, c := range []struct{ w, h, dpi, inset, thick int }{
		{150, 26, 96, 3, 2}, {188, 32, 120, 4, 3}, {225, 39, 144, 5, 3}, {300, 52, 192, 6, 4},
	} {
		button := image.Rect(0, 0, c.w, c.h)
		bars := focusFrame(c.w, c.h, c.dpi)
		var box image.Rectangle
		area := 0
		for i, bar := range bars {
			box = box.Union(bar)
			area += bar.Dx() * bar.Dy()
			for _, other := range bars[i+1:] {
				if bar.Overlaps(other) {
					t.Errorf("%d dpi: the bars %v and %v overlap", c.dpi, bar, other)
				}
			}
		}
		if want := button.Inset(c.inset); box != want {
			t.Errorf("%d dpi: the frame is %v, want %v", c.dpi, box, want)
		}
		// whole, corners included, and hollow
		if want := box.Dx()*box.Dy() - box.Inset(c.thick).Dx()*box.Inset(c.thick).Dy(); area != want {
			t.Errorf("%d dpi: the bars cover %d px, want %d", c.dpi, area, want)
		}
	}
	for _, size := range []image.Point{{0, 0}, {10, 26}, {150, 10}} {
		if bars := focusFrame(size.X, size.Y, 96); bars != [4]image.Rectangle{} {
			t.Errorf("a button of %v has the frame %v, want none", size, bars)
		}
	}
}

func TestIndicatorSizeIdentity(t *testing.T) {
	if got := 2*indicatorMarginV + indicatorSpacing + indicatorTextMin; got != 37 {
		t.Fatalf("2*marginV + spacing + textMin = %d, want 37", got)
	}
}

func TestWrapText(t *testing.T) {
	for _, c := range []struct {
		name, in string
		width    int
		want     []string
	}{
		{"empty", "", 10, []string{""}},
		{"fits", "one two", 7, []string{"one two"}},
		{"greedy", "aa bb cc dd", 5, []string{"aa bb", "cc dd"}},
		{"one over", "one two", 6, []string{"one", "two"}},
		{"spaces collapse", "  a \t  b  ", 10, []string{"a b"}},
		{"newlines", "a\r\nb\rc\nd", 10, []string{"a", "b", "c", "d"}},
		{"blank line kept", "a\n\nb", 10, []string{"a", "", "b"}},
		{"long word", "abcdefgh", 3, []string{"abc", "def", "gh"}},
		{"long Cyrillic word", "абвгдежз", 3, []string{"абв", "где", "жз"}},
		{"narrower than a rune", "абв", 0, []string{"а", "б", "в"}},
	} {
		if got := wrapText(c.in, c.width, runeWidth); !reflect.DeepEqual(got, c.want) {
			t.Errorf("%s: wrapText(%q, %d) = %q, want %q", c.name, c.in, c.width, got, c.want)
		}
	}
}

func TestWrapTextCutsNothing(t *testing.T) {
	in := "Operator " + strings.Repeat("Ы", 80) + " is connected to this computer"
	for width := 1; width <= 100; width++ {
		lines := wrapText(in, width, runeWidth)
		for _, l := range lines {
			if !utf8.ValidString(l) || runeWidth(l) > width {
				t.Fatalf("width %d: bad line %q", width, l)
			}
		}
		if got, want := strings.ReplaceAll(strings.Join(lines, ""), " ", ""), strings.ReplaceAll(in, " ", ""); got != want {
			t.Fatalf("width %d: text changed: %q", width, lines)
		}
	}
}

func TestWrapBalanced(t *testing.T) {
	for _, c := range []struct {
		name, in string
		width    int
		want     []string
	}{
		{"one line", "one two", 7, []string{"one two"}},
		{"no word left over", "aaa bbb ccc dd", 11, []string{"aaa bbb", "ccc dd"}},
		{"three lines", "aa bb cc dd ee", 7, []string{"aa bb", "cc dd", "ee"}},
		{"word wider than a line", "aa abcdefgh", 5, []string{"aa", "abcde", "fgh"}},
	} {
		if got := wrapBalanced(c.in, c.width, runeWidth); !reflect.DeepEqual(got, c.want) {
			t.Errorf("%s: wrapBalanced(%q, %d) = %q, want %q", c.name, c.in, c.width, got, c.want)
		}
	}
	in := "AI on behalf of Ada Operator is connected to this computer"
	for width := 10; width <= 80; width++ {
		got, plain := wrapBalanced(in, width, runeWidth), wrapText(in, width, runeWidth)
		if len(got) != len(plain) || strings.Join(got, " ") != in {
			t.Fatalf("width %d: %q, greedy %q", width, got, plain)
		}
		for _, line := range got {
			if runeWidth(line) > width {
				t.Fatalf("width %d: line too wide: %q", width, line)
			}
		}
	}
}

func TestTextWidths(t *testing.T) {
	one := func(v int) int { return v }
	oneAndHalf := func(v int) int { return v * 3 / 2 }
	for _, c := range []struct {
		name      string
		got, want int
	}{
		{"indicator, client unknown", indicatorTextWidth(0, one), 290},
		{"indicator, narrower client", indicatorTextWidth(340, one), 286},
		{"indicator, client too wide", indicatorTextWidth(900, one), 290},
		{"indicator at 150 %", indicatorTextWidth(0, oneAndHalf), 435},
		{"consent", consentTextWidth(0, consentWidth, one), consentWidth - 34},
		{"wide consent", consentTextWidth(700, 720, one), 682},
	} {
		if c.got != c.want {
			t.Errorf("%s: %d, want %d", c.name, c.got, c.want)
		}
	}
}

func TestBadgeImage(t *testing.T) {
	for _, n := range []int{indicatorIconSize, 32, 36, 48} {
		img := drawBadge(n, false)
		if b := img.Bounds(); b.Dx() != n || b.Dy() != n {
			t.Fatalf("%d: bounds %v", n, b)
		}
		// a round, antialiased disc: the same mirrored, clear corners, partly covered pixels on the rim
		soft := 0
		for y := 0; y < n; y++ {
			for x := 0; x < n; x++ {
				a := img.NRGBAAt(x, y).A
				if a != img.NRGBAAt(n-1-x, y).A || a != img.NRGBAAt(x, n-1-y).A || a != img.NRGBAAt(y, x).A {
					t.Fatalf("%d: not symmetric at %d,%d", n, x, y)
				}
				if a > 0 && a < 255 {
					soft++
				}
			}
		}
		if img.NRGBAAt(0, 0).A != 0 || img.NRGBAAt(n/2, n/2).A != 255 || soft == 0 {
			t.Errorf("%d: corner, middle or rim: %d soft pixels", n, soft)
		}
		if reflect.DeepEqual(img.Pix, drawBadge(n, true).Pix) {
			t.Errorf("%d: unread looks like read", n)
		}
	}
}

func TestFitWidth(t *testing.T) {
	widths := []int{360, 540, 720}
	height := func(w int) int { return 360 * 900 / w } // 900, 600, 450
	for _, c := range []struct {
		name               string
		workW, workH, want int
	}{
		{"first already fits", 1920, 1040, 360},
		{"widens until it fits", 1920, 700, 540},
		{"widest", 1920, 500, 720},
		{"height equal to the work area fits", 1920, 600, 540},
		{"nothing fits: the widest", 1920, 100, 720},
		{"nothing fits: the widest that is narrow enough", 600, 100, 540},
		{"too narrow to widen", 500, 700, 360},
		{"narrower than every width", 200, 100, 360},
	} {
		if got := fitWidth(widths, c.workW, c.workH, height); got != c.want {
			t.Errorf("%s: fitWidth(%d, %d) = %d, want %d", c.name, c.workW, c.workH, got, c.want)
		}
	}
}

func TestMarkImage(t *testing.T) {
	c := rgb{0x1E, 0x7E, 0x34}
	for _, n := range []int{markSize, 24, 32} {
		check, cross := markImage(n, true, c), markImage(n, false, c)
		for name, img := range map[string]*image.NRGBA{"check": check, "cross": cross} {
			if b := img.Bounds(); b.Dx() != n || b.Dy() != n {
				t.Fatalf("%s %d: bounds %v", name, n, b)
			}
			solid, clear := 0, 0
			for y := 0; y < n; y++ {
				for x := 0; x < n; x++ {
					p := img.NRGBAAt(x, y)
					if p.A == 0 {
						clear++
						continue
					}
					if p.R != c.R || p.G != c.G || p.B != c.B {
						t.Fatalf("%s %d: pixel %d,%d is %v", name, n, x, y, p)
					}
					if p.A == 0xFF {
						solid++
					}
				}
			}
			if solid == 0 || clear < n*n/4 {
				t.Errorf("%s %d: %d solid, %d transparent", name, n, solid, clear)
			}
			for _, p := range [][2]int{{0, 0}, {n - 1, 0}, {0, n - 1}, {n - 1, n - 1}} {
				if a := img.NRGBAAt(p[0], p[1]).A; a != 0 {
					t.Errorf("%s %d: corner %v alpha %d", name, n, p, a)
				}
			}
		}
		if reflect.DeepEqual(check.Pix, cross.Pix) {
			t.Errorf("%d: the check and the cross look the same", n)
		}
	}
}
