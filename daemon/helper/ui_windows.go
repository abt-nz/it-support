// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"fmt"
	"os"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/lxn/walk"
	. "github.com/lxn/walk/declarative"
	"github.com/lxn/win"
	"golang.org/x/sys/windows"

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

// uiStoppedExit is the exit code of a process whose window thread stopped.
const uiStoppedExit = 3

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
			root := windows.HWND(mw.Handle())
			returned := mw.Run() // pumps messages for mw AND every window Synchronize creates here
			// Without this loop no window of the process is drawn or answers: the process ends with it. A normal
			// exit does not get here, the process ends while the loop runs. The line on stderr says how the loop ended.
			fmt.Fprintf(os.Stderr, "helper: the window thread stopped: mw.Run() returned %d, root window exists: %t\n",
				returned, windows.IsWindow(root))
			os.Exit(uiStoppedExit)
		}()
		<-ready
	})
	return ui, uiErr
}

// ---- indicator ----

// indicatorWindow is the always-on-top "operator is watching" indicator.
// edge case: it cannot be closed except via its own Abort button
// — the title bar has no [X], and the Closing handler below unconditionally cancels the close, so Alt+F4 is
// inert.
type indicatorWindow struct {
	mu      sync.Mutex
	look    *indicatorLook // nil: no window
	abortCh chan struct{}
	lostCh  chan error    // why a shown indicator could no longer be kept on screen
	guard   chan struct{} // closed by hide(): stops the keep-visible watchdog
	reserve bool          // the next show() keeps the action rows
	// actions paces the redraws of the action rows; it has its own lock and draws on the UI thread.
	actions *latest[IndicatorActionsMsg]
}

// indicatorLook is one indicator window and what is drawn in it. UI thread only.
type indicatorLook struct {
	mw     *walk.MainWindow
	badge  *walk.ImageView                        // nil: no picture
	labels [MaxIndicatorOperators + 1]*walk.Label // one per paragraph, the last for "... and N more"
	abort  *walk.PushButton
	lines  []string // one paragraph per operator
	state  viewState
	styled bool
	// showing is true while show() waits for a relabel to be complete: the guard leaves the window alone.
	showing bool

	// The action rows: optional, so no part of parts() and check(). walk knows their text only as " ".
	area     *walk.Composite // hidden without rows
	rows     [actionRowCount]*walk.Label
	italic   [actionRowCount]bool // the row has the slanted font of the note
	rowSize  walk.Size            // the one size of every row, in pixels
	reserved bool                 // the window keeps rows for an AI operator
	dropped  bool                 // no room for them (rowsFit)
	work     pxRect               // the work area when rowsFit was last asked
	msg      IndicatorActionsMsg  // what the rows say
}

// fit colours the window, wraps the lines to its width and makes it as high as its content.
func (l *indicatorLook) fit() {
	state := viewStateOf(l.mw)
	if !l.styled || state.hc != l.state.hc {
		l.styled = true
		colors := colorsFor(state.hc)
		if brush, err := helperBrush(colors.IndicatorBg, walk.SysColorWindow, colors.System); err == nil {
			l.mw.SetBackground(brush)
			var text walk.Color // 0: the system's window text
			if !colors.System {
				text = toColor(colors.IndicatorText)
			}
			for _, label := range l.labels {
				label.SetTextColor(text) // white only on our background
			}
		}
	}
	l.state = state
	// A height of 1: walk never makes a window smaller than its content, so this is "as high as needed".
	size := walk.Size{Width: IndicatorWidth, Height: 1}
	_ = l.mw.SetSize(size)
	if l.badge != nil {
		if icon, err := badgeInWindow(state.dpi); err == nil {
			_ = l.badge.SetImage(icon)
		}
	}
	width := indicatorTextWidth(l.mw.ClientBoundsPixels().Width, l.mw.IntFrom96DPI)
	for i, label := range l.labels {
		text := ""
		if i < len(l.lines) {
			measure, done := labelMeasurer(label)
			text = strings.Join(wrapBalanced(l.lines[i], width, measure), "\n")
			done()
		}
		label.SetVisible(i < len(l.lines))
		_ = label.SetText(text)
	}
	l.fitArea()
	_ = l.mw.SetSize(size)
	helperWins.layout() // the consent prompt above it moves with it
	l.drawRows()
	helperWins.fitRows()
}

// setReserved takes whether the window keeps the action rows; without them it forgets what they said.
func (l *indicatorLook) setReserved(on bool) {
	if !on {
		l.msg, l.dropped = IndicatorActionsMsg{}, false
	}
	l.reserved = on
}

