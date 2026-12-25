// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"errors"
	"fmt"
	"strings"
	"time"
	"unicode"
)

// The check of the helper's prompt and indicator windows: the parts that need no Windows. wincheck_windows.go
// reads from Windows what is judged here.

const (
	checkEvery      = 50 * time.Millisecond // poll of a window that is being shown
	promptCheckWait = 2 * time.Second       // a prompt that is still incomplete then is refused
	// guardEvery is how often a guarded window is checked: when something minimized or hid it (Win+D, "show
	// desktop", another program), it is shown again, on top, without taking the focus.
	guardEvery = 500 * time.Millisecond
	lostAfter  = 3 * time.Second // an indicator found bad for this long is lost
	// lostTicks is how many guard ticks in a row span lostAfter.
	lostTicks = int(lostAfter/guardEvery) + 1
	minPlace  = 8 // logical px: least width of a drawn text
	// sideSlack is more than a window's frame and margins take of its width, in logical px.
	sideSlack = 64
)

// layoutDue reports whether the window gets a new layout after this many failed checks in a row, checkEvery apart:
// after the first, the second, the fourth and so on, so that each request has twice the time of the one before.
func layoutDue(fails int) bool { return fails > 0 && fails&(fails-1) == 0 }

// part is one text a window must show. name is its role, for error texts: never an operator's name. A part is a
// label unless button is set.
type part struct {
	name, text string
	pointSize  int
	button     bool
}

// drawn is what Windows says about a part: read back, never what was asked for. place is the part of it that
// lies inside all its parents. textW and workW are read for a label only.
type drawn struct {
	text    string
	visible bool
	place   pxRect
	textW   int // px: the width of the widest line of text in the control's font; 0: not measured
	workW   int // px: the width of the work area of the window's monitor; 0: not known
}

// check reports why the part is not shown: its text is there (white space aside, so that wrapping does not
// matter), visible, and has room for every line of it. A label is also as wide as the widest of these lines, or,
// for a line wider than the screen, as the work area less sideSlack; one whose text was not measured fails. An
// empty expected text is not a part.
func (p part) check(d drawn, dpi int) error {
	if p.text == "" {
		return nil
	}
	if dpi <= 0 {
		dpi = 96
	}
	// A line is always higher than the font's em, so the height needs no measuring.
	lines := strings.Count(d.text, "\n") + 1
	width := minPlace * dpi / 96
	if !p.button {
		text := d.textW
		if d.workW > 0 {
			text = min(text, d.workW-sideSlack*dpi/96)
		}
		width = max(width, text)
	}
	switch {
	case !sameText(p.text, d.text):
		return fmt.Errorf("helper: %s: text missing", p.name)
	case !d.visible:
		return fmt.Errorf("helper: %s: not visible", p.name)
	case !p.button && d.textW <= 0:
		return fmt.Errorf("helper: %s: text not measured", p.name)
	case d.place.R-d.place.L < width || d.place.B-d.place.T < lines*(p.pointSize*dpi/72):
		return fmt.Errorf("helper: %s: no room", p.name)
	}
	return nil
}

// shownLines are the lines of a label's text as they are drawn: without the white space that ends a line and,
// unless the control takes '&' literally (noPrefix), without the '&' that marks a mnemonic ("&&" draws one).
func shownLines(text string, noPrefix bool) []string {
	lines := strings.Split(text, "\n")
	for i, line := range lines {
		line = strings.TrimRight(line, "\r ")
		if !noPrefix {
			parts := strings.Split(line, "&&")
			for j := range parts {
				parts[j] = strings.ReplaceAll(parts[j], "&", "")
			}
			line = strings.Join(parts, "&")
		}
		lines[i] = line
	}
	return lines
}

// sameText reports whether want and got are equal when all white space is left out of both.
func sameText(want, got string) bool {
	bare := func(s string) string {
		return strings.Map(func(r rune) rune {
			if unicode.IsSpace(r) {
				return -1
			}
			return r
		}, s)
	}
	return bare(want) == bare(got)
}

// intersect is the area that r and o share; the zero rectangle when they share none.
func (r pxRect) intersect(o pxRect) pxRect {
	r = pxRect{max(r.L, o.L), max(r.T, o.T), min(r.R, o.R), min(r.B, o.B)}
	if r.R <= r.L || r.B <= r.T {
		return pxRect{}
	}
	return r
}

// standing is the state of a top-level window. inside: entirely on its monitor; onMonitor: at least partly.
type standing struct {
	visible, iconic, topmost bool
	monitors                 int
	onMonitor, inside        bool
}

// check reports why the window does not stand on screen. strict (the first show of the service's indicator)
// asks for the whole window on a monitor. Otherwise a part of it is enough, and without any monitor the
// position is not judged.
func (s standing) check(strict bool) error {
	switch {
	case !s.visible:
		return errors.New("helper: indicator window not visible")
	case s.iconic:
		return errors.New("helper: indicator window minimized")
	case !s.topmost:
		return errors.New("helper: indicator window not topmost")
	case strict && (!s.inside || s.monitors == 0), !strict && !s.onMonitor && s.monitors != 0:
		return errors.New("helper: indicator window off screen")
	}
	return nil
}

// displays is what the screens look like: their number, the virtual desktop and the window's DPI.
type displays struct{ n, x, y, w, h, dpi int }

// guardCount counts the consecutive guard ticks that found the indicator bad.
type guardCount struct {
	gen      int // the content the count is about
	fails    int
	reported bool // this row of bad ticks was reported
	last     displays
	seen     bool
}

// tick takes what one tick found of the window's content number gen. Another content than at the last tick starts
// the count anew. So does a change of the displays since the last tick (moved). lost is true once in a row of bad
// ticks: on the first one that finds lostTicks or more of them.
func (g *guardCount) tick(gen int, now displays, err error) (moved, lost bool) {
	if gen != g.gen {
		g.gen, g.fails, g.reported = gen, 0, false
	}
	moved = g.seen && now != g.last
	g.last, g.seen = now, true
	if moved || err == nil {
		g.fails, g.reported = 0, false
		return moved, false
	}
	g.fails++
	if g.reported || g.fails < lostTicks {
		return false, false
	}
	g.reported = true
	return false, true
}
