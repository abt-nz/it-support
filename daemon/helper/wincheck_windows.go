// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"errors"
	"fmt"
	"syscall"
	"time"
	"unsafe"

	"github.com/lxn/walk"
	"github.com/lxn/win"
)

// What the check of the helper's windows reads from Windows (wincheck.go judges it). Everything here runs on the
// UI thread, except awaitShown, and readStanding and readDisplays, with which the helper also looks at a window of
// its window process (winproc_windows.go). It makes no USER or GDI object. A call that fails gives no text, false, an empty
// rectangle or no measurement, and each of these fails the check.

// procSendMessageW is for WM_GETTEXT: the window writes into a Go buffer while the message runs, and the message
// may run Go code on this goroutine. LazyProc.Call with the pointer conversion in its argument list keeps the
// buffer in place for the whole call.
var procSendMessageW = modUser32.NewProc("SendMessageW")

// readText is the text of the window h.
func readText(h win.HWND) string {
	n := int(win.SendMessage(h, win.WM_GETTEXTLENGTH, 0, 0))
	if n <= 0 {
		return ""
	}
	buf := make([]uint16, n+1)
	procSendMessageW.Call(uintptr(h), win.WM_GETTEXT, uintptr(len(buf)), uintptr(unsafe.Pointer(&buf[0])))
	return syscall.UTF16ToString(buf)
}

// readDrawn is what Windows says about the text window h inside the top-level window root.
func readDrawn(h, root win.HWND) drawn {
	d := drawn{visible: win.IsWindowVisible(h), text: readText(h)}
	var r win.RECT
	if !win.GetWindowRect(h, &r) {
		return d
	}
	place := pxRect{int(r.Left), int(r.Top), int(r.Right), int(r.Bottom)}
	for p := h; p != root; {
		p = win.GetParent(p)
		var client win.RECT
		var at win.POINT
		if p == 0 || !win.GetClientRect(p, &client) || !win.ClientToScreen(p, &at) {
			return d
		}
		x, y := int(at.X), int(at.Y)
		place = place.intersect(pxRect{x, y, x + int(client.Right), y + int(client.Bottom)})
	}
	d.place = place
	return d
}

// widestLine is the width in px of the widest line of text as the static control h draws it: in its font, measured
// with the GDI call that walk and labelMeasurer size a label with. It is 0 when it could not be measured.
func widestLine(h win.HWND, text string) int {
	hdc := win.GetDC(h)
	if hdc == 0 {
		return 0
	}
	defer win.ReleaseDC(h, hdc)
	old := win.SelectObject(hdc, win.HGDIOBJ(win.SendMessage(h, win.WM_GETFONT, 0, 0)))
	if old == 0 {
		return 0
	}
	defer win.SelectObject(hdc, old)
	widest := 0
	for _, line := range shownLines(text, win.GetWindowLong(h, win.GWL_STYLE)&win.SS_NOPREFIX != 0) {
		if line == "" {
			continue
		}
		u, err := syscall.UTF16FromString(line)
		var size win.SIZE
		if err != nil || !win.GetTextExtentPoint32(hdc, &u[0], int32(len(u)-1), &size) {
			return 0
		}
		widest = max(widest, int(size.CX))
	}
	return widest
}

// workWidth is the width in px of the work area of the monitor of the window h, or of the nearest one; 0 when
// there is none to ask.
func workWidth(h win.HWND) int {
	var mi win.MONITORINFO
	mi.CbSize = uint32(unsafe.Sizeof(mi))
	if !win.GetMonitorInfo(win.MonitorFromWindow(h, win.MONITOR_DEFAULTTONEAREST), &mi) {
		return 0
	}
	return int(mi.RcWork.Right - mi.RcWork.Left)
}

// labelInner is the static control inside walk's label: it has the font and it is the one that draws.
func labelInner(l *walk.Label) win.HWND { return win.GetWindow(l.Handle(), win.GW_CHILD) }

// clearStale empties a label whose control holds another text than walk knows of: walk writes only a text that
// differs from the one it knows, so the next SetText then reaches the control.
func clearStale(l *walk.Label) {
	if readText(labelInner(l)) != l.Text() {
		_ = l.SetText("")
	}
}

