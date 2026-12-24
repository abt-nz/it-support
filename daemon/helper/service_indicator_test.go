// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"fmt"
	"reflect"
	"strings"
	"testing"
	"unicode/utf8"
)

func TestServiceIndicatorLineTexts(t *testing.T) {
	ops := []IndicatorOperator{{Name: "Ann", Kind: "ai"}, {Name: "Bob", Kind: "manual"}}
	for _, c := range []struct {
		l              Locale
		service, quick []string
		more           string
	}{
		{
			LocaleEN,
			[]string{"AI on behalf of Ann is connected to this computer", "Operator Bob is connected to this computer"},
			[]string{"AI on behalf of Ann", "Operator Bob is connected"},
			"… and 2 more",
		},
		{
			LocaleRU,
			[]string{"ИИ от имени Ann подключён к компьютеру", "Оператор Bob подключён к компьютеру"},
			[]string{"ИИ от имени Ann", "Подключён оператор Bob"},
			"… и ещё 2",
		},
	} {
		useLocale(t, c.l)
		if got := TextsFor(c.l).ServiceIndicatorLines(ops); !reflect.DeepEqual(got, c.service) {
			t.Errorf("%v service: %q, want %q", c.l, got, c.service)
		}
		if got := ServiceIndicatorLines(ops); !reflect.DeepEqual(got, c.service) {
			t.Errorf("%v service, current locale: %q", c.l, got)
		}
		// the quick window keeps the old line
		if got := IndicatorLines(ops); !reflect.DeepEqual(got, c.quick) {
			t.Errorf("%v quick: %q, want %q", c.l, got, c.quick)
		}
		if got, want := IndicatorBody(ops), strings.Join(c.quick, "\n"); got != want {
			t.Errorf("%v body: %q, want %q", c.l, got, want)
		}
		many := []IndicatorOperator{{Name: "A"}, {Name: "B"}, {Name: "C"}, {Name: "D"}, {Name: "E"}}
		got := ServiceIndicatorLines(many)
		if len(got) != MaxIndicatorOperators+1 || got[MaxIndicatorOperators] != c.more {
			t.Errorf("%v summary: %q", c.l, got)
		}
	}
}

// The window measures text with a real font; here every rune is 7 logical px wide (generous for bold
// UI text) and a text line is 17 px high.
const (
	modelRune = 7
	modelLine = 17
)

// modelText is the width fit() wraps to at 96 dpi.
var modelText = indicatorTextWidth(0, func(v int) int { return v })

func modelMeasure(s string) int { return modelRune * utf8.RuneCountInString(s) }

func serviceLines(l Locale, ops []IndicatorOperator) []string {
	var lines []string
	for _, p := range TextsFor(l).ServiceIndicatorLines(ops) {
		lines = append(lines, wrapBalanced(p, modelText, modelMeasure)...)
	}
	return lines
}

// modelHeight is the indicator's logical height: the old one, plus what the text of lines in operators
// paragraphs needs beyond its minimum.
func modelHeight(lines, operators int) int {
	return IndicatorBaseHeight + max(0, lines*modelLine+max(0, operators-1)*indicatorOperatorGap-indicatorTextMin)
}

var longNames = map[string]string{
	"Latin":    strings.Repeat("Maximilian ", 7) + "Ann",
	"Cyrillic": strings.Repeat("Александра ", 7) + "Яна",
	"one word": strings.Repeat("W", 80),
}

func operators(name string, n int) []IndicatorOperator {
	ops := make([]IndicatorOperator, n)
	for i := range ops {
		ops[i] = IndicatorOperator{Name: name, Kind: []string{"ai", "manual"}[i%2]}
	}
	return ops
}

func TestOneOrdinaryNameKeepsTheSize(t *testing.T) {
	for _, l := range []Locale{LocaleEN, LocaleRU} {
		for _, kind := range []string{"ai", "manual"} {
			n := len(serviceLines(l, []IndicatorOperator{{Name: "John Smith", Kind: kind}}))
			// the minimum text row holds two lines
			if n < 1 || n > 2 {
				t.Errorf("%v %s: %d lines", l, kind, n)
			}
		}
	}
}

func TestLongNamesWrapAndAreNotCut(t *testing.T) {
	squash := func(s []string) string { return strings.ReplaceAll(strings.Join(s, ""), " ", "") }
	for script, name := range longNames {
		if utf8.RuneCountInString(name) != 80 {
			t.Fatalf("%s: the name has %d runes", script, utf8.RuneCountInString(name))
		}
		for _, l := range []Locale{LocaleEN, LocaleRU} {
			prev := 0
			// 4 operators is 3 named ones plus the summary line
			for n := 1; n <= MaxIndicatorOperators+1; n++ {
				ops := operators(name, n)
				paras := TextsFor(l).ServiceIndicatorLines(ops)
				lines := serviceLines(l, ops)
				what := fmt.Sprintf("%s %v, %d operators", script, l, n)
				sum := 0
				for _, p := range paras {
					w := wrapBalanced(p, modelText, modelMeasure)
					if modelMeasure(p) > modelText && len(w) < 2 {
						t.Errorf("%s: %q did not wrap", what, p)
					}
					sum += len(w)
				}
				if len(lines) != sum {
					t.Errorf("%s: %d lines, the paragraphs make %d", what, len(lines), sum)
				}
				for _, line := range lines {
					if modelMeasure(line) > modelText {
						t.Errorf("%s: line too wide: %q", what, line)
					}
				}
				if squash(lines) != squash(paras) {
					t.Errorf("%s: text cut: %q", what, lines)
				}
				if len(lines) <= prev || modelHeight(len(lines), len(paras)) < modelHeight(prev, len(paras)) {
					t.Errorf("%s: %d lines after %d", what, len(lines), prev)
				}
				prev = len(lines)
			}
		}
	}
}

