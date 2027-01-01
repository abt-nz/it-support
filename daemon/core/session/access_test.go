// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"reflect"
	"sync"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// The access hook (SetAccess): the facts the tray host is told about who asks, who is connected and the end.

type accessRec struct {
	mu  sync.Mutex
	got []Access
}

// add is the hook: it runs with Manager.mu held, so it only appends.
func (r *accessRec) add(a Access) {
	r.mu.Lock()
	r.got = append(r.got, a)
	r.mu.Unlock()
}

func (r *accessRec) all() []Access {
	r.mu.Lock()
	defer r.mu.Unlock()
	return append([]Access(nil), r.got...)
}

func (r *accessRec) kinds() []AccessKind {
	var out []AccessKind
	for _, a := range r.all() {
		out = append(out, a.Kind)
	}
	return out
}

// wait waits for n events and requires exactly these kinds.
func (r *accessRec) wait(t *testing.T, want ...AccessKind) []Access {
	t.Helper()
	waitFor(t, 4*time.Second, "access events", func() bool { return len(r.all()) >= len(want) })
	if got := r.kinds(); !reflect.DeepEqual(got, want) {
		t.Fatalf("access kinds = %v, want %v (%+v)", got, want, r.all())
	}
	return r.all()
}

func hookAccess(m *Manager) *accessRec {
	r := &accessRec{}
	m.SetAccess(r.add)
	return r
}

func opNames(ops []AccessOperator) []string {
	var out []string
	for _, o := range ops {
		out = append(out, o.Name)
	}
	return out
}

// activeTarget opens an ask session of Ivan Petrov in Windows session 18.
func activeTarget(t *testing.T, sc ...script) (*Manager, *fakeUp, *fakeTL, *accessRec, *fakeHelper) {
	t.Helper()
	m, up, l := newTargetTest(t, sc...)
	r := hookAccess(m)
	startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
	wantOK(t, up.waitRes(t, "r1"), "granted")
	r.wait(t, AccessRequest, AccessAnswered, AccessConnected)
	return m, up, l, r, l.helper(0)
}

func TestAccessOfAStart(t *testing.T) {
	t.Run("granted", func(t *testing.T) {
		m, up, _ := newTargetTest(t, granted)
		r := hookAccess(m)
		before := time.Now()
		startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
		wantOK(t, up.waitRes(t, "r1"), "granted")
		got := r.wait(t, AccessRequest, AccessAnswered, AccessConnected)
		after := time.Now()
		ivan := AccessOperator{Name: "Ivan Petrov", Kind: "manual"}
		req := got[0]
		if req.SessionID != "s_1" || req.Win != 18 || req.Join || req.Operator != ivan || req.Purpose != "printer" {
			t.Fatalf("request = %+v", req)
		}
		if req.Until.Before(before.Add(time.Second)) || req.Until.After(after.Add(time.Second)) {
			t.Fatalf("until = %v, want about 1 s after the prompt was sent", req.Until.Sub(before))
		}
		if a := got[1]; a.SessionID != "s_1" || a.Win != 18 || a.Join {
			t.Fatalf("answered = %+v", a)
		}
		c := got[2]
		if c.SessionID != "s_1" || c.Win != 18 || c.Join || c.Operator != ivan || !reflect.DeepEqual(c.Operators, []AccessOperator{ivan}) {
			t.Fatalf("connected = %+v", c)
		}
	})
	cases := []struct {
		name string
		sc   script
		want AccessKind
	}{
		{"denied", script{consent: "denied", indicator: "yes"}, AccessRefused},
		{"helper timeout", script{consent: "timeout", indicator: "yes"}, AccessTimeout},
		{"service timer", unanswered, AccessTimeout},
		{"indicator not confirmed", script{consent: "granted"}, AccessAnswered},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			m, up, _ := newTargetTest(t, c.sc)
			r := hookAccess(m)
			startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
			if res := up.waitRes(t, "r1"); res["ok"] != false {
				t.Fatalf("res = %v", res)
			}
			got := r.wait(t, AccessRequest, c.want, AccessEnded)
			if got[1].Join || got[1].Win != 18 || got[1].SessionID != "s_1" {
				t.Fatalf("outcome = %+v", got[1])
			}
		})
	}
	t.Run("locked after Allow", func(t *testing.T) {
		m, up, l := newTargetTest(t, unanswered)
		r := hookAccess(m)
		startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
		h := waitPrompt(t, l.fakeLauncher, 1)
		l.setLocked(18, true)
		allow(h)
		wantLockedRefusal(t, up.waitRes(t, "r1"), false)
		r.wait(t, AccessRequest, AccessAnswered, AccessEnded)
	})
	t.Run("the opener left during the prompt", func(t *testing.T) {
		m, up, l := newTargetTest(t, unanswered)
		r := hookAccess(m)
		startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
		h := waitPrompt(t, l.fakeLauncher, 1)
		r.wait(t, AccessRequest)
		sendLeave(t, m, "l1", "s_1", "p1")
		up.waitRes(t, "l1")
		allow(h)
		wantOK(t, up.waitRes(t, "r1"), "granted")
		r.wait(t, AccessRequest, AccessNow, AccessAnswered, AccessClosed)
	})
}

