// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"errors"
	"syscall"
	"time"
	"unsafe"

	"github.com/lxn/walk"
	"github.com/lxn/win"
)

// highContrast reports whether Windows high contrast is on; its colours then win over ours.
func highContrast() bool {
	var hc win.HIGHCONTRAST
	hc.CbSize = uint32(unsafe.Sizeof(hc))
	if !win.SystemParametersInfo(win.SPI_GETHIGHCONTRAST, hc.CbSize, unsafe.Pointer(&hc), 0) {
		return false
	}
	return hc.DwFlags&win.HCF_HIGHCONTRASTON != 0
}

// viewState is what the look of a helper window depends on: when it changes, the window is fitted again.
type viewState struct {
	dpi     int
	hc      bool
	btnText uint32 // another high contrast theme changes the colour of the marks
}

func viewStateOf(mw *walk.MainWindow) viewState {
	return viewState{dpi: mw.DPI(), hc: highContrast(), btnText: win.GetSysColor(win.COLOR_BTNTEXT)}
}

func toColor(c rgb) walk.Color { return walk.RGB(c.R, c.G, c.B) }

// helperBrush is a new solid brush of c, or the system colour brush sys when system colours are asked for.
// walk deletes a brush when its last window lets go of it, so a brush is never shared between windows.
func helperBrush(c rgb, sys walk.SystemColor, system bool) (walk.Brush, error) {
	if system {
		return walk.NewSystemColorBrush(sys)
	}
	return walk.NewSolidColorBrush(toColor(c))
}

// The icons are made once per process and never disposed: walk caches what it derives from an icon by its
// pointer for ever, so an icon per window would leak. UI thread only.
var (
	badgeWindowIcon *walk.Icon
	badgeViewIcons  = map[int]*walk.Icon{} // by dpi
	markIcons       = map[markKey]*walk.Icon{}
)

type markKey struct {
	check bool
	dpi   int
	c     rgb
}

// badgeIcon is the window icon: the tray's blue badge.
func badgeIcon() (*walk.Icon, error) {
	if badgeWindowIcon == nil {
		ic, err := walk.NewIconFromImageForDPI(drawIcon(false), 96)
		if err != nil {
			return nil, err
		}
		badgeWindowIcon = ic
	}
	return badgeWindowIcon, nil
}

// badgeInWindow is the same badge for drawing inside a window at dpi: indicatorIconSize wide and drawn at its
// pixel size, so that Windows does not rescale it.
func badgeInWindow(dpi int) (*walk.Icon, error) {
	if ic, ok := badgeViewIcons[dpi]; ok {
		return ic, nil
	}
	ic, err := walk.NewIconFromImageForDPI(drawBadge(walk.IntFrom96DPI(indicatorIconSize, dpi), false), dpi)
	if err != nil {
		return nil, err
	}
	badgeViewIcons[dpi] = ic
	return ic, nil
}

// markIcon is the green check of Allow or the red cross of Deny at dpi; in high contrast it has the system's
// button text colour.
func markIcon(check bool, dpi int, hc bool) (*walk.Icon, error) {
	colors := colorsFor(hc)
	c := colors.Deny
	if check {
		c = colors.Allow
	}
	if colors.System {
		v := win.GetSysColor(win.COLOR_BTNTEXT) // 0x00BBGGRR
		c = rgb{uint8(v), uint8(v >> 8), uint8(v >> 16)}
	}
	key := markKey{check, dpi, c}
	if ic, ok := markIcons[key]; ok {
		return ic, nil
	}
	ic, err := walk.NewIconFromImageForDPI(markImage(walk.IntFrom96DPI(markSize, dpi), check, c), dpi)
	if err != nil {
		return nil, err
	}
	markIcons[key] = ic
	return ic, nil
}

// labelMeasurer measures the width of one line in the font of l, as walk does. done releases the DC.
func labelMeasurer(l *walk.Label) (measure func(string) int, done func()) {
	h := labelInner(l)
	hdc := win.GetDC(h)
	if hdc == 0 {
		return func(string) int { return 0 }, func() {} // no wrapping: walk then widens the window, nothing is cut
	}
	old := win.SelectObject(hdc, win.HGDIOBJ(win.SendMessage(h, win.WM_GETFONT, 0, 0)))
	measure = func(s string) int {
		u, err := syscall.UTF16FromString(s)
		if err != nil || len(u) < 2 {
			return 0
		}
		var size win.SIZE
		if !win.GetTextExtentPoint32(hdc, &u[0], int32(len(u)-1), &size) {
			return 0
		}
		return int(size.CX)
	}
	return measure, func() {
		win.SelectObject(hdc, old)
		win.ReleaseDC(h, hdc)
	}
}

