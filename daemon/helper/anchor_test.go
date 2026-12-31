// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import "testing"

var (
	monFull    = pxRect{0, 0, 1920, 1080}
	workBottom = pxRect{0, 0, 1920, 1040} // taskbar at the bottom (40 px)
	workTop    = pxRect{0, 40, 1920, 1080}
	workLeft   = pxRect{60, 0, 1920, 1080}
)

func rectOf(x, y, w, h int) pxRect { return pxRect{x, y, x + w, y + h} }

func TestAnchorIsTheBottomRightOfTheWorkArea(t *testing.T) {
	x, y := anchorPoint(workBottom, monFull, 360, 120, 96)
	r := rectOf(x, y, 360, 120)
	if r.R != workBottom.R-windowGap || r.B != workBottom.B-windowGap || !r.within(workBottom) {
		t.Fatalf("%+v", r)
	}
	// 150% DPI: wider gap, still inside
	x, y = anchorPoint(workBottom, monFull, 540, 180, 144)
	if r := rectOf(x, y, 540, 180); r.R != workBottom.R-12 || r.B != workBottom.B-12 {
		t.Fatalf("%+v", r)
	}
}

func TestAnchorFollowsATaskbarOnTopOrLeftAndStaysOnScreen(t *testing.T) {
	x, y := anchorPoint(workTop, monFull, 360, 120, 96)
	if r := rectOf(x, y, 360, 120); r.T != workTop.T+windowGap || r.R != workTop.R-windowGap {
		t.Fatalf("top: %+v", r)
	}
	x, y = anchorPoint(workLeft, monFull, 360, 120, 96)
	if r := rectOf(x, y, 360, 120); r.L != workLeft.L+windowGap || r.B != workLeft.B-windowGap {
		t.Fatalf("left: %+v", r)
	}
	// a window larger than the work area is clamped to its origin, never off the left or top
	x, y = anchorPoint(pxRect{0, 0, 300, 200}, pxRect{0, 0, 300, 240}, 360, 300, 96)
	if x != 0 || y != 0 {
		t.Fatalf("%d,%d", x, y)
	}
}

func TestConsentSitsDirectlyAboveTheIndicatorWithoutOverlap(t *testing.T) {
	for name, wa := range map[string]pxRect{"bottom": workBottom, "left": workLeft} {
		ix, iy := anchorPoint(wa, monFull, 360, 100, 96)
		ind := rectOf(ix, iy, 360, 100)
		cx, cy := stackedPoint(wa, monFull, 360, 195, 96, ind)
		con := rectOf(cx, cy, 360, 195)
		if con.overlaps(ind) {
			t.Fatalf("%s: consent %+v overlaps the indicator %+v", name, con, ind)
		}
		if !con.within(wa) || !ind.within(wa) {
			t.Fatalf("%s: off the work area: %+v %+v", name, con, ind)
		}
		if con.B > ind.T || ind.T-con.B > windowGap {
			t.Fatalf("%s: not directly above: consent %+v indicator %+v", name, con, ind)
		}
		if name == "bottom" && con.R != ind.R {
			t.Fatalf("not in the indicator's column: %+v %+v", con, ind)
		}
		// the indicator grows with operator lines: the prompt moves up with it, still no overlap
		ix, iy = anchorPoint(wa, monFull, 360, 160, 96)
		ind = rectOf(ix, iy, 360, 160)
		cx, cy = stackedPoint(wa, monFull, 360, 195, 96, ind)
		if con = rectOf(cx, cy, 360, 195); con.overlaps(ind) || !con.within(wa) {
			t.Fatalf("%s grown: %+v %+v", name, con, ind)
		}
	}
	// a taskbar on top: the prompt goes below the indicator
	ix, iy := anchorPoint(workTop, monFull, 360, 100, 96)
	ind := rectOf(ix, iy, 360, 100)
	cx, cy := stackedPoint(workTop, monFull, 360, 195, 96, ind)
	if con := rectOf(cx, cy, 360, 195); con.overlaps(ind) || con.T < ind.B || !con.within(workTop) {
		t.Fatalf("top: %+v %+v", con, ind)
	}
}

func TestHelperWindowsAreCompact(t *testing.T) {
	if IndicatorWidth != 360 || consentWidth != 360 {
		t.Fatalf("indicator %d consent %d", IndicatorWidth, consentWidth)
	}
}