// fitArea shows the action rows when they are reserved and there is room, and gives each its one size, from the
// window's width and the font: an update writes text only and never changes a size.
func (l *indicatorLook) fitArea() {
	if !l.reserved {
		l.area.SetVisible(false)
		return
	}
	// walk keeps a size in logical pixels: the height is rounded up to one that is not less than the font's again.
	line := textHeight(l.rows[0])
	high := l.mw.IntTo96DPI(line)
	if l.mw.IntFrom96DPI(high) < line {
		high++
	}
	l.rowSize = walk.Size{
		Width:  actionsTextWidth(l.mw.ClientBoundsPixels().Width, l.mw.IntFrom96DPI),
		Height: l.mw.IntFrom96DPI(high),
	}
	for i, row := range l.rows {
		_ = row.SetMinMaxSizePixels(l.rowSize, l.rowSize)
		walk.SetWindowFont(labelInner(row), row.Font()) // upright for the new DPI; drawRows slants the note
		l.italic[i] = false
	}
	l.area.SetVisible(!l.dropped)
}

// areaHeight is what the action rows add to the window's height, in pixels.
func (l *indicatorLook) areaHeight() int {
	return actionRowCount*l.rowSize.Height + (actionRowCount-1)*l.mw.IntFrom96DPI(actionRowGap) +
		l.mw.IntFrom96DPI(indicatorSpacing)
}

// baseHeight is the window's height in pixels without the action rows, which give way to everything else.
func (l *indicatorLook) baseHeight() int {
	h := l.mw.BoundsPixels().Height
	if l.reserved && !l.dropped {
		h -= l.areaHeight()
	}
	return h
}

// setActions takes the latest state. It is drawn now, or when the re-label that show() waits for is complete.
func (l *indicatorLook) setActions(msg IndicatorActionsMsg) {
	if !l.reserved || !retiredWindows.live(l.mw) {
		return
	}
	l.msg = msg
	if !l.showing {
		l.drawRows()
	}
}

// drawRows writes the latest actions into the rows. The text goes straight into the control that draws it: a walk
// text change asks for a layout, and the rows have their size already. No GDI object is made here; walk keeps one
// slanted font per DPI.
func (l *indicatorLook) drawRows() {
	if !l.reserved || l.dropped {
		return
	}
	rows := Current().ActionRows(l.msg, time.Local)
	colors := colorsFor(l.state.hc)
	width := l.rowSize.Width - l.mw.IntFrom96DPI(wrapSlack)
	for i, label := range l.rows {
		var row actionRow // the zero value: an unused row
		if i < len(rows) {
			row = rows[i]
		}
		h := labelInner(label)
		if slant := row.role == rowNote; slant != l.italic[i] {
			font := label.Font()
			if slant {
				if f, err := walk.NewFont(font.Family(), font.PointSize(), walk.FontItalic); err == nil {
					font = f
				}
			}
			walk.SetWindowFont(h, font)
			l.italic[i] = slant
		}
		var color walk.Color // 0: the system's window text
		if !colors.System {
			switch {
			case row.role == rowNote:
				color = toColor(actionNoteColor)
			case row.role == rowRunning, row.role == rowPast && i == 0:
				color = toColor(colors.IndicatorText)
			default:
				color = toColor(actionPastColor)
			}
		}
		if label.TextColor() != color {
			label.SetTextColor(color)
			win.InvalidateRect(h, nil, true) // walk invalidates only the window around the control
		}
		text := ""
		if i < len(rows) {
			measure, done := labelMeasurer(label)
			text = row.fit(width, measure)
			done()
		}
		if readText(h) != text {
			writeText(h, text)
		}
	}
}

// settleRows runs when the window of show() is complete: it draws what came meanwhile and sees to the rows' place.
func (l *indicatorLook) settleRows() {
	l.drawRows()
	l.placeRows()
}

// placeRows asks once more for the layout that sizes the rows when walk dropped it: the mandatory check does not look
// at them. Not for an update.
func (l *indicatorLook) placeRows() {
	if !l.reserved || l.dropped {
		return
	}
	for _, row := range l.rows {
		if row.BoundsPixels().Height < l.rowSize.Height {
			l.mw.RequestLayout()
			return
		}
	}
}

// parts are what the indicator must show: the operator lines and the Abort button.
func (l *indicatorLook) parts() []winPart {
	var ps []winPart
	for i := 0; i < len(l.lines) && i < len(l.labels); i++ {
		label := l.labels[i]
		ps = append(ps, winPart{part{name: fmt.Sprintf("operator %d", i+1), text: l.lines[i], pointSize: 8},
			func() win.HWND { return labelInner(label) }})
	}
	return append(ps, winPart{part{name: "Abort button", text: Current().IndicatorAbortBtn, pointSize: 8, button: true},
		func() win.HWND { return l.abort.Handle() }})
}

// check reports why the indicator is not completely shown; strict is standing.check's.
func (l *indicatorLook) check(strict bool) error {
	if err := readStanding(l.mw.Handle()).check(strict); err != nil {
		return err
	}
	return checkParts(l.mw, l.parts())
}

