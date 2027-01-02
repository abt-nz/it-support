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

// noteShow keeps h as it is now, if this is its first show. UI thread only.
func noteShow(h win.HWND) {
	var class [64]uint16
	win.GetClassName(h, &class[0], len(class))
	if windows.UTF16ToString(class[:]) != walkMainWindowClass {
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

func TestFirstShowOfHelperWindows(t *testing.T) {
	useLocale(t, LocaleEN)
	u, err := guardedUIThread()
	if err != nil {
		firstShowUnavailable(t, "no window thread: %v", err)
	}
	onUI := func(t *testing.T, f func()) {
		t.Helper()
		done := make(chan struct{})
		u.root.Synchronize(func() { f(); close(done) })
		select {
		case <-done:
		case <-time.After(5 * time.Second):
			t.Fatal("PRECONDITION: the window thread does not answer")
		}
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
	gone := func(t *testing.T, h win.HWND) {
		t.Helper()
		if h != 0 && !waitFor(3*time.Second, func() bool { return !win.IsWindowVisible(h) }) {
			t.Errorf("PRECONDITION: the window %#x does not go", h)
		}
	}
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
