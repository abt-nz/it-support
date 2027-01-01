// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package helper

import (
	"context"
	"net"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// The tray host and access_notice: screen reader, retract, chat notifications that wait.

// noticeSurface records what the tray host shows, in order.
type noticeSurface struct {
	*stubSupport
	nmu    sync.Mutex
	log    []string // "announce <title> | <text>", "retract", "notify"
	builds []func() (string, string)
	fail   string // when set, Announce reports it as the Windows window does
}

func (s *noticeSurface) add(e string) {
	s.nmu.Lock()
	s.log = append(s.log, e)
	s.nmu.Unlock()
}

func (s *noticeSurface) Announce(build func() (string, string)) {
	title, text := build()
	s.nmu.Lock()
	s.builds = append(s.builds, build)
	fail := s.fail
	s.nmu.Unlock()
	s.add("announce " + title + " | " + text)
	if fail != "" {
		s.events <- WinEvent{Kind: "icon", OK: true, Text: fail}
	}
}
func (s *noticeSurface) Retract() { s.add("retract") }
func (s *noticeSurface) Notify()  { s.add("notify") }

func (s *noticeSurface) entries() []string {
	s.nmu.Lock()
	defer s.nmu.Unlock()
	return append([]string(nil), s.log...)
}

type noticeRun struct {
	t      *testing.T
	svc    *fakeService
	win    *noticeSurface
	reader atomic.Bool
	reads  atomic.Int32
	n      int
}

// useScreenReader replaces the screen reader check for the trays started by this test.
func useScreenReader(t *testing.T, f func() bool) {
	was := screenReader
	screenReader = f
	t.Cleanup(func() { screenReader = was }) // runs after the tray's own cleanup
}

func startNoticeTray(t *testing.T) *noticeRun {
	t.Helper()
	r := &noticeRun{t: t, svc: newFakeService(t, "tray.sock")}
	useScreenReader(t, func() bool { r.reads.Add(1); return r.reader.Load() })
	conn, err := net.Dial("unix", r.svc.ln.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	r.svc.accept()
	w, _ := newSupportSurface()
	r.win = &noticeSurface{stubSupport: w.(*stubSupport)}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { _ = runTray(ctx, conn, r.win, 7, &memNames{name: "Ann", company: "ACME"}); close(done) }()
	t.Cleanup(func() {
		cancel()
		<-done
	})
	r.svc.expect("tray_hello")
	r.barrier()
	return r
}

// barrier returns when every frame sent before it has been handled.
func (r *noticeRun) barrier() {
	r.t.Helper()
	r.n++
	name := "barrier " + strconv.Itoa(r.n)
	r.svc.send(TrayConfigMsg{T: "tray_config", Chat: "available", Login: `PC\u`, PCName: "PC", FullName: sp(name), Company: sp("ACME")})
	eventually(r.t, name, func() bool { return r.win.currentView().FullName == name })
}

// send delivers one notice with the screen reader on or off and waits until it is handled.
func (r *noticeRun) send(on bool, event string, edit ...func(*AccessNoticeMsg)) {
	r.t.Helper()
	r.reader.Store(on)
	r.svc.send(notice(event, edit...))
	r.barrier()
}

// want requires exactly these entries, each given by its prefix and a part of it.
func (r *noticeRun) want(entries ...[]string) {
	r.t.Helper()
	got := r.win.entries()
	ok := len(got) == len(entries)
	for i := 0; ok && i < len(got); i++ {
		ok = strings.HasPrefix(got[i], entries[i][0])
		for _, part := range entries[i][1:] {
			ok = ok && strings.Contains(got[i], part)
		}
	}
	if !ok {
		r.t.Fatalf("shown = %q, want %q", got, entries)
	}
}

func said(part string) []string { return []string{"announce ", part} }

var (
	retracted = []string{"retract"}
	notified  = []string{"notify"}
)

// reply delivers an unread support reply: the first opens the thread, the later ones are single messages.
func (r *noticeRun) reply(id int) {
	r.t.Helper()
	msg := map[string]any{"id": id, "from": "support", "text": "a", "operator": "Bob", "kind": "manual", "shown": false}
	if id == 1 {
		r.svc.send(ChatThreadMsg{T: "chat_thread", RequestID: sp("rq_1"), State: sp("open"), LastID: 1, Messages: raw([]any{msg})})
	} else {
		r.svc.send(ChatMsgMsg{T: "chat_msg", RequestID: "rq_1", Msg: raw(msg)})
	}
	r.barrier()
	if !r.win.currentView().Unread {
		r.t.Fatal("the reply is not unread")
	}
}

func TestTrayAnnouncesOnlyWithAScreenReader(t *testing.T) {
	for event, part := range map[string]string{
		"request":   "asks for access.",
		"refused":   "Access refused",
		"timeout":   "Time ran out",
		"connected": "is connected to this computer",
		"ended":     "The session has ended.",
	} {
		t.Run(event, func(t *testing.T) {
			r := startNoticeTray(t)
			r.send(false, event)
			r.want()
			r.send(true, event)
			r.want(said(part))
			r.send(false, event)
			if n := strings.Count(strings.Join(r.win.entries(), "\n"), "announce "); n != 1 {
				t.Fatalf("shown = %q", r.win.entries())
			}
			if r.reads.Load() < 3 {
				t.Fatalf("the screen reader was read %d times for 3 notices", r.reads.Load())
			}
		})
	}
}

func TestTrayRetractsAnAnsweredRequest(t *testing.T) {
	t.Run("closed is spoken", func(t *testing.T) {
		r := startNoticeTray(t)
		r.send(true, "closed") // no request was announced: nothing
		r.want()
		r.send(true, "request")
		r.send(true, "closed")
		r.want(said("asks for access."), said("The access request is closed."))
		r.send(true, "closed") // it is over
		r.want(said("asks for access."), said("The access request is closed."))
	})
	for _, event := range []string{"closed", "refused", "timeout"} {
		t.Run("reader switched off before "+event, func(t *testing.T) {
			r := startNoticeTray(t)
			r.send(true, "request")
			r.send(false, event)
			r.want(said("asks for access."), retracted)
		})
	}
	t.Run("the outcome replaces the request", func(t *testing.T) {
		r := startNoticeTray(t)
		r.send(true, "request")
		r.send(true, "refused")
		r.want(said("asks for access."), said("Access refused"))
	})
	t.Run("connected with the request still open", func(t *testing.T) {
		r := startNoticeTray(t)
		r.send(true, "request")
		r.send(false, "connected", func(m *AccessNoticeMsg) { m.RequestOpen = true })
		r.want(said("asks for access."))
		r.send(false, "closed")
		r.want(said("asks for access."), retracted)
	})
}

func TestTrayAnnouncesTheSecondsAtTheMomentOfShowing(t *testing.T) {
	r := startNoticeTray(t)
	r.send(true, "request", func(m *AccessNoticeMsg) { m.LeftS = 60 })
	seconds := regexp.MustCompile(`(\d+) seconds left`)
	read := func(s string) int {
		m := seconds.FindStringSubmatch(s)
		if m == nil {
			t.Fatalf("no seconds in %q", s)
		}
		n, _ := strconv.Atoi(m[1])
		return n
	}
	r.want(said("seconds left"))
	first := read(r.win.entries()[0])
	time.Sleep(1100 * time.Millisecond) // the time itself is what is tested: the menu held the UI thread
	r.win.nmu.Lock()
	build := r.win.builds[0]
	r.win.nmu.Unlock()
	_, text := build()
	if later := read(text); first < 59 || first > 60 || later >= first {
		t.Fatalf("seconds %d, then %d", first, later)
	}
}

func TestTrayHoldsChatWhileAnAnnouncedRequestIsOpen(t *testing.T) {
	t.Run("one notification, after the outcome", func(t *testing.T) {
		r := startNoticeTray(t)
		r.send(true, "request")
		r.reply(1)
		r.reply(2)
		r.want(said("asks for access."))
		r.send(true, "paused") // an unknown event changes nothing
		r.want(said("asks for access."))
		r.send(true, "refused")
		r.want(said("asks for access."), said("Access refused"), notified)
		r.reply(3) // nothing is open any more
		r.want(said("asks for access."), said("Access refused"), notified, notified)
	})
	t.Run("none if the chat was opened", func(t *testing.T) {
		r := startNoticeTray(t)
		r.send(true, "request")
		r.reply(1)
		r.win.events <- WinEvent{Kind: "open"}
		r.svc.expect("chat_open")
		r.send(true, "refused")
		r.want(said("asks for access."), said("Access refused"))
	})
	t.Run("released when the reader was switched off", func(t *testing.T) {
		r := startNoticeTray(t)
		r.send(true, "request")
		r.reply(1)
		r.send(false, "closed")
		r.want(said("asks for access."), retracted, notified)
	})
	t.Run("still held while a request is open behind a connected", func(t *testing.T) {
		r := startNoticeTray(t)
		r.send(true, "request")
		r.reply(1)
		r.send(true, "connected", func(m *AccessNoticeMsg) { m.RequestOpen = true })
		r.want(said("asks for access."), said("is connected"))
		r.send(true, "refused")
		r.want(said("asks for access."), said("is connected"), said("Access refused"), notified)
	})
	t.Run("not held without a reader", func(t *testing.T) {
		r := startNoticeTray(t)
		r.send(false, "request")
		r.reply(1)
		r.want(notified)
	})
	t.Run("not held for a request under 10 s", func(t *testing.T) {
		r := startNoticeTray(t)
		r.send(true, "request", func(m *AccessNoticeMsg) { m.LeftS = 9 })
		r.reply(1)
		r.want(notified)
		r.send(true, "request", func(m *AccessNoticeMsg) { m.LeftS = 10 })
		r.reply(2)
		r.want(notified, said("asks for access."))
	})
}

func TestTrayIgnoresUnknownMessagesAndEvents(t *testing.T) {
	r := startNoticeTray(t)
	r.reader.Store(true)
	r.svc.send(map[string]any{"t": "access_other", "event": "request", "left_s": 60})
	r.send(true, "paused")
	r.want()
	r.send(true, "ended")
	r.want(said("The session has ended."))
}

func TestTrayReportsANotificationThatWasNotShown(t *testing.T) {
	r := startNoticeTray(t)
	const why = "notification not shown: no icon"
	r.win.nmu.Lock()
	r.win.fail = why
	r.win.nmu.Unlock()
	r.reader.Store(true)
	r.svc.send(notice("ended"))
	st := r.svc.expect("tray_state")
	if st["icon"] != true || st["error"] != why {
		t.Fatalf("%v", st)
	}
}
