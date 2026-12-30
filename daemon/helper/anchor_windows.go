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

// helperWindows places the SYSTEM helper's two windows: the indicator at the anchor corner, the consent
// prompt directly above it (or at the anchor when no indicator is up). UI thread only.
type helperWindows struct {
	ind     *walk.MainWindow
	look    *indicatorLook // what is drawn in ind; set and cleared with it
	consent *walk.MainWindow
	fitting bool // fitRows is fitting the indicator, which calls fitRows again
}

var helperWins helperWindows

// layout re-places both windows. Call it after either one is created, resized or removed.
func (s *helperWindows) layout() {
	wa, mon := trayWorkArea()
	var base *pxRect
	if s.ind != nil && retiredWindows.live(s.ind) {
		b := s.ind.BoundsPixels()
		w, h := int(b.Width), int(b.Height)
		x, y := anchorPoint(wa, mon, w, h, s.ind.DPI())
		placeAt(s.ind, x, y, w, h)
		base = &pxRect{x, y, x + w, y + h}
	}
	if s.consent != nil && retiredWindows.live(s.consent) {
		b := s.consent.BoundsPixels()
		w, h := int(b.Width), int(b.Height)
		var x, y int
		if base != nil {
			x, y = stackedPoint(wa, mon, w, h, s.consent.DPI(), *base)
		} else {
			x, y = anchorPoint(wa, mon, w, h, s.consent.DPI())
		}
		placeAt(s.consent, x, y, w, h)
	}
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
	if s.consent != nil && retiredWindows.live(s.consent) {
		p := s.consent.BoundsPixels()
		prompt = pxSize{p.Width, p.Height}
	}
	l.work, _ = trayWorkArea()
	if dropped := !rowsFit(l.work, without, with, prompt, l.mw.DPI()); dropped != l.dropped {
		l.dropped = dropped
		s.fitting = true
		l.fit()
		s.fitting = false
	}
}
