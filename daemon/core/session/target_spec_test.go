// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"context"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// Target user (multi-user PCs), from the spec: session_start/session_join carry an optional target; with a
// TargetLauncher the helper starts ONLY in the target's Windows session and stays there.

const tsid = "S-1-5-21-1-1-1-"

func wu(win uint32, tail, login, state string) winusers.User {
	return winusers.User{WinSession: win, SID: tsid + tail, Login: login, State: state}
}

func rdsUsers() []winusers.User {
	a, d := winusers.StateActive, winusers.StateDisconnected
	return []winusers.User{
		wu(9, "1001", `EXAMPLE\aaron`, a),
		wu(18, "1002", `EXAMPLE\alice`, a),
		wu(21, "1003", `EXAMPLE\bob`, d),
		wu(2, "1004", `EXAMPLE\twice`, a),
		wu(30, "1004", `EXAMPLE\twice`, a),
		wu(40, "1006", `EXAMPLE\gone`, d),
		wu(41, "1006", `EXAMPLE\gone`, d),
	}
}

// fakeTL is a TargetLauncher on top of the package's fakeLauncher.
type fakeTL struct {
	*fakeLauncher
	tmu       sync.Mutex
	users     []winusers.User
	defWin    uint32
	defOK     bool
	gone      map[uint32]bool // LaunchIn(win) -> ErrNoUser
	launchIn  []uint32
	plainUsed int

	// pins is the pin (WithPin) each LaunchIn got. tokens, when non-nil, plays the launcher's token check: the
	// user SID WTSQueryUserToken would give per Windows session ("" / missing = nobody), compared to the pin
	// with winusers.CheckPin like the Windows launcher does; a mismatch launches nothing.
	pins   []string
	tokens map[uint32]string
	// hold, when set, blocks Users() until it is closed (entered is poked first): a start() held right after
	// the session was published and before the Windows session is pinned.
	hold    chan struct{}
	entered chan struct{}
}

func (l *fakeTL) Users() []winusers.User {
	l.tmu.Lock()
	hold, entered := l.hold, l.entered
	l.tmu.Unlock()
	if hold != nil {
		select {
		case entered <- struct{}{}:
		default:
		}
		<-hold
	}
	l.tmu.Lock()
	defer l.tmu.Unlock()
	return append([]winusers.User(nil), l.users...)
}
func (l *fakeTL) DefaultSession() (uint32, bool) {
	l.tmu.Lock()
	defer l.tmu.Unlock()
	return l.defWin, l.defOK
}
func (l *fakeTL) Launch(ctx context.Context, id string) (Helper, error) {
	l.tmu.Lock()
	l.plainUsed++
	l.tmu.Unlock()
	return l.fakeLauncher.Launch(ctx, id)
}
func (l *fakeTL) LaunchIn(ctx context.Context, id string, win uint32) (Helper, error) {
	l.tmu.Lock()
	l.launchIn = append(l.launchIn, win)
	gone := l.gone[win]
	pin, pinned := PinFrom(ctx)
	if pinned {
		l.pins = append(l.pins, pin)
	}
	tokens := l.tokens
	l.tmu.Unlock()
	if gone {
		return nil, ErrNoUser
	}
	if pinned && tokens != nil {
		if err := winusers.CheckPin(pin, tokens[win]); err != nil {
			return nil, err
		}
	}
	return l.fakeLauncher.Launch(ctx, id)
}
func (l *fakeTL) wins() []uint32 {
	l.tmu.Lock()
	defer l.tmu.Unlock()
	return append([]uint32(nil), l.launchIn...)
}
func (l *fakeTL) setGone(w uint32) {
	l.tmu.Lock()
	l.gone[w] = true
	l.tmu.Unlock()
}

var _ TargetLauncher = (*fakeTL)(nil)