// readStanding is the state of the top-level window h.
func readStanding(h win.HWND) standing {
	s := standing{
		visible:   win.IsWindowVisible(h),
		iconic:    win.IsIconic(h),
		topmost:   uint32(win.GetWindowLong(h, win.GWL_EXSTYLE))&win.WS_EX_TOPMOST != 0,
		monitors:  int(win.GetSystemMetrics(win.SM_CMONITORS)),
		onMonitor: win.MonitorFromWindow(h, win.MONITOR_DEFAULTTONULL) != 0,
	}
	var r win.RECT
	var mi win.MONITORINFO
	mi.CbSize = uint32(unsafe.Sizeof(mi))
	if win.GetWindowRect(h, &r) && win.GetMonitorInfo(win.MonitorFromWindow(h, win.MONITOR_DEFAULTTONEAREST), &mi) {
		s.inside = r.Left >= mi.RcMonitor.Left && r.Top >= mi.RcMonitor.Top &&
			r.Right <= mi.RcMonitor.Right && r.Bottom <= mi.RcMonitor.Bottom
	}
	return s
}

// readDisplays is what the screens look like to a window of the DPI dpi.
func readDisplays(dpi int) displays {
	metric := func(i int32) int { return int(win.GetSystemMetrics(i)) }
	return displays{
		n: metric(win.SM_CMONITORS),
		x: metric(win.SM_XVIRTUALSCREEN), y: metric(win.SM_YVIRTUALSCREEN),
		w: metric(win.SM_CXVIRTUALSCREEN), h: metric(win.SM_CYVIRTUALSCREEN),
		dpi: dpi,
	}
}

// winPart is a part and the window that draws it.
type winPart struct {
	part
	h func() win.HWND
}

// checkParts reports the first part of mw that is not shown.
func checkParts(mw *walk.MainWindow, ps []winPart) error {
	for _, p := range ps {
		h := p.h()
		d := readDrawn(h, mw.Handle())
		if !p.button {
			d.textW, d.workW = widestLine(h, d.text), workWidth(mw.Handle())
		}
		if err := p.check(d, mw.DPI()); err != nil {
			return err
		}
	}
	return nil
}

// raise shows the window again when it is minimized or hidden, and puts it on top, without taking the focus.
// restored reports that it had to be shown.
func raise(h win.HWND) (restored bool) {
	restored = win.IsIconic(h) || !win.IsWindowVisible(h)
	if restored {
		win.ShowWindow(h, win.SW_SHOWNOACTIVATE)
	}
	if uint32(win.GetWindowLong(h, win.GWL_EXSTYLE))&win.WS_EX_TOPMOST == 0 {
		win.SetWindowPos(h, win.HWND_TOPMOST, 0, 0, 0, 0, win.SWP_NOMOVE|win.SWP_NOSIZE|win.SWP_NOACTIVATE)
	}
	return restored
}

// errSuperseded: the window was given another content, or was closed, while it was being checked.
var errSuperseded = errors.New("helper: indicator window changed while it was being shown")

// awaitShown runs check on mw's UI thread until it passes or limit is up, and returns the last error. After a
// check that did not pass, put restores the window's state and place, and the window gets a new layout when one is
// due. Texts are not written again here: only what the caller wrote before the wait can pass. Whatever else writes
// into the window must leave it alone meanwhile. errSuperseded ends the wait at once. It must not be called on the
// UI thread.
func awaitShown(mw *walk.MainWindow, limit time.Duration, check func() error, put func()) error {
	quit := make(chan struct{})
	defer close(quit)
	timeout := time.NewTimer(limit)
	defer timeout.Stop()
	result := make(chan error, 1) // one run is asked for at a time: its answer never blocks the UI thread
	last := fmt.Errorf("helper: indicator update timed out")
	fails := 0
	for {
		// The layout is applied by a later message: the wait comes first.
		select {
		case <-time.After(checkEvery):
		case <-timeout.C:
			return last
		}
		mw.Synchronize(func() {
			select {
			case <-quit:
				return
			default:
			}
			if !retiredWindows.live(mw) {
				result <- errSuperseded
				return
			}
			err := check()
			if err != nil && !errors.Is(err, errSuperseded) {
				put()
				if fails++; layoutDue(fails) {
					mw.RequestLayout()
				}
			}
			result <- err
		})
		select {
		case err := <-result:
			if err == nil || errors.Is(err, errSuperseded) {
				return err
			}
			last = err
		case <-timeout.C:
			return last
		}
	}
}
