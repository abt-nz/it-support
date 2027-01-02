// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"fmt"
	"os"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"
	"unsafe"

	"github.com/lxn/win"
	"golang.org/x/sys/windows"
)

// A window of the helper is ready when it is first on the screen: it has there the place, the size, the styles (title
// bar buttons, topmost) and the background that it then keeps. Texts and buttons may be laid out a frame later and are
// not read. Real windows: the prompt of the installed service, the prompt of quick support, the session indicator and
// the main window of quick support. Like TestIndicatorPlaceOnWindows it needs the common controls v6 manifest, so CI
// runs it in the same step (docs/ci.md).
//
// A hook on the window thread reads the window while it is being shown: a look from another thread, or an event, comes
// when the program has gone on. The message is WM_WINDOWPOSCHANGED with SWP_SHOWWINDOW. WM_SHOWWINDOW, which
// ShowWindow sends first, comes before the window is visible, while what it has may still change; SetWindowPos can
// show a window too, and ends in the same message. The hook runs before the window's procedure (WH_CALLWNDPROC): walk
// lays a window out on that very message, and what it does there comes after the show.

const (
	whCallWndProc = 4

	walkMainWindowClass = `\o/ Walk_MainWindow_Class \o/`
	walkCompositeClass  = `\o/ Walk_Composite_Class \o/`

	// firstShowSettled is how long a window stays the same before it is taken as it is meant to be.
	firstShowSettled = 500 * time.Millisecond
	noColour         = win.COLORREF(0xFFFFFFFF) // CLR_INVALID
)

// cwpStruct is CWPSTRUCT.
type cwpStruct struct {
	lParam, wParam uintptr
	message        uint32
	hwnd           win.HWND
}

// showState is what a window has to have at its first show: place and size in rect, title bar buttons and topmost in
// the style bits, and the background.
type showState struct {
	rect           pxRect
	style, exStyle uint32
	background     win.COLORREF
}

func (s showState) String() string {
	background := "unreadable"
	if s.background != noColour {
		background = fmt.Sprintf("#%02x%02x%02x", byte(s.background), byte(s.background>>8), byte(s.background>>16))
	}
	return fmt.Sprintf("rect %v (%dx%d), style %#08x, ex %#08x, background %s",
		s.rect, s.rect.R-s.rect.L, s.rect.B-s.rect.T, s.style, s.exStyle, background)
}

// readShowState reads h, a main window of walk. UI thread only.
func readShowState(h win.HWND) showState {
	return showState{
		rect:       rectOfWindow(h),
		style:      uint32(win.GetWindowLong(h, win.GWL_STYLE)),
		exStyle:    uint32(win.GetWindowLong(h, win.GWL_EXSTYLE)),
		background: backgroundOf(h),
	}
}

// backgroundOf is the colour that walk fills the client area of h with: that of the brush which its client composite
// names for a static control. Nothing is painted at a first show, so the screen cannot tell. UI thread only.
func backgroundOf(h win.HWND) win.COLORREF {
	composites := focusDescendants(h, walkCompositeClass) // the client composite comes before those inside it
	if len(composites) == 0 {
		return noColour
	}
	screen := win.GetDC(0)
	defer win.ReleaseDC(0, screen)
	dc := win.CreateCompatibleDC(screen)
	defer win.DeleteDC(dc)
	bitmap := win.CreateCompatibleBitmap(screen, 1, 1)
	defer win.DeleteObject(win.HGDIOBJ(bitmap))
	old := win.SelectObject(dc, win.HGDIOBJ(bitmap))
	defer win.SelectObject(dc, old)
	brush := win.SendMessage(composites[0], win.WM_CTLCOLORSTATIC, uintptr(dc), uintptr(composites[0]))
	one := win.RECT{Right: 1, Bottom: 1}
	if r, _, _ := procFillRect.Call(uintptr(dc), uintptr(unsafe.Pointer(&one)), brush); r == 0 {
		return noColour
	}
	return win.GetPixel(dc, 0, 0)
}

// firstShows is each main window of walk as it was at its first show. All of them are noted and a case takes the one
// that is reported to it by its handle, so no other window can stand for it: not one of an earlier case (a helper
// window is never destroyed, so no handle comes again) and not walk's root window, which is never shown.
var firstShows struct {
	sync.Mutex
	seen map[win.HWND]showState
}

