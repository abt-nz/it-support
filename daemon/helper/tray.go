// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"os"
	"time"

	"github.com/google/uuid"

	"github.com/abt-nz/it-support/daemon/core/requests"
)

// The tray host (`<exe> --tray --pipe <name>`): ONE resident process per logged-on Windows session, started
// only by the service and running under the USER's own token. It owns the notification-area icon and the chat
// window, and talks to the service over the tray pipe (PROTOCOL.md "Service <-> tray host pipe"). It has NO
// consent, indicator or session role: it never dials a §E session pipe, never receives a §E frame and has no
// way to allow, abort, close or deny a support session (those stay in the SYSTEM `--helper`). What it hears of
// one is access_notice, which only informs: it says it while a screen reader is on.

// WinEvent is something the PC user did in the window or at the icon.
type WinEvent struct {
	Kind string // "send" | "resend" | "name" | "open" | "icon" | "exit"
	Text string // send/name: the text (name: the full name); resend: the CMID of the failed message; icon: the error ("" = ok)
	// Company is the company of a "name" event (the profile form saves both).
	Company string
	OK      bool // icon: the notification-area icon is present
}

// SupportSurface is the chat window plus the tray icon. Windows: supportwin_windows.go; elsewhere an
// in-memory stub.
type SupportSurface interface {
	// SetView redraws the chat pane.
	SetView(v ChatView)
	// Notify signals a new support reply: unread icon variant and one balloon.
	Notify()
	// Announce takes our notification away and puts up another. build runs at the moment of showing; an empty
	// text changes nothing.
	Announce(build func() (title, text string))
	// Retract takes our notification away.
	Retract()
	// Events delivers what the user did. Closed when the surface is closed.
	Events() <-chan WinEvent
	// Close removes the window and the icon (idempotent).
	Close()
}

// nameStore is where the tray host keeps the profile (full name and company): the user's own HKCU on Windows
// (profile_windows.go).
type nameStore interface {
	Read() (name, company string)
	Write(name, company string) error
}

var errNameWrite = errors.New("helper: name store write refused")

// maxHelloName caps the stored name and company sent in tray_hello (the service validates them again).
const maxHelloName = 1024

// screenReader is how a tray host asks whether a screen reader is on (tests replace it).
var screenReader = screenReaderOn

// trayLogf is the tray host's local log (a failed HKCU write is only logged here). Silent by default.
var trayLogf = func(format string, args ...any) {}

// RunTray connects to the service's tray pipe and runs the tray host until the pipe closes or ctx ends.
func RunTray(ctx context.Context, pipe string) error {
	conn, err := dialTrayPipe(ctx, pipe)
	if err != nil {
		return fmt.Errorf("helper: tray: dial: %w", err)
	}
	win, err := newSupportSurface()
	if err != nil {
		_ = conn.Close()
		return fmt.Errorf("helper: tray: window: %w", err)
	}
	return runTray(ctx, conn, win, ownSession(), newNameStore())
}

type trayApp struct {
	conn  *safeConn
	win   SupportSurface
	model *chatModel
	names nameStore
	quit  context.CancelFunc

	reader func() bool // read anew for every access_notice
	// Used only by the goroutine that calls dispatch.
	announced bool // an announced request is open
	chatHeld  bool // a chat notification waits for its outcome
}

// runTray is RunTray over an established connection and surface (tests). It closes conn and win on return.
func runTray(ctx context.Context, conn net.Conn, win SupportSurface, wts uint32, names nameStore) error {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	a := &trayApp{conn: &safeConn{c: conn}, win: win, model: newChatModel(), names: names, quit: cancel, reader: screenReader}
	defer win.Close()
	defer conn.Close()
	hello := TrayHelloMsg{T: "tray_hello", PID: os.Getpid(), WTSSession: wts}
	if names != nil {
		n, c := names.Read()
		if n != "" && len(n) <= maxHelloName {
			hello.FullName = &n
		}
		if c != "" && len(c) <= maxHelloName {
			hello.Company = &c
		}
	}
	if err := a.conn.WriteJSON(hello); err != nil {
		return fmt.Errorf("helper: tray hello: %w", err)
	}
	go func() { // ReadFrame cannot see ctx: closing the pipe unblocks it
		<-ctx.Done()
		_ = conn.Close()
	}()
	go a.events(ctx)
	a.redraw()
	for {
		kind, payload, err := ReadFrame(conn)
		if err != nil {
			if ctx.Err() != nil {
				return ctx.Err()
			}
			return nil // the service closed the pipe: no orphan, exit quietly
		}
		if kind != frameKindJSON {
			continue
		}
		a.dispatch(payload)
	}
}

func (a *trayApp) redraw() { a.win.SetView(a.model.View(Current())) }

