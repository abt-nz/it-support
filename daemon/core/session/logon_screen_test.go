// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"encoding/json"
	"errors"
	"reflect"
	"sync"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// The logon screen (feature logon_screen; PROTOCOL.md "Logon screen"): a `logon:true` start on the console's logon
// or lock screen, following the console, session_target, Ctrl+Alt+Del. fakeConsoleTL is a ConsoleLauncher over the
// package's fakeTL: a console id and a scripted list of users, moved by the tests like Windows moves them.

type fakeConsoleTL struct {
	*fakeTL
	cmu       sync.Mutex
	console   uint32
	consoleOK bool
}

func (l *fakeConsoleTL) ConsoleSession() (uint32, bool) {
	l.cmu.Lock()
	defer l.cmu.Unlock()
	return l.console, l.consoleOK
}

func (l *fakeConsoleTL) setConsole(id uint32, ok bool) {
	l.cmu.Lock()
	l.console, l.consoleOK = id, ok
	l.cmu.Unlock()
}

// setUsers replaces the PC's users; each active user's token is what the launcher's pin check sees.
func (l *fakeConsoleTL) setUsers(us ...winusers.User) {
	l.tmu.Lock()
	l.users = us
	l.tokens = map[uint32]string{}
	for _, u := range us {
		l.tokens[u.WinSession] = u.SID
	}
	l.tmu.Unlock()
}

var _ ConsoleLauncher = (*fakeConsoleTL)(nil)

// lw is a Windows session of the logon-screen tests.
func lw(win uint32, tail, login, state string, locked bool) winusers.User {
	u := wu(win, tail, login, state)
	u.Locked = locked
	return u
}

// logonTimeouts: a console poll every 20 ms, 600 ms to wait for a console after a logoff.
func logonTimeouts() Timeouts {
	t := testTimeouts
	t.FollowPoll = 20 * time.Millisecond
	t.FollowWait = 600 * time.Millisecond
	return t
}

func newLogonTest(t *testing.T, sc ...script) (*Manager, *fakeUp, *fakeConsoleTL) {
	t.Helper()
	up := newFakeUp()
	tl := &fakeTL{fakeLauncher: &fakeLauncher{scripts: sc}, defWin: 0, gone: map[uint32]bool{}, tokens: map[uint32]string{}}
	l := &fakeConsoleTL{fakeTL: tl, console: 3, consoleOK: true}
	m := New(up, l, logonTimeouts(), t.Logf)
	t.Cleanup(m.Close)
	return m, up, l
}

func startLogon(t *testing.T, m *Manager, id, sid, mode string, target map[string]any) {
	t.Helper()
	f := map[string]any{"t": "session_start", "id": id, "session_id": sid, "kind": "manual", "mode": mode, "logon": true,
		"participant_id": "p1", "operator": map[string]any{"name": "Ivan Petrov"}, "purpose": "no user", "consent_timeout_s": 1}
	if target != nil {
		f["target"] = target
	}
	m.OnMessage(msg(t, f))
}

// targets lists the session_target frames sent so far.
func (u *fakeUp) targets() []map[string]any {
	u.mu.Lock()
	defer u.mu.Unlock()
	var out []map[string]any
	for _, m := range u.msgs {
		if m["t"] == "session_target" {
			out = append(out, m)
		}
	}
	return out
}

func (u *fakeUp) lastTarget() map[string]any {
	ts := u.targets()
	if len(ts) == 0 {
		return nil
	}
	return ts[len(ts)-1]
}

func (u *fakeUp) ended() map[string]any {
	return u.find(func(m map[string]any) bool { return m["t"] == "session_ended" })
}