var firstShowHook = syscall.NewCallback(func(code, wParam, lParam uintptr) uintptr {
	if int32(code) >= 0 {
		m := *(**cwpStruct)(unsafe.Pointer(&lParam))
		if m.message == win.WM_WINDOWPOSCHANGED &&
			(*(**win.WINDOWPOS)(unsafe.Pointer(&m.lParam))).Flags&win.SWP_SHOWWINDOW != 0 {
			noteShow(m.hwnd)
		}
	}
	r, _, _ := procCallNextHookEx.Call(0, code, wParam, lParam)
	return r
})

// isWalkMainWindow reports whether h is a main window of walk. It sends no message.
func isWalkMainWindow(h win.HWND) bool {
	var class [64]uint16
	win.GetClassName(h, &class[0], len(class))
	return windows.UTF16ToString(class[:]) == walkMainWindowClass
}

// noteShow keeps h as it is now, if this is its first show. UI thread only.
func noteShow(h win.HWND) {
	if !isWalkMainWindow(h) {
		return
	}
	firstShows.Lock()
	_, again := firstShows.seen[h]
	firstShows.Unlock()
	if again {
		return
	}
	s := readShowState(h) // sends a message, which the hook sees too: not under the lock
	firstShows.Lock()
	defer firstShows.Unlock()
	firstShows.seen[h] = s
}

var (
	styleNames = map[uint32]string{win.WS_MINIMIZEBOX: "minimize box", win.WS_MAXIMIZEBOX: "maximize box",
		win.WS_SYSMENU: "system menu", win.WS_THICKFRAME: "sizing frame"}
	exStyleNames = map[uint32]string{win.WS_EX_TOPMOST: "topmost", win.WS_EX_NOACTIVATE: "no-activate",
		win.WS_EX_APPWINDOW: "app window", win.WS_EX_TOOLWINDOW: "tool window"}
)

// showDiff says in words how a window at its first show differs from what it is once settled.
func showDiff(first, settled showState) string {
	var d []string
	if first.rect.L != settled.rect.L || first.rect.T != settled.rect.T {
		d = append(d, "place")
	}
	if first.rect.R-first.rect.L != settled.rect.R-settled.rect.L ||
		first.rect.B-first.rect.T != settled.rect.B-settled.rect.T {
		d = append(d, "size")
	}
	bits := func(has, want uint32, names map[uint32]string) {
		for bit := uint32(1); bit != 0; bit <<= 1 {
			if (has^want)&bit == 0 {
				continue
			}
			name := names[bit]
			if name == "" {
				name = fmt.Sprintf("style bit %#x", bit)
			}
			if want&bit != 0 {
				d = append(d, name+" missing")
			} else {
				d = append(d, name+" still there")
			}
		}
	}
	bits(first.style, settled.style, styleNames)
	bits(first.exStyle, settled.exStyle, exStyleNames)
	if first.background != settled.background {
		d = append(d, "background")
	}
	return strings.Join(d, ", ")
}

// firstShowUnavailable ends the test for a missing precondition, by the rule of IT_SUPPORT_TEST_REQUIRE_WINDOWS
// (core/internal/wintest, which this package cannot import): with it the test fails, without it it is skipped.
func firstShowUnavailable(t *testing.T, format string, args ...any) {
	t.Helper()
	if os.Getenv("IT_SUPPORT_TEST_REQUIRE_WINDOWS") == "1" {
		t.Fatalf(format, args...)
	}
	t.Skipf(format, args...)
}

// onWindowThread runs f on the window thread of u and waits for it.
func onWindowThread(t *testing.T, u *uiThread, f func()) {
	t.Helper()
	done := make(chan struct{})
	u.root.Synchronize(func() { f(); close(done) })
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("PRECONDITION: the window thread does not answer")
	}
}

// awaitGone waits for h, a window that was told to go, to be off the screen; 0 is no window.
func awaitGone(t *testing.T, h win.HWND) {
	t.Helper()
	if h != 0 && !waitFor(3*time.Second, func() bool { return !win.IsWindowVisible(h) }) {
		t.Errorf("PRECONDITION: the window %#x does not go", h)
	}
}