func newTargetTest(t *testing.T, sc ...script) (*Manager, *fakeUp, *fakeTL) {
	t.Helper()
	up := newFakeUp()
	l := &fakeTL{fakeLauncher: &fakeLauncher{scripts: sc}, users: rdsUsers(), defWin: 9, defOK: true, gone: map[uint32]bool{}}
	m := New(up, l, testTimeouts, t.Logf)
	t.Cleanup(m.Close)
	return m, up, l
}

// onlyActive replaces the PC's users: only the given sessions are active (the rest of rdsUsers is disconnected).
func (l *fakeTL) onlyActive(wins ...uint32) {
	l.tmu.Lock()
	defer l.tmu.Unlock()
	for i := range l.users {
		l.users[i].State = winusers.StateDisconnected
		for _, w := range wins {
			if l.users[i].WinSession == w {
				l.users[i].State = winusers.StateActive
			}
		}
	}
}

func startT(t *testing.T, m *Manager, id, sid, mode string, target map[string]any) {
	t.Helper()
	f := map[string]any{"t": "session_start", "id": id, "session_id": sid, "kind": "manual", "mode": mode,
		"participant_id": "p1", "operator": map[string]any{"name": "Ivan Petrov"}, "purpose": "printer", "consent_timeout_s": 1}
	if target != nil {
		f["target"] = target
	}
	m.OnMessage(msg(t, f))
}

func joinT(t *testing.T, m *Manager, id, sid, mode, pid string, target map[string]any) {
	t.Helper()
	f := map[string]any{"t": "session_join", "id": id, "session_id": sid, "participant_id": pid, "mode": mode,
		"kind": "manual", "operator": map[string]any{"name": "Anna " + pid}, "purpose": "second pair of eyes", "consent_timeout_s": 1}
	if target != nil {
		f["target"] = target
	}
	m.OnMessage(msg(t, f))
}

func tgt(sidTail string, win uint32) map[string]any {
	m := map[string]any{}
	if sidTail != "" {
		m["sid"] = tsid + sidTail
	}
	if win != 0 {
		m["win_session"] = float64(win)
	}
	return m
}

func resTarget(t *testing.T, res map[string]any) map[string]any {
	t.Helper()
	tg, ok := res["target"].(map[string]any)
	if !ok {
		t.Fatalf("res has no target object: %v", res)
	}
	return tg
}

func noEnd(t *testing.T, up *fakeUp, d time.Duration) {
	t.Helper()
	time.Sleep(d)
	if n := up.count("session_ended"); n != 0 {
		t.Fatalf("the session ended (%d session_ended)", n)
	}
}

// ---- start with a target ----

func TestTargetStartLaunchesInTheTargetSessionAndReportsIt(t *testing.T) {
	cases := []struct {
		name   string
		target map[string]any
	}{
		{"sid and win_session (what the relay sends)", tgt("1002", 18)},
		{"sid only", tgt("1002", 0)},
		{"win_session only", tgt("", 18)},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			m, up, l := newTargetTest(t, granted)
			startT(t, m, "r1", "s_1", "ask", tc.target)
			res := up.waitRes(t, "r1")
			if res["ok"] != true || res["consent"] != "granted" {
				t.Fatalf("res = %v", res)
			}
			if got := l.wins(); !reflect.DeepEqual(got, []uint32{18}) {
				t.Fatalf("LaunchIn wins = %v, want [18]", got)
			}
			if l.plainUsed != 0 {
				t.Fatal("the plain Launch was used for a targeted session")
			}
			tg := resTarget(t, res)
			if tg["win_session"] != float64(18) || tg["sid"] != tsid+"1002" || tg["login"] != `EXAMPLE\alice` {
				t.Fatalf("res.target = %v", tg)
			}
		})
	}
}

func TestTargetedConsentPromptAndIndicatorGoToTheTargetHelper(t *testing.T) {
	m, up, l := newTargetTest(t, granted)
	startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
	up.waitRes(t, "r1")
	h := l.helper(0)
	if h == nil || !h.hasSent("consent_request") || !h.hasSent("indicator_show") {
		t.Fatalf("the helper started in the target session got %v", h.sentTypes())
	}
}