func TestAccessOfNoPromptStart(t *testing.T) {
	m, up, _ := newTargetTest(t, grantedNoPrompt)
	r := hookAccess(m)
	startT(t, m, "r1", "s_1", "no_prompt", tgt("1002", 18))
	up.waitRes(t, "r1")
	got := r.wait(t, AccessConnected)
	if got[0].Win != 18 || !reflect.DeepEqual(opNames(got[0].Operators), []string{"Ivan Petrov"}) {
		t.Fatalf("connected = %+v", got[0])
	}

	lm, lup, ll := newLogonTest(t, grantedNoPrompt)
	lr := hookAccess(lm)
	ll.setUsers()
	startLogon(t, lm, "r1", "s_1", "no_prompt", nil)
	lup.waitRes(t, "r1")
	if got := lr.wait(t, AccessConnected); got[0].Win != 3 {
		t.Fatalf("logon start = %+v", got[0])
	}
}

func TestAccessOfAJoin(t *testing.T) {
	// after: the events of the start and then these of the join
	after := func(t *testing.T, r *accessRec, want ...AccessKind) []Access {
		t.Helper()
		return r.wait(t, append([]AccessKind{AccessRequest, AccessAnswered, AccessConnected}, want...)...)[3:]
	}
	anna := AccessOperator{Name: "Anna Smirnova", Kind: "ai"}
	t.Run("granted", func(t *testing.T) {
		m, up, _, r, _ := activeTarget(t, granted)
		sendJoin(t, m, "j2", "s_1", "ask", "p2", anna.Name, anna.Kind)
		if res := up.waitRes(t, "j2"); res["ok"] != true {
			t.Fatalf("join = %v", res)
		}
		got := after(t, r, AccessRequest, AccessAnswered, AccessConnected, AccessClosed)
		if !got[1].Join {
			t.Fatalf("answered = %+v", got[1])
		}
		req := got[0]
		if !req.Join || req.Operator != anna || req.Purpose != "second pair of eyes" || req.Win != 18 || req.Until.IsZero() {
			t.Fatalf("request = %+v", req)
		}
		c := got[2]
		if c.Operator != anna || !reflect.DeepEqual(c.Operators, []AccessOperator{{Name: "Ivan Petrov", Kind: "manual"}, anna}) {
			t.Fatalf("connected = %+v", c)
		}
		if !got[3].Join {
			t.Fatalf("closed = %+v", got[3])
		}
	})
	for _, c := range []struct {
		name, answer string
		silent       bool
		want         AccessKind
	}{
		{"denied", "denied", false, AccessRefused},
		{"helper timeout", "timeout", false, AccessTimeout},
		{"service timer", "", true, AccessTimeout},
	} {
		t.Run(c.name, func(t *testing.T) {
			m, up, _, r, h := activeTarget(t, granted)
			h.sc.consent, h.sc.noConsent = c.answer, c.silent
			sendJoin(t, m, "j2", "s_1", "ask", "p2", anna.Name, anna.Kind)
			up.waitRes(t, "j2")
			got := after(t, r, AccessRequest, c.want, AccessClosed)
			if !got[1].Join || !got[2].Join {
				t.Fatalf("outcome = %+v", got[1:])
			}
		})
	}
	t.Run("locked after Allow", func(t *testing.T) {
		m, up, l, r, h := activeTarget(t, granted)
		h.sc.noConsent = true
		sendJoin(t, m, "j2", "s_1", "ask", "p2", anna.Name, anna.Kind)
		waitPrompt(t, l.fakeLauncher, 2)
		l.setLocked(18, true)
		allow(h)
		if res := up.waitRes(t, "j2"); res["ok"] != false {
			t.Fatalf("join = %v", res)
		}
		after(t, r, AccessRequest, AccessAnswered, AccessClosed)
	})
	t.Run("indicator not shown", func(t *testing.T) {
		m, up, _, r, h := activeTarget(t, granted)
		h.sc.indicator = ""
		sendJoin(t, m, "j2", "s_1", "ask", "p2", anna.Name, anna.Kind)
		if res := up.waitRes(t, "j2"); res["error"] != "helper_failed" {
			t.Fatalf("join = %v", res)
		}
		// closed before the relabel, and once more when the join returns
		got := after(t, r, AccessRequest, AccessAnswered, AccessNow, AccessClosed, AccessClosed)
		if names := opNames(got[2].Operators); !reflect.DeepEqual(names, []string{"Ivan Petrov"}) {
			t.Fatalf("now = %+v", got[2])
		}
	})
}