func TestFirstShowOfHelperWindows(t *testing.T) {
	useLocale(t, LocaleEN)
	u, err := guardedUIThread()
	if err != nil {
		firstShowUnavailable(t, "no window thread: %v", err)
	}
	onUI := func(t *testing.T, f func()) {
		t.Helper()
		onWindowThread(t, u, f)
	}

	// The hook is on before any window of a case is made.
	firstShows.Lock()
	firstShows.seen = map[win.HWND]showState{}
	firstShows.Unlock()
	var hook uintptr
	var hookErr error
	onUI(t, func() {
		hook, _, hookErr = procSetWindowsHookEx.Call(whCallWndProc, firstShowHook, 0,
			uintptr(windows.GetCurrentThreadId()))
	})
	if hook == 0 {
		firstShowUnavailable(t, "SetWindowsHookEx: %v", hookErr)
	}
	t.Cleanup(func() { onUI(t, func() { procOwnUnhookWindowsHookEx.Call(hook) }) })

	// judge takes h, the window that was reported as shown; visible is whether it was visible at the report.
	judge := func(t *testing.T, h win.HWND, visible bool) {
		t.Helper()
		if !visible {
			t.Errorf("DEFECT: the window %#x is reported as shown and is not visible", h)
		}
		var settled showState
		var since time.Time
		if !waitFor(10*time.Second, func() bool {
			var now showState
			onUI(t, func() { now = readShowState(h) })
			if now != settled {
				settled, since = now, time.Now()
				return false
			}
			return time.Since(since) >= firstShowSettled
		}) {
			t.Fatalf("PRECONDITION: the window does not settle: %v", settled)
		}
		if !win.IsWindowVisible(h) || settled.background == noColour {
			t.Fatalf("PRECONDITION: the settled window is hidden or cannot be read: %v", settled)
		}
		firstShows.Lock()
		first, caught := firstShows.seen[h]
		firstShows.Unlock()
		if !caught {
			t.Fatalf("PRECONDITION: no first show of the window %#x was caught: nothing is proved", h)
		}
		t.Logf("at the first show: %v", first)
		t.Logf("once settled:      %v", settled)
		// Exactly: a second fit at the same DPI puts a window where the first one did.
		if first != settled {
			t.Errorf("DEFECT: the window is shown before it is ready (%s)\nat the first show: %v\nonce settled:      %v",
				showDiff(first, settled), first, settled)
		}
	}
	gone := awaitGone
	shows := func(h win.HWND) bool { return win.IsWindowVisible(h) && !win.IsIconic(h) }
	backendOf := func(t *testing.T, backend Backend) *windowsBackend {
		t.Helper()
		b := backend.(*windowsBackend)
		if b.uiErr != nil {
			t.Fatalf("PRECONDITION: no window thread: %v", b.uiErr)
		}
		return b
	}
	prompt := func(t *testing.T, b *windowsBackend) {
		t.Helper()
		type report struct {
			h       win.HWND
			visible bool
		}
		reported := make(chan report, 1)
		b.OnPromptShown(func(window uint32) { // on the UI thread: it does not wait
			h := win.HWND(window)
			select {
			case reported <- report{h, shows(h)}:
			default:
			}
		})
		t.Cleanup(func() {
			select {
			case <-b.CloseConsentDialog():
			case <-time.After(5 * time.Second):
				t.Error("PRECONDITION: the prompt does not go")
			}
		})
		b.ShowConsentDialog(focusRequest(), NewConsentCountdown())
		select {
		case r := <-reported:
			judge(t, r.h, r.visible)
		case <-time.After(10 * time.Second):
			t.Fatal("DEFECT: the prompt is not reported as shown")
		}
	}

	t.Run("prompt of the installed service", func(t *testing.T) {
		prompt(t, backendOf(t, newBackend()))
	})

	t.Run("prompt of quick support", func(t *testing.T) {
		prompt(t, backendOf(t, newQuickBackend()))
	})

	t.Run("session indicator", func(t *testing.T) {
		b := backendOf(t, newBackend())
		var h win.HWND
		t.Cleanup(func() {
			b.HideIndicator()
			gone(t, h)
		})
		b.ReserveActions(true) // as for an AI operator: the rows are a part of the full size
		if err := b.ShowIndicator([]IndicatorOperator{{Name: "Alice Admin", Kind: "ai"}}); err != nil {
			t.Fatalf("DEFECT: the indicator is not reported as shown: %v", err)
		}
		h = win.HWND(b.IndicatorWindow())
		judge(t, h, shows(h))
	})

	t.Run("window of quick support", func(t *testing.T) {
		q, err := NewQuickWindow("Connecting")
		if err != nil {
			t.Fatalf("DEFECT: the window is not reported as shown: %v", err)
		}
		mw, _, _ := q.(*walkQuickWindow).parts()
		h := mw.Handle()
		visible := shows(h)
		t.Cleanup(func() {
			q.Close()
			gone(t, h)
		})
		judge(t, h, visible)
	})
}