func TestTargetedAskDoesNotNeedTheConsoleUserToBePresent(t *testing.T) {
	// UserPresent describes the console/default session; the picker already guarantees the target is active
	m, up, l := newTargetTest(t, granted)
	l.noUser = true
	startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
	if res := up.waitRes(t, "r1"); res["ok"] != true || res["consent"] != "granted" {
		t.Fatalf("res = %v", res)
	}
}

// Rule f: a disconnected session has no display, so no_prompt does not pin it either (it used to, and the helper
// never streamed: no_screen_stream). The logon screen is the way to a PC with nobody at it (logon_screen_test.go).
func TestTargetedNoPromptDisconnectedUserIsRefused(t *testing.T) {
	m, up, l := newTargetTest(t, grantedNoPrompt)
	startT(t, m, "r1", "s_1", "no_prompt", tgt("1003", 21))
	res := up.waitRes(t, "r1")
	if res["ok"] != false || res["error"] != "user_not_active" || res["reason"] != "disconnected" {
		t.Fatalf("res = %v", res)
	}
	if got := l.wins(); len(got) != 0 {
		t.Fatalf("nothing may be launched: wins = %v", got)
	}
}

func TestTargetedSidWithTwoSessionsOfAnotherUserPicksTheRightOne(t *testing.T) {
	// the relay's list was stale: win 99 is gone, so the daemon re-picks live by SID
	m, up, l := newTargetTest(t, granted)
	startT(t, m, "r1", "s_1", "ask", tgt("1001", 99))
	res := up.waitRes(t, "r1")
	if res["ok"] != true {
		t.Fatalf("res = %v", res)
	}
	if got := l.wins(); !reflect.DeepEqual(got, []uint32{9}) {
		t.Fatalf("wins = %v, want the live session of the SID [9]", got)
	}
	if tg := resTarget(t, res); tg["win_session"] != float64(9) {
		t.Fatalf("res.target must report where the helper really runs: %v", tg)
	}
}

// ---- refusals ----

func TestTargetRefusals(t *testing.T) {
	cases := []struct {
		name         string
		mode         string
		target       map[string]any
		code, reason string
	}{
		{"disconnected, ask", "ask", tgt("1003", 21), "user_not_active", "disconnected"},
		{"not logged on", "ask", tgt("9999", 0), "user_not_active", "not_logged_on"},
		{"not logged on, no_prompt", "no_prompt", tgt("9999", 0), "user_not_active", "not_logged_on"},
		{"unknown win_session alone", "ask", tgt("", 77), "user_not_active", "not_logged_on"},
		{"two active sessions of one user", "ask", tgt("1004", 0), "target_ambiguous", ""},
		{"two disconnected sessions, no_prompt", "no_prompt", tgt("1006", 0), "user_not_active", "disconnected"},
		{"two disconnected sessions, ask", "ask", tgt("1006", 0), "user_not_active", "disconnected"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			m, up, l := newTargetTest(t, granted)
			startT(t, m, "r1", "s_1", tc.mode, tc.target)
			res := up.waitRes(t, "r1")
			if res["ok"] != false || res["error"] != tc.code {
				t.Fatalf("res = %v, want error %s", res, tc.code)
			}
			if tc.reason == "" {
				if _, has := res["reason"]; has {
					t.Fatalf("%s must carry no reason: %v", tc.code, res)
				}
			} else if res["reason"] != tc.reason {
				t.Fatalf("reason = %v, want %s", res["reason"], tc.reason)
			}
			if l.launches() != 0 || len(l.wins()) != 0 || l.plainUsed != 0 {
				t.Fatalf("a helper was launched for a refused target (%d)", l.launches())
			}
			if up.count("consent_request") != 0 {
				t.Fatal("a refused target was prompted")
			}
			waitFor(t, 2*time.Second, "manager idle", func() bool { return !m.Active() })
			// the manager is free for the next start
			startT(t, m, "r2", "s_2", "ask", tgt("1002", 18))
			if res := up.waitRes(t, "r2"); res["ok"] != true {
				t.Fatalf("next start after a refusal: %v", res)
			}
		})
	}
}

