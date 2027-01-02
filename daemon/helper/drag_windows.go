// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"sync"
	"sync/atomic"
	"syscall"
	"time"
	"unsafe"

	"github.com/lxn/walk"
	"github.com/lxn/win"
)

// While the person holds a helper window (a move or a resize, also the press on its title bar or frame before
// Windows says so; its open menu), its thread runs a modal loop of Windows: nothing queued for that thread runs
// (walk's Synchronize, the guard, a re-label, a prompt), only window messages. So these loops of the helper's
// windows are watched here, and no hold lasts for ever.

var procMonitorFromRect = modUser32.NewProc("MonitorFromRect")

// workAreaNear is the work area of the monitor that holds most of r, or of the nearest one.
func workAreaNear(r pxRect) pxRect {
	rc := win.RECT{Left: int32(r.L), Top: int32(r.T), Right: int32(r.R), Bottom: int32(r.B)}
	hm, _, _ := procMonitorFromRect.Call(uintptr(unsafe.Pointer(&rc)), win.MONITOR_DEFAULTTONEAREST)
	mi := win.MONITORINFO{CbSize: uint32(unsafe.Sizeof(win.MONITORINFO{}))}
	if !win.GetMonitorInfo(win.HMONITOR(hm), &mi) {
		work, _ := trayWorkArea()
		return work
	}
	return pxRect{int(mi.RcWork.Left), int(mi.RcWork.Top), int(mi.RcWork.Right), int(mi.RcWork.Bottom)}
}

const (
	dragMax   = 10 * time.Second // a hold is ended by the program after this
	dragYield = 2 * time.Second  // and after this when show() needs the window thread
	dragStop  = time.Second      // how long the end of a hold may take
)

// maNoActivate answers WM_MOUSEACTIVATE: the press goes on to the window, and Windows itself activates nothing.
const maNoActivate = 3

// isPress reports whether msg, the mouse message of a WM_MOUSEACTIVATE, is the press of a button, on the window or
// on its frame.
func isPress(msg uint16) bool {
	switch msg {
	case win.WM_LBUTTONDOWN, win.WM_RBUTTONDOWN, win.WM_MBUTTONDOWN, win.WM_XBUTTONDOWN,
		win.WM_NCLBUTTONDOWN, win.WM_NCRBUTTONDOWN, win.WM_NCMBUTTONDOWN, win.WM_NCXBUTTONDOWN:
		return true
	}
	return false
}

// watchedWindow is a helper window whose modal loops are watched. UI thread only.
type watchedWindow struct {
	old         uintptr
	start, last pxRect // the window at the start of the hold; the last rectangle of a move (zero: none)
	timer       *time.Timer
	menu        bool // the hold that runs was begun for its menu
	clamp       bool
	dropped     func(at pxRect, moved bool)
	// pressActivates: a press of a mouse button on any part of the window activates it, which notByItself keeps
	// Windows from doing.
	pressActivates bool
	// viewerDrag: a viewer's left press on the title bar may move the window.
	viewerDrag bool
}

// drag is the state of the one hold that can run on the window thread.
var drag struct {
	held   atomic.Uintptr // the window that is held; 0: none
	refuse atomic.Int32   // > 0: no new hold begins
	ended  atomic.Bool    // this hold was ended by the program
	// frame counts the presses on a window's frame that Windows is following itself, as with the [X] held down: a loop
	// without an end by the program. It is only told (windowsBackend.Held).
	frame   atomic.Int32
	windows map[win.HWND]*watchedWindow
}

// endHold ends the running hold, if there is one.
func endHold() {
	if h := drag.held.Load(); h != 0 {
		drag.ended.Store(true)
		win.PostMessage(win.HWND(h), win.WM_CANCELMODE, 0, 0)
	}
}

// yieldHold makes room on the window thread: no new hold begins until resume is called, a running one gets dragYield
// more and is then ended. Never on the UI thread.
func yieldHold() (resume func()) {
	drag.refuse.Add(1)
	wait := func(d time.Duration) bool {
		for end := time.Now().Add(d); time.Now().Before(end); time.Sleep(20 * time.Millisecond) {
			if drag.held.Load() == 0 {
				return true
			}
		}
		return drag.held.Load() == 0
	}
	if !wait(dragYield) {
		endHold()
		wait(dragStop)
	}
	return sync.OnceFunc(func() { drag.refuse.Add(-1) })
}

// begin starts a hold of the window, h, or goes on with the one that runs; true: it started one. A hold of the
// other window is forgotten: WM_CANCELMODE is for the innermost loop. A hold lasts dragMax, and only dragYield more
// once show() waits for the thread or the program has tried to end it.
func (w *watchedWindow) begin(h uintptr) (began bool) {
	if began = drag.held.Load() != h; began {
		w.start, w.last = rectOfWindow(win.HWND(h)), pxRect{}
		drag.ended.Store(false)
		drag.held.Store(h) // before refuse is read: yieldHold adds to it and then reads held
		w.arm(dragMax)
	}
	if drag.refuse.Load() > 0 || drag.ended.Load() {
		w.arm(dragYield)
	}
	return began
}

func (w *watchedWindow) arm(d time.Duration) {
	w.stopTimer()
	w.timer = time.AfterFunc(d, endHold)
}

// release ends the hold of the window, h; while another window is held that hold stays.
func (w *watchedWindow) release(h uintptr) {
	w.stopTimer()
	drag.held.CompareAndSwap(h, 0)
	own.drag = false // whatever ends a hold ends a viewer's permission
}