// A window that its caller gave up on while it was being made is never shown, not even for the moment until it is
// retired. A hook holds the window thread at the WM_CREATE of the case's window: the closure that makes it has by then
// looked whether the caller still waits, and nothing has shown the window yet. The thread is held until the call has
// given up and returned, and every show of the window is noted. Real windows, in the same CI step as
// TestFirstShowOfHelperWindows (docs/ci.md). No input is sent: the input hooks of the window thread are held too.

// heldLimit is the longest hold, so that a call which waits for the window thread does not hang the run.
const heldLimit = 15 * time.Second

// held is the scene of one case of TestAbandonedWindowIsNeverShown. The hook writes it on the window thread and the
// test reads it on its own goroutine: under the lock.
var held struct {
	sync.Mutex
	release chan struct{} // not nil: the next main window of walk that is made is held until this is closed
	window  win.HWND      // the window that was held; 0: none
	expired bool          // the hold lasted heldLimit: the test did not end it
	shows   []string      // the messages that showed window
}

var heldHook = syscall.NewCallback(func(code, wParam, lParam uintptr) uintptr {
	if int32(code) >= 0 {
		m := *(**cwpStruct)(unsafe.Pointer(&lParam))
		switch {
		case m.message == win.WM_CREATE:
			holdMaking(m.hwnd)
		case m.message == win.WM_SHOWWINDOW && m.wParam != 0:
			noteHeldShow(m.hwnd, "WM_SHOWWINDOW")
		case m.message == win.WM_WINDOWPOSCHANGED &&
			(*(**win.WINDOWPOS)(unsafe.Pointer(&m.lParam))).Flags&win.SWP_SHOWWINDOW != 0:
			noteHeldShow(m.hwnd, "SWP_SHOWWINDOW")
		}
	}
	r, _, _ := procCallNextHookEx.Call(0, code, wParam, lParam)
	return r
})

// holdMaking keeps the window thread in the making of h, if h is the window a case waits for. UI thread only.
func holdMaking(h win.HWND) {
	held.Lock()
	release := held.release
	if release == nil || !isWalkMainWindow(h) {
		held.Unlock()
		return
	}
	held.release, held.window = nil, h // one window for a case
	held.Unlock()
	select {
	case <-release:
	case <-time.After(heldLimit):
		held.Lock()
		held.expired = true
		held.Unlock()
	}
}

func noteHeldShow(h win.HWND, by string) {
	held.Lock()
	defer held.Unlock()
	if h == held.window {
		held.shows = append(held.shows, by)
	}
}