// put restores the window and places it.
func (l *indicatorLook) put() {
	raise(l.mw.Handle())
	helperWins.layout()
}

// write puts the whole content into the window, also what is gone from it.
func (l *indicatorLook) write() {
	for _, label := range l.labels {
		clearStale(label)
	}
	_ = l.abort.SetText(Current().IndicatorAbortBtn)
	l.abort.SetVisible(true)
	l.fit()
}

// repair writes the content again and asks for a new layout.
func (l *indicatorLook) repair() {
	l.write()
	l.mw.RequestLayout()
}

func newIndicatorWindow() *indicatorWindow {
	return &indicatorWindow{abortCh: make(chan struct{}, 1), lostCh: make(chan error, 1),
		actions: &latest[IndicatorActionsMsg]{
			every: actionRedrawEvery,
			now:   time.Now,
			after: func(d time.Duration, f func()) {
				time.AfterFunc(d, func() {
					if u, err := getUIThread(); err == nil {
						u.root.Synchronize(f)
					}
				})
			},
			run: func(msg IndicatorActionsMsg) { // on the UI thread: it must not take ind.mu (show() holds it)
				if look := helperWins.look; look != nil {
					look.setActions(msg)
				}
			},
		}}
}

// reserveActions says whether the next show() keeps the action rows.
func (ind *indicatorWindow) reserveActions(on bool) {
	ind.mu.Lock()
	defer ind.mu.Unlock()
	ind.reserve = on
}

// showActions draws msg in the rows at the pace of the window. It never waits.
func (ind *indicatorWindow) showActions(msg IndicatorActionsMsg) { ind.actions.put(msg) }

// offerLost hands err to whoever listens on ch, without ever blocking.
func offerLost(ch chan error, err error) {
	select {
	case ch <- fmt.Errorf("helper: indicator lost: %w", err):
	default:
	}
}

// dropLost takes back a report that nobody has read: it was about an indicator that is gone.
func dropLost(ch chan error) {
	select {
	case <-ch:
	default:
	}
}

// indicatorShowTimeout bounds how long show() waits for the window to be
// there and complete. A wedged message loop must not look like "shown".
// A window that the person holds (drag_windows.go) keeps the thread too:
// show() first waits for the hold to end (yieldHold, at most 3 s more).
const indicatorShowTimeout = 5 * time.Second

