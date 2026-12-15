// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package helper

import (
	"context"
	"encoding/json"
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// fakeService is the service end of a tray pipe (a unix socket off Windows).
type fakeService struct {
	t  *testing.T
	ln net.Listener
	c  net.Conn
	in chan map[string]any
}

func newFakeService(t *testing.T, name string) *fakeService {
	// Short base: a long $TMPDIR would push the socket path past sun_path.
	dir, err := os.MkdirTemp("/tmp", "it-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	ln, err := net.Listen("unix", filepath.Join(dir, name))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { ln.Close() })
	return &fakeService{t: t, ln: ln, in: make(chan map[string]any, 64)}
}

func (s *fakeService) accept() {
	c, err := s.ln.Accept()
	if err != nil {
		s.t.Fatal(err)
	}
	s.c = c
	go func() {
		for {
			_, p, err := ReadFrame(c)
			if err != nil {
				close(s.in)
				return
			}
			var m map[string]any
			_ = json.Unmarshal(p, &m)
			s.in <- m
		}
	}()
}

func (s *fakeService) send(v any) {
	s.t.Helper()
	if err := WriteJSON(s.c, v); err != nil {
		s.t.Fatal(err)
	}
}

func (s *fakeService) expect(typ string) map[string]any {
	s.t.Helper()
	select {
	case m, ok := <-s.in:
		if !ok {
			s.t.Fatalf("pipe closed while waiting for %s", typ)
		}
		if m["t"] != typ {
			s.t.Fatalf("got %v, want %s", m, typ)
		}
		return m
	case <-time.After(3 * time.Second):
		s.t.Fatalf("timed out waiting for %s", typ)
	}
	return nil
}

func eventually(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("timed out: %s", what)
}

type trayRun struct {
	svc   *fakeService
	win   *stubSupport
	names *memNames
	done  chan error
	stop  context.CancelFunc
}

func startTray(t *testing.T, stored string) *trayRun {
	svc := newFakeService(t, "tray.sock")
	conn, err := net.Dial("unix", svc.ln.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	svc.accept()
	w, _ := newSupportSurface()
	win := w.(*stubSupport)
	names := &memNames{name: stored}
	if stored != "" {
		names.company = "ACME"
	}
	ctx, cancel := context.WithCancel(context.Background())
	r := &trayRun{svc: svc, win: win, names: names, done: make(chan error, 1), stop: cancel}
	go func() { r.done <- runTray(ctx, conn, win, 7, names) }()
	t.Cleanup(cancel)
	return r
}

func (r *trayRun) notified() int {
	r.win.mu.Lock()
	defer r.win.mu.Unlock()
	return r.win.notified
}

func TestTrayHelloCarriesTheStoredNameAndOwnSession(t *testing.T) {
	r := startTray(t, "Ann Lee")
	h := r.svc.expect("tray_hello")
	if h["wts_session"] != float64(7) || h["pid"] == nil || h["full_name"] != "Ann Lee" || h["company"] != "ACME" {
		t.Fatalf("%v", h)
	}
	r2 := startTray(t, "")
	if h := r2.svc.expect("tray_hello"); h["full_name"] != nil || h["company"] != nil {
		t.Fatalf("no stored name or company must be null: %v", h)
	}
	r3 := startTray(t, strings.Repeat("x", 2000))
	if h := r3.svc.expect("tray_hello"); h["full_name"] != nil {
		t.Fatalf("an oversized stored value must not be sent: %v", h)
	}
}

func TestTrayConfigAndChatFlow(t *testing.T) {
	r := startTray(t, "")
	r.svc.expect("tray_hello")
	r.svc.send(TrayConfigMsg{T: "tray_config", Chat: "available", Login: `PC\u`, PCName: "PC", FullName: nil})
	eventually(t, "name form", func() bool { return r.win.currentView().NeedName })

	// a message with no name is never sent
	r.win.events <- WinEvent{Kind: "send", Text: "hi"}
	// name first
	r.win.events <- WinEvent{Kind: "name", Text: "Ann Lee", Company: "ACME"}
	ps := r.svc.expect("profile_set") // the first frame: the unsent "hi" produced no chat_send
	if ps["full_name"] != "Ann Lee" || ps["company"] != "ACME" {
		t.Fatalf("%v", ps)
	}
	r.svc.send(ProfileResultMsg{T: "profile_result", OK: true, FullName: "Ann Lee", Company: "ACME"})
	eventually(t, "name and company written to the tray host's own store", func() bool {
		n, c := r.names.Read()
		return n == "Ann Lee" && c == "ACME"
	})
	r.svc.send(TrayConfigMsg{T: "tray_config", Chat: "available", Login: `PC\u`, PCName: "PC", FullName: sp("Ann Lee"), Company: sp("ACME")})
	eventually(t, "name stored", func() bool { return r.win.currentView().FullName == "Ann Lee" })

	r.win.events <- WinEvent{Kind: "open"}
	r.svc.expect("chat_open")
	r.win.events <- WinEvent{Kind: "send", Text: "my printer is on fire"}
	cs := r.svc.expect("chat_send")
	cmid, _ := cs["cmid"].(string)
	if cmid == "" || cs["text"] != "my printer is on fire" {
		t.Fatalf("%v", cs)
	}
	eventually(t, "sending", func() bool {
		v := r.win.currentView()
		return len(v.Lines) == 1 && v.Lines[0].Status == Current().Chat.StatusSending
	})
	r.svc.send(ChatAckMsg{T: "chat_ack", CMID: cmid, OK: true, RequestID: "rq_1", MsgID: 1})
	eventually(t, "delivered", func() bool { return r.win.currentView().Lines[0].Status == Current().Chat.StatusDelivered })

	// a support reply: shown, signalled once
	r.svc.send(ChatMsgMsg{T: "chat_msg", RequestID: "rq_1", Msg: raw(map[string]any{"id": 2, "from": "support", "text": "on it", "operator": "Bob", "kind": "manual"})})
	eventually(t, "reply", func() bool { return len(r.win.currentView().Lines) == 2 })
	if n := r.notified(); n != 1 || !r.win.currentView().Unread {
		t.Fatalf("notified %d unread %v", n, r.win.currentView().Unread)
	}
	// unsupported: nothing is sent
	r.svc.send(TrayConfigMsg{T: "tray_config", Chat: "unsupported", Login: `PC\u`, PCName: "PC", FullName: sp("Ann Lee"), Company: sp("ACME")})
	eventually(t, "unsupported", func() bool { return !r.win.currentView().Available })
	r.win.events <- WinEvent{Kind: "send", Text: "x"}
	r.win.events <- WinEvent{Kind: "icon", OK: true}
	r.svc.expect("tray_state") // the next frame is tray_state, so the send above produced no chat_send

	// the service closes the pipe: the tray ends by itself
	r.svc.c.Close()
	select {
	case <-r.done:
	case <-time.After(3 * time.Second):
		t.Fatal("tray did not exit on pipe EOF")
	}
}

func TestFailedNameWriteIsOnlyLogged(t *testing.T) {
	r := startTray(t, "")
	r.svc.expect("tray_hello")
	r.names.mu.Lock()
	r.names.fail = true
	r.names.mu.Unlock()
	r.svc.send(ProfileResultMsg{T: "profile_result", OK: true, FullName: "Ann", Company: "ACME"})
	r.svc.send(TrayConfigMsg{T: "tray_config", Chat: "available", Login: `PC\u`, PCName: "PC", FullName: sp("Ann"), Company: sp("ACME")})
	eventually(t, "the name works for this run", func() bool { return r.win.currentView().FullName == "Ann" })
	select {
	case err := <-r.done:
		t.Fatalf("the tray host ended: %v", err)
	default:
	}
}

func TestThreadUnshownSignalsOnce(t *testing.T) {
	r := startTray(t, "Ann")
	r.svc.expect("tray_hello")
	r.svc.send(TrayConfigMsg{T: "tray_config", Chat: "available", Login: `PC\u`, PCName: "PC", FullName: sp("Ann"), Company: sp("ACME")})
	thread := ChatThreadMsg{T: "chat_thread", RequestID: sp("rq_1"), State: sp("open"), LastID: 4, Messages: raw([]any{
		map[string]any{"id": 1, "from": "user", "text": "q", "status": "stored", "cmid": "u1"},
		map[string]any{"id": 2, "from": "support", "text": "a", "operator": "Bob", "shown": true},
		map[string]any{"id": 3, "from": "support", "text": "b", "operator": "Bob", "shown": false},
		map[string]any{"id": 4, "from": "support", "text": "c", "operator": "Bob", "shown": false},
	})}
	r.svc.send(thread)
	eventually(t, "one notify, unread", func() bool { return r.notified() == 1 && r.win.currentView().Unread })
	r.svc.send(thread) // the same thread again: already signalled
	r.svc.send(ChatStateMsg{T: "chat_state", RequestID: "rq_1", State: "open"})
	eventually(t, "state applied", func() bool { return len(r.win.currentView().Lines) == 4 })
	time.Sleep(50 * time.Millisecond)
	if n := r.notified(); n != 1 {
		t.Fatalf("notified %d times", n)
	}
	// an old relay (no shown field) never signals
	r2 := startTray(t, "Ann")
	r2.svc.expect("tray_hello")
	r2.svc.send(ChatThreadMsg{T: "chat_thread", RequestID: sp("rq_1"), State: sp("open"), Messages: raw([]any{
		map[string]any{"id": 2, "from": "support", "text": "a", "operator": "Bob"}})})
	eventually(t, "thread applied", func() bool { return len(r2.win.currentView().Lines) == 1 })
	if n := r2.notified(); n != 0 {
		t.Fatalf("notified %d", n)
	}
}

func TestPendingMessageIsMergedWithTheStoredOneByCMID(t *testing.T) {
	r := startTray(t, "Ann")
	r.svc.expect("tray_hello")
	r.svc.send(TrayConfigMsg{T: "tray_config", Chat: "available", Login: `PC\u`, PCName: "PC", FullName: sp("Ann"), Company: sp("ACME")})
	eventually(t, "config", func() bool { return r.win.currentView().FullName == "Ann" })
	r.win.events <- WinEvent{Kind: "send", Text: "hello"}
	cs := r.svc.expect("chat_send")
	cmid := cs["cmid"].(string)
	r.svc.send(ChatThreadMsg{T: "chat_thread", RequestID: sp("rq_1"), State: sp("open"), Messages: raw([]any{
		map[string]any{"id": 1, "from": "user", "text": "hello", "status": "stored", "cmid": cmid}})})
	eventually(t, "merged", func() bool {
		v := r.win.currentView()
		return len(v.Lines) == 1 && v.Lines[0].Status == Current().Chat.StatusDelivered
	})
}

func TestTheTrayHostHasNoSessionRole(t *testing.T) {
	// A session_attach (round 1) is just an unknown frame now: nothing is dialled, nothing is answered, the host runs on.
	r := startTray(t, "Ann")
	r.svc.expect("tray_hello")
	r.svc.send(map[string]any{"t": "session_attach", "pipe": filepath.Join(t.TempDir(), "x.sock"), "session_id": "s_1"})
	r.svc.send(map[string]any{"t": "consent_request", "operator": "Eve", "kind": "manual", "timeout_s": 5})
	r.win.events <- WinEvent{Kind: "icon", OK: true}
	if m := r.svc.expect("tray_state"); m["icon"] != true {
		t.Fatal(m)
	}
	select {
	case err := <-r.done:
		t.Fatalf("the tray host ended: %v", err)
	default:
	}
}

func TestTrayExitsOnContextCancel(t *testing.T) {
	r := startTray(t, "")
	r.svc.expect("tray_hello")
	r.stop()
	select {
	case <-r.done:
	case <-time.After(3 * time.Second):
		t.Fatal("tray did not stop")
	}
}

func TestMenuExitTellsTheServiceAndEnds(t *testing.T) {
	r := startTray(t, "")
	r.svc.expect("tray_hello")
	r.win.events <- WinEvent{Kind: "exit"}
	r.svc.expect("tray_exit")
	select {
	case <-r.done:
	case <-time.After(3 * time.Second):
		t.Fatal("tray did not end after Exit")
	}
}
