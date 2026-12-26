// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"errors"
	"slices"
	"strings"
	"testing"
	"time"
)

// roomy is what Windows reports of a text that is drawn in full.
func roomy(text string) drawn {
	return drawn{text: text, visible: true, place: pxRect{10, 10, 2010, 510}, textW: 100}
}

func TestPartCheck(t *testing.T) {
	en := "Operator " + strings.Repeat("Maximilian Alexander ", 4)[:80] + " is connected"
	ru := "Подключён оператор " + strings.Repeat("Константинопольский ", 4)
	solid := "Operator " + strings.Repeat("x", 80) + " is connected"
	nbsp := "Operator Ann\u00a0Lee is connected"

	cases := []struct {
		name string
		want string
		d    drawn
		ok   bool
	}{
		{"same text", "Operator Ann is connected", roomy("Operator Ann is connected"), true},
		{"wrapped at spaces", en, roomy(strings.Join(wrapText(en, 30, runeWidth), "\n")), true},
		{"wrapped balanced", en, roomy(strings.Join(wrapBalanced(en, 30, runeWidth), "\n")), true},
		{"wrapped, Russian", ru, roomy(strings.Join(wrapText(ru, 25, runeWidth), "\n")), true},
		{"wrapped balanced, Russian", ru, roomy(strings.Join(wrapBalanced(ru, 25, runeWidth), "\n")), true},
		{"wrapped inside a word", solid, roomy(strings.Join(wrapText(solid, 20, runeWidth), "\n")), true},
		{"wrapped balanced inside a word", solid, roomy(strings.Join(wrapBalanced(solid, 20, runeWidth), "\n")), true},
		{"non-breaking space", nbsp, roomy(strings.Join(wrapText(nbsp, 12, runeWidth), "\n")), true},
		{"CRLF line ends", "one two", roomy("one\r\ntwo"), true},
		{"nothing read back", "Operator Ann is connected", roomy(""), false},
		{"only white space read back", "Operator Ann is connected", roomy(" \n "), false},
		{"the names of before", "Operator Bob is connected", roomy("Operator Ann is connected"), false},
		{"one of two names", "Operator Ann is connected\nOperator Bob is connected", roomy("Operator Ann is connected"), false},
		{"cut short", "Operator Ann is connected", roomy("Operator Ann is"), false},
		{"hidden", "Ann", drawn{text: "Ann", textW: 1, place: pxRect{0, 0, 200, 50}}, false},
		{"empty place", "Ann", drawn{text: "Ann", textW: 1, visible: true}, false},
		{"no width", "Ann", drawn{text: "Ann", textW: 1, visible: true, place: pxRect{5, 0, 5, 50}}, false},
		{"no height", "Ann", drawn{text: "Ann", textW: 1, visible: true, place: pxRect{0, 5, 200, 5}}, false},
		{"width 7", "Ann", drawn{text: "Ann", textW: 1, visible: true, place: pxRect{0, 0, 7, 50}}, false},
		{"one line high for two lines of text", "Ann Bob",
			drawn{text: "Ann\nBob", visible: true, place: pxRect{0, 0, 200, 20}, textW: 30}, false},
		{"two lines high for two lines of text", "Ann Bob",
			drawn{text: "Ann\nBob", visible: true, place: pxRect{0, 0, 200, 32}, textW: 30}, true},
		// An expected text that is empty is not a part of the window.
		{"no expected text", "", drawn{}, true},
	}
	for _, c := range cases {
		err := part{name: "operator 2", text: c.want, pointSize: 12}.check(c.d, 96)
		if (err == nil) != c.ok {
			t.Errorf("%s: check = %v, want ok=%v", c.name, err, c.ok)
		}
	}
}

