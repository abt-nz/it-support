// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"errors"
	"fmt"
	"strings"
	"sync/atomic"
	"time"

	"github.com/lxn/walk"
	. "github.com/lxn/walk/declarative"
	"github.com/lxn/win"

	"github.com/abt-nz/it-support/daemon/brand"
)

// winSupport is the tray host's chat window plus its notification-area icon (PROTOCOL.md "The tray host
// window (chat only)"). It runs under the logged-on user's token on the shared UI thread (getUIThread).
//
// It has NO consent and NO indicator section and is NOT topmost: the SYSTEM helper's consent prompt and
// indicator are separate topmost windows in the same corner, always above this one. [X] and Esc only hide the
// window (the tray host has no exit and no role in a support session; its access notifications only inform).
type winSupport struct {
	u *uiThread

	// widgets and state: UI thread only, except where noted
	mw          *walk.MainWindow
	nameForm    *walk.Composite
	nameEdit    *walk.LineEdit
	companyEdit *walk.LineEdit
	nameErr     *walk.Label
	nameBar     *walk.Composite
	youLabel    *walk.Label
	history     *walk.TextEdit
	notice      *walk.Label
	inputRow    *walk.Composite
	input       *walk.LineEdit
	sendBtn     *walk.PushButton
	resendBtn   *walk.PushButton
	icon        *trayIcon

	shown       bool // the user opened the window
	editName    bool
	view        ChatView
	lastName    string
	lastCompany string
	lastResend  string

	events chan WinEvent
	closed atomic.Bool
}

// Window geometry in logical (96 dpi) pixels.
const (
	swWidth       = 360
	swMargin      = 8
	swChatBodyH   = 264
	swNameBodyH   = 250
	swShowTimeout = 5 * time.Second
)

func newSupportSurface() (SupportSurface, error) {
	u, err := getUIThread()
	if err != nil {
		return nil, err
	}
	w := &winSupport{u: u, events: make(chan WinEvent, 32)}
	result := make(chan error, 1)
	var abandoned atomic.Bool
	u.root.Synchronize(func() {
		if abandoned.Load() {
			return
		}
		result <- w.create()
	})
	select {
	case err := <-result:
		if err != nil {
			return nil, err
		}
	case <-time.After(swShowTimeout):
		abandoned.Store(true)
		return nil, fmt.Errorf("helper: tray window creation timed out")
	}
	return w, nil
}