// ---- start without a target ----

func TestUntargetedStartUsesDefaultSessionAndPinsIt(t *testing.T) {
	m, up, l := newTargetTest(t, granted)
	l.defWin = 18
	l.onlyActive(18)
	startT(t, m, "r1", "s_1", "ask", nil)
	res := up.waitRes(t, "r1")
	if res["ok"] != true {
		t.Fatalf("res = %v", res)
	}
	if got := l.wins(); !reflect.DeepEqual(got, []uint32{18}) {
		t.Fatalf("wins = %v, want the DefaultSession [18]", got)
	}
	if tg := resTarget(t, res); tg["win_session"] != float64(18) || tg["sid"] != tsid+"1002" || tg["login"] != `EXAMPLE\alice` {
		t.Fatalf("res.target = %v", tg)
	}
}

func TestUntargetedDefaultWithoutAUserEntryReportsNullSidAndLogin(t *testing.T) {
	// the login screen: a console session, nobody on it
	m, up, l := newTargetTest(t, grantedNoPrompt)
	l.defWin = 1
	l.onlyActive() // nobody is logged on actively
	startT(t, m, "r1", "s_1", "no_prompt", nil)
	res := up.waitRes(t, "r1")
	if res["ok"] != true {
		t.Fatalf("res = %v", res)
	}
	if got := l.wins(); !reflect.DeepEqual(got, []uint32{1}) {
		t.Fatalf("wins = %v", got)
	}
	tg := resTarget(t, res)
	if tg["win_session"] != float64(1) {
		t.Fatalf("res.target = %v", tg)
	}
	for _, k := range []string{"sid", "login"} {
		v, has := tg[k]
		if !has || v != nil {
			t.Fatalf("res.target.%s = %v (present=%v), want an explicit null", k, v, has)
		}
	}
}

func TestUntargetedNoDefaultSessionIsNoUser(t *testing.T) {
	for _, mode := range []string{"ask", "no_prompt"} {
		t.Run(mode, func(t *testing.T) {
			m, up, l := newTargetTest(t, granted)
			l.defOK = false
			l.onlyActive()
			startT(t, m, "r1", "s_1", mode, nil)
			res := up.waitRes(t, "r1")
			if res["ok"] != false || res["error"] != "no_user" {
				t.Fatalf("res = %v", res)
			}
			if l.launches() != 0 {
				t.Fatal("launched without a session")
			}
			waitFor(t, 2*time.Second, "idle", func() bool { return !m.Active() })
		})
	}
}

func TestUntargetedAskStillNeedsAUserPresent(t *testing.T) {
	m, up, l := newTargetTest(t, granted)
	l.noUser = true
	l.onlyActive(9)
	startT(t, m, "r1", "s_1", "ask", nil)
	if res := up.waitRes(t, "r1"); res["ok"] != false || res["error"] != "no_user" {
		t.Fatalf("res = %v", res)
	}
	if l.launches() != 0 {
		t.Fatal("launched with nobody to ask")
	}
}

// ---- a plain Launcher ----

func TestTargetOnAPlainLauncherIsRefused(t *testing.T) {
	m, up, l := newTest(t, granted)
	startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
	res := up.waitRes(t, "r1")
	if res["ok"] != false {
		t.Fatalf("res = %v", res)
	}
	got, _ := res["error"].(string)
	detail, _ := res["detail"].(string)
	if !strings.HasPrefix(got, "bad_request") || !strings.Contains(got+" "+detail, "target unsupported") {
		t.Fatalf("error = %q detail %q, want bad_request: target unsupported", got, detail)
	}
	if l.launches() != 0 {
		t.Fatal("launched")
	}
	waitFor(t, 2*time.Second, "idle", func() bool { return !m.Active() })
	// no target: the plain path, no target in the answer
	startT(t, m, "r2", "s_2", "ask", nil)
	res = up.waitRes(t, "r2")
	if res["ok"] != true || res["consent"] != "granted" {
		t.Fatalf("plain start = %v", res)
	}
	if _, has := res["target"]; has {
		t.Fatalf("a plain launcher answer carries a target: %v", res)
	}
}

