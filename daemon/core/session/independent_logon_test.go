// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"encoding/json"
	"sync"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// Independent checks of the logon-screen design (feature logon_screen), written from the design and PROTOCOL.md.
// Only fakes_test.go / target_spec_test.go helpers are used, plus the types below (all prefixed ind).

type indConsole struct {
	*fakeTL
	cmu sync.Mutex
	id  uint32
	ok  bool
}

func (l *indConsole) ConsoleSession() (uint32, bool) {
	l.cmu.Lock()
	defer l.cmu.Unlock()
	return l.id, l.ok
}

func (l *indConsole) console(id uint32, ok bool) { l.cmu.Lock(); l.id, l.ok = id, ok; l.cmu.Unlock() }

func (l *indConsole) users(us ...winusers.User) {
	l.tmu.Lock()
	l.users_(us)
	l.tmu.Unlock()
}

func (l *indConsole) users_(us []winusers.User) {
	l.fakeTL.users = us
	l.fakeTL.tokens = map[uint32]string{}
	for _, u := range us {
		l.fakeTL.tokens[u.WinSession] = u.SID
	}
}

func (l *indConsole) gone(win uint32) { l.tmu.Lock(); l.fakeTL.gone[win] = true; l.tmu.Unlock() }

func (l *indConsole) launched() []uint32 { return l.wins() }

func indUser(win uint32, tail, state string, locked bool) winusers.User {
	u := wu(win, tail, `EXAMPLE\u`+tail, state)
	u.Locked = locked
	return u
}

func indMgr(t *testing.T, sc ...script) (*Manager, *fakeUp, *indConsole) {
	t.Helper()
	up := newFakeUp()
	tl := &fakeTL{fakeLauncher: &fakeLauncher{scripts: sc}, gone: map[uint32]bool{}, tokens: map[uint32]string{}}
	l := &indConsole{fakeTL: tl, id: 3, ok: true}
	to := testTimeouts
	to.FollowPoll = 20 * time.Millisecond
	to.FollowWait = 500 * time.Millisecond
	m := New(up, l, to, t.Logf)
	t.Cleanup(m.Close)
	return m, up, l
}

func indStart(t *testing.T, m *Manager, id, sid, mode string, logon bool, target map[string]any) {
	t.Helper()
	f := map[string]any{"t": "session_start", "id": id, "session_id": sid, "kind": "manual", "mode": mode,
		"participant_id": "p1", "operator": map[string]any{"name": "Ivan Petrov"}, "purpose": "x", "consent_timeout_s": 1}
	if logon {
		f["logon"] = true
	}
	if target != nil {
		f["target"] = target
	}
	m.OnMessage(msg(t, f))
}

func indTargets(up *fakeUp) []map[string]any {
	up.mu.Lock()
	defer up.mu.Unlock()
	var out []map[string]any
	for _, m := range up.msgs {
		if m["t"] == "session_target" {
			out = append(out, m)
		}
	}
	return out
}

func indWaitTarget(t *testing.T, up *fakeUp, win uint32, screen string) map[string]any {
	t.Helper()
	var got map[string]any
	waitFor(t, 3*time.Second, "session_target win/screen", func() bool {
		for _, m := range indTargets(up) {
			tg, _ := m["target"].(map[string]any)
			if tg != nil && tg["win_session"] == float64(win) && m["screen"] == screen {
				got = m
				return true
			}
		}
		return false
	})
	return got
}

func indEnded(t *testing.T, up *fakeUp) map[string]any {
	t.Helper()
	var got map[string]any
	waitFor(t, 3*time.Second, "session_ended", func() bool {
		got = up.find(func(m map[string]any) bool { return m["t"] == "session_ended" })
		return got != nil
	})
	return got
}

func indNoEnd(t *testing.T, up *fakeUp, d time.Duration) {
	t.Helper()
	time.Sleep(d)
	if e := up.find(func(m map[string]any) bool { return m["t"] == "session_ended" }); e != nil {
		t.Fatalf("session ended unexpectedly: %v", e)
	}
}

func indPins(l *indConsole) []string {
	l.tmu.Lock()
	defer l.tmu.Unlock()
	return append([]string(nil), l.pins...)
}

func indInputs(h *fakeHelper) [][]map[string]any {
	h.mu.Lock()
	defer h.mu.Unlock()
	var out [][]map[string]any
	for _, m := range h.sent {
		if m["t"] != "input" {
			continue
		}
		var evs []map[string]any
		b, _ := json.Marshal(m["ev"])
		_ = json.Unmarshal(b, &evs)
		out = append(out, evs)
	}
	return out
}

func indInput(t *testing.T, m *Manager, sid string, ev ...map[string]any) {
	t.Helper()
	m.OnMessage(msg(t, map[string]any{"t": "input", "session_id": sid, "ev": ev}))
}