// The least place is 8 logical px wide and one em of the font high for every line read back.
func TestPartCheckLeastPlace(t *testing.T) {
	for _, c := range []struct{ dpi, w, h int }{{96, 8, 16}, {120, 10, 20}, {144, 12, 24}, {192, 16, 32}} {
		for lines, text := range map[int]string{1: "Ann", 2: "Ann\nBob", 3: "Ann\nBob\nEve"} {
			p := part{name: "headline", text: text, pointSize: 12}
			at := func(w, h int) error {
				return p.check(drawn{text: text, visible: true, place: pxRect{100, 100, 100 + w, 100 + h}, textW: 1}, c.dpi)
			}
			if err := at(c.w, c.h*lines); err != nil {
				t.Errorf("%d dpi, %d lines: the least place refused: %v", c.dpi, lines, err)
			}
			if at(c.w-1, c.h*lines) == nil {
				t.Errorf("%d dpi, %d lines: width %d accepted", c.dpi, lines, c.w-1)
			}
			if at(c.w, c.h*lines-1) == nil {
				t.Errorf("%d dpi, %d lines: height %d accepted", c.dpi, lines, c.h*lines-1)
			}
		}
	}
}

// A label is as wide as the widest line of the text it holds, measured; a line wider than the screen asks for the
// width of the work area less the slack. A button sizes itself.
func TestPartCheckTextWidth(t *testing.T) {
	const old, now = "Operator Ann is connected", "Operator Maximilian is connected"
	label := part{name: "operator 1", text: now, pointSize: 8}
	button := part{name: "Abort button", text: now, pointSize: 8, button: true}
	at := func(w, textW, workW int) drawn {
		return drawn{text: now, visible: true, place: pxRect{50, 0, 50 + w, 40}, textW: textW, workW: workW}
	}
	oldW, nowW := 7*len(old), 7*len(now)
	cases := []struct {
		name string
		p    part
		d    drawn
		dpi  int
		ok   bool
	}{
		{"wide enough for the old name, not for the new one", label, at(oldW, nowW, 1920), 96, false},
		{"one px short", label, at(nowW-1, nowW, 1920), 96, false},
		{"as wide as the text", label, at(nowW, nowW, 1920), 96, true},
		{"not measured", label, at(2000, 0, 1920), 96, false},
		{"work area not known", label, at(959, 3000, 0), 96, false},
		{"longer than the screen, as wide as it can be", label, at(960, 3000, 1024), 96, true},
		{"longer than the screen, narrower than it can be", label, at(959, 3000, 1024), 96, false},
		{"longer than the screen at 144 dpi", label, at(928, 3000, 1024), 144, true},
		{"longer than the screen at 144 dpi, narrower", label, at(927, 3000, 1024), 144, false},
		{"a button", button, at(20, 0, 0), 96, true},
	}
	for _, c := range cases {
		if err := c.p.check(c.d, c.dpi); (err == nil) != c.ok {
			t.Errorf("%s: check = %v, want ok=%v", c.name, err, c.ok)
		}
	}
}

func TestShownLines(t *testing.T) {
	for _, c := range []struct {
		text     string
		noPrefix bool
		want     []string
	}{
		{"Ann", false, []string{"Ann"}},
		{"Ann \r\nBob  ", false, []string{"Ann", "Bob"}},
		{"Tom & Jerry && Co", false, []string{"Tom  Jerry & Co"}},
		{"&&& R&D &", false, []string{"& RD "}},
		{"Tom & Jerry && Co", true, []string{"Tom & Jerry && Co"}},
	} {
		if got := shownLines(c.text, c.noPrefix); !slices.Equal(got, c.want) {
			t.Errorf("shownLines(%q, %v) = %q, want %q", c.text, c.noPrefix, got, c.want)
		}
	}
}

// The error text names the part by its role, never by what it says: it goes to the log.
func TestPartCheckErrorNamesTheRole(t *testing.T) {
	p := part{name: "operator 2", text: "Operator Zebedee is connected", pointSize: 8}
	for _, d := range []drawn{{}, roomy("Operator Quentin is connected"), {text: p.text}, {text: p.text, visible: true}} {
		err := p.check(d, 96)
		if err == nil {
			t.Fatalf("accepted %+v", d)
		}
		if msg := err.Error(); !strings.Contains(msg, "operator 2") || strings.Contains(msg, "Zebedee") || strings.Contains(msg, "Quentin") {
			t.Errorf("error %q must name the role and no operator", msg)
		}
	}
}

