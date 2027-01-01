// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"reflect"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"
)

// A helper may report `indicator_state {shown:false}` at any time: the indicator it had confirmed is gone.

var notShown = map[string]any{"t": "indicator_state", "shown": false, "error": "window is gone"}

// taken waits until the manager has read every frame the fake helper pushed, so that a Close that follows
// cannot overtake them (a pipe delivers what was written before it ends).
func (h *fakeHelper) taken(t *testing.T) {
	t.Helper()
	waitFor(t, 2*time.Second, "frames read", func() bool { return len(h.in) == 0 || h.isClosed() })
}

// wantHelperLost wants exactly one session_ended{helper_lost}, after launches helpers.
func wantHelperLost(t *testing.T, m *Manager, up *fakeUp, l *fakeLauncher, launches int) {
	t.Helper()
	if e := waitEnded(t, up); e["by"] != "helper_lost" {
		t.Fatalf("session_ended = %v", e)
	}
	m.teardown.Wait()
	if n := up.count("session_ended"); n != 1 {
		t.Fatalf("%d session_ended", n)
	}
	if m.Active() {
		t.Fatal("session still active")
	}
	if n := l.launches(); n != launches {
		t.Fatalf("launches = %d, want %d", n, launches)
	}
}

func TestIndicatorLostEndsTheSessionWithoutRespawn(t *testing.T) {
	// an older helper sends `abort` behind the report; the reason stays helper_lost
	for name, abort := range map[string]bool{"report then close": false, "abort behind the report": true} {
		t.Run(name, func(t *testing.T) {
			for i := 0; i < 20; i++ {
				m, up, l := newTest(t, granted)
				h := activate(t, m, up, l, "s_1")
				h.push(notShown)
				if abort {
					h.push(map[string]any{"t": "abort"})
				}
				h.taken(t)
				_ = h.Close()
				wantHelperLost(t, m, up, l, 1)
			}
		})
	}
}

func TestIndicatorLostWhileAJoinPromptIsUp(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activeMulti(t, m, up, l, "s_1")
	h.sc.noConsent = true
	sendJoin(t, m, "j2", "s_1", "ask", "p2", "Anna Smirnova", "manual")
	waitFor(t, 2*time.Second, "join prompt", func() bool { return len(h.sentOf("consent_request")) == 2 })
	h.push(notShown)
	if res := up.waitRes(t, "j2"); res["ok"] != false || res["error"] != "helper_failed" {
		t.Fatalf("join res = %v", res)
	}
	wantHelperLost(t, m, up, l, 1)
}

func TestIndicatorLostWhileAJoinWaitsForTheConfirmation(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activeMulti(t, m, up, l, "s_1")
	h.sc.indicator = "" // the helper answers the relabel with the report below
	sendJoin(t, m, "j2", "s_1", "no_prompt", "p2", "Anna Smirnova", "manual")
	waitFor(t, 2*time.Second, "relabel", func() bool { return len(h.sentOf("indicator_show")) == 2 })
	h.push(notShown)
	if res := up.waitRes(t, "j2"); res["ok"] != false || res["error"] != "helper_failed" {
		t.Fatalf("join res = %v", res)
	}
	wantHelperLost(t, m, up, l, 1)
	if n := len(h.sentOf("indicator_show")); n != 2 {
		t.Fatalf("%d indicator_show: an ended session is not relabelled", n)
	}
}

// waiter is a goroutine that waits in confirmIndicator for the answer of h.
type waiter struct {
	h *fakeHelper
	g string // how a stack dump names the goroutine
}

// keepsSilent is an onShow hook that answers nothing and tells who asked.
func keepsSilent(asked chan<- waiter) func(*fakeHelper) {
	return func(h *fakeHelper) {
		buf := make([]byte, 64)
		f := strings.Fields(string(buf[:runtime.Stack(buf, false)])) // "goroutine N [running]: ..."
		asked <- waiter{h, "goroutine " + f[1] + " "}
	}
}

// parked reports whether a goroutine whose stack dump begins with g is blocked in state inside that Manager method.
func parked(g, state, method string) bool {
	buf := make([]byte, 4<<20)
	for _, d := range strings.Split(string(buf[:runtime.Stack(buf, true)]), "\n\n") {
		header, frames, _ := strings.Cut(d, "\n")
		if strings.HasPrefix(header, g) && strings.Contains(header, "["+state) &&
			strings.Contains(frames, ".(*Manager)."+method+"(") {
			return true
		}
	}
	return false
}

// wantNotWokenBeforeHandled has w's helper report the indicator as not shown while m.mu is held, which stops the
// reader inside indicatorLost. The report must not have reached w by then: nothing else ends its wait here, as long
// as the indicator timeout is far away.
func wantNotWokenBeforeHandled(t *testing.T, m *Manager, w waiter) {
	t.Helper()
	waiting := func() bool { return parked(w.g, "select", "confirmIndicator") }
	waitFor(t, 5*time.Second, "the wait for the confirmation", waiting)
	m.mu.Lock()
	defer m.mu.Unlock() // nothing below takes m.mu
	w.h.push(notShown)
	waitFor(t, 5*time.Second, "the reader in indicatorLost", func() bool {
		return parked("goroutine ", "sync.Mutex.Lock", "indicatorLost")
	})
	if !waiting() {
		t.Fatal("the wait for the confirmation was woken before the report was acted on")
	}
}

