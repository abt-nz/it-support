// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"fmt"
	"sync"
	"sync/atomic"
	"time"

	"github.com/lxn/walk"
	. "github.com/lxn/walk/declarative"
	"github.com/lxn/win"
)

// walkQuickWindow is the ONE window of the quick exe. It lives on the shared UI thread (getUIThread) and is
// also the session indicator of the in-process helper (the helper's own indicatorWindow is never created
// in quick mode): the same fail-closed rules apply to it, see ShowIndicator.
//
// States: plain (connecting text or a final text, button "Закрыть": closing it is the client ending the quick
// run) and session (operator names, button "Прервать": the button and [X] are an Abort, delivered through
// AbortChan; the window itself cannot be closed while the session runs, and cannot stay minimized, like the
// service's indicator, and it is reported through IndicatorLost when it cannot be kept on screen).
type walkQuickWindow struct {
	u       *uiThread
	mu      sync.Mutex
	mw      *walk.MainWindow
	label   *walk.Label
	btn     *walk.PushButton
	session atomic.Bool // true between a successful ShowIndicator and HideIndicator / a final SetText
	closed  chan struct{}
	once    sync.Once
	abortCh chan struct{}
	lostCh  chan error
	// guarded is true while the window is an indicator that was found complete; not while a new content is being
	// shown, so that only the content ShowIndicator wrote can pass its check.
	guarded atomic.Bool
	grown   bool   // UI thread only: the window was resized for the session text, plain states restore the size
	want    string // UI thread only: the indicator text
	gen     int    // UI thread only: counts the changes of the content
}

const (
	quickWindowTimeout = 5 * time.Second
	quickPlainWidth    = 440
	quickPlainHeight   = 140
)

// restorePlain puts the window back to its plain look (close button, plain size). UI thread only.
func (w *walkQuickWindow) restorePlain(mw *walk.MainWindow, btn *walk.PushButton) {
	_ = btn.SetText(Current().QuickCloseBtn)
	if w.grown {
		w.grown = false
		_ = mw.SetSize(walk.Size{Width: quickPlainWidth, Height: quickPlainHeight})
	}
}

// NewQuickWindow opens the quick-support window with its first status line.
func NewQuickWindow(text string) (QuickWindow, error) {
	u, err := guardedUIThread()
	if err != nil {
		return nil, err
	}
	w := &walkQuickWindow{u: u, closed: make(chan struct{}), abortCh: make(chan struct{}, 1), lostCh: make(chan error, 1)}
	var claimed atomic.Bool // as in indicatorWindow.show: the closure publishes, or this call gives up
	result := make(chan error, 1)
	u.root.Synchronize(func() {
		if claimed.Load() {
			return
		}
		if retiredWindows.full() {
			result <- fmt.Errorf("helper: quick window: %w", errRetiredFull)
			return
		}
		var mw *walk.MainWindow
		var label *walk.Label
		var btn *walk.PushButton
		err := MainWindow{
			AssignTo: &mw,
			Title:    Current().QuickWindowTitle(),
			Visible:  false, // until it is topmost
			Size:     Size{Width: quickPlainWidth, Height: quickPlainHeight},
			Layout:   VBox{},
			Children: []Widget{
				Label{AssignTo: &label, Text: text},
				PushButton{AssignTo: &btn, Text: Current().QuickCloseBtn, OnClicked: w.userClose},
			},
		}.Create()
		if err != nil {
			result <- fmt.Errorf("helper: quick window: %w", err)
			return
		}
		sizeAsShown(mw)
		noFocusOnShow(mw, btn)
		mw.Closing().Attach(func(canceled *bool, reason walk.CloseReason) {
			// The user closed it ([X], Alt+F4). The close itself is always cancelled: Close, which the quick
			// run calls when it is over, hides the window for good (retire, as for the indicator and consent
			// windows). What the user's close MEANS depends on the state, see userClose.
			*canceled = true
			w.userClose()
		})
		win.SetWindowPos(mw.Handle(), win.HWND_TOPMOST, 0, 0, 0, 0, win.SWP_NOMOVE|win.SWP_NOSIZE|win.SWP_NOACTIVATE)
		if claimed.Load() {
			retire(mw) // the caller gave up while the window was made: it is never shown
			return
		}
		mw.SetVisible(true)
		if !claimed.CompareAndSwap(false, true) {
			retire(mw) // the caller gave up: nobody would close this window
			return
		}
		w.mu.Lock()
		w.mw, w.label, w.btn = mw, label, btn
		w.mu.Unlock()
		result <- nil
	})
	select {
	case err = <-result:
	case <-time.After(quickWindowTimeout):
		if claimed.CompareAndSwap(false, true) {
			return nil, fmt.Errorf("helper: quick window creation timed out")
		}
		err = <-result // published just now: the closure sends at once
	}
	if err != nil {
		return nil, err
	}
	// Only while a session runs: before one the user may minimize the window.
	mw, label, btn := w.parts()
	go keepVisible(mw, w.closed, guard{
		active: w.guarded.Load,
		gen:    func() int { return w.gen },
		check:  func() error { return w.check(mw, label, btn) },
		place:  func() { clampToWorkArea(mw) },
		after: func(_, incomplete bool) {
			if incomplete {
				_ = writeIndicator(w.want, label, btn)
				mw.RequestLayout()
			}
		},
		lost: func(err error) { offerLost(w.lostCh, err) },
	})
	return w, nil
}