// show creates (or re-labels) the indicator and returns nil only when the
// window is on screen with every operator line and the Abort button. Any
// failure is returned, never swallowed: the runner then ends the session, so
// no stream or input ever runs without the indicator (fail closed).
func (ind *indicatorWindow) show(u *uiThread, operators []IndicatorOperator) error {
	ind.mu.Lock()
	defer ind.mu.Unlock()
	lines := ServiceIndicatorLines(operators)
	reserve := ind.reserve
	resume := yieldHold() // no new hold begins before show() returns
	defer resume()
	deadline := time.Now().Add(indicatorShowTimeout)
	if look := ind.look; look != nil {
		done := make(chan error, 1)
		look.mw.Synchronize(func() {
			if !retiredWindows.live(look.mw) {
				done <- fmt.Errorf("helper: indicator window is gone") // fail closed: nothing is shown
				return
			}
			h := look.mw.Handle()
			if win.IsIconic(h) || !win.IsWindowVisible(h) {
				win.ShowWindow(h, win.SW_SHOWNOACTIVATE) // a size set on a minimized window is lost
			}
			look.showing = true
			look.lines = lines
			look.setReserved(reserve)
			look.write()
			done <- nil
		})
		select {
		case err := <-done:
			if err != nil {
				return err
			}
		case <-time.After(time.Until(deadline)):
			return fmt.Errorf("helper: indicator update timed out")
		}
		// After a failure the guard stays off: the session ends and the window is closed.
		return awaitShown(look.mw, time.Until(deadline), func() error {
			err := look.check(false)
			if err == nil {
				look.showing = false
				look.settleRows()
			}
			return err
		}, look.put)
	}

	// Claimed once, by whoever is first: the closure to publish its window, or show() to give up. After show()
	// gave up, a closure creates nothing, or retires the window it was still making without showing it.
	var claimed atomic.Bool
	result := make(chan error, 1)
	u.root.Synchronize(func() {
		if claimed.Load() {
			return
		}
		if retiredWindows.full() {
			result <- fmt.Errorf("helper: indicator window: %w", errRetiredFull)
			return
		}
		var mw *walk.MainWindow
		var strip *walk.Composite
		var abort *walk.PushButton
		look := &indicatorLook{lines: lines, reserved: reserve}
		stop := make(chan struct{}) // closed by hide(): the window is done
		texts := make([]Widget, len(look.labels))
		for i := range texts {
			texts[i] = Label{AssignTo: &look.labels[i], NoPrefix: true, Visible: i < len(lines), Alignment: AlignHNearVNear,
				Font: Font{Family: "MS Shell Dlg 2", PointSize: 8, Bold: true}}
		}
		actionRows := make([]Widget, len(look.rows))
		for i := range actionRows {
			actionRows[i] = Label{AssignTo: &look.rows[i], Text: " ", NoPrefix: true, EllipsisMode: EllipsisEnd,
				Alignment: AlignHNearVNear, Font: Font{Family: "MS Shell Dlg 2", PointSize: 8},
				OnSizeChanged: func() { fillRow(look.rows[i]) }}
		}
		row := []Widget{
			Composite{Layout: VBox{MarginsZero: true, Spacing: indicatorOperatorGap}, Children: texts},
			HSpacer{},
		}
		// Without a system menu Windows draws no title bar icon, so the badge is inside the window. A picture
		// that cannot be made never keeps the indicator from showing.
		if badge, err := badgeInWindow(96); err == nil {
			row = append([]Widget{ImageView{
				AssignTo:  &look.badge,
				Image:     badge,
				Mode:      ImageViewModeIdeal,
				MinSize:   Size{Width: indicatorIconSize, Height: indicatorTextMin},
				Alignment: AlignHNearVNear, // beside the first operator
			}}, row...)
		}
		err := MainWindow{
			AssignTo: &mw,
			Title:    Current().IndicatorWindowTitle(),
			Visible:  false, // until it has its colour, place and size
			Size:     Size{Width: IndicatorWidth, Height: 1},
			Layout: VBox{
				Margins: Margins{Left: indicatorMarginH, Top: indicatorMarginV, Right: indicatorMarginH, Bottom: indicatorMarginV},
				Spacing: indicatorSpacing,
			},
			Children: []Widget{
				Composite{Layout: HBox{MarginsZero: true, Spacing: indicatorRowGap}, Children: row},
				Composite{AssignTo: &look.area, Visible: false, Layout: VBox{MarginsZero: true, Spacing: actionRowGap},
					Children: actionRows},
				Composite{AssignTo: &strip, Layout: HBox{MarginsZero: true}, Children: []Widget{
					PushButton{AssignTo: &abort, Text: Current().IndicatorAbortBtn, OnClicked: func() {
						if !retiredWindows.counts(mw, stop) {
							return // abortCh serves the next indicator too
						}
						select {
						case ind.abortCh <- struct{}{}:
						default:
						}
					}},
				}},
			},
		}.Create()
		if err != nil {
			result <- fmt.Errorf("helper: indicator window: %w", err)
			return
		}
		notByItself(mw.Handle())
		look.abort = abort
		noFocusOnShow(mw, abort)
		_ = walk.InitWrapperWindow(buttonStrip{strip})
		abort.SetBackground(walk.NullBrush()) // a button has no background of its own: walk then takes the window's
		mw.Closing().Attach(func(canceled *bool, reason walk.CloseReason) {
			*canceled = true // only Abort ends the session; the window itself cannot be closed
		})
		// No minimize, maximize or [X]: nothing in the window offers to hide or close it (the watchdog below
		// covers the rest).
		dropFrameButtons(mw.Handle(), win.WS_MINIMIZEBOX|win.WS_MAXIMIZEBOX|win.WS_SYSMENU)
		// The person can drag the window, inside the work area. Where it is dropped is its place from then on; the
		// fit also undoes a resize by the frame.
		watchHold(mw, &watchedWindow{clamp: true, viewerDrag: true, dropped: func(at pxRect, moved bool) {
			if moved && helperWins.ind == mw {
				helperWins.place = personPlacement(workAreaNear(at), at)
			}
			mw.Synchronize(func() {
				if retiredWindows.live(mw) {
					look.fit()
				}
			})
		}})
		if icon, err := badgeIcon(); err == nil {
			_ = mw.SetIcon(icon)
		}
		look.mw = mw
		sizeAsShown(mw)
		look.fit()
		helperWins.ind, helperWins.look = mw, look
		helperWins.place = placement{}
		helperWins.layout() // bottom-right of the work area of the tray's monitor
		fail := func(msg string) {
			helperWins.ind, helperWins.look = nil, nil
			retire(mw)
			helperWins.layout()
			result <- fmt.Errorf("helper: indicator %s", msg)
		}
		if !win.SetWindowPos(mw.Handle(), win.HWND_TOPMOST, 0, 0, 0, 0,
			win.SWP_NOMOVE|win.SWP_NOSIZE|win.SWP_NOACTIVATE) {
			fail("topmost failed")
			return
		}
		if claimed.Load() { // show() gave up while the window was made: it is never shown
			fail("creation timed out")
			return
		}
		mw.SetVisible(true)
		// walk may resize on the first show and the DPI may differ from the creation-time layout: fit and place
		// again now that the window is shown. show() then checks what is on screen.
		look.fit()
		inLayout := false // a DPI change resizes the window (WM_SIZE): re-anchor it, without recursing
		mw.SizeChanged().Attach(func() {
			if inLayout {
				return
			}
			inLayout = true
			helperWins.layout()
			inLayout = false
		})
		if !claimed.CompareAndSwap(false, true) {
			fail("creation timed out")
			return
		}
		ind.look = look // show() holds ind.mu and waits for result
		ind.guard = stop
		result <- nil
	})
	var err error
	select {
	case err = <-result:
	case <-time.After(time.Until(deadline)):
		if claimed.CompareAndSwap(false, true) {
			return fmt.Errorf("helper: indicator creation timed out")
		}
		err = <-result // published just now: the closure sends at once
	}
	if err != nil {
		return err
	}
	look, stop := ind.look, ind.guard
	if err := awaitShown(look.mw, time.Until(deadline), func() error {
		err := look.check(true)
		if err == nil {
			look.settleRows()
		}
		return err
	}, look.put); err != nil {
		ind.hideLocked(u)
		return err
	}
	// Only an indicator that was found complete is guarded and can be reported as lost.
	go keepVisible(look.mw, stop, guard{
		active: func() bool { return !look.showing },
		check:  func() error { return look.check(false) },
		place:  helperWins.layout,
		after: func(restored, incomplete bool) {
			// Moved by something else (Win+Shift+arrow, another program), a monitor gone, a new work area.
			if helperWins.astray() {
				helperWins.layout()
			}
			refit := restored || viewStateOf(look.mw) != look.state
			if refit {
				look.fit()
			}
			// A resolution or taskbar change at the same DPI changes none of the above, and the rows may no longer
			// fit, or fit again.
			if work := helperWins.place.area(helperWins.screen()); work != look.work {
				refit = true
				helperWins.fitRows()
			}
			if incomplete {
				look.repair()
			} else if !refit { // the layout of a fit is applied later: the next tick looks
				look.placeRows()
			}
		},
		lost: func(err error) { offerLost(ind.lostCh, err) },
	})
	return nil
}

