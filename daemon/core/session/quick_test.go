// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"strings"
	"sync"
	"testing"
	"time"
)

// Quick-support policy (SetQuick): one session_start per process lifetime, exec as the process itself and
// never run_as=system, the end callback.

type endLog struct {
	mu  sync.Mutex
	bys []string
}

func (e *endLog) add(by string) { e.mu.Lock(); e.bys = append(e.bys, by); e.mu.Unlock() }
func (e *endLog) get() []string {
	e.mu.Lock()
	defer e.mu.Unlock()
	return append([]string(nil), e.bys...)
}

func newQuick(t *testing.T, sc ...script) (*Manager, *fakeUp, *fakeLauncher, *endLog) {
	t.Helper()
	m, up, l := newTest(t, sc...)
	el := &endLog{}
	m.SetQuick(el.add)
	return m, up, l, el
}

var grantedNoPrompt = script{indicator: "yes"}

func startQuick(t *testing.T, m *Manager, up *fakeUp, id, sid string) map[string]any {
	t.Helper()
	m.OnMessage(startMsg(t, id, sid, "no_prompt"))
	return up.waitRes(t, id)
}

func TestQuickAcceptsExactlyOneSessionStart(t *testing.T) {
	m, up, l, _ := newQuick(t, grantedNoPrompt)
	if res := startQuick(t, m, up, "r1", "s_1"); res["ok"] != true {
		t.Fatalf("first start = %v", res)
	}
	// busy while it runs
	if res := startQuick(t, m, up, "r2", "s_2"); res["ok"] != false || res["error"] != "busy" {
		t.Fatalf("second start during the session = %v", res)
	}
	// and still busy after it ended: the process serves one session in its lifetime
	m.OnMessage(msg(t, map[string]any{"t": "session_stop", "session_id": "s_1", "reason": "close"}))
	waitFor(t, time.Second, "stop", func() bool { return !m.Active() })
	if res := startQuick(t, m, up, "r3", "s_3"); res["ok"] != false || res["error"] != "busy" {
		t.Fatalf("start after the session ended = %v, want busy", res)
	}
	if l.launches() != 1 {
		t.Fatalf("%d helpers launched, want 1", l.launches())
	}
}

func TestNonQuickManagerAllowsASecondStart(t *testing.T) {
	m, up, _ := newTest(t, grantedNoPrompt)
	startQuick(t, m, up, "r1", "s_1")
	m.OnMessage(msg(t, map[string]any{"t": "session_stop", "session_id": "s_1", "reason": "close"}))
	waitFor(t, time.Second, "stop", func() bool { return !m.Active() })
	if res := startQuick(t, m, up, "r2", "s_2"); res["ok"] != true {
		t.Fatalf("service manager refused a 2nd start: %v", res)
	}
}

// A failed first open (indicator not confirmed) still spends the one start: a quick PC never retries.
func TestQuickFailedOpenSpendsTheStart(t *testing.T) {
	m, up, l, _ := newQuick(t, script{indicator: "no"}, grantedNoPrompt)
	if res := startQuick(t, m, up, "r1", "s_1"); res["ok"] != false || res["error"] != "helper_failed" {
		t.Fatalf("first start = %v", res)
	}
	waitFor(t, time.Second, "torn down", func() bool { return !m.Active() })
	if res := startQuick(t, m, up, "r2", "s_2"); res["ok"] != false || res["error"] != "busy" {
		t.Fatalf("retry after a failed open = %v, want busy", res)
	}
	if l.launches() != 1 {
		t.Fatalf("%d helpers launched", l.launches())
	}
}

func TestQuickAllowsJoinsOnTheSession(t *testing.T) {
	m, up, l, _ := newQuick(t, script{consent: "granted", indicator: "yes"})
	startWith(t, m, "r1", "s_1", "no_prompt", "p1", "Anna Operator")
	if res := up.waitRes(t, "r1"); res["ok"] != true {
		t.Fatalf("start = %v", res)
	}
	h := l.helper(0)
	sendJoin(t, m, "j1", "s_1", "ask", "p2", "Boris Second", "manual")
	if res := up.waitRes(t, "j1"); res["ok"] != true {
		t.Fatalf("join = %v", res)
	}
	if !h.hasSent("consent_request") {
		t.Fatal("a joiner on a quick session was not asked")
	}
	names := m.OperatorNames()
	if len(names) != 2 || names[0] != "Anna Operator" || names[1] != "Boris Second" {
		t.Fatalf("OperatorNames = %v", names)
	}
}

