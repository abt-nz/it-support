// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package svchost

import (
	"encoding/json"
	"net"
	"reflect"
	"sync"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/ipc"
	"github.com/abt-nz/it-support/daemon/core/requests"
	"github.com/abt-nz/it-support/daemon/core/session"
)

// The hub between the session facts and the tray hosts: delay, routing, replay.

const hubDelay = 20 * time.Millisecond

type hubHost struct {
	mu  sync.Mutex
	got []requests.AccessNotice
}

func (h *hubHost) offer(v any) {
	var n requests.AccessNotice
	b, err := json.Marshal(v)
	if err == nil {
		err = json.Unmarshal(b, &n)
	}
	if err != nil || n.T != "access_notice" {
		n.Event = "bad frame: " + string(b)
	}
	h.mu.Lock()
	h.got = append(h.got, n)
	h.mu.Unlock()
}

func (h *hubHost) all() []requests.AccessNotice {
	h.mu.Lock()
	defer h.mu.Unlock()
	return append([]requests.AccessNotice(nil), h.got...)
}

func (h *hubHost) events() []string {
	out := []string{}
	for _, n := range h.all() {
		out = append(out, n.Event)
	}
	return out
}

func (h *hubHost) want(t *testing.T, events ...string) []requests.AccessNotice {
	t.Helper()
	if events == nil {
		events = []string{}
	}
	waitFor(t, "access notices", func() bool { return len(h.all()) >= len(events) })
	if got := h.events(); !reflect.DeepEqual(got, events) {
		t.Fatalf("events = %v, want %v", got, events)
	}
	return h.all()
}

// quiet is a window in which nothing more may come.
func quiet() { time.Sleep(5 * hubDelay) }

func newHub() *accessNotices {
	n := newAccessNotices()
	n.delay = hubDelay
	return n
}

func hubOp(name string) session.AccessOperator {
	return session.AccessOperator{Name: name, Kind: "manual"}
}

func hubRequest(sid string, win uint32, name string, join bool) session.Access {
	return session.Access{Kind: session.AccessRequest, SessionID: sid, Win: win, Join: join,
		Operator: hubOp(name), Purpose: "printer " + name, Until: time.Now().Add(30900 * time.Millisecond)}
}

func hubConnected(sid string, win uint32, names ...string) session.Access {
	a := session.Access{Kind: session.AccessConnected, SessionID: sid, Win: win}
	for _, n := range names {
		a.Operators = append(a.Operators, hubOp(n))
	}
	a.Operator = a.Operators[len(a.Operators)-1]
	return a
}

func hubEvent(k session.AccessKind, sid string, win uint32) session.Access {
	return session.Access{Kind: k, SessionID: sid, Win: win}
}

func TestAccessRequestComesAfterTheDelayWithTheTimeLeft(t *testing.T) {
	n := newAccessNotices()
	if n.delay != time.Second || accessDelay != time.Second {
		t.Fatalf("delay = %v, want 1 s", n.delay)
	}
	n.delay = 200 * time.Millisecond
	h := &hubHost{}
	n.attach(1, h)
	a := hubRequest("s_1", 1, "Ann", true)
	a.Operator.Kind = "ai"
	start := time.Now()
	n.on(a)
	if got := h.all(); len(got) != 0 {
		t.Fatalf("offered before the delay: %+v", got)
	}
	got := h.want(t, requests.AccessRequest)[0]
	if d := time.Since(start); d < n.delay {
		t.Fatalf("offered after %v", d)
	}
	// 30.9 s less the delay, rounded down
	if got.LeftS < 29 || got.LeftS > 30 {
		t.Fatalf("left_s = %d", got.LeftS)
	}
	if !got.Join || got.Operator != "Ann" || got.Kind != "ai" || got.Purpose != "printer Ann" {
		t.Fatalf("notice = %+v", got)
	}
}