// textHeight is the height in px of a line of text in the font of l.
func textHeight(l *walk.Label) int {
	h := labelInner(l)
	if hdc := win.GetDC(h); hdc != 0 {
		defer win.ReleaseDC(h, hdc)
		old := win.SelectObject(hdc, win.HGDIOBJ(win.SendMessage(h, win.WM_GETFONT, 0, 0)))
		defer win.SelectObject(hdc, old)
		var tm win.TEXTMETRIC
		if win.GetTextMetrics(hdc, &tm) {
			return int(tm.TmHeight)
		}
	}
	return l.IntFrom96DPI(15) // 8 pt
}

// fillRow gives the control that draws an action row the whole row, at every size the row gets. walk centres that
// control at the height of the text it knows of, and leaves out the spaces at its end: for a row, whose walk text is
// " ", that is a height of 0. walk reports a new size after it did so.
func fillRow(row *walk.Label) {
	var r win.RECT
	if win.GetClientRect(row.Handle(), &r) {
		win.MoveWindow(labelInner(row), 0, 0, r.Right, r.Bottom, true)
	}
}

// writeText writes text into the window h without walk: walk's own text of a label stays, and no layout is asked for.
func writeText(h win.HWND, text string) {
	if p, err := syscall.UTF16PtrFromString(text); err == nil {
		procSendMessageW.Call(uintptr(h), win.WM_SETTEXT, 0, uintptr(unsafe.Pointer(p)))
	}
}

// sizeAsShown makes walk size a window that is not shown yet as it sizes a shown one: never smaller than its content.
// walk does that only once it has a size to lay the window out at, which SetBoundsPixels and Show give it and the Size
// of the declaration does not: Create applies that one while the window is suspended. Call it after Create, before
// the first fit and the first show: else fit() reads the least height Windows allows as that of the content, and the
// window grows while it is being shown.
func sizeAsShown(mw *walk.MainWindow) { _ = mw.SetBoundsPixels(mw.BoundsPixels()) }

// dropFrameButtons removes style bits of the title bar (minimize, maximize, system menu).
func dropFrameButtons(h win.HWND, bits int32) {
	win.SetWindowLong(h, win.GWL_STYLE, win.GetWindowLong(h, win.GWL_STYLE)&^bits)
	win.SetWindowPos(h, 0, 0, 0, 0, 0, win.SWP_NOMOVE|win.SWP_NOSIZE|win.SWP_NOZORDER|win.SWP_NOACTIVATE|win.SWP_FRAMECHANGED)
}

// noFocusOnShow keeps a window from taking the keyboard focus by itself. After every layout walk focuses the
// first tab stop of a window that does not have the focus, which can bring it to the foreground: a key meant for
// another program would then press Allow or Abort. So the buttons are no tab stops. A window that the user
// activates has the focus itself, no button, and Esc works; Tab and Shift+Tab move to the buttons, and the focused
// one then has a frame (focusmark_windows.go).
func noFocusOnShow(mw *walk.MainWindow, buttons ...*walk.PushButton) {
	for _, b := range buttons {
		h := b.Handle()
		win.SetWindowLong(h, win.GWL_STYLE, win.GetWindowLong(h, win.GWL_STYLE)&^win.WS_TABSTOP)
	}
	mw.Activating().Attach(func() { win.SetFocus(mw.Handle()) })
	mark := newFocusMark(mw, buttons)
	// walk's message loop handles Tab only for its hidden root window, so it is done here.
	for _, back := range []bool{false, true} {
		shortcut := walk.Shortcut{Key: walk.KeyTab}
		if back {
			shortcut.Modifiers = walk.ModShift
		}
		tab := walk.NewAction()
		if tab.SetShortcut(shortcut) != nil {
			return
		}
		tab.Triggered().Attach(func() {
			focused, h := -1, win.GetFocus()
			for i, b := range buttons {
				if b.Handle() == h {
					focused = i
				}
			}
			mark.show(true)
			// show the focus rectangle, which Windows hides until the keyboard is used
			mw.SendMessage(win.WM_CHANGEUISTATE, uintptr(win.MAKELONG(win.UIS_CLEAR, win.UISF_HIDEFOCUS)), 0)
			_ = buttons[nextButton(len(buttons), focused, back)].SetFocus()
		})
		_ = mw.ShortcutActions().Add(tab)
	}
}