func (ind *indicatorWindow) hide(u *uiThread) {
	ind.mu.Lock()
	defer ind.mu.Unlock()
	ind.hideLocked(u)
}

// hideLocked is hide with ind.mu held.
func (ind *indicatorWindow) hideLocked(u *uiThread) {
	look := ind.look
	ind.look = nil
	if ind.guard != nil {
		close(ind.guard)
		ind.guard = nil
	}
	if look == nil {
		return
	}
	u.root.Synchronize(func() {
		helperWins.ind, helperWins.look = nil, nil
		helperWins.place = placement{}
		retire(look.mw)
		helperWins.layout()
		dropLost(ind.lostCh) // a tick that ran while the guard was being stopped
	})
}

// window is the handle of the indicator window, 0 without one. It waits for a show that is under way.
func (ind *indicatorWindow) window() uint32 {
	ind.mu.Lock()
	defer ind.mu.Unlock()
	if ind.look == nil {
		return 0
	}
	return uint32(ind.look.mw.Handle())
}

// place asks for the indicator in another corner. It answers by until at the latest and moves nothing after it. It
// does not take ind.mu, which show() holds.
func (ind *indicatorWindow) place(corner string, waitS int, until time.Time) (result, reason string) {
	// Off the UI thread, at once: a held window keeps that thread from answering.
	if currentDesktopName() != "default" {
		return "refused", "screen_locked"
	}
	if drag.held.Load() != 0 {
		return "refused", "being_dragged"
	}
	u, err := getUIThread()
	if err != nil {
		return "busy", ""
	}
	// Claimed once, by whoever is first: the closure to judge the request, or the caller to give up.
	var claimed atomic.Bool
	answer := make(chan [2]string, 1)
	u.root.Synchronize(func() {
		if !claimed.CompareAndSwap(false, true) {
			return
		}
		result, reason := "busy", ""
		if !time.Now().After(until) {
			result, reason = helperWins.move(corner, waitS)
		}
		answer <- [2]string{result, reason}
	})
	select {
	case a := <-answer:
		return a[0], a[1]
	case <-time.After(time.Until(until)):
		if claimed.CompareAndSwap(false, true) {
			return "busy", ""
		}
		a := <-answer // claimed just now: the closure sends at once
		return a[0], a[1]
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
	stop    chan struct{} // non-nil from show() to close(), closed by close()
	gone    chan struct{} // of the latest close() that had a window: closed once that is off the screen
	// onShown is called on the UI thread once the prompt of the next show() is on the screen, with its handle. It must
	// not wait. nil: nobody asks.
	onShown func(window uint32)
}

func newConsentDialog() *consentDialog { return &consentDialog{compact: true, gone: noPrompt} }

// newQuickConsentDialog is the quick exe's in-process helper prompt: the original size and placement.
func newQuickConsentDialog() *consentDialog { return &consentDialog{gone: noPrompt} }

func (cd *consentDialog) show(u *uiThread, req ConsentRequestMsg, countdown *ConsentCountdown) {
	cd.mu.Lock()
	defer cd.mu.Unlock()
	if cd.stop != nil {
		return // already showing one; §C scope choice is one session per PC, so this should not happen
	}
	stop := make(chan struct{})
	cd.stop = stop
	shown := cd.onShown
	// Same effective timeout runner.go waits for, so the label and the
	// real deadline agree (timeout_s<=0 means the 60 s default).
	deadline := time.Now().Add(ConsentWait(req.TimeoutS))

	// A held window keeps the thread that makes the prompt: the hold gets a short time and is then ended.
	go func() { yieldHold()() }()
	u.root.Synchronize(func() {
		select {
		case <-stop:
			return // closed before the window was made
		default:
		}
		if retiredWindows.full() {
			countdown.Deny() // no window is made: fail closed
			return
		}
		var mw *walk.MainWindow
		var setCountdown func(string)
		var look *consentLook
		var parts []winPart // what the prompt must show
		var err error
		// A button, [X], Alt+F4 or Esc answers only while the window is in use: see retiredSet.counts.
		// Allow counts only for a prompt that shows all its parts at that moment.
		grant := func() {
			if !retiredWindows.counts(mw, stop) {
				return
			}
			if len(parts) == 0 || checkParts(mw, parts) != nil {
				countdown.Deny()
				return
			}
			countdown.Grant()
		}
		deny := func() {
			if retiredWindows.counts(mw, stop) {
				countdown.Deny()
			}
		}
		if cd.compact {
			if look, err = createCompactConsent(req, deadline); err == nil {
				mw, setCountdown, parts = look.mw, look.setCountdown, look.parts()
			}
		} else {
			mw, setCountdown, parts, err = createQuickConsent(req, deadline, grant, deny)
		}
		if err != nil {
			countdown.Deny() // can't show the dialog: fail closed, not open
			return
		}
		if look != nil {
			look.allow.Clicked().Attach(grant)
			look.deny.Clicked().Attach(deny)
		}
		// [X], Alt+F4 and Esc count as Deny (fail closed; README "What the PC user can rely on"). The close
		// itself is always cancelled: close(), which the runner calls once the answer is in, hides the window.
		mw.Closing().Attach(func(canceled *bool, reason walk.CloseReason) {
			*canceled = true
			deny()
		})
		if esc := walk.NewAction(); esc.SetShortcut(walk.Shortcut{Key: walk.KeyEscape}) == nil {
			esc.Triggered().Attach(deny)
			_ = mw.ShortcutActions().Add(esc)
		}
		cd.mu.Lock()
		defer cd.mu.Unlock()
		select {
		case <-stop:
			retire(mw) // closed while it was being made
			return
		default:
		}
		if look != nil {
			noFocusOnShow(mw, look.allow, look.deny)
			describeButton(mw, look.allow, look.texts[0]) // who asks, for a screen reader
			dropFrameButtons(mw.Handle(), win.WS_MINIMIZEBOX|win.WS_MAXIMIZEBOX)
			// A held prompt keeps the thread as a held indicator does. Its place is neither clamped nor kept.
			// Unlike the indicator it is activated by a press on it.
			watchHold(mw, &watchedWindow{pressActivates: true, dropped: func(pxRect, bool) {}})
			if icon, err := badgeIcon(); err == nil {
				_ = mw.SetIcon(icon)
			}
			helperWins.consent = mw
			look.fit() // bottom-right, next to the indicator when that stands there
		} else {
			watchQuick(mw, false) // before the first show: the window has its styles there
		}
		win.SetWindowPos(mw.Handle(), win.HWND_TOPMOST, 0, 0, 0, 0,
			win.SWP_NOMOVE|win.SWP_NOSIZE|win.SWP_NOACTIVATE)
		own.prompt = true // before it is on the screen: from here on the hooks take no remote input
		mw.SetVisible(true)
		if shown != nil {
			shown(uint32(mw.Handle()))
		}
		cd.mw = mw
		if look != nil {
			look.fit() // the DPI may differ from the creation-time layout
			go keepVisible(mw, stop, guard{after: func(restored, _ bool) {
				if restored || viewStateOf(mw) != look.state {
					look.fit()
				}
			}})
		}

		// A prompt that does not show all its parts within promptCheckWait is refused. Runs are counted, not
		// time: none happens while the user drags the window.
		runs := 0
		go everyUI(mw, stop, checkEvery, func() bool {
			if checkParts(mw, parts) == nil {
				return false
			}
			if runs++; runs < int(promptCheckWait/checkEvery) {
				if layoutDue(runs) {
					mw.RequestLayout()
				}
				return true
			}
			countdown.Deny()
			return false
		})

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
						select {
						case <-stop:
							return // the window is being retired
						default:
						}
						if retiredWindows.live(mw) {
							setCountdown(text)
						}
					})
				}
			}
		}()
	})
}