func TestAccessOfASessionThatEndsDuringThePrompt(t *testing.T) {
	t.Run("start", func(t *testing.T) {
		m, up, l := newTargetTest(t, unanswered)
		r := hookAccess(m)
		startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
		waitPrompt(t, l.fakeLauncher, 1)
		r.wait(t, AccessRequest) // told after the prompt is sent: an end before that says nothing
		m.Shutdown("client_abort")
		up.waitRes(t, "r1")
		waitIdle(t, m)
		r.wait(t, AccessRequest, AccessEnded)
		time.Sleep(100 * time.Millisecond) // nothing may follow the end
		r.wait(t, AccessRequest, AccessEnded)
	})
	t.Run("join", func(t *testing.T) {
		m, up, l, r, h := activeTarget(t, granted)
		h.sc.noConsent = true
		sendJoin(t, m, "j2", "s_1", "ask", "p2", "Anna Smirnova", "manual")
		waitPrompt(t, l.fakeLauncher, 2)
		r.wait(t, AccessRequest, AccessAnswered, AccessConnected, AccessRequest)
		h.push(map[string]any{"t": "abort"})
		up.waitRes(t, "j2")
		waitIdle(t, m)
		want := []AccessKind{AccessRequest, AccessAnswered, AccessConnected, AccessRequest, AccessEnded}
		r.wait(t, want...)
		time.Sleep(100 * time.Millisecond) // neither a timeout nor a closed after the end
		r.wait(t, want...)
	})
}

// start() and end() run on different goroutines: "connected" must never follow "ended".
func TestAccessEndedIsLast(t *testing.T) {
	for i := range 100 {
		m, up, l := newTargetTest(t, unanswered)
		r := hookAccess(m)
		startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
		h := waitPrompt(t, l.fakeLauncher, 1)
		done := make(chan struct{})
		go func() {
			defer close(done)
			for !h.hasSent("indicator_show") && !h.isClosed() {
				time.Sleep(20 * time.Microsecond)
			}
			time.Sleep(time.Duration(i%10) * 20 * time.Microsecond) // moves the abort across the activation
			m.Shutdown("client_abort")
		}()
		allow(h)
		<-done
		up.waitRes(t, "r1")
		waitIdle(t, m)
		got := r.kinds()
		if len(got) < 2 || got[len(got)-1] != AccessEnded {
			t.Fatalf("round %d: kinds = %v, want ended last", i, got)
		}
		m.Close()
	}
}