var workRight = pxRect{0, 0, 1860, 1080}

// The four corners of the work area, with the gap of the usual corner, wherever the taskbar is.
func TestCornersOfTheWorkArea(t *testing.T) {
	for name, wa := range map[string]pxRect{"bottom": workBottom, "top": workTop, "left": workLeft, "right": workRight,
		"a second monitor": {-1280, 100, 0, 1060}} {
		for _, dpi := range []int{96, 144, 192} {
			s, gap := pxSize{360 * dpi / 96, 150 * dpi / 96}, 8*dpi/96
			l, r := wa.L+gap, wa.R-gap-s.W
			top, bottom := wa.T+gap, wa.B-gap-s.H
			for corner, want := range map[string]pxRect{
				"top_left": rectOf(l, top, s.W, s.H), "top_right": rectOf(r, top, s.W, s.H),
				"bottom_left": rectOf(l, bottom, s.W, s.H), "bottom_right": rectOf(r, bottom, s.W, s.H),
			} {
				x, y := cornerPoint(wa, corner, s, dpi)
				if got := rectOf(x, y, s.W, s.H); got != want || !got.within(wa) {
					t.Errorf("%s %d dpi %s: %+v, want %+v", name, dpi, corner, got, want)
				}
				p := placement{kind: placeAgent, corner: corner}
				if got := p.rect(placeScreen{work: wa, mon: monFull}, s, dpi); got != want {
					t.Errorf("%s %d dpi %s: rect %+v, want %+v", name, dpi, corner, got, want)
				}
			}
		}
	}
	// an unknown DPI is 96; a window larger than the work area keeps its left and top
	if x, y := cornerPoint(workBottom, "top_left", pxSize{360, 150}, 0); x != 8 || y != 8 {
		t.Errorf("dpi 0: %d,%d", x, y)
	}
	small := pxRect{10, 20, 310, 120}
	for _, corner := range placeCorners {
		if x, y := cornerPoint(small, corner, pxSize{360, 150}, 96); x != small.L || y != small.T {
			t.Errorf("%s of a smaller work area: %d,%d", corner, x, y)
		}
	}
}

// The zero placement is where the windows stood before there were places.
func TestTheUsualPlacementIsTheAnchor(t *testing.T) {
	for name, wa := range map[string]pxRect{"bottom": workBottom, "top": workTop, "left": workLeft, "right": workRight} {
		for _, dpi := range []int{96, 144, 192} {
			ind, prompt := pxSize{360 * dpi / 96, 150 * dpi / 96}, pxSize{360 * dpi / 96, 250 * dpi / 96}
			sc := placeScreen{work: wa, mon: monFull}
			x, y := anchorPoint(wa, monFull, ind.W, ind.H, dpi)
			want := rectOf(x, y, ind.W, ind.H)
			if got := (placement{}).rect(sc, ind, dpi); got != want {
				t.Errorf("%s %d: indicator %+v, want %+v", name, dpi, got, want)
			}
			cx, cy := stackedPoint(wa, monFull, prompt.W, prompt.H, dpi, want)
			beside := rectOf(cx, cy, prompt.W, prompt.H)
			i, q, home := placeBoth(placement{}, sc, ind, prompt, dpi, dpi)
			if i != want || q != beside || home {
				t.Errorf("%s %d: %+v %+v home %v, want %+v %+v", name, dpi, i, q, home, want, beside)
			}
			x, y = anchorPoint(wa, monFull, prompt.W, prompt.H, dpi)
			if r, room := promptRect(sc, prompt, dpi, nil); r != rectOf(x, y, prompt.W, prompt.H) || !room {
				t.Errorf("%s %d: a prompt alone at %+v, room %v", name, dpi, r, room)
			}
		}
	}
	// the corner by the clock is the usual place, so a request for it moves nothing
	s := pxSize{360, 150}
	for corner, wa := range map[string]pxRect{"bottom_right": workBottom, "top_right": workTop, "bottom_left": workLeft} {
		sc := placeScreen{work: wa, mon: monFull}
		if a, u := (placement{kind: placeAgent, corner: corner}).rect(sc, s, 96), (placement{}).rect(sc, s, 96); a != u {
			t.Errorf("%s: %+v, usual %+v", corner, a, u)
		}
	}
}