// create builds the window (hidden) and the tray icon. UI thread.
func (w *winSupport) create() error {
	t := Current()
	c := t.Chat
	const lw = swWidth - 2*swMargin - 6
	err := MainWindow{
		AssignTo: &w.mw,
		Title:    brand.DisplayName + ": " + c.ChatHeader,
		Visible:  false,
		Size:     Size{Width: swWidth, Height: 120},
		Layout:   VBox{Margins: Margins{Left: swMargin, Top: swMargin, Right: swMargin, Bottom: swMargin}, Spacing: 4},
		Children: []Widget{
			Composite{AssignTo: &w.nameForm, Visible: false, Layout: VBox{MarginsZero: true, Spacing: 3}, Children: []Widget{
				Label{Text: c.NamePrompt, MinSize: Size{Width: lw, Height: 34}, MaxSize: Size{Width: lw, Height: 34}},
				Label{Text: c.NameLabel},
				LineEdit{AssignTo: &w.nameEdit, MaxLength: MaxNameLen},
				Label{Text: c.CompanyLabel},
				LineEdit{AssignTo: &w.companyEdit, MaxLength: MaxCompanyLen},
				Label{AssignTo: &w.nameErr, MinSize: Size{Width: lw, Height: 18}, TextColor: walk.RGB(0xb0, 0x20, 0x20)},
				Composite{Layout: HBox{MarginsZero: true}, Children: []Widget{
					PushButton{Text: c.NameSave, OnClicked: w.saveName},
					PushButton{Text: c.NameCancel, OnClicked: w.cancelName},
				}},
			}},
			Composite{AssignTo: &w.nameBar, Visible: false, Layout: HBox{MarginsZero: true}, Children: []Widget{
				Label{AssignTo: &w.youLabel, MinSize: Size{Width: 230, Height: 22}},
				PushButton{Text: c.Change, OnClicked: func() {
					w.editName = true
					_ = w.nameEdit.SetText(w.lastName)
					_ = w.companyEdit.SetText(w.lastCompany)
					w.relayout()
				}},
			}},
			TextEdit{AssignTo: &w.history, ReadOnly: true, VScroll: true, MinSize: Size{Width: lw, Height: 150}},
			Label{AssignTo: &w.notice, MinSize: Size{Width: lw, Height: 18}},
			PushButton{AssignTo: &w.resendBtn, Text: c.Resend, Visible: false, OnClicked: func() { w.emit(WinEvent{Kind: "resend", Text: w.lastResend}) }},
			Composite{AssignTo: &w.inputRow, Layout: HBox{MarginsZero: true}, Children: []Widget{
				LineEdit{AssignTo: &w.input, MaxLength: MaxChatLen, CueBanner: c.InputHint},
				PushButton{AssignTo: &w.sendBtn, Text: c.Send, MaxSize: Size{Width: 80}, OnClicked: w.send},
			}},
		},
	}.Create()
	if err != nil {
		return fmt.Errorf("helper: tray window: %w", err)
	}
	h := w.mw.Handle()
	// Not minimizable, not maximizable, not resizable, no taskbar button.
	style := win.GetWindowLong(h, win.GWL_STYLE)
	style &^= win.WS_MINIMIZEBOX | win.WS_MAXIMIZEBOX | win.WS_THICKFRAME
	win.SetWindowLong(h, win.GWL_STYLE, style)
	ex := win.GetWindowLong(h, win.GWL_EXSTYLE)
	win.SetWindowLong(h, win.GWL_EXSTYLE, (ex|win.WS_EX_TOOLWINDOW)&^win.WS_EX_TOPMOST)
	win.SetWindowPos(h, 0, 0, 0, 0, 0, win.SWP_NOMOVE|win.SWP_NOSIZE|win.SWP_NOZORDER|win.SWP_NOACTIVATE|win.SWP_FRAMECHANGED)

	w.mw.Closing().Attach(func(canceled *bool, reason walk.CloseReason) {
		*canceled = true // the window is never disposed (see retire); [X] hides it
		w.userClose()
	})
	w.input.KeyDown().Attach(func(key walk.Key) {
		if key == walk.KeyReturn {
			w.send()
		}
	})
	for _, e := range []*walk.LineEdit{w.nameEdit, w.companyEdit} {
		e.KeyDown().Attach(func(key walk.Key) {
			if key == walk.KeyReturn {
				w.saveName()
			}
		})
	}
	esc := walk.NewAction()
	if err := esc.SetShortcut(walk.Shortcut{Key: walk.KeyEscape}); err == nil {
		esc.Triggered().Attach(w.userClose) // Esc is the same as [X]: hide
		w.mw.ShortcutActions().Add(esc)
	}

	// walk re-adds the icon by itself when Explorer restarts: the UI thread's root window gets the
	// broadcast TaskbarCreated (a same-integrity process receives it normally) and walk's form window
	// procedure calls readdToTaskbar for every NotifyIcon (icon, visibility and tooltip restored).
	// At logon the service may start the tray host before the taskbar exists: Shell_NotifyIcon then fails
	// and walk has no icon to re-add on TaskbarCreated, so the icon is retried until it is there.
	if err := w.addIcon(); err != nil {
		w.emit(WinEvent{Kind: "icon", OK: false, Text: err.Error()})
		go w.retryIcon()
	}
	w.applyView(ChatView{Available: false})
	w.relayout()
	return nil
}

// iconRetryEvery and iconRetries: how often and how long (10 min) a failed icon is tried again.
const (
	iconRetryEvery = 2 * time.Second
	iconRetries    = 300
)

// addIcon creates the notification-area icon and brings it up to the current state. UI thread.
func (w *winSupport) addIcon() error {
	ic, err := newTrayIcon(w.u.root, w.toggleFromIcon, w.openChat, func() { w.emit(WinEvent{Kind: "exit"}) }, Current())
	if err != nil {
		return err
	}
	w.icon = ic
	w.icon.setTooltip(Current().TrayTooltip())
	w.icon.setUnread(w.view.Unread)
	w.emit(WinEvent{Kind: "icon", OK: true})
	return nil
}

// retryIcon tries the icon again every iconRetryEvery until it is added or the window is closed.
func (w *winSupport) retryIcon() {
	for i := 0; i < iconRetries && !w.closed.Load(); i++ {
		time.Sleep(iconRetryEvery)
		done := make(chan bool, 1)
		w.ui(func() { done <- w.icon != nil || w.addIcon() == nil })
		select {
		case ok := <-done:
			if ok {
				return
			}
		case <-time.After(swShowTimeout): // the window is gone or the UI thread is busy: try again
		}
	}
}

// MaxNameLen, MaxCompanyLen and MaxChatLen bound the edit controls (the service validates again).
const (
	MaxNameLen    = 100
	MaxCompanyLen = 100
	MaxChatLen    = 4000
)