// check reports why the window is not completely shown as the indicator. UI thread only.
func (w *walkQuickWindow) check(mw *walk.MainWindow, label *walk.Label, btn *walk.PushButton) error {
	if err := readStanding(mw.Handle()).check(false); err != nil {
		return err
	}
	// 8 pt: walk's default font
	return checkParts(mw, []winPart{
		{part{name: "operator names", text: w.want, pointSize: 8},
			func() win.HWND { return labelInner(label) }},
		{part{name: "Abort button", text: Current().IndicatorAbortBtn, pointSize: 8, button: true},
			func() win.HWND { return btn.Handle() }},
	})
}

// writeIndicator puts text and the Abort button into the window, also what is gone from it. UI thread only.
func writeIndicator(text string, label *walk.Label, btn *walk.PushButton) error {
	clearStale(label)
	if err := label.SetText(text); err != nil {
		return err
	}
	label.SetVisible(true)
	btn.SetVisible(true)
	return btn.SetText(Current().IndicatorAbortBtn)
}

// clampToWorkArea moves mw, keeping its size, into the work area of the tray's monitor. UI thread only.
func clampToWorkArea(mw *walk.MainWindow) {
	var r win.RECT
	if !win.GetWindowRect(mw.Handle(), &r) {
		return
	}
	wa, _ := trayWorkArea()
	width, height := int(r.Right-r.Left), int(r.Bottom-r.Top)
	x, y := clampTo(wa, int(r.Left), int(r.Top), width, height)
	placeAt(mw, x, y, width, height)
}

// unguard ends the indicator's content: its guard stops and an unread report is dropped. UI thread only.
func (w *walkQuickWindow) unguard() {
	w.gen++
	w.guarded.Store(false)
	dropLost(w.lostCh)
}

// userClose is the button and [X]: in a session an Abort (the helper relays it to the session manager,
// which ends the session as client_abort), otherwise the end of the quick run. After Close it is nothing.
func (w *walkQuickWindow) userClose() {
	if mw, _, _ := w.parts(); mw == nil {
		return // Close took the window: it is done
	}
	if w.session.Load() {
		select {
		case w.abortCh <- struct{}{}:
		default:
		}
		return
	}
	w.markClosed()
}

func (w *walkQuickWindow) markClosed() { w.once.Do(func() { close(w.closed) }) }

func (w *walkQuickWindow) parts() (*walk.MainWindow, *walk.Label, *walk.PushButton) {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.mw, w.label, w.btn
}

// holds reports whether mw is still the run's window: Close takes it away and only then retires it.
func (w *walkQuickWindow) holds(mw *walk.MainWindow) bool {
	cur, _, _ := w.parts()
	return cur == mw
}

// SetText writes a plain status or final text. It ends the session state (a final text is only set once the
// run is over), so the button becomes "Закрыть" again.
func (w *walkQuickWindow) SetText(text string) {
	mw, label, btn := w.parts()
	if mw == nil {
		return
	}
	mw.Synchronize(func() {
		if !w.holds(mw) {
			return
		}
		w.unguard()
		_ = label.SetText(text)
		// The plain window: the text replaces the indicator too, when one is up.
		w.session.Store(false)
		w.restorePlain(mw, btn)
	})
}