func TestThePersonsPlaceKeepsItsNearestEdges(t *testing.T) {
	size, higher := pxSize{360, 150}, pxSize{360, 300}
	for _, c := range []struct {
		name  string
		at    pxRect
		grown pxRect // the same place with a higher window
	}{
		{"top left", rectOf(100, 200, 360, 150), rectOf(100, 200, 360, 300)},
		{"top right", rectOf(1400, 200, 360, 150), rectOf(1400, 200, 360, 300)},
		{"bottom left", rectOf(100, 700, 360, 150), rectOf(100, 550, 360, 300)},
		{"bottom right", rectOf(1400, 700, 360, 150), rectOf(1400, 550, 360, 300)},
		{"flush with the corner", rectOf(1560, 890, 360, 150), rectOf(1560, 740, 360, 300)},
	} {
		p := personPlacement(workBottom, c.at)
		if p.kind != placePerson || p.at != c.at {
			t.Errorf("%s: %+v", c.name, p)
		}
		// the clock's work area plays no part in a person's place
		sc := placeScreen{work: workTop, mon: monFull, person: workBottom}
		if got := p.rect(sc, size, 96); got != c.at {
			t.Errorf("%s: %+v, dropped at %+v", c.name, got, c.at)
		}
		if got := p.rect(sc, higher, 96); got != c.grown {
			t.Errorf("%s, higher: %+v, want %+v", c.name, got, c.grown)
		}
	}
	// wider too: the right edge stays
	p := personPlacement(workBottom, rectOf(1400, 700, 360, 150))
	if got := p.rect(placeScreen{person: workBottom}, pxSize{540, 225}, 144); got != rectOf(1220, 625, 540, 225) {
		t.Errorf("another DPI: %+v", got)
	}
}

func TestThePersonsPlaceStaysOnItsWorkArea(t *testing.T) {
	size := pxSize{360, 150}
	p := personPlacement(workBottom, rectOf(1400, 700, 360, 150)) // 160 from the right, 190 from the bottom
	for name, c := range map[string]struct{ area, want pxRect }{
		"a smaller work area":      {pxRect{0, 0, 800, 600}, rectOf(280, 260, 360, 150)},
		"another monitor":          {pxRect{1920, 100, 3840, 1140}, rectOf(3320, 800, 360, 150)},
		"too small for the edges":  {pxRect{0, 0, 400, 200}, rectOf(0, 0, 360, 150)},
		"smaller than the window":  {pxRect{50, 60, 350, 160}, rectOf(50, 60, 360, 150)},
		"left of the main monitor": {pxRect{-1280, 0, 0, 720}, rectOf(-520, 380, 360, 150)},
	} {
		if got := p.rect(placeScreen{work: workBottom, mon: monFull, person: c.area}, size, 96); got != c.want {
			t.Errorf("%s: %+v, want %+v", name, got, c.want)
		}
	}
	// the distance that does not fit is given up, the window is whole
	q := personPlacement(workBottom, rectOf(900, 100, 360, 150))
	if got := q.rect(placeScreen{person: pxRect{0, 0, 800, 600}}, size, 96); got != rectOf(0, 100, 360, 150) {
		t.Errorf("clamped on the left: %+v", got)
	}
}