func rectOfWindow(h win.HWND) pxRect {
	var r win.RECT
	win.GetWindowRect(h, &r)
	return pxRect{int(r.Left), int(r.Top), int(r.Right), int(r.Bottom)}
}

// dragProc is the window procedure of every watched window. It is created once: syscall.NewCallback slots are never
// freed.
var dragProc = syscall.NewCallback(func(hwnd, msg, wParam, lParam uintptr) uintptr {
	h := win.HWND(hwnd)
	w := drag.windows[h]
	if w == nil {
		return win.DefWindowProc(h, uint32(msg), wParam, lParam)
	}
	switch uint32(msg) {
	case win.WM_MOUSEACTIVATE:
		if own.quiet {
			return maNoActivate // a viewer's press on the title bar
		}
		// It comes for every part, the labels and buttons too: they pass it on. Only for a press: Windows also asks
		// when it activates windows by hovering. The window is active before the press reaches it. If Windows
		// refuses, the press goes on all the same.
		if w.pressActivates && isPress(win.HIWORD(uint32(lParam))) && win.SetForegroundWindow(h) {
			return maNoActivate
		}
	case win.WM_SYSCOMMAND:
		if c := wParam & 0xFFF0; c != win.SC_MOVE && c != win.SC_SIZE {
			break
		}
		// The thread is in the loop of Windows from here on: also before WM_ENTERSIZEMOVE, and when that never
		// comes (a press on the title bar without a move).
		began := w.begin(hwnd)
		if drag.refuse.Load() > 0 {
			if began {
				w.release(hwnd)
			}
			return 0
		}
		if began {
			out := win.CallWindowProc(w.old, h, uint32(msg), wParam, lParam)
			w.release(hwnd) // WM_EXITSIZEMOVE has done it, if the loop got that far
			return out
		}
	case win.WM_ENTERSIZEMOVE:
		w.begin(hwnd)
		w.start, w.last = rectOfWindow(h), pxRect{}
	case win.WM_ENTERMENULOOP:
		if w.begin(hwnd) {
			w.menu = true
		}
	case win.WM_EXITMENULOOP:
		if w.menu {
			w.menu = false
			w.release(hwnd)
		}
	case win.WM_MOVING:
		if !w.clamp || lParam == 0 {
			break
		}
		// Into the work area of the monitor under the pointer: the window is whole on one monitor and can still
		// pass to another. (The direct conversion of lParam does not pass go vet.)
		r := *(**win.RECT)(unsafe.Pointer(&lParam))
		at := pxRect{int(r.Left), int(r.Top), int(r.Right), int(r.Bottom)}
		near := at
		var c win.POINT
		if win.GetCursorPos(&c) {
			near = pxRect{int(c.X), int(c.Y), int(c.X) + 1, int(c.Y) + 1}
		}
		x, y := clampTo(workAreaNear(near), at.L, at.T, at.R-at.L, at.B-at.T)
		w.last = pxRect{x, y, x + at.R - at.L, y + at.B - at.T}
		*r = win.RECT{Left: int32(w.last.L), Top: int32(w.last.T), Right: int32(w.last.R), Bottom: int32(w.last.B)}
		return 1
	case win.WM_EXITSIZEMOVE:
		if drag.held.Load() != hwnd {
			break // no hold of this window that we saw begin
		}
		out := win.CallWindowProc(w.old, h, uint32(msg), wParam, lParam)
		w.stopTimer()
		at := rectOfWindow(h)
		if drag.ended.Load() && w.last != (pxRect{}) {
			at = w.last // whatever Windows does with the place of a cancelled move
		}
		// A move by the person: the window was moved, not only resized, and is elsewhere than at the start.
		moved := w.last != (pxRect{}) && (at.L != w.start.L || at.T != w.start.T)
		w.release(hwnd)
		w.dropped(at, moved)
		return out
	case win.WM_NCLBUTTONDOWN, win.WM_NCRBUTTONDOWN:
		drag.frame.Add(1)
		out := win.CallWindowProc(w.old, h, uint32(msg), wParam, lParam)
		drag.frame.Add(-1)
		return out
	}
	return win.CallWindowProc(w.old, h, uint32(msg), wParam, lParam)
})

func (w *watchedWindow) stopTimer() {
	if w.timer != nil {
		w.timer.Stop()
	}
}

// watchHold watches the modal loops of mw as w says. With clamp the window cannot be dragged out of a work area;
// dropped is told at the end of every move loop where the window is and whether the person moved it; with
// pressActivates a press on the window activates it. UI thread only.
func watchHold(mw *walk.MainWindow, w *watchedWindow) {
	if drag.windows == nil {
		drag.windows = map[win.HWND]*watchedWindow{}
	}
	drag.windows[mw.Handle()] = w
	w.old = win.SetWindowLongPtr(mw.Handle(), win.GWLP_WNDPROC, dragProc)
}

// unwatchHold gives a watched window its own procedure back and forgets it; for any other window it does nothing.
// UI thread only.
func unwatchHold(h win.HWND) {
	w := drag.windows[h]
	// A procedure that was put on top of ours calls ours: then the entry stays.
	if w == nil || win.GetWindowLongPtr(h, win.GWLP_WNDPROC) != dragProc {
		return
	}
	win.SetWindowLongPtr(h, win.GWLP_WNDPROC, w.old)
	w.release(uintptr(h))
	delete(drag.windows, h)
}
