// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

// Window placement of the SYSTEM helper's consent dialog and indicator, and of the tray host's chat window
// (PROTOCOL.md §E "Helper window placement"): a compact window anchored to the corner of the WORK AREA of the
// monitor that holds the notification area, fully on screen. The geometry is pure (pixels in, pixels out), so
// it is unit tested on any host; the Windows side (anchor_windows.go) supplies the rectangles.

// pxRect is a rectangle in physical pixels: left, top, right, bottom (right and bottom exclusive).
type pxRect struct{ L, T, R, B int }

func (r pxRect) overlaps(o pxRect) bool { return r.L < o.R && o.L < r.R && r.T < o.B && o.T < r.B }

// within reports whether r lies entirely inside o.
func (r pxRect) within(o pxRect) bool { return r.L >= o.L && r.T >= o.T && r.R <= o.R && r.B <= o.B }

// consentWidth is the consent prompt's logical width: the same compact column as the indicator.
const consentWidth = IndicatorWidth

// windowGap is the logical (96 dpi) margin between a window and the work-area edge, and between stacked windows.
const windowGap = 8

// clampTo moves a w x h window at (x, y) into wa.
func clampTo(wa pxRect, x, y, w, h int) (int, int) {
	if x+w > wa.R {
		x = wa.R - w
	}
	if y+h > wa.B {
		y = wa.B - h
	}
	if x < wa.L {
		x = wa.L
	}
	if y < wa.T {
		y = wa.T
	}
	return x, y
}

// anchorPoint places a w x h window at the work-area corner next to the taskbar (bottom-right by default, the
// corner follows a taskbar docked at the top or left) and clamps it to the work area. mon is the full monitor
// rectangle, which tells where the taskbar is.
func anchorPoint(wa, mon pxRect, w, h, dpi int) (x, y int) {
	if dpi <= 0 {
		dpi = 96
	}
	gap := windowGap * dpi / 96
	switch {
	case wa.T > mon.T: // taskbar on top: top-right
		x, y = wa.R-w-gap, wa.T+gap
	case wa.L > mon.L: // taskbar on the left: bottom-left
		x, y = wa.L+gap, wa.B-h-gap
	default: // bottom or right: bottom-right
		x, y = wa.R-w-gap, wa.B-h-gap
	}
	return clampTo(wa, x, y, w, h)
}

// stackedPoint places a w x h window directly next to base (an already placed window at the anchor): above it
// for a taskbar at the bottom or right, below it for a taskbar on top, without overlap, in the same column.
// When the work area is too low for that, it goes beside base (left of it; right of it with a left taskbar),
// level with the anchor edge of base. With room for neither it is only kept inside the work area.
func stackedPoint(wa, mon pxRect, w, h, dpi int, base pxRect) (x, y int) {
	if dpi <= 0 {
		dpi = 96
	}
	gap := windowGap / 2 * dpi / 96
	left := wa.L > mon.L && wa.T <= mon.T // left taskbar: same column as the base
	top := wa.T > mon.T                   // top taskbar: anchor is the top corner, stack downwards
	if left {
		x = base.L
	} else {
		x = base.R - w
	}
	if top {
		y = base.B + gap
	} else {
		y = base.T - gap - h
	}
	if y < wa.T || (top && y+h > wa.B) {
		bx, by := base.L-gap-w, base.B-h
		if left {
			bx = base.R + gap
		}
		if top {
			by = base.T
		}
		if bx >= wa.L && bx+w <= wa.R {
			return clampTo(wa, bx, by, w, h)
		}
	}
	return clampTo(wa, x, y, w, h)
}