func TestStandingCheck(t *testing.T) {
	good := standing{visible: true, topmost: true, monitors: 1, onMonitor: true, inside: true}
	with := func(f func(*standing)) standing {
		s := good
		f(&s)
		return s
	}
	cases := []struct {
		name          string
		s             standing
		strict, loose bool // passes the strict and the other check
	}{
		{"standing", good, true, true},
		{"hidden", with(func(s *standing) { s.visible = false }), false, false},
		{"minimized", with(func(s *standing) { s.iconic = true }), false, false},
		{"not topmost", with(func(s *standing) { s.topmost = false }), false, false},
		{"partly off its monitor", with(func(s *standing) { s.inside = false }), false, true},
		{"off every monitor", with(func(s *standing) { s.inside, s.onMonitor = false, false }), false, false},
		// with no monitor at all the position cannot be judged, the rest still can
		{"no monitor", with(func(s *standing) { s.monitors, s.inside, s.onMonitor = 0, false, false }), false, true},
		{"no monitor, hidden", with(func(s *standing) { s.monitors, s.onMonitor, s.visible = 0, false, false }), false, false},
		{"no monitor, minimized", with(func(s *standing) { s.monitors, s.onMonitor, s.iconic = 0, false, true }), false, false},
		{"no monitor, not topmost", with(func(s *standing) { s.monitors, s.onMonitor, s.topmost = 0, false, false }), false, false},
		{"nothing known", standing{}, false, false},
	}
	for _, c := range cases {
		if err := c.s.check(true); (err == nil) != c.strict {
			t.Errorf("%s: strict check = %v, want ok=%v", c.name, err, c.strict)
		}
		if err := c.s.check(false); (err == nil) != c.loose {
			t.Errorf("%s: check = %v, want ok=%v", c.name, err, c.loose)
		}
	}
}

func TestGuardCount(t *testing.T) {
	one := displays{n: 1, w: 1920, h: 1080, dpi: 96}
	bad := errors.New("not there")
	// run feeds n ticks of the same state and wants neither a move nor a report.
	run := func(t *testing.T, g *guardCount, d displays, err error, n int) {
		t.Helper()
		for i := 1; i <= n; i++ {
			if moved, lost := g.tick(0, d, err); moved || lost {
				t.Fatalf("tick %d of %d: moved=%v lost=%v", i, n, moved, lost)
			}
		}
	}
	report := func(t *testing.T, g *guardCount, d displays) {
		t.Helper()
		if moved, lost := g.tick(0, d, bad); moved || !lost {
			t.Fatalf("want the report, got moved=%v lost=%v", moved, lost)
		}
	}

	t.Run("the seventh bad tick in a row, once", func(t *testing.T) {
		var g guardCount // the first tick is not a change of the displays
		run(t, &g, one, bad, 6)
		report(t, &g, one)
		run(t, &g, one, bad, 30)
	})
	t.Run("a count past the limit reports, once", func(t *testing.T) {
		g := guardCount{fails: lostTicks + 1}
		report(t, &g, one)
		run(t, &g, one, bad, 30)
	})
	t.Run("another content starts over", func(t *testing.T) {
		for name, before := range map[string]int{"before the report": 6, "after the report": 7} {
			var g guardCount
			for i := 0; i < before; i++ {
				g.tick(0, one, bad)
			}
			for i := 1; i < lostTicks; i++ {
				if _, lost := g.tick(1, one, bad); lost {
					t.Fatalf("%s: report on tick %d of the new content", name, i)
				}
			}
			if _, lost := g.tick(1, one, bad); !lost {
				t.Fatalf("%s: no report for the new content", name)
			}
		}
	})
	t.Run("a good tick starts over", func(t *testing.T) {
		var g guardCount
		for i := 0; i < 5; i++ {
			run(t, &g, one, bad, 6)
			run(t, &g, one, nil, 1)
		}
		run(t, &g, one, bad, 6)
		report(t, &g, one)
	})
	for name, other := range map[string]displays{
		"resolution":      {n: 1, w: 1024, h: 768, dpi: 96},
		"monitor added":   {n: 2, w: 1920, h: 1080, dpi: 96},
		"monitor removed": {n: 0, w: 1920, h: 1080, dpi: 96},
		"origin":          {n: 1, x: -1920, w: 1920, h: 1080, dpi: 96},
		"origin height":   {n: 1, y: -1080, w: 1920, h: 1080, dpi: 96},
		"DPI":             {n: 1, w: 1920, h: 1080, dpi: 144},
	} {
		t.Run("a change of the displays starts over: "+name, func(t *testing.T) {
			var g guardCount
			run(t, &g, one, bad, 6)
			if moved, lost := g.tick(0, other, bad); !moved || lost {
				t.Fatalf("on the change: moved=%v lost=%v", moved, lost)
			}
			run(t, &g, other, bad, 6)
			report(t, &g, other)
		})
	}
	t.Run("displays that change on every tick never report", func(t *testing.T) {
		var g guardCount
		for i := 0; i < 50; i++ {
			d := one
			d.w += i
			if moved, lost := g.tick(0, d, bad); lost || moved != (i > 0) {
				t.Fatalf("tick %d: moved=%v lost=%v", i, moved, lost)
			}
		}
	})
}