func TestQuickManagerNeverPinsAndKeepsSelfExec(t *testing.T) {
	m, up, _, _ := newQuick(t, grantedNoPrompt)
	if res := startQuick(t, m, up, "r1", "s_1"); res["ok"] != true {
		t.Fatalf("res = %v", res)
	}
	if _, has := up.waitRes(t, "r1")["target"]; has {
		t.Fatal("a quick session answers with a target")
	}
	m.mu.Lock()
	s := curSess(m)
	pinned := s.winSet
	win := execWinSession(s)
	m.mu.Unlock()
	if pinned || win != 0 {
		t.Fatalf("quick session pinned=%v win=%d", pinned, win)
	}
}

func TestExecWinSessionPureHelper(t *testing.T) {
	if got := execWinSession(&sess{}); got != 0 {
		t.Fatalf("unpinned = %d, want 0", got)
	}
	if got := execWinSession(&sess{win: 18, winSet: true}); got != 18 {
		t.Fatalf("pinned = %d, want 18", got)
	}
	if got := execWinSession(&sess{win: 18}); got != 0 {
		t.Fatalf("a win without winSet must not count: %d", got)
	}
}

func TestExecWinSessionOfAStartedPinnedSession(t *testing.T) {
	m, up, _ := newTargetTest(t, granted)
	startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
	up.waitRes(t, "r1")
	m.mu.Lock()
	got := execWinSession(curSess(m))
	m.mu.Unlock()
	if got != 18 {
		t.Fatalf("execWinSession = %d, want 18", got)
	}
}

// ---- respawn stays in the pinned session ----

func TestRespawnAfterHelperCrashStaysInThePinnedSession(t *testing.T) {
	m, up, l := newTargetTest(t, granted)
	startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
	up.waitRes(t, "r1")
	// the world moves on: another user took the default session and the target's SID shows up elsewhere
	l.tmu.Lock()
	l.defWin = 9
	l.users = append([]winusers.User{wu(19, "1002", `EXAMPLE\alice`, winusers.StateActive)}, l.users...)
	l.tmu.Unlock()
	_ = l.helper(0).Close()
	waitFor(t, 3*time.Second, "respawn", func() bool { return len(l.wins()) == 2 })
	if got := l.wins(); !reflect.DeepEqual(got, []uint32{18, 18}) {
		t.Fatalf("wins = %v, a respawn must stay in 18 (no re-pick)", got)
	}
	if l.plainUsed != 0 {
		t.Fatal("the respawn used the plain Launch")
	}
	waitFor(t, 3*time.Second, "active again", func() bool {
		m.mu.Lock()
		defer m.mu.Unlock()
		return sessActive(m)
	})
	noEnd(t, up, 50*time.Millisecond)
}

func TestLockUnlockRespawnStaysInThePinnedSession(t *testing.T) {
	m, up, l := newTargetTest(t, granted)
	startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
	up.waitRes(t, "r1")
	m.SessionEvent(EvLock, 18)
	waitFor(t, 3*time.Second, "respawn on lock", func() bool { return len(l.wins()) == 2 })
	waitFor(t, 3*time.Second, "active", func() bool {
		m.mu.Lock()
		defer m.mu.Unlock()
		return sessActive(m)
	})
	m.SessionEvent(EvUnlock, 18)
	waitFor(t, 3*time.Second, "respawn on unlock", func() bool { return len(l.wins()) == 3 })
	if got := l.wins(); !reflect.DeepEqual(got, []uint32{18, 18, 18}) {
		t.Fatalf("wins = %v", got)
	}
}