func TestAccessAnswerBeforeTheDelay(t *testing.T) {
	for _, c := range []struct {
		name string
		kind session.AccessKind
		want []string
	}{
		{"refused", session.AccessRefused, []string{requests.AccessRefused}},
		{"timeout", session.AccessTimeout, []string{requests.AccessTimeout}},
		{"closed", session.AccessClosed, nil},
	} {
		t.Run(c.name, func(t *testing.T) {
			n := newHub()
			n.delay = 200 * time.Millisecond
			h := &hubHost{}
			n.attach(1, h)
			n.on(hubRequest("s_1", 1, "Ann", true))
			o := hubEvent(c.kind, "s_1", 1)
			o.Join = true
			n.on(o)
			time.Sleep(2 * n.delay) // the stopped request must not come
			for _, x := range h.want(t, c.want...) {
				if !x.Join {
					t.Fatalf("join lost: %+v", x)
				}
			}
			// an outcome with no open request says nothing; the next request is told
			n.on(o)
			n.on(hubRequest("s_1", 1, "Bob", false))
			got := h.want(t, append(c.want, requests.AccessRequest)...)
			if got[len(got)-1].Operator != "Bob" {
				t.Fatalf("notices = %+v", got)
			}
		})
	}
	t.Run("connected", func(t *testing.T) {
		n := newHub()
		n.delay = 200 * time.Millisecond
		h := &hubHost{}
		n.attach(1, h)
		n.on(hubRequest("s_1", 1, "Ann", false))
		n.on(hubConnected("s_1", 1, "Ann"))
		time.Sleep(2 * n.delay)
		h.want(t, requests.AccessConnected)
	})
	t.Run("allowed before it is due", func(t *testing.T) {
		n := newHub()
		n.delay = 200 * time.Millisecond
		h := &hubHost{}
		n.attach(1, h)
		n.on(hubRequest("s_1", 1, "Ann", false))
		n.on(hubEvent(session.AccessAnswered, "s_1", 1))
		time.Sleep(2 * n.delay) // the indicator is slow: the answered prompt must not be told
		h.want(t)
		n.on(hubConnected("s_1", 1, "Ann"))
		h.want(t, requests.AccessConnected)
	})
	t.Run("allowed after it was told", func(t *testing.T) {
		n := newHub()
		h := &hubHost{}
		n.attach(1, h)
		n.on(hubConnected("s_1", 1, "Ann"))
		n.on(hubRequest("s_1", 1, "Bob", true))
		h.want(t, requests.AccessConnected, requests.AccessRequest)
		n.on(hubEvent(session.AccessAnswered, "s_1", 1))
		late := &hubHost{}
		n.attach(1, late) // no replay of the answered request
		if got := late.want(t, requests.AccessConnected); got[0].RequestOpen {
			t.Fatalf("an answered request is not open: %+v", got[0])
		}
		n.on(hubEvent(session.AccessClosed, "s_1", 1))
		late.want(t, requests.AccessConnected, requests.AccessClosed)
	})
	t.Run("ended after it was allowed", func(t *testing.T) {
		n := newHub()
		h := &hubHost{}
		n.attach(1, h)
		n.on(hubRequest("s_1", 1, "Ann", false))
		h.want(t, requests.AccessRequest)
		n.on(hubEvent(session.AccessAnswered, "s_1", 1))
		n.on(hubEvent(session.AccessEnded, "s_1", 1)) // no operator was ever connected
		h.want(t, requests.AccessRequest, requests.AccessClosed)
	})
	t.Run("two requests", func(t *testing.T) {
		n := newHub()
		n.delay = 200 * time.Millisecond // the first is answered before it is due, also on a slow runner
		h := &hubHost{}
		n.attach(1, h)
		n.on(hubRequest("s_1", 1, "Ann", false))
		n.on(hubEvent(session.AccessRefused, "s_1", 1))
		n.on(hubRequest("s_1", 1, "Bob", false))
		got := h.want(t, requests.AccessRefused, requests.AccessRequest)
		quiet()
		h.want(t, requests.AccessRefused, requests.AccessRequest)
		if got[1].Operator != "Bob" {
			t.Fatalf("notices = %+v", got)
		}
	})
	t.Run("closed after it was told", func(t *testing.T) {
		n := newHub()
		h := &hubHost{}
		n.attach(1, h)
		n.on(hubRequest("s_1", 1, "Ann", false))
		h.want(t, requests.AccessRequest)
		n.on(hubEvent(session.AccessClosed, "s_1", 1))
		h.want(t, requests.AccessRequest, requests.AccessClosed)
	})
}