// setOnShown sets onShown for the next show().
func (cd *consentDialog) setOnShown(f func(window uint32)) {
	cd.mu.Lock()
	defer cd.mu.Unlock()
	cd.onShown = f
}

// promptParts are the texts a prompt must show: who asks, who is connected already (a join) and why. The
// countdown is not one of them.
func promptParts(labels [3]*walk.Label, texts [3]string, pointSizes [3]int) []winPart {
	names := [3]string{"headline", "connected line", "purpose"}
	ps := make([]winPart, len(labels))
	for i := range ps {
		label := labels[i]
		ps[i] = winPart{part{name: names[i], text: texts[i], pointSize: pointSizes[i]},
			func() win.HWND { return labelInner(label) }}
	}
	return ps
}

// createQuickConsent builds the quick exe's prompt in its original look.
func createQuickConsent(req ConsentRequestMsg, deadline time.Time, grant, deny func()) (*walk.MainWindow, func(string), []winPart, error) {
	var mw *walk.MainWindow
	var label *walk.Label
	var shown [3]*walk.Label
	texts := [3]string{consentHeadline(req), consentConnectedText(req), ConsentPurposeLine(req.Purpose)}
	var allowBtn, denyBtn *walk.PushButton
	err := MainWindow{
		AssignTo: &mw,
		Title:    Current().ConsentWindowTitle(),
		Visible:  false, // show() shows it
		Size:     Size{Width: 420, Height: consentHeightQuick(req)},
		Layout:   VBox{},
		Children: []Widget{
			Label{AssignTo: &shown[0], Text: texts[0]},
			Label{AssignTo: &shown[1], Text: texts[1], Visible: req.Join && len(req.Connected) > 0},
			Label{AssignTo: &shown[2], Text: texts[2]},
			Label{AssignTo: &label, Text: ConsentCountdownText(time.Until(deadline))},
			Composite{
				Layout: HBox{},
				Children: []Widget{
					PushButton{AssignTo: &allowBtn, Text: Current().ConsentAllowLabel, OnClicked: grant},
					PushButton{AssignTo: &denyBtn, Text: Current().ConsentDenyLabel, OnClicked: deny},
				},
			},
		},
	}.Create()
	if err != nil {
		return nil, nil, nil, err
	}
	sizeAsShown(mw)
	noFocusOnShow(mw, allowBtn, denyBtn)
	describeButton(mw, allowBtn, texts[0]) // who asks, for a screen reader
	// 8 pt: walk's default font
	return mw, func(text string) { _ = label.SetText(text) }, promptParts(shown, texts, [3]int{8, 8, 8}), nil
}