func TestQuickJoinIsAskedEvenWhenTheRelaySendsNoPrompt(t *testing.T) {
	m, up, l, _ := newQuick(t, script{consent: "granted", indicator: "yes"})
	startWith(t, m, "r1", "s_1", "no_prompt", "p1", "Anna Operator")
	if res := up.waitRes(t, "r1"); res["ok"] != true {
		t.Fatalf("start = %v", res)
	}
	h := l.helper(0)
	sendJoin(t, m, "j1", "s_1", "no_prompt", "p2", "Boris Second", "manual")
	if res := up.waitRes(t, "j1"); res["ok"] != true {
		t.Fatalf("join = %v", res)
	}
	if !h.hasSent("consent_request") {
		t.Fatal("a joiner with mode no_prompt was not asked on a quick session")
	}
}

// startKind opens a session of the given kind (startWith always opens a manual one).
func startKind(t *testing.T, m *Manager, id, sid, mode, pid, name, kind string) {
	t.Helper()
	m.OnMessage(msg(t, map[string]any{"t": "session_start", "id": id, "session_id": sid, "kind": kind, "mode": mode,
		"participant_id": pid, "operator": map[string]any{"name": name}, "purpose": "printer", "consent_timeout_s": 1}))
}

// The opener's own second place (the viewer of its AI place, a manual one) is not asked again: the user consented to it.
func TestQuickJoinOfTheOpenersOtherKindIsNotAsked(t *testing.T) {
	m, up, l, _ := newQuick(t, script{consent: "granted", indicator: "yes"})
	startKind(t, m, "r1", "s_1", "no_prompt", "p1", "Anna Operator", "ai")
	if res := up.waitRes(t, "r1"); res["ok"] != true {
		t.Fatalf("start = %v", res)
	}
	h := l.helper(0)
	sendJoin(t, m, "j1", "s_1", "no_prompt", "p2", "Anna Operator", "manual")
	if res := up.waitRes(t, "j1"); res["ok"] != true || res["consent"] != "not_required" {
		t.Fatalf("join = %v", res)
	}
	if h.hasSent("consent_request") {
		t.Fatal("the opener's second place was asked again")
	}
}

// Negative: the same name as a joiner who was asked, the same kind as the opener's place, or a session not started
// no_prompt: still asked.
func TestQuickSameNameJoinerIsStillAsked(t *testing.T) {
	cases := []struct{ name, openMode, openKind, joinKind string }{
		{"same kind as the opener", "no_prompt", "ai", "ai"},
		{"opener started ask", "ask", "ai", "manual"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			m, up, l, _ := newQuick(t, script{consent: "granted", indicator: "yes"})
			startKind(t, m, "r1", "s_1", c.openMode, "p1", "Anna Operator", c.openKind)
			if res := up.waitRes(t, "r1"); res["ok"] != true {
				t.Fatalf("start = %v", res)
			}
			h := l.helper(0)
			sendJoin(t, m, "j1", "s_1", "no_prompt", "p2", "Anna Operator", c.joinKind)
			if res := up.waitRes(t, "j1"); res["ok"] != true || res["consent"] != "granted" {
				t.Fatalf("join = %v", res)
			}
			if !h.hasSent("consent_request") {
				t.Fatal("the joiner was not asked")
			}
		})
	}
	// a joined name (asked, granted) that is not the opener's does not open the exception for a later same-name join
	t.Run("joiner who was asked", func(t *testing.T) {
		m, up, l, _ := newQuick(t, script{consent: "granted", indicator: "yes"})
		startKind(t, m, "r1", "s_1", "no_prompt", "p1", "Anna Operator", "ai")
		up.waitRes(t, "r1")
		h := l.helper(0)
		sendJoin(t, m, "j1", "s_1", "no_prompt", "p2", "Boris Second", "ai")
		if res := up.waitRes(t, "j1"); res["ok"] != true {
			t.Fatalf("join = %v", res)
		}
		n := countSent(h, "consent_request")
		sendJoin(t, m, "j2", "s_1", "no_prompt", "p3", "Boris Second", "manual")
		if res := up.waitRes(t, "j2"); res["ok"] != true {
			t.Fatalf("join 2 = %v", res)
		}
		if countSent(h, "consent_request") != n+1 {
			t.Fatal("a same-name joiner who was asked before was not asked again")
		}
	})
}