func TestAccessOnlyTheTrayOfThatWindowsSession(t *testing.T) {
	n := newHub()
	h1, h2, h3 := &hubHost{}, &hubHost{}, &hubHost{}
	n.attach(1, h1)
	n.attach(2, h2)
	n.on(hubRequest("s_1", 1, "Ann", false))
	n.on(hubConnected("s_2", 2, "Bob"))
	n.on(hubConnected("s_3", 3, "Cid")) // no tray there: kept for a later one
	h1.want(t, requests.AccessRequest)
	h2.want(t, requests.AccessConnected)
	n.on(hubEvent(session.AccessEnded, "s_2", 2))
	h2.want(t, requests.AccessConnected, requests.AccessEnded)
	h1.want(t, requests.AccessRequest)
	n.attach(3, h3)
	if got := h3.want(t, requests.AccessConnected); got[0].Operator != "Cid" {
		t.Fatalf("notices = %+v", got)
	}

	// events of a session the hub never heard of say nothing and make no record
	h4 := &hubHost{}
	n.attach(4, h4)
	for _, k := range []session.AccessKind{session.AccessRefused, session.AccessTimeout, session.AccessClosed, session.AccessNow, session.AccessEnded} {
		a := hubEvent(k, "s_4", 4)
		a.Operators = []session.AccessOperator{hubOp("Dee")}
		n.on(a)
	}
	again := &hubHost{}
	n.attach(4, again)
	h4.want(t)
	again.want(t)

	// an old host that leaves late does not take the new one with it
	n.detach(4, h4)
	n.on(hubConnected("s_4", 4, "Dee"))
	again.want(t, requests.AccessConnected)
	n.detach(4, again)
	n.on(hubEvent(session.AccessEnded, "s_4", 4))
	again.want(t, requests.AccessConnected)
}

func TestAccessReplayToARestartedTray(t *testing.T) {
	t.Run("request only", func(t *testing.T) {
		n := newHub()
		old := &hubHost{}
		n.attach(1, old)
		n.on(hubRequest("s_1", 1, "Ann", false))
		old.want(t, requests.AccessRequest)
		n.detach(1, old)
		h := &hubHost{}
		n.attach(1, h)
		got := h.want(t, requests.AccessRequest)[0]
		if got.Operator != "Ann" || got.Purpose != "printer Ann" || got.LeftS < 29 || got.LeftS > 30 {
			t.Fatalf("notice = %+v", got)
		}
	})
	t.Run("session only", func(t *testing.T) {
		n := newHub()
		n.on(hubConnected("s_1", 1, "Ann", "Bob", "Cid"))
		h := &hubHost{}
		n.attach(1, h)
		got := h.want(t, requests.AccessConnected)[0]
		if got.Operator != "Ann" || got.Kind != "manual" || got.More != 2 || got.RequestOpen {
			t.Fatalf("notice = %+v", got)
		}
	})
	t.Run("both", func(t *testing.T) {
		n := newHub()
		old := &hubHost{}
		n.attach(1, old)
		n.on(hubConnected("s_1", 1, "Ann"))
		n.on(hubRequest("s_1", 1, "Bob", true))
		old.want(t, requests.AccessConnected, requests.AccessRequest)
		h := &hubHost{}
		n.attach(1, h)
		got := h.want(t, requests.AccessConnected, requests.AccessRequest)
		if !got[0].RequestOpen || got[0].Operator != "Ann" || got[0].More != 0 || !got[1].Join || got[1].Operator != "Bob" {
			t.Fatalf("notices = %+v", got)
		}
	})
	t.Run("not yet due", func(t *testing.T) {
		n := newHub()
		n.delay = 200 * time.Millisecond
		n.on(hubConnected("s_1", 1, "Ann"))
		n.on(hubRequest("s_1", 1, "Bob", true))
		h := &hubHost{}
		n.attach(1, h)
		if got := h.want(t, requests.AccessConnected); !got[0].RequestOpen {
			t.Fatalf("an untold request is open too: %+v", got[0])
		}
		h.want(t, requests.AccessConnected, requests.AccessRequest)
		time.Sleep(2 * n.delay) // once only
		h.want(t, requests.AccessConnected, requests.AccessRequest)
	})
}