func TestIndRuleFNoLogonRefusesDisconnected(t *testing.T) {
	m, up, l := indMgr(t, grantedNoPrompt)
	l.users(indUser(21, "1003", winusers.StateDisconnected, false))
	indStart(t, m, "r1", "s_1", "no_prompt", false, tgt("1003", 21))
	res := up.waitRes(t, "r1")
	if res["ok"] != false || res["error"] != "user_not_active" || res["reason"] != "disconnected" {
		t.Fatalf("res = %v", res)
	}
	if len(l.launched()) != 0 {
		t.Fatalf("a helper was launched: %v", l.launched())
	}
}

func TestIndLogonConsoleFallbackNeverPinsDisconnected(t *testing.T) {
	m, up, l := indMgr(t, grantedNoPrompt)
	l.users(indUser(21, "1003", winusers.StateDisconnected, false))
	indStart(t, m, "r1", "s_1", "no_prompt", true, nil)
	res := up.waitRes(t, "r1")
	if res["ok"] != true || res["screen"] != "logon" {
		t.Fatalf("res = %v", res)
	}
	tg := resTarget(t, res)
	if tg["win_session"] != float64(3) || tg["sid"] != nil || tg["login"] != nil {
		t.Fatalf("target = %v", tg)
	}
	if got := l.launched(); len(got) != 1 || got[0] != 3 {
		t.Fatalf("launches = %v, want the console only", got)
	}
	if pins := indPins(l); len(pins) != 1 || pins[0] != "" {
		t.Fatalf("pins = %q, want a logon-screen pin", pins)
	}
	// session_target follows the answer with the same facts
	st := indWaitTarget(t, up, 3, "logon")
	if st["session_id"] != "s_1" {
		t.Fatalf("session_target = %v", st)
	}
}

func TestIndLogonStartLockedConsoleUserIsPinned(t *testing.T) {
	m, up, l := indMgr(t, script{indicator: "yes", helloDesktop: "winlogon", reportsDesktop: true})
	l.console(2, true)
	l.users(indUser(2, "1001", winusers.StateActive, true))
	indStart(t, m, "r1", "s_1", "no_prompt", true, nil)
	res := up.waitRes(t, "r1")
	if res["ok"] != true || res["screen"] != "locked" {
		t.Fatalf("res = %v", res)
	}
	if tg := resTarget(t, res); tg["sid"] != tsid+"1001" || tg["win_session"] != float64(2) {
		t.Fatalf("target = %v", tg)
	}
}

func TestIndNoFollowWithoutLogon(t *testing.T) {
	m, up, l := indMgr(t, grantedNoPrompt)
	l.console(2, true)
	l.users(indUser(2, "1001", winusers.StateActive, false))
	indStart(t, m, "r1", "s_1", "no_prompt", false, tgt("1001", 2))
	if res := up.waitRes(t, "r1"); res["ok"] != true {
		t.Fatalf("res = %v", res)
	}
	l.users()
	l.gone(2)
	l.console(0, false)
	m.SessionEvent(EvLogoff, 2)
	if e := indEnded(t, up); e["by"] != "user_logoff" {
		t.Fatalf("ended = %v", e)
	}
	for _, st := range indTargets(up) {
		if tg, _ := st["target"].(map[string]any); tg != nil && tg["win_session"] != float64(2) {
			t.Fatalf("a session that does not follow was relocated: %v", st)
		}
	}
}

func TestIndFollowLogon(t *testing.T) {
	m, up, l := indMgr(t, grantedNoPrompt)
	l.users()
	indStart(t, m, "r1", "s_1", "no_prompt", true, nil)
	up.waitRes(t, "r1")
	indWaitTarget(t, up, 3, "logon")
	m.SessionEvent(EvLogon, 3)
	l.users(indUser(3, "1001", winusers.StateActive, false))
	st := indWaitTarget(t, up, 3, "desktop")
	tg := st["target"].(map[string]any)
	if tg["sid"] != tsid+"1001" || tg["login"] != `EXAMPLE\u`+"1001" {
		t.Fatalf("session_target = %v", st)
	}
	indNoEnd(t, up, 100*time.Millisecond)
}

func TestIndFollowLogoffRelocatesToLogon(t *testing.T) {
	m, up, l := indMgr(t, grantedNoPrompt)
	l.console(2, true)
	l.users(indUser(2, "1001", winusers.StateActive, true))
	indStart(t, m, "r1", "s_1", "no_prompt", true, nil)
	up.waitRes(t, "r1")
	l.users()
	l.gone(2)
	l.console(0, false) // transition
	m.SessionEvent(EvLogoff, 2)
	indNoEnd(t, up, 100*time.Millisecond)
	l.console(8, true)
	st := indWaitTarget(t, up, 8, "logon")
	if tg := st["target"].(map[string]any); tg["sid"] != nil {
		t.Fatalf("session_target = %v", st)
	}
	indNoEnd(t, up, 50*time.Millisecond)
}