func TestIndicatorGrowthIsMonotonic(t *testing.T) {
	for _, l := range []Locale{LocaleEN, LocaleRU} {
		prev := 0
		for length := 1; length <= 80; length++ {
			n := len(serviceLines(l, operators(strings.Repeat("n", length), 1)))
			if n < prev {
				t.Fatalf("%v: %d lines at length %d after %d", l, n, length, prev)
			}
			prev = n
		}
	}
	for n := 2; n <= MaxIndicatorOperators; n++ {
		if IndicatorHeight(n) < IndicatorHeight(n-1) {
			t.Fatalf("quick window shrinks at %d operators", n)
		}
	}
}

type screen struct {
	name      string
	w, h, dpi int
}

func TestGrownIndicatorAndConsentOnRealScreens(t *testing.T) {
	// the tallest indicator the model produces
	tallest := 0
	for _, name := range longNames {
		for _, l := range []Locale{LocaleEN, LocaleRU} {
			tallest = max(tallest, modelHeight(len(serviceLines(l, operators(name, MaxIndicatorOperators+1))), MaxIndicatorOperators+1))
		}
	}
	indicators := []int{IndicatorBaseHeight, (IndicatorBaseHeight + tallest) / 2, tallest}
	for _, s := range []screen{
		{"1920x1080 100%", 1920, 1080, 96},
		{"1024x768 100%", 1024, 768, 96},
		{"1366x768 150%", 1366, 768, 144},
		{"1920x1080 150%", 1920, 1080, 144},
		{"1920x1080 200%", 1920, 1080, 192},
		{"3840x2160 200%", 3840, 2160, 192},
		{"1280x720 150%", 1280, 720, 144},
		{"1280x720 200%", 1280, 720, 192},
	} {
		px := func(v int) int { return v * s.dpi / 96 }
		mon := pxRect{0, 0, s.w, s.h}
		bar := px(40)
		for edge, wa := range map[string]pxRect{
			"bottom": {0, 0, s.w, s.h - bar},
			"top":    {0, bar, s.w, s.h},
			"left":   {bar, 0, s.w, s.h},
			"right":  {0, 0, s.w - bar, s.h},
		} {
			for _, ih := range indicators {
				w, h, gap := px(IndicatorWidth), px(ih), px(windowGap)
				ix, iy := anchorPoint(wa, mon, w, h, s.dpi)
				ind := rectOf(ix, iy, w, h)
				if h+gap <= wa.B-wa.T && !ind.within(wa) {
					t.Errorf("%s %s: indicator %+v off %+v", s.name, edge, ind, wa)
				}
				for _, ch := range []int{200, 280, 360} {
					cw, chh := px(consentWidth), px(ch)
					vertical := h+chh+3*gap <= wa.B-wa.T
					beside := w+cw+3*gap <= wa.R-wa.L && chh+2*gap <= wa.B-wa.T
					if !vertical && !beside {
						continue // two such windows do not fit this screen
					}
					cx, cy := stackedPoint(wa, mon, cw, chh, s.dpi, ind)
					con := rectOf(cx, cy, cw, chh)
					if con.overlaps(ind) || !con.within(wa) {
						t.Errorf("%s %s, indicator %d consent %d: consent %+v indicator %+v work %+v",
							s.name, edge, ih, ch, con, ind, wa)
					}
				}
			}
		}
	}
}

func TestConsentGoesBesideTheIndicatorWithoutRoomAboveOrBelow(t *testing.T) {
	mon := pxRect{0, 0, 1366, 768}
	const dpi, w, h, ch = 144, 540, 405, 420
	gap := windowGap * dpi / 96
	for edge, wa := range map[string]pxRect{
		"bottom": {0, 0, 1366, 708},
		"top":    {0, 60, 1366, 768},
		"left":   {60, 0, 1366, 768},
		"right":  {0, 0, 1306, 768},
	} {
		ix, iy := anchorPoint(wa, mon, w, h, dpi)
		ind := rectOf(ix, iy, w, h)
		cx, cy := stackedPoint(wa, mon, w, ch, dpi, ind)
		con := rectOf(cx, cy, w, ch)
		if con.overlaps(ind) || !con.within(wa) {
			t.Errorf("%s: consent %+v indicator %+v", edge, con, ind)
			continue
		}
		d := ind.L - con.R
		if edge == "left" {
			d = con.L - ind.R
		}
		if d < 0 || d > gap {
			t.Errorf("%s: not beside: consent %+v indicator %+v", edge, con, ind)
		}
		if edge == "top" && con.T != ind.T {
			t.Errorf("%s: tops differ: %+v %+v", edge, con, ind)
		}
		if edge != "top" && con.B != ind.B {
			t.Errorf("%s: bottoms differ: %+v %+v", edge, con, ind)
		}
	}
}