func TestWindowCheckTimes(t *testing.T) {
	if promptCheckWait != 2*time.Second || lostAfter != 3*time.Second {
		t.Fatalf("prompt wait %v, lost after %v", promptCheckWait, lostAfter)
	}
	// the report comes after at least lostAfter of bad ticks, guardEvery apart
	if span := time.Duration(lostTicks-1) * guardEvery; span != lostAfter {
		t.Fatalf("%d ticks of %v span %v", lostTicks, guardEvery, span)
	}
}

// A window that stays incomplete gets a new layout at once, then ever more rarely: often enough to be complete
// well inside the limits, and with more and more time for the layout in work to end.
func TestLayoutDue(t *testing.T) {
	due := func(checks int) (at []int) {
		for n := 0; n < checks; n++ {
			if layoutDue(n) {
				at = append(at, n)
			}
		}
		return at
	}
	prompt := due(int(promptCheckWait / checkEvery)) // the last failed check refuses the prompt
	if want := []int{1, 2, 4, 8, 16, 32}; !slices.Equal(prompt, want) {
		t.Fatalf("a prompt gets layouts after the failed checks %v, want %v", prompt, want)
	}
	indicator := due(int(5 * time.Second / checkEvery))
	if want := []int{1, 2, 4, 8, 16, 32, 64}; !slices.Equal(indicator, want) {
		t.Fatalf("an indicator gets layouts after the failed checks %v, want %v", indicator, want)
	}
	for _, n := range []int{-4, -1, 0} {
		if layoutDue(n) {
			t.Errorf("layoutDue(%d)", n)
		}
	}
}

func TestIntersect(t *testing.T) {
	base := pxRect{0, 0, 100, 50}
	for _, c := range []struct {
		name    string
		o, want pxRect
	}{
		{"same", base, base},
		{"inside", pxRect{10, 5, 20, 15}, pxRect{10, 5, 20, 15}},
		{"around", pxRect{-10, -10, 200, 200}, base},
		{"over the top left corner", pxRect{-10, -10, 30, 20}, pxRect{0, 0, 30, 20}},
		{"over the bottom right corner", pxRect{90, 40, 130, 80}, pxRect{90, 40, 100, 50}},
		{"apart sideways", pxRect{200, 0, 300, 50}, pxRect{}},
		{"apart upwards", pxRect{0, -80, 100, -10}, pxRect{}},
		{"touching", pxRect{100, 0, 150, 50}, pxRect{}},
		{"empty", pxRect{}, pxRect{}},
	} {
		if got := base.intersect(c.o); got != c.want {
			t.Errorf("%s: %v.intersect(%v) = %v, want %v", c.name, base, c.o, got, c.want)
		}
		if got := c.o.intersect(base); got != c.want {
			t.Errorf("%s: %v.intersect(%v) = %v, want %v", c.name, c.o, base, got, c.want)
		}
	}
}