// waitTarget waits until a session_target with this window session and screen has been sent.
func waitTarget(t *testing.T, up *fakeUp, win uint32, screen string) map[string]any {
	t.Helper()
	var got map[string]any
	waitFor(t, 3*time.Second, "session_target win="+screen, func() bool {
		for _, m := range up.targets() {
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

func waitEnded(t *testing.T, up *fakeUp) map[string]any {
	t.Helper()
	var got map[string]any
	waitFor(t, 3*time.Second, "session_ended", func() bool {
		got = up.ended()
		return got != nil
	})
	return got
}

func waitLaunches(t *testing.T, l *fakeConsoleTL, n int) {
	t.Helper()
	waitFor(t, 3*time.Second, "helper launches", func() bool { return len(l.wins()) >= n })
}

func nullTarget(t *testing.T, res map[string]any, win uint32) {
	t.Helper()
	tg := resTarget(t, res)
	if tg["win_session"] != float64(win) || tg["sid"] != nil || tg["login"] != nil {
		t.Fatalf("target = %v, want win %d with sid/login null", tg, win)
	}
}

// ---- start ----

func TestLogonStartNobodyOpensTheConsoleLogonScreen(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setUsers() // nobody at all
	startLogon(t, m, "r1", "s_1", "ask", nil)
	res := up.waitRes(t, "r1")
	// logon:true is a no_prompt start whatever the mode said: nobody could answer a prompt
	if res["ok"] != true || res["consent"] != "not_required" || res["screen"] != "logon" {
		t.Fatalf("res = %v", res)
	}
	nullTarget(t, res, 3)
	if got := l.wins(); !reflect.DeepEqual(got, []uint32{3}) {
		t.Fatalf("launches = %v, want the console [3]", got)
	}
	if !reflect.DeepEqual(l.pins, []string{""}) {
		t.Fatalf("pins = %q, want one pin at the logon screen", l.pins)
	}
	if l.helper(0).hasSent("consent_request") {
		t.Fatal("a logon start must not ask")
	}
	// session_target follows the answer
	tg := waitTarget(t, up, 3, "logon")
	if tgt, _ := tg["target"].(map[string]any); tgt["sid"] != nil || tgt["login"] != nil || tg["session_id"] != "s_1" {
		t.Fatalf("session_target = %v", tg)
	}
}

func TestLogonStartOnlyDisconnectedUsersLandsOnTheConsole(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	// RVN-WS-236: the only user is disconnected; the console shows the logon screen of another session
	l.setUsers(lw(2, "1003", `EXAMPLE\bob`, winusers.StateDisconnected, false))
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	res := up.waitRes(t, "r1")
	if res["ok"] != true || res["screen"] != "logon" {
		t.Fatalf("res = %v", res)
	}
	nullTarget(t, res, 3)
	if got := l.wins(); !reflect.DeepEqual(got, []uint32{3}) {
		t.Fatalf("launches = %v: the disconnected session must never be pinned", got)
	}
}

func TestLogonStartLockedConsoleUserPinsThatUser(t *testing.T) {
	m, up, l := newLogonTest(t, script{indicator: "yes", helloDesktop: "winlogon", reportsDesktop: true})
	l.setConsole(2, true)
	l.setUsers(lw(2, "1001", `EXAMPLE\aaron`, winusers.StateActive, true))
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	res := up.waitRes(t, "r1")
	if res["ok"] != true || res["screen"] != "locked" {
		t.Fatalf("res = %v", res)
	}
	if tg := resTarget(t, res); tg["win_session"] != float64(2) || tg["sid"] != tsid+"1001" || tg["login"] != `EXAMPLE\aaron` {
		t.Fatalf("target = %v", tg)
	}
	if !reflect.DeepEqual(l.pins, []string{tsid + "1001"}) {
		t.Fatalf("pins = %q", l.pins)
	}
}

func TestLogonStartDisconnectedTargetFallsBackToTheConsole(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setUsers(lw(21, "1003", `EXAMPLE\bob`, winusers.StateDisconnected, false))
	startLogon(t, m, "r1", "s_1", "no_prompt", tgt("1003", 21))
	res := up.waitRes(t, "r1")
	if res["ok"] != true || res["screen"] != "logon" {
		t.Fatalf("res = %v", res)
	}
	nullTarget(t, res, 3)
}

func TestLogonStartActiveTargetKeepsTheTarget(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setUsers(lw(9, "1001", `EXAMPLE\aaron`, winusers.StateActive, false), lw(3, "1002", `EXAMPLE\alice`, winusers.StateActive, false))
	startLogon(t, m, "r1", "s_1", "no_prompt", tgt("1001", 9))
	res := up.waitRes(t, "r1")
	if res["ok"] != true || res["screen"] != "desktop" {
		t.Fatalf("res = %v", res)
	}
	if tg := resTarget(t, res); tg["win_session"] != float64(9) {
		t.Fatalf("target = %v", tg)
	}
}

func TestLogonStartNoConsoleSessionIsNoUser(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setConsole(0, false) // 0xFFFFFFFF: a switch-user transition
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	if res := up.waitRes(t, "r1"); res["ok"] != false || res["error"] != "no_user" {
		t.Fatalf("res = %v", res)
	}
	if n := len(l.wins()); n != 0 {
		t.Fatalf("launches = %d", n)
	}
}

func TestLogonStartConsoleHoldsADisconnectedUserIsRefused(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setUsers(lw(3, "1003", `EXAMPLE\bob`, winusers.StateDisconnected, false))
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	if res := up.waitRes(t, "r1"); res["ok"] != false || res["error"] != "user_not_active" || res["reason"] != "disconnected" {
		t.Fatalf("res = %v", res)
	}
}

func TestLogonStartUnlockedConsoleUserIsSomeonePresent(t *testing.T) {
	// the relay's list said nobody was there; the live list says a user is signed in and unlocked at the console
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setConsole(2, true)
	l.setUsers(lw(2, "1001", `EXAMPLE\aaron`, winusers.StateActive, false))
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	if res := up.waitRes(t, "r1"); res["ok"] != false || res["error"] != "someone_present" {
		t.Fatalf("res = %v", res)
	}
	if n := len(l.wins()); n != 0 {
		t.Fatalf("launches = %d: nothing may start", n)
	}
	// a disconnected target falls back to the console: the same rule applies there
	l.setUsers(lw(2, "1001", `EXAMPLE\aaron`, winusers.StateActive, false), lw(21, "1003", `EXAMPLE\bob`, winusers.StateDisconnected, false))
	startLogon(t, m, "r3", "s_3", "no_prompt", tgt("1003", 21))
	if res := up.waitRes(t, "r3"); res["ok"] != false || res["error"] != "someone_present" {
		t.Fatalf("res = %v", res)
	}
}

func TestLogonStartWithoutTheFeatureStaysAsAsked(t *testing.T) {
	// a TargetLauncher that is not a ConsoleLauncher (an old build): logon:true is ignored, ask asks
	m, up, _ := newTargetTest(t, granted)
	f := map[string]any{"t": "session_start", "id": "r1", "session_id": "s_1", "kind": "manual", "mode": "ask", "logon": true,
		"operator": map[string]any{"name": "Ivan Petrov"}, "purpose": "x", "consent_timeout_s": 1,
		"target": tgt("1002", 18)}
	m.OnMessage(msg(t, f))
	res := up.waitRes(t, "r1")
	if res["ok"] != true || res["consent"] != "granted" {
		t.Fatalf("res = %v", res)
	}
	if _, has := res["screen"]; has {
		t.Fatalf("a daemon without the feature answers no screen: %v", res)
	}
	time.Sleep(50 * time.Millisecond)
	if n := up.count("session_target"); n != 0 {
		t.Fatalf("session_target sent without the feature: %d", n)
	}
}

func TestStartWithoutLogonRefusesDisconnectedWithoutTouchingTheConsole(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setUsers(lw(21, "1003", `EXAMPLE\bob`, winusers.StateDisconnected, false))
	startT(t, m, "r1", "s_1", "no_prompt", tgt("1003", 21))
	if res := up.waitRes(t, "r1"); res["ok"] != false || res["error"] != "user_not_active" || res["reason"] != "disconnected" {
		t.Fatalf("res = %v", res)
	}
	if n := len(l.wins()); n != 0 {
		t.Fatalf("launches = %d", n)
	}
}

func TestLogonDoesNotFollowWithoutLogonFlag(t *testing.T) {
	// an ask session pinned to the console user: a logoff ends it as before, and nothing polls the console
	m, up, l := newLogonTest(t, granted)
	l.setConsole(2, true)
	l.setUsers(lw(2, "1001", `EXAMPLE\aaron`, winusers.StateActive, false))
	startT(t, m, "r1", "s_1", "ask", tgt("1001", 2))
	if res := up.waitRes(t, "r1"); res["ok"] != true || res["screen"] != "desktop" {
		t.Fatalf("res = %v", res)
	}
	m.SessionEvent(EvLogoff, 2)
	if e := waitEnded(t, up); e["by"] != "user_logoff" {
		t.Fatalf("ended = %v", e)
	}
}

// ---- following ----

func TestFollowSignInAtTheLogonScreenTakesThatUser(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setUsers()
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	up.waitRes(t, "r1")
	waitTarget(t, up, 3, "logon")
	// somebody signs in at the console: same Windows session, the token is ready a moment later
	m.SessionEvent(EvLogon, 3)
	l.setUsers(lw(3, "1001", `EXAMPLE\aaron`, winusers.StateActive, false))
	tg := waitTarget(t, up, 3, "desktop")
	if tt, _ := tg["target"].(map[string]any); tt["sid"] != tsid+"1001" || tt["login"] != `EXAMPLE\aaron` {
		t.Fatalf("session_target = %v", tg)
	}
	if up.ended() != nil {
		t.Fatalf("a sign-in must not end the session: %v", up.ended())
	}
	if n := len(l.wins()); n != 1 {
		t.Fatalf("launches = %d: the helper stays where it is", n)
	}
	// the pin now holds the user: exec as the user, and a respawn, stay with him
	m.mu.Lock()
	sid := curSess(m).targetSID
	m.mu.Unlock()
	if sid != tsid+"1001" {
		t.Fatalf("pinned sid = %q", sid)
	}
}

func TestFollowAnotherSessionBecomingTheConsole(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setUsers(lw(2, "1003", `EXAMPLE\bob`, winusers.StateDisconnected, false))
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	up.waitRes(t, "r1")
	// bob reconnects at the console: his session becomes the console
	l.setUsers(lw(2, "1003", `EXAMPLE\bob`, winusers.StateActive, false))
	l.setConsole(2, true)
	m.SessionEvent(EvConnect, 2)
	tg := waitTarget(t, up, 2, "desktop")
	if tt, _ := tg["target"].(map[string]any); tt["sid"] != tsid+"1003" {
		t.Fatalf("session_target = %v", tg)
	}
	if got := l.wins(); !reflect.DeepEqual(got, []uint32{3, 2}) {
		t.Fatalf("launches = %v", got)
	}
	if !reflect.DeepEqual(l.pins, []string{"", tsid + "1003"}) {
		t.Fatalf("pins = %q", l.pins)
	}
	if up.ended() != nil {
		t.Fatalf("ended: %v", up.ended())
	}
	// the stream state is back: the old helper was told to go
	if !l.helper(0).isClosed() {
		t.Fatal("the old helper must be closed")
	}
}

func TestFollowLogoffReturnsToTheLogonScreen(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setConsole(2, true)
	l.setUsers(lw(2, "1001", `EXAMPLE\aaron`, winusers.StateActive, true))
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	up.waitRes(t, "r1")
	// the user logs off: his session goes, the console is a new logon session a moment later
	l.setUsers()
	l.setConsole(0, false)
	l.setGone(2)
	m.SessionEvent(EvLogoff, 2)
	time.Sleep(100 * time.Millisecond)
	if up.ended() != nil {
		t.Fatalf("the session ended while the console is in transition: %v", up.ended())
	}
	l.setConsole(7, true)
	tg := waitTarget(t, up, 7, "logon")
	if tt, _ := tg["target"].(map[string]any); tt["sid"] != nil {
		t.Fatalf("session_target = %v", tg)
	}
	if got := l.wins(); !reflect.DeepEqual(got, []uint32{2, 7}) {
		t.Fatalf("launches = %v", got)
	}
	if up.ended() != nil {
		t.Fatalf("ended: %v", up.ended())
	}
	// and it works: input reaches the new helper
	m.OnMessage(msg(t, map[string]any{"t": "input", "session_id": "s_1", "ev": []any{map[string]any{"k": "move", "x": 1, "y": 2}}}))
	waitFor(t, time.Second, "input on the new helper", func() bool { return l.helper(1).hasSent("input") })
}

func TestFollowLogoffWaitsForAConsoleIdThatMovedOn(t *testing.T) {
	// the console id still names the session that just left: it must change before we relocate
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setConsole(2, true)
	l.setUsers(lw(2, "1001", `EXAMPLE\aaron`, winusers.StateActive, true))
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	up.waitRes(t, "r1")
	l.setUsers()
	m.SessionEvent(EvDisconnect, 2) // the console id is still 2
	time.Sleep(150 * time.Millisecond)
	if n := len(l.wins()); n != 1 {
		t.Fatalf("launches = %d: nothing may be launched into the session that left", n)
	}
	l.setConsole(5, true)
	waitTarget(t, up, 5, "logon")
}

func TestFollowLogoffNoConsoleInTimeEndsUserLogoff(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setConsole(2, true)
	l.setUsers(lw(2, "1001", `EXAMPLE\aaron`, winusers.StateActive, true))
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	up.waitRes(t, "r1")
	l.setUsers()
	l.setConsole(0, false)
	m.SessionEvent(EvLogoff, 2)
	e := waitEnded(t, up)
	if e["by"] != "user_logoff" || e["session_id"] != "s_1" {
		t.Fatalf("ended = %v", e)
	}
	if _, has := e["detail"]; has {
		t.Fatalf("a plain timeout has no detail: %v", e)
	}
}

func TestFollowOtherSessionLeavingDoesNothing(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setConsole(2, true)
	l.setUsers(lw(2, "1001", `EXAMPLE\aaron`, winusers.StateActive, true), lw(9, "1002", `EXAMPLE\alice`, winusers.StateActive, false))
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	up.waitRes(t, "r1")
	m.SessionEvent(EvLogoff, 9)
	m.SessionEvent(EvDisconnect, 9)
	time.Sleep(150 * time.Millisecond)
	if up.ended() != nil || len(l.wins()) != 1 {
		t.Fatalf("ended=%v launches=%v", up.ended(), l.wins())
	}
}

func TestFollowRDSUserLogoffWithAUserAtTheConsoleEnds(t *testing.T) {
	// pinned to an RDS user's own session (not the console): his logoff must never land in the console user's session
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setConsole(3, true)
	l.setUsers(lw(3, "1002", `EXAMPLE\alice`, winusers.StateActive, false), lw(9, "1001", `EXAMPLE\aaron`, winusers.StateActive, false))
	startLogon(t, m, "r1", "s_1", "no_prompt", tgt("1001", 9))
	res := up.waitRes(t, "r1")
	if res["ok"] != true || resTarget(t, res)["win_session"] != float64(9) {
		t.Fatalf("res = %v", res)
	}
	// the console moving does not move us: only the console is followed
	l.setConsole(4, true)
	time.Sleep(100 * time.Millisecond)
	l.setConsole(3, true)
	if up.ended() != nil || len(l.wins()) != 1 {
		t.Fatalf("an RDS session must not follow the console: ended=%v launches=%v", up.ended(), l.wins())
	}
	l.setUsers(lw(3, "1002", `EXAMPLE\alice`, winusers.StateActive, false))
	m.SessionEvent(EvLogoff, 9)
	if e := waitEnded(t, up); e["by"] != "user_logoff" {
		t.Fatalf("ended = %v", e)
	}
	if got := l.wins(); !reflect.DeepEqual(got, []uint32{9}) {
		t.Fatalf("launches = %v: nothing in the bystander's session", got)
	}
}

func TestFollowRDSUserLogoffWithNobodyAtTheConsoleGoesThere(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setConsole(3, true)
	l.setUsers(lw(9, "1001", `EXAMPLE\aaron`, winusers.StateActive, false))
	startLogon(t, m, "r1", "s_1", "no_prompt", tgt("1001", 9))
	up.waitRes(t, "r1")
	l.setUsers()
	l.setGone(9)
	m.SessionEvent(EvLogoff, 9)
	waitTarget(t, up, 3, "logon")
	if got := l.wins(); !reflect.DeepEqual(got, []uint32{9, 3}) {
		t.Fatalf("launches = %v", got)
	}
}

func TestFollowRelocationIntoATakenWindowsSessionEnds(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setConsole(3, true)
	l.setUsers(lw(7, "1001", `EXAMPLE\aaron`, winusers.StateActive, false))
	// A: a session of alexp in Windows session 7
	startT(t, m, "rA", "s_a", "no_prompt", tgt("1001", 7))
	if res := up.waitRes(t, "rA"); res["ok"] != true {
		t.Fatalf("A: %v", res)
	}
	// B: follows the console, which is the logon screen of session 3
	startLogon(t, m, "rB", "s_b", "no_prompt", nil)
	if res := up.waitRes(t, "rB"); res["ok"] != true {
		t.Fatalf("B: %v", res)
	}
	// session 7 becomes the console (alexp sits down at it): B would land where A already is
	l.setConsole(7, true)
	e := waitEnded(t, up)
	if e["session_id"] != "s_b" || e["by"] != "user_logoff" || e["detail"] != DetailTargetTaken {
		t.Fatalf("ended = %v", e)
	}
	if up.count("session_ended") != 1 {
		t.Fatal("only B ends")
	}
	m.mu.Lock()
	_, aLive := m.sessions["s_a"]
	m.mu.Unlock()
	if !aLive {
		t.Fatal("A must go on")
	}
}

func TestFollowHelperLostRelaunchesWhereTheConsoleIs(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setUsers()
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	up.waitRes(t, "r1")
	_ = l.helper(0).Close() // the helper died (a logoff often kills it before the event arrives)
	waitLaunches(t, l, 2)
	waitFor(t, 3*time.Second, "active again", func() bool {
		m.mu.Lock()
		defer m.mu.Unlock()
		s := curSess(m)
		return s != nil && s.state == stActive && s.indicatorOK && !s.moving
	})
	if got := l.wins(); !reflect.DeepEqual(got, []uint32{3, 3}) {
		t.Fatalf("launches = %v", got)
	}
	if up.ended() != nil {
		t.Fatalf("ended: %v", up.ended())
	}
}

func TestFollowHelperLostWithTheSessionGoneRetriesUntilTheConsoleMoves(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setConsole(2, true)
	l.setUsers(lw(2, "1001", `EXAMPLE\aaron`, winusers.StateActive, true))
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	up.waitRes(t, "r1")
	// logoff in progress: the helper is dead, the list and the console id still name session 2, which is going
	l.setGone(2)
	_ = l.helper(0).Close()
	time.Sleep(150 * time.Millisecond) // launches into 2 keep failing with no_user
	if up.ended() != nil {
		t.Fatalf("ended too early: %v", up.ended())
	}
	l.setUsers()
	l.setConsole(8, true)
	waitTarget(t, up, 8, "logon")
}

func TestFollowHelperLostCountsTowardMaxRespawns(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setUsers()
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	up.waitRes(t, "r1")
	for i := 0; i <= MaxRespawns; i++ {
		i := i
		waitFor(t, 3*time.Second, "active", func() bool {
			m.mu.Lock()
			defer m.mu.Unlock()
			s := curSess(m)
			return s == nil || (s.state == stActive && s.indicatorOK && !s.moving)
		})
		if up.ended() != nil {
			break
		}
		_ = l.helper(i).Close()
		waitFor(t, 3*time.Second, "next helper or end", func() bool { return len(l.wins()) > i+1 || up.ended() != nil })
	}
	if e := waitEnded(t, up); e["by"] != "helper_lost" {
		t.Fatalf("ended = %v", e)
	}
}

func TestFollowSessionsEndWithTheTunnelAndStopPolling(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setUsers()
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	up.waitRes(t, "r1")
	m.OnDisconnected(errors.New("gone"))
	l.setConsole(9, true) // would be a relocation
	time.Sleep(100 * time.Millisecond)
	if n := len(l.wins()); n != 1 {
		t.Fatalf("launches = %d after the session ended", n)
	}
}

// ---- screen: the helper's desktop ----

func TestHelperDesktopMessageSendsSessionTarget(t *testing.T) {
	m, up, l := newLogonTest(t, script{indicator: "yes", reportsDesktop: true})
	l.setConsole(2, true)
	l.setUsers(lw(2, "1001", `EXAMPLE\aaron`, winusers.StateActive, false))
	startT(t, m, "r1", "s_1", "no_prompt", tgt("1001", 2))
	if res := up.waitRes(t, "r1"); res["screen"] != "desktop" {
		t.Fatalf("res = %v", res)
	}
	waitTarget(t, up, 2, "desktop")
	h := l.helper(0)
	h.push(map[string]any{"t": "desktop", "desktop": "winlogon"}) // the user locked the PC
	waitTarget(t, up, 2, "locked")
	before := len(up.targets())
	h.push(map[string]any{"t": "desktop", "desktop": "winlogon"}) // unchanged: nothing to say
	h.push(map[string]any{"t": "desktop", "desktop": "bogus"})
	time.Sleep(60 * time.Millisecond)
	if n := len(up.targets()); n != before {
		t.Fatalf("session_target count %d -> %d for no change", before, n)
	}
	h.push(map[string]any{"t": "desktop", "desktop": "default"}) // unlocked
	waitFor(t, 3*time.Second, "desktop again", func() bool {
		lt := up.lastTarget()
		return lt != nil && lt["screen"] == "desktop" && len(up.targets()) > before
	})
}

func TestLockUnlockNeedsNoRespawnForAHelperThatReportsDesktop(t *testing.T) {
	m, up, l := newLogonTest(t, script{indicator: "yes", reportsDesktop: true})
	l.setConsole(2, true)
	l.setUsers(lw(2, "1001", `EXAMPLE\aaron`, winusers.StateActive, false))
	startT(t, m, "r1", "s_1", "no_prompt", tgt("1001", 2))
	up.waitRes(t, "r1")
	m.SessionEvent(EvLock, 2)
	m.SessionEvent(EvUnlock, 2)
	time.Sleep(100 * time.Millisecond)
	if n := len(l.wins()); n != 1 {
		t.Fatalf("launches = %d: a helper that follows the desktop is not respawned", n)
	}
}

func TestLockUnlockStillRespawnsAnOldHelper(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt) // does not report desktop
	l.setConsole(2, true)
	l.setUsers(lw(2, "1001", `EXAMPLE\aaron`, winusers.StateActive, false))
	startT(t, m, "r1", "s_1", "no_prompt", tgt("1001", 2))
	up.waitRes(t, "r1")
	m.SessionEvent(EvLock, 2)
	waitLaunches(t, l, 2)
}

func TestFollowLockUnlockNeedsNoRespawnEither(t *testing.T) {
	m, up, l := newLogonTest(t, script{indicator: "yes", reportsDesktop: true})
	l.setConsole(2, true)
	l.setUsers(lw(2, "1001", `EXAMPLE\aaron`, winusers.StateActive, true))
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	up.waitRes(t, "r1")
	m.SessionEvent(EvLock, 2)
	m.SessionEvent(EvUnlock, 2)
	time.Sleep(100 * time.Millisecond)
	if n := len(l.wins()); n != 1 {
		t.Fatalf("launches = %d", n)
	}
}

func TestScreenFor(t *testing.T) {
	cases := []struct{ sid, desktop, want string }{
		{"", "winlogon", "logon"}, {"", "default", "logon"}, {"", "", "logon"},
		{"S-1-5-21-1", "winlogon", "locked"}, {"S-1-5-21-1", "default", "desktop"}, {"S-1-5-21-1", "", "desktop"},
	}
	for _, c := range cases {
		if got := screenFor(c.sid, c.desktop); got != c.want {
			t.Errorf("screenFor(%q,%q) = %q, want %q", c.sid, c.desktop, got, c.want)
		}
	}
}

func TestJoinAnswersTheScreen(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setUsers()
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	up.waitRes(t, "r1")
	joinT(t, m, "j1", "s_1", "no_prompt", "p2", nil)
	if res := up.waitRes(t, "j1"); res["ok"] != true || res["screen"] != "logon" {
		t.Fatalf("join res = %v", res)
	}
}

// ---- Ctrl+Alt+Del ----

func sendInput(t *testing.T, m *Manager, evs ...map[string]any) {
	t.Helper()
	m.OnMessage(msg(t, map[string]any{"t": "input", "session_id": "s_1", "ev": evs}))
}

// helperInputs lists the `ev` arrays the helper got, in order.
func helperInputs(h *fakeHelper) [][]map[string]any {
	h.mu.Lock()
	defer h.mu.Unlock()
	var out [][]map[string]any
	for _, m := range h.sent {
		if m["t"] != "input" {
			continue
		}
		b, _ := json.Marshal(m["ev"])
		var evs []map[string]any
		_ = json.Unmarshal(b, &evs)
		out = append(out, evs)
	}
	return out
}

func TestSASIsStrippedAndSentByTheService(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setUsers()
	var order []string
	var mu sync.Mutex
	m.SetSAS(func() error { mu.Lock(); order = append(order, "sas"); mu.Unlock(); return nil })
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	up.waitRes(t, "r1")
	h := l.helper(0)

	sendInput(t, m, map[string]any{"k": "move", "x": 5, "y": 6}, map[string]any{"k": "sas"}, map[string]any{"k": "text", "s": "pw"})
	waitFor(t, 2*time.Second, "events around the SAS", func() bool { return len(helperInputs(h)) >= 2 })
	got := helperInputs(h)
	want := [][]map[string]any{{{"k": "move", "x": float64(5), "y": float64(6)}}, {{"k": "text", "s": "pw"}}}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("helper input = %v, want %v", got, want)
	}
	mu.Lock()
	n := len(order)
	mu.Unlock()
	if n != 1 {
		t.Fatalf("SendSAS called %d times", n)
	}

	// a lone SAS: nothing at all goes to the helper
	sendInput(t, m, map[string]any{"k": "sas"})
	waitFor(t, 2*time.Second, "second SAS", func() bool { mu.Lock(); defer mu.Unlock(); return len(order) == 2 })
	if got := helperInputs(h); len(got) != 2 {
		t.Fatalf("an input with only a SAS must not reach the helper: %v", got)
	}
	// text that merely contains the word is not a SAS
	sendInput(t, m, map[string]any{"k": "text", "s": `"sas"`})
	waitFor(t, 2*time.Second, "text input", func() bool { return len(helperInputs(h)) == 3 })
	mu.Lock()
	n = len(order)
	mu.Unlock()
	if n != 2 {
		t.Fatalf("SendSAS called %d times for text", n)
	}
	if up.count("error") != 0 {
		t.Fatal("no error expected")
	}
}

func TestSASOnlyForTheConsoleSession(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setConsole(3, true)
	l.setUsers(lw(9, "1001", `EXAMPLE\aaron`, winusers.StateActive, false), lw(3, "1002", `EXAMPLE\alice`, winusers.StateActive, false))
	called := 0
	m.SetSAS(func() error { called++; return nil })
	startT(t, m, "r1", "s_1", "no_prompt", tgt("1001", 9)) // an RDS session, not the console
	up.waitRes(t, "r1")
	sendInput(t, m, map[string]any{"k": "sas"})
	e := up.waitFor(t, "error")
	if e["error"] != "sas_failed" || e["session_id"] != "s_1" {
		t.Fatalf("error = %v", e)
	}
	if called != 0 {
		t.Fatal("SendSAS must not be called for a session that is not the console")
	}
}

func (u *fakeUp) waitFor(t *testing.T, typ string) map[string]any {
	t.Helper()
	var got map[string]any
	waitFor(t, 2*time.Second, typ, func() bool {
		got = u.find(func(m map[string]any) bool { return m["t"] == typ })
		return got != nil
	})
	return got
}

func TestSASFailureIsReported(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setUsers()
	m.SetSAS(func() error { return errors.New("policy: SoftwareSASGeneration=0 does not allow services") })
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	up.waitRes(t, "r1")
	sendInput(t, m, map[string]any{"k": "sas"})
	e := up.waitFor(t, "error")
	if e["error"] != "sas_failed" || e["detail"] != "policy: SoftwareSASGeneration=0 does not allow services" {
		t.Fatalf("error = %v", e)
	}
}

func TestSASWithoutAHookFails(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setUsers()
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	up.waitRes(t, "r1")
	sendInput(t, m, map[string]any{"k": "sas"})
	if e := up.waitFor(t, "error"); e["error"] != "sas_failed" {
		t.Fatalf("error = %v", e)
	}
	if got := helperInputs(l.helper(0)); len(got) != 0 {
		t.Fatalf("the helper must never see a sas: %v", got)
	}
}

func TestSASIsDroppedUntilTheIndicatorIsConfirmed(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setUsers()
	called := 0
	m.SetSAS(func() error { called++; return nil })
	sendInput(t, m, map[string]any{"k": "sas"}) // no session yet
	time.Sleep(50 * time.Millisecond)
	if called != 0 || up.count("error") != 0 {
		t.Fatalf("called=%d errors=%d", called, up.count("error"))
	}
}

func TestInputWithoutTheFeatureIsForwardedAsIs(t *testing.T) {
	m, up, l := newTargetTest(t, granted) // not a ConsoleLauncher
	startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
	up.waitRes(t, "r1")
	m.OnMessage(msg(t, map[string]any{"t": "input", "session_id": "s_1", "ev": []any{map[string]any{"k": "sas"}}}))
	h := l.helper(0)
	waitFor(t, time.Second, "forwarded", func() bool { return len(helperInputs(h)) == 1 })
}

func TestHelloDesktopIsTakenInTheReaderSoALaterDesktopMessageWins(t *testing.T) {
	// the reader handles the helper's messages in order: hello (desktop default), then desktop winlogon. bringUp takes the
	// hello off its channel later; it must not bring the older value back.
	m, _, _ := newLogonTest(t, grantedNoPrompt)
	s := &sess{id: "s_1"}
	hc := newHelperConn(nil, 1)
	s.hc = hc
	m.onHelperJSON(s, hc, []byte(`{"t":"hello","pid":7,"session_id":"s_1","desktop":"default"}`))
	m.mu.Lock()
	got := s.desktop
	m.mu.Unlock()
	if got != "default" {
		t.Fatalf("after hello desktop = %q, want default", got)
	}
	m.onHelperJSON(s, hc, []byte(`{"t":"desktop","desktop":"winlogon"}`))
	h := <-hc.hello // what bringUp reads afterwards
	if h.Desktop != "default" {
		t.Fatalf("hello = %+v", h)
	}
	m.mu.Lock()
	got = s.desktop
	m.mu.Unlock()
	if got != "winlogon" {
		t.Fatalf("desktop = %q, want winlogon (the later message)", got)
	}
	// a hello of a stale generation or for another session changes nothing
	other := newHelperConn(nil, 2)
	m.onHelperJSON(s, other, []byte(`{"t":"hello","pid":8,"session_id":"s_1","desktop":"default"}`))
	m.onHelperJSON(s, hc, []byte(`{"t":"hello","pid":8,"session_id":"s_9","desktop":"default"}`))
	m.mu.Lock()
	got = s.desktop
	m.mu.Unlock()
	if got != "winlogon" {
		t.Fatalf("desktop = %q after foreign hellos", got)
	}
}

// Console-id reuse after a logoff is an ASSUMPTION to check live (design scenario 3): when the id stays, a different
// user on it, or nobody on it for a third of the wait, counts as "moved on".
func TestFollowLogoffSameConsoleIdWithAnotherUserMovesOn(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setConsole(2, true)
	l.setUsers(lw(2, "1001", `EXAMPLE\aaron`, winusers.StateActive, true))
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	up.waitRes(t, "r1")
	// alexp logs off and bob signs in at once; the console id is 2 again
	l.setUsers(lw(2, "1003", `EXAMPLE\bob`, winusers.StateActive, false))
	m.SessionEvent(EvLogoff, 2)
	waitFor(t, 3*time.Second, "session_target for bob", func() bool {
		tg := up.lastTarget()
		tt, _ := tg["target"].(map[string]any)
		return tt != nil && tt["sid"] == tsid+"1003"
	})
	if up.ended() != nil {
		t.Fatalf("ended: %v", up.ended())
	}
}

func TestFollowLogoffSameConsoleIdWithNobodyMovesOnAfterAThirdOfTheWait(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt) // FollowWait 600 ms: the id is trusted to be reused after 200 ms
	l.setConsole(2, true)
	l.setUsers(lw(2, "1001", `EXAMPLE\aaron`, winusers.StateActive, true))
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	up.waitRes(t, "r1")
	l.setUsers()
	m.SessionEvent(EvLogoff, 2) // the console id stays 2
	time.Sleep(100 * time.Millisecond)
	if n := len(l.wins()); n != 1 {
		t.Fatalf("launches = %d: too early", n)
	}
	waitFor(t, 3*time.Second, "session_target logon", func() bool { return up.lastTarget()["screen"] == "logon" })
	if got := l.wins(); !reflect.DeepEqual(got, []uint32{2, 2}) {
		t.Fatalf("launches = %v", got)
	}
	if up.ended() != nil {
		t.Fatalf("ended: %v", up.ended())
	}
}