func TestRespawnWhenThePinnedSessionIsGoneIsHelperLost(t *testing.T) {
	m, up, l := newTargetTest(t, granted)
	startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
	up.waitRes(t, "r1")
	l.setGone(18)
	_ = l.helper(0).Close()
	waitFor(t, 3*time.Second, "session_ended", func() bool { return up.count("session_ended") == 1 })
	e := up.find(func(m map[string]any) bool { return m["t"] == "session_ended" })
	if e["by"] != "helper_lost" {
		t.Fatalf("session_ended = %v, want helper_lost", e)
	}
	if got := l.wins(); !reflect.DeepEqual(got, []uint32{18, 18}) {
		t.Fatalf("wins = %v (the gone session is tried, never swapped for another)", got)
	}
}

// ---- join ----

func TestJoinWithADifferentTargetIsBusyOtherUser(t *testing.T) {
	cases := []struct {
		name   string
		target map[string]any
	}{
		{"another win_session", tgt("", 9)},
		{"another sid with its own win_session", tgt("1001", 9)},
		{"another sid, same win_session", tgt("1001", 18)},
		{"another sid only", tgt("1001", 0)},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			m, up, l := newTargetTest(t, granted)
			startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
			up.waitRes(t, "r1")
			h := l.helper(0)
			prompts := len(h.sentOf("consent_request"))
			joinT(t, m, "j2", "s_1", "ask", "p2", tc.target)
			res := up.waitRes(t, "j2")
			if res["ok"] != false || res["error"] != "busy_other_user" {
				t.Fatalf("res = %v", res)
			}
			if n := len(h.sentOf("consent_request")); n != prompts {
				t.Fatalf("the refused joiner was prompted (%d prompts, was %d)", n, prompts)
			}
			if !m.Active() || up.count("session_ended") != 0 || h.isClosed() {
				t.Fatal("a refused join must leave the session alone")
			}
			if got := m.OperatorNames(); !reflect.DeepEqual(got, []string{"Ivan Petrov"}) {
				t.Fatalf("operators = %v", got)
			}
			// the place is still free: a matching join works afterwards
			joinT(t, m, "j3", "s_1", "ask", "p2", tgt("1002", 18))
			if res := up.waitRes(t, "j3"); res["ok"] != true {
				t.Fatalf("a matching join after the refusal: %v", res)
			}
		})
	}
}

func TestJoinWithMatchingOrNoTargetJoins(t *testing.T) {
	cases := []struct {
		name   string
		target map[string]any
	}{
		{"sid and win_session", tgt("1002", 18)},
		{"sid only", tgt("1002", 0)},
		{"sid in lower case", map[string]any{"sid": strings.ToLower(tsid + "1002")}},
		{"win_session only", tgt("", 18)},
		{"no target", nil},
		{"an empty target", map[string]any{}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			m, up, l := newTargetTest(t, granted)
			startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
			up.waitRes(t, "r1")
			h := l.helper(0)
			joinT(t, m, "j2", "s_1", "ask", "p2", tc.target)
			if res := up.waitRes(t, "j2"); res["ok"] != true {
				t.Fatalf("res = %v", res)
			}
			if n := len(h.sentOf("consent_request")); n != 2 {
				t.Fatalf("the joiner must get its own prompt (%d prompts)", n)
			}
			if l.launches() != 1 {
				t.Fatal("a join must not launch a helper")
			}
		})
	}
}

// ---- OS session events with a pinned session ----

func TestPinnedSessionIgnoresOtherWindowsSessions(t *testing.T) {
	m, up, l := newTargetTest(t, granted)
	startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
	up.waitRes(t, "r1")
	// the fake helper reports OS session 1: the pin (18) is what counts, not the helper's own id
	for _, ev := range []OSEvent{EvLogon, EvConnect, EvLogoff, EvDisconnect, EvLock, EvUnlock} {
		for _, w := range []uint32{9, 1, 21} {
			m.SessionEvent(ev, w)
		}
	}
	noEnd(t, up, 150*time.Millisecond)
	if !m.Active() || l.helper(0).isClosed() {
		t.Fatal("another Windows session's events touched the pinned session")
	}
	if len(l.wins()) != 1 {
		t.Fatalf("wins = %v: events of other sessions must not respawn the helper", l.wins())
	}
}

