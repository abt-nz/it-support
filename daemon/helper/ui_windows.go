// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"fmt"
	"runtime"
	"sync"
	"sync/atomic"
	"time"

	"github.com/lxn/walk"
	. "github.com/lxn/walk/declarative"
	"github.com/lxn/win"

	"github.com/abt-nz/it-support/daemon/brand"
)

// uiThread owns the one OS thread every walk window in this process lives
// on (Win32 message queues are per-thread). root is a never-shown 1x1 window that exists only to
// give that thread a message loop to run (the usual walk MainWindow.Run()
// pattern) — every other
// window (indicator, consent dialog) is created through root.Synchronize so
// it ends up on the same thread and is serviced by the same loop.
type uiThread struct {
	root *walk.MainWindow
}

var (
	uiOnce sync.Once
	ui     *uiThread
	uiErr  error
)

func getUIThread() (*uiThread, error) {
	uiOnce.Do(func() {
		ready := make(chan struct{})
		go func() {
			runtime.LockOSThread() // never unlocked: this goroutine owns the message queue for life
			var mw *walk.MainWindow
			err := MainWindow{
				AssignTo: &mw,
				Title:    brand.DisplayName + " (helper)",
				Visible:  false,
				Size:     Size{Width: 1, Height: 1},
			}.Create()
			if err != nil {
				uiErr = fmt.Errorf("helper: UI thread init failed: %w", err)
				close(ready)
				return
			}
			ui = &uiThread{root: mw}
			close(ready)
			mw.Run() // pumps messages for mw AND every window Synchronize creates here
		}()
		<-ready
	})
	return ui, uiErr
}

// ---- indicator ----

// indicatorWindow is the always-on-top "operator is watching" indicator.
// edge case: it cannot be closed except via its own Abort button
// — the Closing handler below unconditionally cancels the close, so the
// window's system [X] (if the operator finds it, e.g. Alt+F4) is inert.
type indicatorWindow struct {
	mu      sync.Mutex
	mw      *walk.MainWindow
	label   *walk.Label
	abortCh chan struct{}
	guard   chan struct{} // closed by hide(): stops the keep-visible watchdog
}

// indicatorGuardEvery is how often the indicator checks that nothing minimized or hid it (Win+D, "show desktop",
// another program): it is then shown again, on top, without taking the focus.
const indicatorGuardEvery = 500 * time.Millisecond

func newIndicatorWindow() *indicatorWindow {
	return &indicatorWindow{abortCh: make(chan struct{}, 1)}
}

// indicatorShowTimeout bounds how long show() waits for the UI thread to
// create the window. A wedged message loop must not look like "shown".
const indicatorShowTimeout = 5 * time.Second

