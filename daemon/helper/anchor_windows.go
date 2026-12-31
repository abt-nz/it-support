// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"syscall"
	"unsafe"

	"github.com/lxn/walk"
	"github.com/lxn/win"
)

// trayWorkArea returns the work area and the full rectangle of the monitor that holds the notification area
// (the monitor of Shell_TrayWnd; the primary monitor when there is none, e.g. the logon desktop).
func trayWorkArea() (work, mon pxRect) {
	hwnd := win.FindWindow(syscall.StringToUTF16Ptr("Shell_TrayWnd"), nil)
	hm := win.MonitorFromWindow(hwnd, win.MONITOR_DEFAULTTOPRIMARY)
	var mi win.MONITORINFO
	mi.CbSize = uint32(unsafe.Sizeof(mi))
	if !win.GetMonitorInfo(hm, &mi) {
		return pxRect{0, 0, 1024, 768}, pxRect{0, 0, 1024, 768}
	}
	return pxRect{int(mi.RcWork.Left), int(mi.RcWork.Top), int(mi.RcWork.Right), int(mi.RcWork.Bottom)},
		pxRect{int(mi.RcMonitor.Left), int(mi.RcMonitor.Top), int(mi.RcMonitor.Right), int(mi.RcMonitor.Bottom)}
}

// placeAt moves a window to (x, y) keeping its size.
func placeAt(mw *walk.MainWindow, x, y, w, h int) {
	win.SetWindowPos(mw.Handle(), 0, int32(x), int32(y), int32(w), int32(h), win.SWP_NOZORDER|win.SWP_NOACTIVATE)
}

// helperWindows places the SYSTEM helper's two windows: the indicator where place says (the anchor corner unless it
// was moved), the consent prompt at the anchor or, where that covers the indicator, next to it. UI thread only.
type helperWindows struct {
	ind     *walk.MainWindow
	look    *indicatorLook // what is drawn in ind; set and cleared with it
	consent *walk.MainWindow
	fitting bool // fitRows is fitting the indicator, which calls fitRows again
	// place is where ind stands. It lives with the window: a new indicator starts at the usual corner.
	place placement
}

var helperWins helperWindows

// screen is what the placement is computed from now.
func (s *helperWindows) screen() placeScreen {
	work, mon := trayWorkArea()
	sc := placeScreen{work: work, mon: mon}
	if s.place.kind == placePerson {
		sc.person = workAreaNear(s.place.at)
	}
	return sc
}

// want is where the windows belong at their present sizes; the zero value for a window that is not there.
func (s *helperWindows) want() (ind, prompt pxRect) {
	var indSize, promptSize pxSize
	var indDPI, promptDPI int
	up := s.ind != nil && retiredWindows.live(s.ind)
	if up {
		b := s.ind.BoundsPixels()
		indSize, indDPI = pxSize{b.Width, b.Height}, s.ind.DPI()
	}
	if s.consent != nil && retiredWindows.live(s.consent) {
		b := s.consent.BoundsPixels()
		promptSize, promptDPI = pxSize{b.Width, b.Height}, s.consent.DPI()
	}
	sc := s.screen()
	if up {
		ind, prompt, _ = placeBoth(s.place, sc, indSize, promptSize, indDPI, promptDPI)
	} else if promptSize != (pxSize{}) {
		prompt, _ = promptRect(sc, promptSize, promptDPI, nil)
	}
	return ind, prompt
}

// layout re-places both windows. Call it after either one is created, resized, moved or removed. While a window is
// held it does nothing: nobody places a window under the person's hand, the drop does it.
func (s *helperWindows) layout() {
	if drag.held.Load() != 0 {
		return
	}
	ind, prompt := s.want()
	if s.ind != nil && retiredWindows.live(s.ind) {
		placeAt(s.ind, ind.L, ind.T, ind.R-ind.L, ind.B-ind.T)
	}
	if s.consent != nil && retiredWindows.live(s.consent) {
		placeAt(s.consent, prompt.L, prompt.T, prompt.R-prompt.L, prompt.B-prompt.T)
	}
}

// astray reports whether the indicator is not where it belongs: moved by something else, or its monitor or work area
// is not what it was.
func (s *helperWindows) astray() bool {
	if s.ind == nil || !retiredWindows.live(s.ind) {
		return false
	}
	ind, _ := s.want()
	at := rectOfWindow(s.ind.Handle())
	return at.L != ind.L || at.T != ind.T
}

// pointerMargin is how close, in logical px, the pointer may be to a window that an agent asks to move, or to where
// that window would go.
const pointerMargin = 24

// pointerNear reports whether the pointer is in one of the rectangles or within pointerMargin of it. A pointer that
// cannot be read counts as near.
func pointerNear(dpi int, rects ...pxRect) bool {
	var c win.POINT
	if !win.GetCursorPos(&c) {
		return true
	}
	m := pointerMargin * dpi / 96
	x, y := int(c.X), int(c.Y)
	for _, r := range rects {
		if x >= r.L-m && x < r.R+m && y >= r.T-m && y < r.B+m {
			return true
		}
	}
	return false
}

// move is a request for a corner, judged and, when nothing is against it, carried out.
func (s *helperWindows) move(corner string, waitS int) (result, reason string) {
	l := s.look
	if l == nil || !retiredWindows.live(l.mw) || l.showing {
		return "busy", ""
	}
	sc := s.screen()
	b := l.mw.BoundsPixels()
	size, dpi := pxSize{b.Width, b.Height}, l.mw.DPI()
	to := placement{kind: placeAgent, corner: corner}
	at, next := s.place.rect(sc, size, dpi), to.rect(sc, size, dpi)
	drawn, _ := s.want() // not at its place while a prompt without room has sent it home
	result, reason = moveFacts{
		locked:  currentDesktopName() != "default",
		held:    drag.held.Load() != 0,
		same:    at == next && drawn == at,
		person:  s.place.kind == placePerson,
		prompt:  s.consent != nil && retiredWindows.live(s.consent),
		pointer: pointerNear(dpi, rectOfWindow(l.mw.Handle()), next),
		waitS:   waitS,
	}.decide()
	if result == "moved" {
		s.place = to
		s.layout()
		s.fitRows()
	}
	return result, reason
}

// fitRows drops the indicator's action rows where they would not fit, and brings them back when they do (rowsFit).
// Call it after the indicator or the prompt is fitted or removed, and when the work area changes.
func (s *helperWindows) fitRows() {
	l := s.look
	if s.fitting || l == nil || !l.reserved || !retiredWindows.live(l.mw) {
		return
	}
	without := pxSize{l.mw.BoundsPixels().Width, l.baseHeight()}
	with := pxSize{without.W, without.H + l.areaHeight()}
	var prompt pxSize
	var promptDPI int
	if s.consent != nil && retiredWindows.live(s.consent) {
		p := s.consent.BoundsPixels()
		prompt, promptDPI = pxSize{p.Width, p.Height}, s.consent.DPI()
	}
	sc := s.screen()
	l.work = s.place.area(sc)
	if dropped := !rowsFit(s.place, sc, without, with, prompt, l.mw.DPI(), promptDPI); dropped != l.dropped {
		l.dropped = dropped
		s.fitting = true
		l.fit()
		s.fitting = false
	}
}