func TestPinnedSessionEndsWithTheTargetsLogoffOrDisconnect(t *testing.T) {
	for _, ev := range []struct {
		name string
		ev   OSEvent
	}{{"logoff", EvLogoff}, {"disconnect", EvDisconnect}} {
		t.Run(ev.name, func(t *testing.T) {
			m, up, _ := newTargetTest(t, granted)
			startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
			up.waitRes(t, "r1")
			m.SessionEvent(ev.ev, 18)
			waitFor(t, 2*time.Second, "session_ended", func() bool { return up.count("session_ended") == 1 })
			if e := up.find(func(m map[string]any) bool { return m["t"] == "session_ended" }); e["by"] != "user_logoff" {
				t.Fatalf("session_ended = %v", e)
			}
			waitFor(t, 2*time.Second, "idle", func() bool { return !m.Active() })
		})
	}
}

func TestPinnedSessionReconnectOfTheTargetRespawns(t *testing.T) {
	m, up, l := newTargetTest(t, granted)
	startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
	up.waitRes(t, "r1")
	m.SessionEvent(EvConnect, 18)
	waitFor(t, 3*time.Second, "respawn", func() bool { return len(l.wins()) == 2 })
	if got := l.wins(); !reflect.DeepEqual(got, []uint32{18, 18}) {
		t.Fatalf("wins = %v", got)
	}
	waitFor(t, 3*time.Second, "indicator re-confirmed", func() bool {
		m.mu.Lock()
		defer m.mu.Unlock()
		return sessActive(m)
	})
	if l.helper(1) == nil || !l.helper(1).hasSent("indicator_show") {
		t.Fatal("the respawned helper was not asked to show the indicator")
	}
	noEnd(t, up, 50*time.Millisecond)
}

func TestPinnedFromDefaultSessionAlsoIgnoresOtherSessions(t *testing.T) {
	// an untargeted start on a TargetLauncher pins DefaultSession too (today's landing, now stable)
	m, up, l := newTargetTest(t, granted)
	l.defWin = 9
	l.onlyActive(9)
	startT(t, m, "r1", "s_1", "ask", nil)
	up.waitRes(t, "r1")
	m.SessionEvent(EvLogon, 18)
	m.SessionEvent(EvConnect, 18)
	noEnd(t, up, 100*time.Millisecond)
	m.SessionEvent(EvLogoff, 9)
	waitFor(t, 2*time.Second, "session_ended", func() bool { return up.count("session_ended") == 1 })
}

func TestUnpinnedSessionKeepsTheOldEventRules(t *testing.T) {
	// plain launcher: a logon elsewhere (someone took the console) still ends the session
	m, up, l := newTest(t, granted)
	activate(t, m, up, l, "s_1")
	m.SessionEvent(EvLogon, 7)
	waitFor(t, 2*time.Second, "session_ended", func() bool { return up.count("session_ended") == 1 })
	if e := up.find(func(m map[string]any) bool { return m["t"] == "session_ended" }); e["by"] != "user_logoff" {
		t.Fatalf("session_ended = %v", e)
	}
}

func TestUnpinnedConnectElsewhereEndsAndOwnLogoffEnds(t *testing.T) {
	m, up, l := newTest(t, granted)
	activate(t, m, up, l, "s_1")
	m.SessionEvent(EvConnect, 1) // the helper's own session: nothing
	noEnd(t, up, 50*time.Millisecond)
	m.SessionEvent(EvConnect, 7)
	waitFor(t, 2*time.Second, "session_ended", func() bool { return up.count("session_ended") == 1 })
}