func TestAccessFollowsTheConsole(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	r := hookAccess(m)
	l.setUsers(lw(2, "1003", `EXAMPLE\bob`, winusers.StateDisconnected, false))
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	up.waitRes(t, "r1")
	r.wait(t, AccessConnected)
	l.setUsers(lw(2, "1003", `EXAMPLE\bob`, winusers.StateActive, false))
	l.setConsole(2, true)
	m.SessionEvent(EvConnect, 2)
	got := r.wait(t, AccessConnected, AccessNow)
	if got[0].Win != 3 || got[1].Win != 2 || got[1].SessionID != "s_1" ||
		!reflect.DeepEqual(opNames(got[1].Operators), []string{"Ivan Petrov"}) {
		t.Fatalf("events = %+v", got)
	}
}

func TestAccessNotToldOfALeaveWhileMoving(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	r := hookAccess(m)
	l.setUsers()
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	up.waitRes(t, "r1")
	r.wait(t, AccessConnected)
	l.setConsole(3, false) // no console to go to yet: the session stays on the move
	m.SessionEvent(EvLogoff, 3)
	sendLeave(t, m, "l1", "s_1", "p1")
	up.waitRes(t, "l1")
	r.wait(t, AccessConnected)
	l.setConsole(2, true)
	got := r.wait(t, AccessConnected, AccessNow)
	if got[1].Win != 2 || len(got[1].Operators) != 0 {
		t.Fatalf("now = %+v", got[1])
	}
}

func TestAccessAfterALeave(t *testing.T) {
	m, up, _, r, _ := activeTarget(t, granted)
	sendJoin(t, m, "j2", "s_1", "ask", "p2", "Anna Smirnova", "manual")
	up.waitRes(t, "j2")
	before := []AccessKind{AccessRequest, AccessAnswered, AccessConnected, AccessRequest, AccessAnswered, AccessConnected, AccessClosed}
	r.wait(t, before...)
	sendLeave(t, m, "l1", "s_1", "p1")
	up.waitRes(t, "l1")
	got := r.wait(t, append(before, AccessNow)...)
	if now := got[7]; now.Win != 18 || !reflect.DeepEqual(opNames(now.Operators), []string{"Anna Smirnova"}) {
		t.Fatalf("now = %+v", now)
	}
	if names := opNames(got[5].Operators); !reflect.DeepEqual(names, []string{"Ivan Petrov", "Anna Smirnova"}) {
		t.Fatalf("the earlier event was changed by the leave: %v", names)
	}
}

func TestAccessNamesThePinnedWindowsSession(t *testing.T) {
	m, up, _ := newTargetTest(t, granted)
	r := hookAccess(m)
	startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
	wantOK(t, up.waitRes(t, "r1"), "granted")
	r.wait(t, AccessRequest, AccessAnswered, AccessConnected)
	startT(t, m, "r2", "s_2", "ask", tgt("1001", 9))
	wantOK(t, up.waitRes(t, "r2"), "granted")
	got := r.wait(t, AccessRequest, AccessAnswered, AccessConnected, AccessRequest, AccessAnswered, AccessConnected)
	for i, a := range got {
		sid, win := "s_1", uint32(18)
		if i > 2 {
			sid, win = "s_2", 9
		}
		if a.SessionID != sid || a.Win != win {
			t.Fatalf("event %d = %+v, want %s in %d", i, a, sid, win)
		}
	}
}

func TestAccessNothingWithoutAPin(t *testing.T) {
	// the control: the same hook on a pinned session does hear of it
	pm, pup, _ := newTargetTest(t, granted)
	pr := hookAccess(pm)
	startT(t, pm, "r1", "s_1", "ask", tgt("1002", 18))
	wantOK(t, pup.waitRes(t, "r1"), "granted")
	pr.wait(t, AccessRequest, AccessAnswered, AccessConnected)

	plain, up, _ := newTest(t, granted)
	quick, qup, _, _ := newQuick(t, granted)
	for name, c := range map[string]struct {
		m  *Manager
		up *fakeUp
	}{"plain launcher": {plain, up}, "quick": {quick, qup}} {
		r := hookAccess(c.m)
		c.m.OnMessage(startMsg(t, "r1", "s_1", "ask"))
		wantOK(t, c.up.waitRes(t, "r1"), "granted")
		c.m.Shutdown("client_abort")
		waitIdle(t, c.m)
		if got := r.all(); len(got) != 0 {
			t.Fatalf("%s: %+v", name, got)
		}
	}
}