func TestQuickExecRefusesSystemAndRunsUserOrDefault(t *testing.T) {
	m, up, _, _ := newQuick(t, grantedNoPrompt)
	startQuick(t, m, up, "r1", "s_1")

	m.OnMessage(msg(t, map[string]any{"t": "exec", "id": "e1", "session_id": "s_1", "command": "echo MUST-NOT-RUN", "run_as": "system", "timeout_s": 10}))
	r := up.waitRes(t, "e1")
	e, _ := r["error"].(string)
	if r["ok"] != false || !strings.HasPrefix(e, "bad_request") || !strings.Contains(e, "run_as=system") || !strings.Contains(e, "quick") {
		t.Fatalf("system exec = %v", r)
	}
	if _, has := r["stdout"]; has {
		t.Fatalf("the refused command produced output: %v", r)
	}

	for id, ra := range map[string]any{"e2": "user", "e3": nil, "e4": ""} {
		f := map[string]any{"t": "exec", "id": id, "session_id": "s_1", "command": "echo ok-" + id, "timeout_s": 10}
		if ra != nil {
			f["run_as"] = ra
		}
		m.OnMessage(msg(t, f))
		r := up.waitRes(t, id)
		if r["ok"] != true || !strings.Contains(r["stdout"].(string), "ok-"+id) {
			t.Fatalf("exec run_as=%v = %v", ra, r)
		}
	}
	// the refusal is not sticky and does not end the session
	if !m.Active() {
		t.Fatal("a refused exec ended the session")
	}
}

func TestQuickExecRefusalIsCaseExact(t *testing.T) {
	// "System" is not a wire value: ops.Normalize refuses it as bad_request too, never runs it
	m, up, _, _ := newQuick(t, grantedNoPrompt)
	startQuick(t, m, up, "r1", "s_1")
	m.OnMessage(msg(t, map[string]any{"t": "exec", "id": "e1", "session_id": "s_1", "command": "echo MUST-NOT-RUN", "run_as": "SYSTEM"}))
	r := up.waitRes(t, "e1")
	if r["ok"] != false {
		t.Fatalf("run_as=SYSTEM ran: %v", r)
	}
}

func TestQuickEndCallback(t *testing.T) {
	t.Run("client abort", func(t *testing.T) {
		m, up, l, el := newQuick(t, grantedNoPrompt)
		startQuick(t, m, up, "r1", "s_1")
		l.helper(0).push(map[string]any{"t": "abort"})
		waitFor(t, time.Second, "callback", func() bool { return len(el.get()) == 1 })
		if got := el.get(); got[0] != "client_abort" {
			t.Fatalf("by = %v", got)
		}
	})
	t.Run("relay session_stop", func(t *testing.T) {
		m, up, _, el := newQuick(t, grantedNoPrompt)
		startQuick(t, m, up, "r1", "s_1")
		m.OnMessage(msg(t, map[string]any{"t": "session_stop", "session_id": "s_1", "reason": "close"}))
		waitFor(t, time.Second, "callback", func() bool { return len(el.get()) == 1 })
		if got := el.get(); got[0] != "" {
			t.Fatalf("by = %q, want empty (relay-driven)", got[0])
		}
	})
	t.Run("tunnel lost", func(t *testing.T) {
		m, up, _, el := newQuick(t, grantedNoPrompt)
		startQuick(t, m, up, "r1", "s_1")
		m.OnDisconnected(nil)
		waitFor(t, time.Second, "callback", func() bool { return len(el.get()) == 1 })
		if got := el.get(); got[0] != "" {
			t.Fatalf("by = %q", got[0])
		}
	})
	t.Run("shutdown", func(t *testing.T) {
		m, up, _, el := newQuick(t, grantedNoPrompt)
		startQuick(t, m, up, "r1", "s_1")
		m.Shutdown("client_abort")
		if got := el.get(); len(got) != 1 || got[0] != "client_abort" {
			t.Fatalf("by = %v", got)
		}
		m.Shutdown("client_abort") // a second call has no session: no second callback
		if got := el.get(); len(got) != 1 {
			t.Fatalf("callback fired twice: %v", got)
		}
	})
	t.Run("no session no callback", func(t *testing.T) {
		m, _, _, el := newQuick(t, grantedNoPrompt)
		m.Shutdown("client_abort")
		m.OnDisconnected(nil)
		if got := el.get(); len(got) != 0 {
			t.Fatalf("callback without a session: %v", got)
		}
	})
}