// show creates (or re-labels) the indicator and returns nil only when the
// window really exists and is visible. Any failure is returned, never
// swallowed: the runner turns it into an abort so no stream or input ever
// runs without the indicator (fail closed).
func (ind *indicatorWindow) show(u *uiThread, operators []IndicatorOperator) error {
	ind.mu.Lock()
	defer ind.mu.Unlock()
	text := IndicatorBody(operators)
	height := IndicatorHeight(len(IndicatorLines(operators)))
	if ind.mw != nil {
		done := make(chan struct{})
		ind.mw.Synchronize(func() {
			_ = ind.label.SetText(text)
			_ = ind.mw.SetSize(walk.Size{Width: IndicatorWidth, Height: height}) // one more name, one more line
			helperWins.layout()                                                  // the consent prompt above it moves with it
			close(done)
		})
		select {
		case <-done:
			return nil
		case <-time.After(indicatorShowTimeout):
			return fmt.Errorf("helper: indicator update timed out")
		}
	}

	var abandoned atomic.Bool // set when show() gave up waiting: a late closure must not create the window
	result := make(chan error, 1)
	u.root.Synchronize(func() {
		if abandoned.Load() {
			return
		}
		var mw *walk.MainWindow
		var label *walk.Label
		err := MainWindow{
			AssignTo: &mw,
			Title:    Current().IndicatorWindowTitle(),
			Size:     Size{Width: IndicatorWidth, Height: height},
			Layout:   VBox{},
			Children: []Widget{
				Label{AssignTo: &label, Text: text},
				PushButton{Text: Current().IndicatorAbortBtn, OnClicked: func() {
					select {
					case ind.abortCh <- struct{}{}:
					default:
					}
				}},
			},
		}.Create()
		if err != nil {
			result <- fmt.Errorf("helper: indicator window: %w", err)
			return
		}
		mw.Closing().Attach(func(canceled *bool, reason walk.CloseReason) {
			*canceled = true // only Abort ends the session; the window itself cannot be closed
		})
		// No minimize/maximize box: nothing in the window offers to hide it (the watchdog below covers the rest).
		{
			h := mw.Handle()
			st := win.GetWindowLong(h, win.GWL_STYLE)
			win.SetWindowLong(h, win.GWL_STYLE, st&^(win.WS_MINIMIZEBOX|win.WS_MAXIMIZEBOX))
			win.SetWindowPos(h, 0, 0, 0, 0, 0, win.SWP_NOMOVE|win.SWP_NOSIZE|win.SWP_NOZORDER|win.SWP_NOACTIVATE|win.SWP_FRAMECHANGED)
		}
		_ = mw.SetSize(walk.Size{Width: IndicatorWidth, Height: height}) // compact, DPI aware (logical px)
		helperWins.ind = mw
		helperWins.layout() // bottom-right of the work area of the tray's monitor
		fail := func(msg string) {
			helperWins.ind = nil
			mw.Dispose()
			helperWins.layout()
			result <- fmt.Errorf("helper: indicator %s", msg)
		}
		if !win.SetWindowPos(mw.Handle(), win.HWND_TOPMOST, 0, 0, 0, 0,
			win.SWP_NOMOVE|win.SWP_NOSIZE|win.SWP_NOACTIVATE) {
			fail("topmost failed")
			return
		}
		mw.SetVisible(true)
		// walk may resize on the first show and the DPI may differ from the creation-time layout: place again
		// now that the window is shown, before the on-screen checks.
		_ = mw.SetSize(walk.Size{Width: IndicatorWidth, Height: height})
		helperWins.layout()
		inLayout := false // a DPI change resizes the window (WM_SIZE): re-anchor it, without recursing
		mw.SizeChanged().Attach(func() {
			if inLayout {
				return
			}
			inLayout = true
			helperWins.layout()
			inLayout = false
		})
		// The same confirmation as always: visible, not minimized, on screen, topmost.
		h := mw.Handle()
		if !mw.Visible() || !win.IsWindowVisible(h) {
			fail("window not visible")
			return
		}
		if win.IsIconic(h) {
			fail("window minimized")
			return
		}
		if uint32(win.GetWindowLong(h, win.GWL_EXSTYLE))&win.WS_EX_TOPMOST == 0 {
			fail("window not topmost")
			return
		}
		if !onScreen(mw) {
			fail("window off screen")
			return
		}
		ind.mw = mw
		ind.label = label
		ind.guard = make(chan struct{})
		go keepIndicatorVisible(mw, ind.guard)
		result <- nil
	})
	select {
	case err := <-result:
		return err
	case <-time.After(indicatorShowTimeout):
		abandoned.Store(true)
		return fmt.Errorf("helper: indicator creation timed out")
	}
}

func (ind *indicatorWindow) hide(u *uiThread) {
	ind.mu.Lock()
	mw := ind.mw
	ind.mw, ind.label = nil, nil
	if ind.guard != nil {
		close(ind.guard)
		ind.guard = nil
	}
	ind.mu.Unlock()
	if mw == nil {
		return
	}
	u.root.Synchronize(func() {
		helperWins.ind = nil
		mw.Dispose()
		helperWins.layout()
	})
}

// keepIndicatorVisible shows the indicator again whenever something minimized or hid it, and puts it back on
// top. It runs until stop is closed (hide).
func keepIndicatorVisible(mw *walk.MainWindow, stop <-chan struct{}) {
	t := time.NewTicker(indicatorGuardEvery)
	defer t.Stop()
	for {
		select {
		case <-stop:
			return
		case <-t.C:
			mw.Synchronize(func() {
				if mw.IsDisposed() {
					return
				}
				h := mw.Handle()
				if win.IsIconic(h) || !win.IsWindowVisible(h) {
					win.ShowWindow(h, win.SW_SHOWNOACTIVATE)
					helperWins.layout()
				}
				if uint32(win.GetWindowLong(h, win.GWL_EXSTYLE))&win.WS_EX_TOPMOST == 0 {
					win.SetWindowPos(h, win.HWND_TOPMOST, 0, 0, 0, 0, win.SWP_NOMOVE|win.SWP_NOSIZE|win.SWP_NOACTIVATE)
				}
			})
		}
	}
}

// ---- consent dialog ----

// consentDialog shows the "ask" consent prompt. ShowConsentDialog/Close are
// the Backend methods; Grant/Deny are wired to the Yes/No buttons, and a
// background ticker (not the UI thread) keeps the countdown label current
// without blocking message dispatch.
type consentDialog struct {
	compact bool // the SYSTEM service helper: compact size, anchored near the tray. The quick exe keeps the original look.
	mu      sync.Mutex
	mw      *walk.MainWindow
	stop    chan struct{}
}

func newConsentDialog() *consentDialog { return &consentDialog{compact: true} }

// newQuickConsentDialog is the quick exe's in-process helper prompt: the original size and placement.
func newQuickConsentDialog() *consentDialog { return &consentDialog{} }