// consentLook is the service's prompt. UI thread only.
type consentLook struct {
	mw          *walk.MainWindow
	labels      [4]*walk.Label // headline, already connected, purpose, countdown
	texts       [4]string      // the labels' texts before wrapping
	allow, deny *walk.PushButton
	width       int // logical outer width
	state       viewState
	styled      bool
}

// parts are the texts the service's prompt must show.
func (l *consentLook) parts() []winPart {
	return promptParts([3]*walk.Label(l.labels[:3]), [3]string(l.texts[:3]), [3]int{12, 10, 10})
}

// createCompactConsent builds the prompt of the installed service; fit() fills and sizes it. Allow and Deny are
// equal: same size, a mark each, neither is the default.
func createCompactConsent(req ConsentRequestMsg, deadline time.Time) (*consentLook, error) {
	l := &consentLook{
		width: consentWidth,
		texts: [4]string{consentHeadline(req), consentConnectedText(req), ConsentPurposeLine(req.Purpose), ConsentCountdownText(time.Until(deadline))},
	}
	text := Font{Family: "Segoe UI", PointSize: 10}
	button := Size{Width: consentButtonW}
	err := MainWindow{
		AssignTo: &l.mw,
		Title:    Current().ConsentWindowTitle(),
		Visible:  false, // show() shows it once fit() has run
		Size:     Size{Width: consentWidth, Height: 1},
		Layout: VBox{
			Margins: Margins{Left: consentMargin, Top: consentMargin, Right: consentMargin, Bottom: consentMargin},
			Spacing: consentSpacing,
		},
		Children: []Widget{
			Label{AssignTo: &l.labels[0], NoPrefix: true, Font: Font{Family: "Segoe UI", PointSize: 12, Bold: true}},
			Label{AssignTo: &l.labels[1], NoPrefix: true, Font: text, Visible: req.Join && len(req.Connected) > 0},
			Label{AssignTo: &l.labels[2], NoPrefix: true, Font: text},
			Label{AssignTo: &l.labels[3], NoPrefix: true, Font: Font{Family: "Segoe UI", PointSize: 8}},
			Composite{
				Layout: HBox{MarginsZero: true},
				Children: []Widget{
					PushButton{AssignTo: &l.allow, Text: Current().ConsentAllowLabel, MinSize: button},
					PushButton{AssignTo: &l.deny, Text: Current().ConsentDenyLabel, MinSize: button},
				},
			},
		},
	}.Create()
	if err != nil {
		return nil, err
	}
	notByItself(l.mw.Handle()) // a press by the person still activates it: show() sets pressActivates
	sizeAsShown(l.mw)
	return l, nil
}