func TestIndFollowConnectOfAnotherSessionRelocates(t *testing.T) {
	m, up, l := indMgr(t, grantedNoPrompt)
	l.users(indUser(2, "1003", winusers.StateDisconnected, false))
	indStart(t, m, "r1", "s_1", "no_prompt", true, nil)
	up.waitRes(t, "r1")
	l.users(indUser(2, "1003", winusers.StateActive, false))
	l.console(2, true)
	m.SessionEvent(EvConnect, 2)
	st := indWaitTarget(t, up, 2, "desktop")
	if tg := st["target"].(map[string]any); tg["sid"] != tsid+"1003" {
		t.Fatalf("session_target = %v", st)
	}
}

func TestIndFollowRelocateTimeoutEnds(t *testing.T) {
	m, up, l := indMgr(t, grantedNoPrompt)
	l.console(2, true)
	l.users(indUser(2, "1001", winusers.StateActive, true))
	indStart(t, m, "r1", "s_1", "no_prompt", true, nil)
	up.waitRes(t, "r1")
	l.users()
	l.gone(2)
	l.console(0, false) // never comes back
	m.SessionEvent(EvLogoff, 2)
	if e := indEnded(t, up); e["by"] != "user_logoff" {
		t.Fatalf("ended = %v", e)
	}
}

func TestIndFollowRDSBystanderRule(t *testing.T) {
	m, up, l := indMgr(t, grantedNoPrompt)
	l.console(3, true)
	l.users(indUser(3, "1002", winusers.StateActive, false), indUser(9, "1001", winusers.StateActive, false))
	indStart(t, m, "r1", "s_1", "no_prompt", true, tgt("1001", 9))
	if res := up.waitRes(t, "r1"); res["ok"] != true {
		t.Fatalf("res = %v", res)
	}
	// RDS user logs off while a bystander sits at the console: never land in his session
	l.users(indUser(3, "1002", winusers.StateActive, false))
	l.gone(9)
	m.SessionEvent(EvLogoff, 9)
	if e := indEnded(t, up); e["by"] != "user_logoff" {
		t.Fatalf("ended = %v", e)
	}
	for _, w := range l.launched() {
		if w == 3 {
			t.Fatalf("launched into the bystander's session: %v", l.launched())
		}
	}
}

func TestIndFollowClashTargetTaken(t *testing.T) {
	m, up, l := indMgr(t, grantedNoPrompt)
	l.console(3, true)
	l.users(indUser(7, "1001", winusers.StateActive, false))
	indStart(t, m, "rA", "s_a", "no_prompt", false, tgt("1001", 7))
	if res := up.waitRes(t, "rA"); res["ok"] != true {
		t.Fatalf("A: %v", res)
	}
	indStart(t, m, "rB", "s_b", "no_prompt", true, nil)
	if res := up.waitRes(t, "rB"); res["ok"] != true {
		t.Fatalf("B: %v", res)
	}
	l.console(7, true) // B's console becomes the session A holds
	e := indEnded(t, up)
	if e["session_id"] != "s_b" || e["by"] != "user_logoff" || e["detail"] != "target_taken" {
		t.Fatalf("ended = %v", e)
	}
}

func TestIndSASStrippedAndConsoleOnly(t *testing.T) {
	m, up, l := indMgr(t, grantedNoPrompt)
	l.users()
	var mu sync.Mutex
	calls := 0
	m.SetSAS(func() error { mu.Lock(); calls++; mu.Unlock(); return nil })
	indStart(t, m, "r1", "s_1", "no_prompt", true, nil)
	up.waitRes(t, "r1")
	h := l.helper(0)
	indInput(t, m, "s_1", map[string]any{"k": "sas"}, map[string]any{"k": "text", "s": "pw"})
	waitFor(t, 2*time.Second, "text reaches the helper", func() bool { return len(indInputs(h)) >= 1 })
	for _, evs := range indInputs(h) {
		for _, e := range evs {
			if e["k"] == "sas" {
				t.Fatalf("sas reached the helper: %v", evs)
			}
		}
	}
	waitFor(t, 2*time.Second, "SendSAS called", func() bool { mu.Lock(); defer mu.Unlock(); return calls == 1 })
}

func TestIndSASNotForNonConsole(t *testing.T) {
	m, up, l := indMgr(t, grantedNoPrompt)
	l.console(3, true)
	l.users(indUser(3, "1002", winusers.StateActive, false), indUser(9, "1001", winusers.StateActive, false))
	calls := 0
	m.SetSAS(func() error { calls++; return nil })
	indStart(t, m, "r1", "s_1", "no_prompt", false, tgt("1001", 9))
	up.waitRes(t, "r1")
	indInput(t, m, "s_1", map[string]any{"k": "sas"})
	waitFor(t, 2*time.Second, "an error", func() bool {
		return up.find(func(m map[string]any) bool { return m["t"] == "error" }) != nil
	})
	if calls != 0 {
		t.Fatalf("SendSAS called %d times for a non-console session", calls)
	}
}