func TestAbandonedWindowIsNeverShown(t *testing.T) {
	useLocale(t, LocaleEN)
	u, err := guardedUIThread()
	if err != nil {
		firstShowUnavailable(t, "no window thread: %v", err)
	}
	var hook uintptr
	var hookErr error
	onWindowThread(t, u, func() {
		hook, _, hookErr = procSetWindowsHookEx.Call(whCallWndProc, heldHook, 0, uintptr(windows.GetCurrentThreadId()))
	})
	if hook == 0 {
		firstShowUnavailable(t, "SetWindowsHookEx: %v", hookErr)
	}
	t.Cleanup(func() { onWindowThread(t, u, func() { procOwnUnhookWindowsHookEx.Call(hook) }) })

	// abandon runs call, which makes a window, and holds the window thread in the making until call has returned. It
	// wants the timeout error of call and gives the window that call gave up on, as it is once the making has ended.
	abandon := func(t *testing.T, call func() error) win.HWND {
		t.Helper()
		release := make(chan struct{})
		free := sync.OnceFunc(func() { close(release) })
		held.Lock()
		held.release, held.window, held.expired, held.shows = release, 0, false, nil
		held.Unlock()
		disarm := func() {
			held.Lock()
			held.release = nil
			held.Unlock()
		}
		defer free()
		defer disarm()
		err := call()
		disarm()
		free()
		// The closure that makes the window goes on; a round trip ends after it. What walk has still queued by then,
		// such as a layout of the window, is applied before a later one.
		onWindowThread(t, u, func() {})
		time.Sleep(firstShowSettled)
		onWindowThread(t, u, func() {})
		held.Lock()
		h, expired := held.window, held.expired
		held.Unlock()
		if h == 0 {
			t.Fatalf("PRECONDITION: no new main window of walk was held, nothing is proved (the call returned: %v)", err)
		}
		if expired {
			t.Fatalf("DEFECT: the call did not return while the window thread was held (it returned: %v)", err)
		}
		if err == nil || !strings.Contains(err.Error(), "creation timed out") {
			t.Errorf("DEFECT: the call does not return its timeout error: %v", err)
		}
		var visible, retired bool
		onWindowThread(t, u, func() {
			visible = win.IsWindowVisible(h)
			for mw := range retiredWindows {
				retired = retired || mw.Handle() == h
			}
		})
		if visible {
			t.Errorf("DEFECT: the window %#x that was given up on is visible", h)
		}
		if !retired {
			t.Errorf("DEFECT: the window %#x that was given up on is not retired", h)
		}
		return h
	}
	// neverShown is asked last, so that it covers what came after the window was given up too.
	neverShown := func(t *testing.T, h win.HWND) {
		t.Helper()
		held.Lock()
		defer held.Unlock()
		if len(held.shows) > 0 {
			t.Errorf("DEFECT: the window %#x that was given up on was shown: %s", h, strings.Join(held.shows, ", "))
		}
	}

	t.Run("session indicator", func(t *testing.T) {
		b := newBackend().(*windowsBackend)
		if b.uiErr != nil {
			t.Fatalf("PRECONDITION: no window thread: %v", b.uiErr)
		}
		var next win.HWND
		t.Cleanup(func() {
			b.HideIndicator()
			awaitGone(t, next)
		})
		operators := []IndicatorOperator{{Name: "Alice Admin", Kind: "ai"}}
		h := abandon(t, func() error { return b.ShowIndicator(operators) })
		var kept bool
		onWindowThread(t, u, func() {
			kept = helperWins.ind != nil && helperWins.ind.Handle() == h ||
				helperWins.look != nil && helperWins.look.mw.Handle() == h
		})
		if kept || b.IndicatorWindow() != 0 {
			t.Errorf("DEFECT: the window %#x that was given up on is still held as the indicator", h)
		}
		if err := b.ShowIndicator(operators); err != nil {
			t.Errorf("DEFECT: the next indicator is not shown: %v", err)
		} else if next = win.HWND(b.IndicatorWindow()); !win.IsWindowVisible(next) {
			t.Errorf("DEFECT: the next indicator %#x is reported as shown and is not visible", next)
		}
		neverShown(t, h)
	})

	t.Run("window of quick support", func(t *testing.T) {
		var q QuickWindow
		var next win.HWND
		t.Cleanup(func() {
			if q != nil {
				q.Close()
				awaitGone(t, next)
			}
		})
		open := func() (err error) {
			q, err = NewQuickWindow("Connecting")
			return err
		}
		h := abandon(t, open)
		if err := open(); err != nil {
			t.Errorf("DEFECT: the next window is not shown: %v", err)
		} else {
			mw, _, _ := q.(*walkQuickWindow).parts()
			if next = mw.Handle(); !win.IsWindowVisible(next) {
				t.Errorf("DEFECT: the next window %#x is reported as shown and is not visible", next)
			}
		}
		neverShown(t, h)
	})
}