func (cd *consentDialog) show(u *uiThread, req ConsentRequestMsg, countdown *ConsentCountdown) {
	cd.mu.Lock()
	defer cd.mu.Unlock()
	if cd.mw != nil {
		return // already showing one; §C scope choice is one session per PC, so this should not happen
	}
	// Same effective timeout runner.go waits for, so the label and the
	// real deadline agree (timeout_s<=0 means the 60 s default).
	deadline := time.Now().Add(ConsentWait(req.TimeoutS))

	u.root.Synchronize(func() {
		var mw *walk.MainWindow
		var label *walk.Label
		compact := cd.compact
		size := Size{Width: 420, Height: consentHeightQuick(req)}
		layout := Layout(VBox{})
		var lm [4]Size // MinSize of the four labels: zero = the original layout
		if compact {
			size = Size{Width: consentWidth, Height: consentHeight(req)}
			layout = VBox{Margins: Margins{Left: 8, Top: 8, Right: 8, Bottom: 8}, Spacing: 3}
			lm = [4]Size{{Width: consentLabelW, Height: 40}, {Width: consentLabelW, Height: 34}, {Width: consentLabelW, Height: 34}, {Width: consentLabelW, Height: 34}}
		}
		err := MainWindow{
			AssignTo: &mw,
			Title:    Current().ConsentWindowTitle(),
			Size:     size,
			Layout:   layout,
			Children: []Widget{
				Label{Text: consentHeadline(req), MinSize: lm[0]},
				Label{Text: consentConnectedText(req), Visible: req.Join && len(req.Connected) > 0, MinSize: lm[1]},
				Label{Text: ConsentPurposeLine(req.Purpose), MinSize: lm[2]},
				Label{AssignTo: &label, Text: ConsentCountdownText(time.Until(deadline)), MinSize: lm[3]},
				Composite{
					Layout: HBox{},
					Children: []Widget{
						PushButton{Text: Current().ConsentAllowLabel, OnClicked: func() { countdown.Grant() }},
						PushButton{Text: Current().ConsentDenyLabel, OnClicked: func() { countdown.Deny() }},
					},
				},
			},
		}.Create()
		if err != nil {
			countdown.Deny() // can't show the dialog: fail closed, not open
			return
		}
		// [X], Alt+F4 and Esc count as Deny (fail closed; README "What the PC user can rely on"). The window
		// itself is disposed only by close(), which the runner calls once the answer is in.
		mw.Closing().Attach(func(canceled *bool, reason walk.CloseReason) {
			*canceled = true
			countdown.Deny()
		})
		if esc := walk.NewAction(); esc.SetShortcut(walk.Shortcut{Key: walk.KeyEscape}) == nil {
			esc.Triggered().Attach(func() { countdown.Deny() })
			_ = mw.ShortcutActions().Add(esc)
		}
		if compact {
			_ = mw.SetSize(walk.Size{Width: consentWidth, Height: consentHeight(req)})
			helperWins.consent = mw
			helperWins.layout() // bottom-right, directly above the indicator when one is up
		}
		win.SetWindowPos(mw.Handle(), win.HWND_TOPMOST, 0, 0, 0, 0,
			win.SWP_NOMOVE|win.SWP_NOSIZE|win.SWP_NOACTIVATE)
		mw.SetVisible(true)
		cd.mw = mw
		cd.stop = make(chan struct{})

		stop := cd.stop
		go func() {
			t := time.NewTicker(1 * time.Second)
			defer t.Stop()
			for {
				select {
				case <-stop:
					return
				case <-t.C:
					text := ConsentCountdownText(time.Until(deadline))
					mw.Synchronize(func() {
						if label != nil {
							_ = label.SetText(text)
						}
					})
				}
			}
		}()
	})
}

func (cd *consentDialog) close(u *uiThread) {
	cd.mu.Lock()
	mw, stop := cd.mw, cd.stop
	cd.mw, cd.stop = nil, nil
	cd.mu.Unlock()
	if stop != nil {
		close(stop)
	}
	if mw == nil {
		return
	}
	compact := cd.compact
	u.root.Synchronize(func() {
		if compact {
			helperWins.consent = nil
		}
		mw.Dispose()
		if compact {
			helperWins.layout()
		}
	})
}

// consentHeadline is the first line of the prompt: a request for access, or to join the running session.
func consentHeadline(req ConsentRequestMsg) string {
	if req.Join {
		return ConsentJoinHeadline(req.Operator, req.Kind)
	}
	return ConsentHeadline(req.Operator, req.Kind)
}

func consentConnectedText(req ConsentRequestMsg) string {
	if req.Join && len(req.Connected) > 0 {
		return ConsentConnectedLine(req.Connected)
	}
	return ""
}

// The consent prompt is compact like the indicator: the same logical width (DPI aware), anchored near the tray.
const consentLabelW = consentWidth - 40

// consentHeightQuick is the original height of the quick exe's prompt.
func consentHeightQuick(req ConsentRequestMsg) int {
	if req.Join && len(req.Connected) > 0 {
		return 185
	}
	return 160
}

// consentHeight (logical px) leaves room for the "already connected" line of a join prompt.
func consentHeight(req ConsentRequestMsg) int {
	if req.Join && len(req.Connected) > 0 {
		return 235
	}
	return 195
}