func TestAccessNoReplayAfterTheEnd(t *testing.T) {
	n := newHub()
	h := &hubHost{}
	n.attach(1, h)
	// a running session: one "ended", and no "closed" for the join it cut off (told)
	n.on(hubConnected("s_1", 1, "Ann"))
	n.on(hubRequest("s_1", 1, "Bob", true))
	h.want(t, requests.AccessConnected, requests.AccessRequest)
	n.on(hubEvent(session.AccessEnded, "s_1", 1))
	h.want(t, requests.AccessConnected, requests.AccessRequest, requests.AccessEnded)
	// a start that ends with its request told is closed; untold it says nothing
	n.on(hubRequest("s_2", 1, "Cid", false))
	h.want(t, requests.AccessConnected, requests.AccessRequest, requests.AccessEnded, requests.AccessRequest)
	n.on(hubEvent(session.AccessEnded, "s_2", 1))
	all := []string{requests.AccessConnected, requests.AccessRequest, requests.AccessEnded, requests.AccessRequest, requests.AccessClosed}
	h.want(t, all...)
	n.delay = 200 * time.Millisecond // ended before it is due, also on a slow runner
	n.on(hubRequest("s_3", 1, "Dee", false))
	n.on(hubEvent(session.AccessEnded, "s_3", 1))
	time.Sleep(2 * n.delay)
	h.want(t, all...)
	late := &hubHost{}
	n.attach(1, late)
	quiet()
	late.want(t)
}

func TestAccessReplayAfterALeaveNamesWhoIsThere(t *testing.T) {
	n := newHub()
	h := &hubHost{}
	n.attach(1, h)
	n.on(hubConnected("s_1", 1, "Ann", "Bob"))
	now := hubEvent(session.AccessNow, "s_1", 1)
	now.Operators = []session.AccessOperator{hubOp("Bob")}
	n.on(now)
	h.want(t, requests.AccessConnected) // a leave is not announced
	late := &hubHost{}
	n.attach(1, late)
	got := late.want(t, requests.AccessConnected)[0]
	if got.Operator != "Bob" || got.More != 0 {
		t.Fatalf("notice = %+v", got)
	}
}

func TestAccessMoveToAnotherWindowsSession(t *testing.T) {
	n := newHub()
	h1, h2 := &hubHost{}, &hubHost{}
	n.attach(1, h1)
	n.attach(2, h2)
	n.on(hubConnected("s_1", 1, "Ann"))
	now := hubEvent(session.AccessNow, "s_1", 2)
	now.Operators = []session.AccessOperator{hubOp("Ann")}
	n.on(now)
	h1.want(t, requests.AccessConnected, requests.AccessEnded)
	if got := h2.want(t, requests.AccessConnected); got[0].Operator != "Ann" {
		t.Fatalf("notice = %+v", got[0])
	}
	n.on(now) // the same Windows session: nothing
	h2.want(t, requests.AccessConnected)
	l1, l2 := &hubHost{}, &hubHost{}
	n.attach(1, l1)
	n.attach(2, l2)
	l2.want(t, requests.AccessConnected)
	l1.want(t)
}

func TestAccessOfferNeverBlocks(t *testing.T) {
	a, b := net.Pipe() // nobody reads b
	t.Cleanup(func() { a.Close(); b.Close() })
	h := newTrayHost(ipc.NewConn(a, 0), 1)
	t.Cleanup(h.close)
	done := make(chan struct{})
	go func() {
		defer close(done)
		for range 300 {
			h.offer(requests.AccessNotice{T: "access_notice", Event: requests.AccessEnded})
		}
	}()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("offer blocked")
	}
	waitFor(t, "the host that does not read is closed", h.closed)
}