func (w *winSupport) emit(e WinEvent) {
	select {
	case w.events <- e:
	default: // the tray runner is not reading: drop (UI events are re-creatable by the user)
	}
}

func (w *winSupport) Events() <-chan WinEvent { return w.events }

// ui runs f on the UI thread unless the window is gone.
func (w *winSupport) ui(f func()) {
	if w.closed.Load() {
		return
	}
	w.u.root.Synchronize(func() {
		if w.closed.Load() || w.mw == nil {
			return
		}
		f()
	})
}

// ---- user actions (UI thread) ----

// userClose is [X] and Esc: hide the window.
func (w *winSupport) userClose() {
	w.shown, w.editName = false, false
	w.relayout()
}

// open shows the window and tells the model the user is reading.
func (w *winSupport) open() {
	w.shown = true
	w.icon.setUnread(false)
	w.emit(WinEvent{Kind: "open"})
}

// toggleFromIcon is the left click on the tray icon: show or hide the window.
func (w *winSupport) toggleFromIcon() {
	if w.closed.Load() {
		return
	}
	w.u.root.Synchronize(func() {
		if w.closed.Load() {
			return
		}
		if w.shown {
			w.userClose()
			return
		}
		w.open()
		w.relayout()
		w.foreground()
	})
}

// openChat is the menu's "Chat with support".
func (w *winSupport) openChat() {
	if w.closed.Load() {
		return
	}
	w.u.root.Synchronize(func() {
		if w.closed.Load() {
			return
		}
		if !w.shown {
			w.open()
		}
		w.relayout()
		w.foreground()
	})
}

// cancelName is the form's Cancel: back to the chat, or, while no name or company is stored yet (the chat
// cannot be used without them), hide the window like [X].
func (w *winSupport) cancelName() {
	_ = w.nameErr.SetText("")
	if w.view.NeedName {
		w.userClose()
		return
	}
	w.editName = false
	w.relayout()
}

func (w *winSupport) saveName() {
	name, ok := validChatName(w.nameEdit.Text())
	if !ok {
		_ = w.nameErr.SetText(Current().Chat.NameInvalid)
		return
	}
	company, ok := validChatName(w.companyEdit.Text())
	if !ok {
		_ = w.nameErr.SetText(Current().Chat.CompanyInvalid)
		return
	}
	_ = w.nameErr.SetText("")
	w.emit(WinEvent{Kind: "name", Text: name, Company: company})
}

func (w *winSupport) send() {
	text := strings.TrimSpace(w.input.Text())
	if text == "" || !w.view.Available || w.view.NeedName {
		return
	}
	_ = w.input.SetText("")
	w.emit(WinEvent{Kind: "send", Text: text})
}

// validChatName mirrors the service's rule for the full name and the company (1..100 characters, no control
// characters) so the form answers at once.
func validChatName(s string) (string, bool) {
	s = strings.TrimSpace(s)
	n := 0
	for _, r := range s {
		n++
		if r < 0x20 || r == 0x7f || (r >= 0x80 && r < 0xa0) {
			return "", false
		}
	}
	return s, n >= 1 && n <= MaxNameLen
}

// ---- layout (UI thread) ----

// relayout applies the state to the widgets, sizes the window to what is visible and places it at the corner of
// the work area next to the notification area. The window is never topmost.
func (w *winSupport) relayout() {
	if !w.shown || w.closed.Load() {
		w.mw.SetVisible(false)
		return
	}
	needName := w.view.NeedName || w.editName
	w.nameForm.SetVisible(needName)
	w.nameBar.SetVisible(!needName)
	w.history.SetVisible(!needName)
	w.notice.SetVisible(!needName)
	w.inputRow.SetVisible(!needName)
	w.resendBtn.SetVisible(!needName && w.view.CanResend)
	h := 2 * swMargin
	if needName {
		h += swNameBodyH
	} else {
		h += swChatBodyH
	}
	w.place(h)
	win.SetWindowPos(w.mw.Handle(), win.HWND_NOTOPMOST, 0, 0, 0, 0, win.SWP_NOMOVE|win.SWP_NOSIZE|win.SWP_NOACTIVATE)
	if !w.mw.Visible() {
		w.mw.SetVisible(true)
	}
	if win.IsIconic(w.mw.Handle()) {
		win.ShowWindow(w.mw.Handle(), win.SW_RESTORE)
	}
	w.mw.RequestLayout()
}