func (a *trayApp) dispatch(payload []byte) {
	var env Envelope
	if json.Unmarshal(payload, &env) != nil {
		return
	}
	switch env.T {
	case "tray_config":
		var m TrayConfigMsg
		if json.Unmarshal(payload, &m) == nil {
			a.model.SetConfig(m) // statuses re-render with the new chat availability
			a.redraw()
		}
	case "profile_result":
		var m ProfileResultMsg
		if json.Unmarshal(payload, &m) == nil {
			a.model.ProfileResult(m)
			if m.OK && a.names != nil {
				if err := a.names.Write(m.FullName, m.Company); err != nil {
					trayLogf("tray: could not store the profile (%d + %d characters): %v", len([]rune(m.FullName)), len([]rune(m.Company)), err)
				}
			}
			a.redraw()
		}
	case "chat_thread":
		var m ChatThreadMsg
		if json.Unmarshal(payload, &m) == nil {
			fresh := a.model.Thread(m)
			a.redraw()
			if fresh > 0 {
				a.notifyChat() // ONE signal per chat_thread, however many unseen replies it holds
			}
		}
	case "chat_msg":
		var m ChatMsgMsg
		if json.Unmarshal(payload, &m) == nil && a.model.Msg(m) {
			a.redraw()
			a.notifyChat()
		}
	case "chat_state":
		var m ChatStateMsg
		if json.Unmarshal(payload, &m) == nil {
			a.model.State(m)
			a.redraw()
		}
	case "chat_ack":
		var m ChatAckMsg
		if json.Unmarshal(payload, &m) == nil {
			a.model.Ack(m)
			a.redraw()
		}
	case "access_notice":
		var m AccessNoticeMsg
		if json.Unmarshal(payload, &m) == nil {
			a.access(m)
		}
	}
}

// access says what happened to access, while a screen reader is on. An announced request's notification is
// taken away or replaced when the request is over, whether or not the reader is still on.
func (a *trayApp) access(m AccessNoticeMsg) {
	on := a.reader()
	switch m.Event {
	case requests.AccessRequest:
		if on && m.LeftS >= minNoticeLeftS {
			a.announced = true
			until := time.Now().Add(time.Duration(m.LeftS) * time.Second)
			a.announce(m, until)
		}
		return
	case requests.AccessRefused, requests.AccessTimeout, requests.AccessClosed, requests.AccessConnected, requests.AccessEnded:
	default:
		return
	}
	was := a.announced
	if !m.RequestOpen {
		a.announced = false
	}
	switch {
	case on && (m.Event != requests.AccessClosed || was): // "closed" only after a request that was said
		a.announce(m, time.Time{})
	case was && !a.announced:
		a.win.Retract()
	}
	if !a.announced && a.chatHeld {
		a.chatHeld = false
		if a.model.View(Current()).Unread {
			a.win.Notify()
		}
	}
}

// announce shows m; the seconds left until the deadline are counted when the notification is shown.
func (a *trayApp) announce(m AccessNoticeMsg, until time.Time) {
	a.win.Announce(func() (string, string) {
		left := int((time.Until(until) + time.Second - 1) / time.Second) // round up, as the prompt's countdown
		return Current().AccessNoticeText(m, left)
	})
}

// notifyChat signals a reply; while an announced request is open it waits, so as not to take its place.
func (a *trayApp) notifyChat() {
	if a.announced {
		a.chatHeld = true
		return
	}
	a.win.Notify()
}

// events turns what the user did in the window into pipe messages.
func (a *trayApp) events(ctx context.Context) {
	ev := a.win.Events()
	for {
		select {
		case <-ctx.Done():
			return
		case e, ok := <-ev:
			if !ok {
				return
			}
			a.onEvent(e)
		}
	}
}

func (a *trayApp) onEvent(e WinEvent) {
	switch e.Kind {
	case "exit": // the menu's Exit: tell the service not to respawn us, then end (RunTray returns ctx.Err)
		_ = a.conn.WriteJSON(TrayExitMsg{T: "tray_exit"})
		a.quit()
	case "icon":
		_ = a.conn.WriteJSON(TrayStateMsg{T: "tray_state", Icon: e.OK, Error: e.Text})
	case "open":
		a.model.ClearUnread()
		a.redraw()
		_ = a.conn.WriteJSON(ChatOpenMsg{T: "chat_open"})
	case "name":
		_ = a.conn.WriteJSON(ProfileSetMsg{T: "profile_set", FullName: e.Text, Company: e.Company})
	case "send":
		cmid := uuid.NewString()
		if a.model.Sent(cmid, e.Text) {
			_ = a.conn.WriteJSON(ChatSendMsg{T: "chat_send", CMID: cmid, Text: e.Text})
		}
		a.redraw()
	case "resend":
		cmid := uuid.NewString()
		if text, ok := a.model.Resend(e.Text, cmid); ok {
			_ = a.conn.WriteJSON(ChatSendMsg{T: "chat_send", CMID: cmid, Text: text})
		}
		a.redraw()
	}
}