func TestSetQuickNilCallbackIsFine(t *testing.T) {
	m, up, _ := newTest(t, grantedNoPrompt)
	m.SetQuick(nil)
	startQuick(t, m, up, "r1", "s_1")
	m.Shutdown("client_abort") // must not panic on the nil callback
}

func TestOperatorNames(t *testing.T) {
	m, up, _, _ := newQuick(t, grantedNoPrompt)
	if n := m.OperatorNames(); n != nil {
		t.Fatalf("names before a session: %v", n)
	}
	startQuick(t, m, up, "r1", "s_1")
	if n := m.OperatorNames(); len(n) != 1 || n[0] != "Ivan Petrov" {
		t.Fatalf("names = %v", n)
	}
	m.Shutdown("client_abort")
	if n := m.OperatorNames(); n != nil {
		t.Fatalf("names after the end: %v", n)
	}
}

// A refused start (indicator not confirmed) tells the quick callback so, apart from a tunnel loss ("").
func TestQuickRefusedStartCallbackName(t *testing.T) {
	m, up, _, el := newQuick(t, script{indicator: "no"})
	if res := startQuick(t, m, up, "r1", "s_1"); res["ok"] != false || res["error"] != "helper_failed" {
		t.Fatalf("start = %v", res)
	}
	waitFor(t, time.Second, "callback", func() bool { return len(el.get()) == 1 })
	if got := el.get(); got[0] != EndStartRefused {
		t.Fatalf("by = %q, want %q", got[0], EndStartRefused)
	}
}

// An Abort pressed right after the indicator confirmed (the window already shows "Прервать") is never
// lost: the session ends as client_abort whether it landed before or after start() marked it active.
func TestQuickAbortRightAfterIndicatorConfirmed(t *testing.T) {
	for i := 0; i < 20; i++ {
		m, up, l, el := newQuick(t, script{}) // indicator: silence, the test answers by hand
		m.OnMessage(startMsg(t, "r1", "s_1", "no_prompt"))
		waitFor(t, 2*time.Second, "indicator_show", func() bool { return l.helper(0) != nil && l.helper(0).hasSent("indicator_show") })
		h := l.helper(0)
		h.push(map[string]any{"t": "indicator_state", "shown": true})
		h.push(map[string]any{"t": "abort"})
		waitFor(t, 2*time.Second, "callback", func() bool { return len(el.get()) == 1 })
		if got := el.get(); got[0] != "client_abort" {
			t.Fatalf("run %d: by = %q, want client_abort", i, got[0])
		}
		waitFor(t, time.Second, "ended", func() bool { return !m.Active() })
		_ = up
	}
}

func countSent(h *fakeHelper, typ string) int {
	n := 0
	for _, x := range h.sentTypes() {
		if x == typ {
			n++
		}
	}
	return n
}

// On a quick PC the helper's pipe is inside the process: nothing is written to ask whether it is there.
func TestQuickDoesNotAskWhetherTheHelperIsThere(t *testing.T) {
	dir := t.TempDir()
	for name, quick := range map[string]bool{"quick": true, "service": false} {
		t.Run(name, func(t *testing.T) {
			m, up, l := newTest(t, grantedNoPrompt)
			if quick {
				m.SetQuick(func(string) {})
			}
			if res := startQuick(t, m, up, "r1", "s_1"); res["ok"] != true {
				t.Fatalf("start = %v", res)
			}
			m.OnMessage(msg(t, map[string]any{"t": "file_list", "id": "l1", "session_id": "s_1", "path": dir}))
			if res := up.waitRes(t, "l1"); res["ok"] != true {
				t.Fatalf("file_list = %v", res)
			}
			// the control: the service does ask, so the message is there to be seen
			if asked := l.helper(0).hasSent("still_there"); asked == quick {
				t.Errorf("still_there sent: %v", asked)
			}
		})
	}
}