// place sizes the client area to clientH logical pixels and anchors the window to the corner of the work
// area next to the taskbar (the notification area), fully on screen.
func (w *winSupport) place(clientH int) {
	_ = w.mw.SetClientSize(walk.Size{Width: swWidth, Height: clientH})
	b := w.mw.BoundsPixels()
	wa, mon := trayWorkArea()
	x, y := anchorPoint(wa, mon, int(b.Width), int(b.Height), w.mw.DPI())
	placeAt(w.mw, x, y, int(b.Width), int(b.Height))
}

// foreground brings the window to the front (a user's own open).
func (w *winSupport) foreground() {
	h := w.mw.Handle()
	if win.IsIconic(h) {
		win.ShowWindow(h, win.SW_RESTORE)
	}
	win.SetForegroundWindow(h)
}

// ---- chat view ----

func (w *winSupport) SetView(v ChatView) {
	w.ui(func() {
		w.applyView(v)
		w.relayout()
	})
}

func (w *winSupport) applyView(v ChatView) {
	prevName, prevCompany := w.lastName, w.lastCompany
	readNow := w.shown && v.Unread // the window is open: the reply is being read
	if readNow {
		v.Unread = false
	}
	w.view = v
	w.lastName, w.lastCompany = v.FullName, v.Company
	if (v.FullName != prevName || v.Company != prevCompany) && !v.NeedName {
		w.editName = false // the saved profile came back: close the form
	}
	if v.NeedName && !w.editName {
		// Forced profile form (e.g. upgraded user with a saved name but no company): prefill what is known.
		if w.nameEdit.Text() == "" {
			_ = w.nameEdit.SetText(v.FullName)
		}
		if w.companyEdit.Text() == "" {
			_ = w.companyEdit.SetText(v.Company)
		}
	}
	_ = w.youLabel.SetText(fmt.Sprintf(Current().Chat.YouAre, v.FullName, v.Company))
	_ = w.nameErr.SetText(v.NameError)
	_ = w.notice.SetText(v.Notice)
	w.input.SetEnabled(v.Available && !v.NeedName)
	w.sendBtn.SetEnabled(v.Available && !v.NeedName)
	w.lastResend = ""
	var sb strings.Builder
	for _, l := range v.Lines {
		// Plain text only: the EDIT control shows the characters as they are, a link is not clickable.
		sb.WriteString(l.Label + ": " + strings.ReplaceAll(strings.ReplaceAll(l.Text, "\r\n", "\n"), "\n", "\r\n") + "\r\n")
		if l.Mine && l.Status != "" {
			sb.WriteString("    " + l.Status + "\r\n")
		}
		sb.WriteString("\r\n")
		if l.Mine && l.Failed {
			w.lastResend = l.CMID
		}
	}
	if len(v.Lines) == 0 {
		sb.WriteString(Current().Chat.Empty)
	}
	if w.history.Text() != sb.String() {
		_ = w.history.SetText(sb.String())
		n := w.history.TextLength()
		w.history.SetTextSelection(n, n)
		w.history.ScrollToCaret()
	}
	w.icon.setUnread(v.Unread)
	w.icon.setTooltip(Current().TrayTooltip())
	if readNow {
		w.emit(WinEvent{Kind: "open"}) // clears the model's mark and refreshes the thread
	}
}

func (w *winSupport) Notify() {
	w.ui(func() {
		if w.shown && w.mw.Visible() {
			return // the reply is on screen already
		}
		w.icon.setUnread(true)
		c := Current().Chat
		w.notified(w.icon.balloon(brand.DisplayName+": "+c.NotifyTitle, c.NotifyText))
	})
}

func (w *winSupport) Announce(build func() (title, text string)) {
	w.ui(func() {
		title, text := build() // here, so that the seconds are right when our own menu held the thread
		if text != "" {
			w.notified(w.icon.announce(title, text))
		}
	})
}

func (w *winSupport) Retract() {
	w.ui(func() { w.notified(w.icon.retract()) })
}

// notified reports a notification that was not shown to the service, which logs it. UI thread.
func (w *winSupport) notified(err error) {
	if err == nil {
		return
	}
	message := err.Error()
	var we *walk.Error
	if errors.As(err, &we) {
		message = we.Message() // Error() carries a stack
	}
	w.emit(WinEvent{Kind: "icon", OK: w.icon != nil, Text: "notification not shown: " + message})
}

func (w *winSupport) Close() {
	if w.closed.Swap(true) {
		return
	}
	mw := w.mw
	w.u.root.Synchronize(func() {
		w.icon.dispose() // read on the UI thread: retryIcon may have set it
		if mw != nil {
			retire(mw)
		}
	})
}
