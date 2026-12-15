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