// The prompt never gives way: it is at its usual place, or beside the indicator that stands there; without room for
// both the indicator is computed at the usual corner and its place is kept for later.
func TestThePromptAndAMovedIndicator(t *testing.T) {
	ind, prompt := pxSize{360, 150}, pxSize{360, 250}
	sc := placeScreen{work: workBottom, mon: monFull, person: workBottom}
	usualPrompt := rectOf(1920-8-360, 1040-8-250, 360, 250)
	topLeft := placement{kind: placeAgent, corner: "top_left"}

	i, q, home := placeBoth(topLeft, sc, ind, prompt, 96, 96)
	if i != rectOf(8, 8, 360, 150) || q != usualPrompt || home {
		t.Errorf("the usual place: %+v %+v home %v", i, q, home)
	}
	if i, q, home = placeBoth(topLeft, sc, ind, pxSize{}, 96, 96); i != rectOf(8, 8, 360, 150) || q != (pxRect{}) || home {
		t.Errorf("no prompt: %+v %+v home %v", i, q, home)
	}

	// the indicator where the prompt would be: the prompt goes beside it, the indicator stays
	moved := personPlacement(workBottom, rectOf(1500, 800, 360, 150))
	i, q, home = placeBoth(moved, sc, ind, prompt, 96, 96)
	if i != rectOf(1500, 800, 360, 150) || q.overlaps(i) || !q.within(workBottom) || home {
		t.Errorf("beside: %+v %+v home %v", i, q, home)
	}
	if r, room := promptRect(sc, prompt, 96, &i); r != q || !room {
		t.Errorf("beside: promptRect %+v room %v, placeBoth %+v", r, room, q)
	}

	// no room for both
	small := placeScreen{work: pxRect{0, 0, 720, 400}, mon: pxRect{0, 0, 720, 440}}
	usual := (placement{}).rect(small, ind, 96)
	was := topLeft.rect(small, ind, 96)
	if r, room := promptRect(small, prompt, 96, &was); room {
		t.Fatalf("there is room after all: %+v beside %+v", r, was)
	}
	i, q, home = placeBoth(topLeft, small, ind, prompt, 96, 96)
	wantPrompt, _ := promptRect(small, prompt, 96, &usual)
	if i != usual || q != wantPrompt || !home {
		t.Errorf("no room: %+v %+v home %v, want %+v %+v", i, q, home, usual, wantPrompt)
	}
	if i, _, home = placeBoth(topLeft, small, ind, pxSize{}, 96, 96); i != was || home {
		t.Errorf("after the prompt: %+v home %v, want %+v", i, home, was)
	}
	// the usual indicator is never "sent home"
	if _, _, home = placeBoth(placement{}, small, ind, prompt, 96, 96); home {
		t.Error("the usual corner went home")
	}

	// a person's place on another monitor: the prompt is at its usual place by the clock
	other := placeScreen{work: workBottom, mon: monFull, person: pxRect{1920, 0, 3840, 1040}}
	far := personPlacement(other.person, rectOf(3400, 800, 360, 150))
	i, q, home = placeBoth(far, other, ind, prompt, 96, 96)
	if i != rectOf(3400, 800, 360, 150) || q != usualPrompt || home {
		t.Errorf("another monitor: %+v %+v home %v", i, q, home)
	}
}

func TestThePromptColumnIsTheWholeHeightAtItsUsualPlace(t *testing.T) {
	for name, c := range map[string]struct{ wa, want pxRect }{
		"bottom": {workBottom, pxRect{1192, 0, 1912, 1040}},
		"top":    {workTop, pxRect{1192, 40, 1912, 1080}},
		"left":   {workLeft, pxRect{68, 0, 788, 1080}},
	} {
		if got := promptColumn(placeScreen{work: c.wa, mon: monFull}, 720, 96); got != c.want {
			t.Errorf("%s: %+v, want %+v", name, got, c.want)
		}
	}
}

// The order of the answers: every fact of a row is below the one that answers.
func TestTheOrderOfTheAnswersToAMove(t *testing.T) {
	for _, c := range []struct {
		facts          moveFacts
		result, reason string
	}{
		{moveFacts{locked: true, held: true, same: true, person: true, prompt: true, pointer: true, waitS: 9}, "refused", "screen_locked"},
		{moveFacts{held: true, same: true, person: true, prompt: true, pointer: true, waitS: 9}, "refused", "being_dragged"},
		{moveFacts{same: true, person: true, prompt: true, pointer: true, waitS: 9}, "unchanged", ""},
		{moveFacts{person: true, prompt: true, pointer: true, waitS: 9}, "refused", "person_placed"},
		{moveFacts{prompt: true, pointer: true, waitS: 9}, "refused", "prompt_open"},
		{moveFacts{pointer: true, waitS: 9}, "refused", "pointer_near"},
		{moveFacts{waitS: 1}, "refused", "too_soon"},
		{moveFacts{}, "moved", ""},
	} {
		if result, reason := c.facts.decide(); result != c.result || reason != c.reason {
			t.Errorf("%+v: %q %q, want %q %q", c.facts, result, reason, c.result, c.reason)
		}
	}
}
