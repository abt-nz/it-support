// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

// Window placement of the SYSTEM helper's consent dialog and indicator, and of the tray host's chat window
// (PROTOCOL.md §E "Helper window placement"): a compact window anchored to the corner of the WORK AREA of the
// monitor that holds the notification area, fully on screen. The indicator can be moved from there, by the person or
// on the AI agent's request (placement). The geometry is pure (pixels in, pixels out), so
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

// pxSize is the size of a window in physical pixels; the zero value is no window.
type pxSize struct{ W, H int }

// placeKind is who decided where the indicator stands.
type placeKind int

const (
	placeUsual  placeKind = iota // the corner by the clock
	placeAgent                   // a corner the AI agent asked for
	placePerson                  // where the person dropped it
)

// The four corners an agent can ask for.
var placeCorners = []string{"top_left", "top_right", "bottom_left", "bottom_right"}

// placement is the indicator's place as state: written at the end of a drag and on an accepted request, never derived
// from where the window is. The zero value is the usual corner.
type placement struct {
	kind   placeKind
	corner string // placeAgent
	// placePerson: the distances to the nearest vertical and horizontal edge of the work area it was dropped on, and
	// the rectangle it had, which finds the monitor again.
	right, bottom bool
	dx, dy        int
	at            pxRect
}

// personPlacement is the place of a window that the person dropped at at, on the monitor with the work area work.
func personPlacement(work, at pxRect) placement {
	p := placement{kind: placePerson, at: at, dx: at.L - work.L, dy: at.T - work.T}
	if d := work.R - at.R; d < p.dx {
		p.right, p.dx = true, d
	}
	if d := work.B - at.B; d < p.dy {
		p.bottom, p.dy = true, d
	}
	return p
}

// screen is what the placement is computed from: the clock's monitor, and the work area of the monitor nearest to
// placement.at (only looked at for a person's place).
type placeScreen struct{ work, mon, person pxRect }

// area is the work area the indicator stands on.
func (p placement) area(sc placeScreen) pxRect {
	if p.kind == placePerson {
		return sc.person
	}
	return sc.work
}

// cornerPoint places a window of size s in the named corner of wa, with the usual gap, and clamps it to wa.
func cornerPoint(wa pxRect, corner string, s pxSize, dpi int) (x, y int) {
	if dpi <= 0 {
		dpi = 96
	}
	gap := windowGap * dpi / 96
	x, y = wa.L+gap, wa.T+gap
	if corner == "top_right" || corner == "bottom_right" {
		x = wa.R - s.W - gap
	}
	if corner == "bottom_left" || corner == "bottom_right" {
		y = wa.B - s.H - gap
	}
	return clampTo(wa, x, y, s.W, s.H)
}

// rect is where an indicator of size s stands. A person's place keeps its distances to the two nearest edges, so more
// height grows away from them; the window stays inside the work area.
func (p placement) rect(sc placeScreen, s pxSize, dpi int) pxRect {
	var x, y int
	switch p.kind {
	case placeAgent:
		x, y = cornerPoint(sc.work, p.corner, s, dpi)
	case placePerson:
		x, y = sc.person.L+p.dx, sc.person.T+p.dy
		if p.right {
			x = sc.person.R - p.dx - s.W
		}
		if p.bottom {
			y = sc.person.B - p.dy - s.H
		}
		x, y = clampTo(sc.person, x, y, s.W, s.H)
	default:
		x, y = anchorPoint(sc.work, sc.mon, s.W, s.H, dpi)
	}
	return pxRect{x, y, x + s.W, y + s.H}
}

// promptRect is where a join prompt of size s goes: its usual place, or next to the indicator when that covers it.
// room is false when next to it is off the work area or still over it.
func promptRect(sc placeScreen, s pxSize, dpi int, ind *pxRect) (r pxRect, room bool) {
	x, y := anchorPoint(sc.work, sc.mon, s.W, s.H, dpi)
	r = pxRect{x, y, x + s.W, y + s.H}
	if ind == nil || !r.overlaps(*ind) {
		return r, true
	}
	x, y = stackedPoint(sc.work, sc.mon, s.W, s.H, dpi, *ind)
	r = pxRect{x, y, x + s.W, y + s.H}
	return r, r.within(sc.work) && !r.overlaps(*ind)
}

// placeBoth is where the indicator and the prompt go (prompt the zero value: there is none). When a moved indicator
// leaves the prompt no room, it is computed at the usual corner (home) for as long as the prompt is up; p is kept.
func placeBoth(p placement, sc placeScreen, ind, prompt pxSize, indDPI, promptDPI int) (i, q pxRect, home bool) {
	i = p.rect(sc, ind, indDPI)
	if prompt == (pxSize{}) {
		return i, pxRect{}, false
	}
	q, room := promptRect(sc, prompt, promptDPI, &i)
	if room || p.kind == placeUsual {
		return i, q, false
	}
	i = placement{}.rect(sc, ind, indDPI)
	q, _ = promptRect(sc, prompt, promptDPI, &i)
	return i, q, true
}

// overlapped is the area that two rectangles share.
func overlapped(a, b pxRect) int {
	r := a.intersect(b)
	return (r.R - r.L) * (r.B - r.T)
}

// rowsFit reports whether the indicator may keep its action rows, which make it withRows instead of ind: with them it
// is not higher than its work area less two gaps, a join prompt that is up (prompt) overlaps it no more than without
// them, and the rows alone do not send a moved indicator home. The rows are optional, so they never take room from
// the names, Abort or the prompt.
func rowsFit(p placement, sc placeScreen, ind, withRows, prompt pxSize, indDPI, promptDPI int) bool {
	dpi := indDPI
	if dpi <= 0 {
		dpi = 96
	}
	wa := p.area(sc)
	if withRows.H > wa.B-wa.T-2*(windowGap*dpi/96) {
		return false
	}
	if prompt == (pxSize{}) {
		return true
	}
	i, q, home := placeBoth(p, sc, ind, prompt, indDPI, promptDPI)
	ri, rq, rowsHome := placeBoth(p, sc, withRows, prompt, indDPI, promptDPI)
	return (home || !rowsHome) && overlapped(ri, rq) <= overlapped(i, q)
}

// promptColumn is where a prompt of width w at its usual place could reach, over the whole height of the work area.
func promptColumn(sc placeScreen, w, dpi int) pxRect {
	x, _ := anchorPoint(sc.work, sc.mon, w, 1, dpi)
	return pxRect{x, sc.work.T, x + w, sc.work.B}
}

// moveFacts is what a request for a corner is judged by; waitS are the seconds left of the session's limit.
type moveFacts struct {
	locked, held, same, person, prompt, pointer bool
	waitS                                       int
}

// decide is the answer to a request; the first fact that applies gives it.
func (f moveFacts) decide() (result, reason string) {
	switch {
	case f.locked:
		return "refused", "screen_locked"
	case f.held:
		return "refused", "being_dragged"
	case f.same:
		return "unchanged", ""
	case f.person:
		return "refused", "person_placed"
	case f.prompt:
		return "refused", "prompt_open"
	case f.pointer:
		return "refused", "pointer_near"
	case f.waitS > 0:
		return "refused", "too_soon"
	}
	return "moved", ""
}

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