// notByItself keeps Windows from giving the window h the keyboard on its own: when the active program ends or is
// minimized Windows passes over a WS_EX_NOACTIVATE window, and a click does not activate it. WS_EX_APPWINDOW keeps
// it on the taskbar and in Alt+Tab, where the person can still switch to it. Both bits are set in one call.
// They do not cover a window that was in front right before that program: Windows returns to it. Making a hidden window
// the active one of the thread instead is no way out: that one can get the keyboard then.
func notByItself(h win.HWND) {
	win.SetWindowLong(h, win.GWL_EXSTYLE, win.GetWindowLong(h, win.GWL_EXSTYLE)|win.WS_EX_NOACTIVATE|win.WS_EX_APPWINDOW)
}

// buttonStrip is a composite that paints what a button leaves free around itself (its margin and rounded
// corners) with the background behind it, not with the system's button colour.
type buttonStrip struct{ *walk.Composite }

func (s buttonStrip) WndProc(hwnd win.HWND, msg uint32, wParam, lParam uintptr) uintptr {
	if msg == win.WM_CTLCOLORBTN {
		msg = win.WM_CTLCOLORSTATIC // walk answers this one with the background's brush
	}
	return s.Composite.WndProc(hwnd, msg, wParam, lParam)
}

// retiredWindows are the helper windows that retire has hidden. UI thread only.
var retiredWindows = retiredSet[*walk.MainWindow]{}

// errRetiredFull is why a window is not made once retiredWindows is full.
var errRetiredFull = errors.New("helper: too many closed windows in this process, no new window is made")

// retire hides mw for good. A helper window is never disposed: walk computes a layout in goroutines, and
// disposing the window while one runs can panic the process ("send on closed channel"). Windows frees it when
// the process exits, and a helper process lives for one support session. A closed window keeps about 17 USER
// and 8 GDI objects, against the 10000 Windows allows per process, so a process that keeps retiredLimit (200)
// closed windows makes no new one (retiredSet.full); a window that is already up is not touched by that. A
// retired window is dead: nothing shows it or lays it out again, and nothing done to it counts as an answer.
// UI thread only.
func retire(mw *walk.MainWindow) {
	unwatchHold(mw.Handle())
	forgetFocusMark(mw.Handle())
	retiredWindows.add(mw)
	mw.SetVisible(false)
}

// everyUI runs fn on mw's UI thread, each time `every` after the previous run ended, until fn says no, stop is
// closed or mw is retired. The next run is asked for only after the last one ran, so while the user drags a
// window, runs are missing and none pile up: nothing queued for this thread runs during a hold (drag_windows.go).
func everyUI(mw *walk.MainWindow, stop <-chan struct{}, every time.Duration, fn func() (again bool)) {
	t := time.NewTimer(every)
	defer t.Stop()
	answer := make(chan bool, 1)
	for {
		select {
		case <-stop:
			return
		case <-t.C:
		}
		mw.Synchronize(func() {
			again := false
			select {
			case <-stop:
			default:
				again = retiredWindows.live(mw) && fn()
			}
			answer <- again
		})
		select {
		case <-stop:
			return
		case again := <-answer:
			if !again {
				return
			}
		}
		t.Reset(every)
	}
}

// guard is what keepVisible does with a window. All of it runs on the UI thread; every field may be nil.
type guard struct {
	active func() bool                     // nil: always
	gen    func() int                      // the number of the window's content; nil: it never changes
	check  func() error                    // why the window is not complete; nil: it is only kept visible
	place  func()                          // puts the window back on a monitor
	after  func(restored, incomplete bool) // refits or repairs
	lost   func(error)                     // the window could not be kept complete for lostAfter
}

// keepVisible guards mw until stop is closed. A tick does nothing while active says no. restored means the
// window had to be shown again, incomplete that it stands but a part of it is missing.
func keepVisible(mw *walk.MainWindow, stop <-chan struct{}, g guard) {
	var count guardCount
	everyUI(mw, stop, guardEvery, func() bool {
		if g.active != nil && !g.active() {
			count = guardCount{}
			return true
		}
		var found error
		var moved, lost bool
		if g.check != nil {
			found = g.check() // what the tick finds is judged, before anything is put right
			gen := 0
			if g.gen != nil {
				gen = g.gen()
			}
			moved, lost = count.tick(gen, readDisplays(mw.DPI()), found)
		}
		h := mw.Handle()
		restored := raise(h)
		if g.place != nil {
			if s := readStanding(h); !s.onMonitor || (moved && !s.inside) {
				g.place()
			}
		}
		incomplete := found != nil && readStanding(h).check(false) == nil && g.check() != nil
		if g.after != nil {
			g.after(restored, incomplete)
		}
		if lost && g.lost != nil {
			g.lost(found)
		}
		return true
	})
}