// ShowIndicator turns the window into the session indicator (names every connected operator, abort button)
// and returns nil only when it is visible, topmost and on a monitor with those names and the button. Any
// failure is returned, never swallowed: the runner then ends the session, so no stream or input ever runs
// without the operator names on screen (fail closed).
func (w *walkQuickWindow) ShowIndicator(operators []IndicatorOperator) error {
	select {
	case <-w.closed:
		return errQuickWindowClosed
	default:
	}
	mw, label, btn := w.parts()
	if mw == nil {
		return errQuickWindowClosed
	}
	text := IndicatorBody(operators)
	height := IndicatorHeight(len(IndicatorLines(operators)))
	deadline := time.Now().Add(quickWindowTimeout)
	result := make(chan error, 1)
	var abandoned atomic.Bool // set when this call gave up waiting: a late closure must not flip the state
	var gen int               // UI thread only: the content this call wrote, 0 none
	var before string         // UI thread only: the text it replaced
	mw.Synchronize(func() {
		if abandoned.Load() {
			return
		}
		if !w.holds(mw) {
			result <- errQuickWindowClosed
			return
		}
		// The window may be minimized (the user waited in the connecting state): a minimized window still
		// reports Visible, so restore it first, without taking the focus, and require that it really stands.
		// Nothing is written into it before those checks passed, a failed show leaves the plain window as it
		// was.
		if win.IsIconic(mw.Handle()) {
			win.ShowWindow(mw.Handle(), win.SW_SHOWNOACTIVATE)
		}
		if !win.SetWindowPos(mw.Handle(), win.HWND_TOPMOST, 0, 0, 0, 0,
			win.SWP_NOMOVE|win.SWP_NOSIZE|win.SWP_NOACTIVATE) {
			result <- fmt.Errorf("helper: indicator topmost failed")
			return
		}
		mw.SetVisible(true)
		if !readStanding(mw.Handle()).onMonitor {
			clampToWorkArea(mw)
		}
		if err := readStanding(mw.Handle()).check(false); err != nil {
			result <- err
			return
		}
		watchQuick(mw, true)   // not before: until a session the window is as Windows makes it
		w.guarded.Store(false) // until the new content is found complete
		// Counted as this call's content before it is written: a failure from here on puts the plain window back.
		before, w.want = label.Text(), text
		w.gen++
		gen = w.gen
		if err := writeIndicator(text, label, btn); err != nil {
			result <- fmt.Errorf("helper: quick window text: %w", err)
			return
		}
		w.grown = true
		_ = mw.SetSize(walk.Size{Width: IndicatorWidth, Height: height}) // one more name, one more line
		w.session.Store(true)                                            // from here a click is an Abort: the button says so
		result <- nil
	})
	var err error
	select {
	case err = <-result:
		if err == nil {
			err = awaitShown(mw, time.Until(deadline), func() error {
				if !w.holds(mw) || w.gen != gen {
					return errSuperseded
				}
				if err := w.check(mw, label, btn); err != nil {
					return err
				}
				w.guarded.Store(true)
				return nil
			}, func() {
				raise(mw.Handle())
				if !readStanding(mw.Handle()).onMonitor {
					clampToWorkArea(mw)
				}
			})
		}
	case <-time.After(time.Until(deadline)):
		abandoned.Store(true)
		err = fmt.Errorf("helper: indicator update timed out")
	}
	if err != nil {
		mw.Synchronize(func() {
			if !w.holds(mw) || gen == 0 || w.gen != gen {
				return // nothing was written, or the window has other content by now
			}
			w.unguard()
			w.session.Store(false)
			clearStale(label)
			_ = label.SetText(before)
			w.restorePlain(mw, btn)
		})
	}
	return err
}

// HideIndicator ends the session state: the window shows the end text with "Закрыть". The window itself
// stays (it is the quick run's only window); the run closes it when it exits.
func (w *walkQuickWindow) HideIndicator() {
	mw, label, btn := w.parts()
	if mw == nil {
		return
	}
	mw.Synchronize(func() {
		if !w.holds(mw) {
			return
		}
		w.unguard()
		if w.session.Swap(false) {
			_ = label.SetText(Current().QuickEndedText)
			w.restorePlain(mw, btn)
		}
	})
}

func (w *walkQuickWindow) AbortChan() <-chan struct{} { return w.abortCh }

func (w *walkQuickWindow) IndicatorLost() <-chan error { return w.lostCh }

func (w *walkQuickWindow) Closed() <-chan struct{} { return w.closed }

func (w *walkQuickWindow) Close() {
	w.markClosed()
	w.mu.Lock()
	mw := w.mw
	w.mw, w.label, w.btn = nil, nil, nil
	w.mu.Unlock()
	if mw != nil {
		w.u.root.Synchronize(func() { retire(mw) })
	}
}