// A join woken before the session is ended still sees it active and relabels it. The same order before the
// activation: whoever is woken finds the report already noted on the helper.
func TestIndicatorLostIsHandledBeforeTheWaitIsWoken(t *testing.T) {
	t.Run("a join", func(t *testing.T) {
		m, up, l := newTest(t, granted)
		m.t.Indicator = time.Minute
		h := activeMulti(t, m, up, l, "s_1")
		asked := make(chan waiter, 4)
		h.sc.onShow = keepsSilent(asked)
		sendJoin(t, m, "j2", "s_1", "no_prompt", "p2", "Anna Smirnova", "manual")
		wantNotWokenBeforeHandled(t, m, recvWithin(t, asked, "relabel"))
		if res := up.waitRes(t, "j2"); res["ok"] != false || res["error"] != "helper_failed" {
			t.Fatalf("join res = %v", res)
		}
		wantHelperLost(t, m, up, l, 1)
		if n := len(h.sentOf("indicator_show")); n != 2 {
			t.Fatalf("%d indicator_show: an ended session is not relabelled", n)
		}
	})
	t.Run("before the activation", func(t *testing.T) {
		asked := make(chan waiter, 4)
		m, up, l := newTest(t, script{consent: "granted", onShow: keepsSilent(asked)})
		m.t.Indicator = time.Minute
		m.OnMessage(startMsg(t, "r1", "s_1", "ask"))
		wantNotWokenBeforeHandled(t, m, recvWithin(t, asked, "indicator_show"))
		if res := up.waitRes(t, "r1"); res["ok"] != false || res["error"] != "helper_failed" {
			t.Fatalf("start res = %v", res)
		}
		m.teardown.Wait()
		if m.Active() || up.count("session_ended") != 0 || l.launches() != 1 {
			t.Fatal("a refused start leaves no session")
		}
	})
}

// A leave that waits for its turn while the session ends sends nothing: the pipe of an ended session's helper stays
// open until the teardown closes it. The test holds indMu as a join would.
func TestLeaveSendsNoIndicatorAfterTheSessionEnded(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activeMulti(t, m, up, l, "s_1")
	sendJoin(t, m, "j2", "s_1", "ask", "p2", "Anna Smirnova", "manual")
	if res := up.waitRes(t, "j2"); res["ok"] != true {
		t.Fatalf("join res = %v", res)
	}
	shown := len(h.sentOf("indicator_show"))
	s := liveSess(t, m, "s_1")
	s.indMu.Lock()
	unlock := sync.OnceFunc(s.indMu.Unlock)
	defer unlock() // a failed wait must not leave the leave stuck
	sendLeave(t, m, "l1", "s_1", "p2")
	waitFor(t, 5*time.Second, "the leave waiting for its turn", func() bool {
		return parked("goroutine ", "sync.Mutex.Lock", "confirmIndicator")
	})
	s.cancel() // the session's context is done, its helper is not closed yet
	unlock()
	if res := up.waitRes(t, "l1"); res["ok"] != true {
		t.Fatalf("leave res = %v", res)
	}
	if n := len(h.sentOf("indicator_show")); n != shown {
		t.Fatalf("%d indicator_show, want %d: an ended session is not relabelled", n, shown)
	}
}

// The report of a respawned helper races the rest of the respawn, hence the repeats.
func TestRespawnedHelperThatCannotShowEndsTheSession(t *testing.T) {
	for i := 0; i < 50; i++ {
		m, up, l := newTest(t, granted, script{indicator: "no"})
		h := activate(t, m, up, l, "s_1")
		_ = h.Close()
		wantHelperLost(t, m, up, l, 2)
	}
}

func TestStartRefusedWhenTheIndicatorIsNotShown(t *testing.T) {
	m, up, _ := newTest(t, script{consent: "granted", indicator: "no"})
	m.OnMessage(startMsg(t, "r1", "s_1", "ask"))
	if r := up.waitRes(t, "r1"); r["ok"] != false || r["error"] != "helper_failed" {
		t.Fatalf("res = %v", r)
	}
	m.teardown.Wait()
	if m.Active() || up.count("session_ended") != 0 {
		t.Fatal("a refused start leaves no session")
	}
}

// A session that follows the console tries the next helper instead of ending on one that cannot show.
func TestFollowRetriesAfterAHelperThatCannotShow(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt, script{indicator: "no"}, grantedNoPrompt)
	l.setUsers()
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	up.waitRes(t, "r1")
	_ = l.helper(0).Close()
	waitLaunches(t, l, 3)
	waitFor(t, 3*time.Second, "active again", func() bool {
		m.mu.Lock()
		defer m.mu.Unlock()
		s := curSess(m)
		return s != nil && s.state == stActive && s.indicatorOK && !s.moving
	})
	if got := l.wins(); !reflect.DeepEqual(got, []uint32{3, 3, 3}) {
		t.Fatalf("launches = %v", got)
	}
	if up.ended() != nil {
		t.Fatalf("ended: %v", up.ended())
	}
}

// Without a helper that can show the indicator a following session ends once the wait for a place is over. The
// reason is helper_lost; another failure of the last helper keeps user_logoff.
func TestFollowEndReasonWhenNoHelperComesUp(t *testing.T) {
	for name, c := range map[string]struct{ indicator, by string }{
		"cannot show":                  {"no", "helper_lost"},
		"cannot show and ends its run": {"no_close", "helper_lost"},
		"no confirmation":              {"", "user_logoff"},
	} {
		t.Run(name, func(t *testing.T) {
			m, up, l := newLogonTest(t, grantedNoPrompt, script{indicator: c.indicator})
			l.setUsers()
			startLogon(t, m, "r1", "s_1", "no_prompt", nil)
			up.waitRes(t, "r1")
			_ = l.helper(0).Close()
			if e := waitEnded(t, up); e["by"] != c.by {
				t.Fatalf("session_ended = %v, want by %s", e, c.by)
			}
			m.teardown.Wait()
			if n := up.count("session_ended"); n != 1 {
				t.Fatalf("%d session_ended", n)
			}
			if m.Active() {
				t.Fatal("session still active")
			}
		})
	}
}