// fit colours the prompt, wraps its texts and makes it as high as its content. It is wider than usual only when
// the text would not fit on the screen otherwise, so the buttons are never pushed off it.
func (l *consentLook) fit() {
	state := viewStateOf(l.mw)
	if !l.styled || state.hc != l.state.hc {
		l.styled = true
		colors := colorsFor(state.hc)
		background := walk.SysColorBtnFace
		var countdown walk.Color // 0: the system's window text
		if colors.System {
			background = walk.SysColorWindow
		} else {
			countdown = toColor(colors.Countdown)
		}
		// walk applies a text colour only over an explicit background.
		if brush, err := walk.NewSystemColorBrush(background); err == nil {
			l.mw.SetBackground(brush)
			l.labels[3].SetTextColor(countdown)
		}
	}
	l.state = state
	for _, b := range []struct {
		btn   *walk.PushButton
		check bool
	}{{l.allow, true}, {l.deny, false}} {
		if icon, err := markIcon(b.check, b.btn.DPI(), state.hc); err == nil {
			_ = b.btn.SetImage(icon)
		}
	}
	sc := helperWins.screen()
	work := sc.work
	logical := func(px int) int { return px * 96 / state.dpi }
	workW, workH := logical(work.R-work.L), logical(work.B-work.T)-2*windowGap
	if look := helperWins.look; look != nil && retiredWindows.live(look.mw) {
		// An indicator in the prompt's column takes its height: the prompt is stacked on it. Its action rows give way
		// (rowsFit), so they never widen the prompt.
		if ind, _ := helperWins.want(); ind.overlaps(promptColumn(sc, 2*consentWidth*state.dpi/96, state.dpi)) {
			workH -= logical(look.baseHeight()) + windowGap
		}
	}
	width := fitWidth([]int{consentWidth, consentWidth * 3 / 2, consentWidth * 2}, workW, workH,
		func(w int) int { return logical(l.sizeTo(w)) })
	l.sizeTo(width)
	helperWins.layout()
	helperWins.fitRows()
}

// sizeTo lays the prompt out at a logical width and returns its height in pixels.
func (l *consentLook) sizeTo(width int) int {
	l.width = width
	size := walk.Size{Width: width, Height: 1} // walk never makes a window smaller than its content
	_ = l.mw.SetSize(size)
	for i := range l.labels {
		l.wrap(i)
	}
	_ = l.mw.SetSize(size)
	return l.mw.BoundsPixels().Height
}

// wrap writes text i into its label, broken to the window's width.
func (l *consentLook) wrap(i int) {
	width := consentTextWidth(l.mw.ClientBoundsPixels().Width, l.width, l.mw.IntFrom96DPI)
	measure, done := labelMeasurer(l.labels[i])
	_ = l.labels[i].SetText(strings.Join(wrapText(l.texts[i], width, measure), "\n"))
	done()
}

func (l *consentLook) setCountdown(text string) {
	l.texts[3] = text
	l.wrap(3)
}

// close takes the prompt away. The channel is closed once it is off the screen; while the window thread hangs it is
// not.
func (cd *consentDialog) close(u *uiThread) <-chan struct{} {
	cd.mu.Lock()
	mw, stop := cd.mw, cd.stop
	cd.mw, cd.stop = nil, nil
	// Closed under the lock: show()'s closure either has published mw, which was read above, or sees stop closed.
	if stop != nil {
		close(stop)
	}
	if mw != nil {
		cd.gone = make(chan struct{})
	}
	gone := cd.gone
	cd.mu.Unlock()
	if mw == nil {
		return gone // no prompt, or one that an earlier close() is still taking away
	}
	compact := cd.compact
	u.root.Synchronize(func() {
		if compact {
			helperWins.consent = nil
		}
		retire(mw)
		own.prompt = false
		close(gone)
		if compact {
			helperWins.layout()
			helperWins.fitRows() // the action rows that made way for the prompt come back
		}
	})
	return gone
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

// consentHeightQuick is the original height of the quick exe's prompt.
func consentHeightQuick(req ConsentRequestMsg) int {
	if req.Join && len(req.Connected) > 0 {
		return 185
	}
	return 160
}
