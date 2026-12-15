// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"errors"
	"reflect"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// Review fixes of "Target user": the daemon decides for itself on an untargeted start, never lands in a
// bystander's Windows session (respawn / exec token check), and OS events of other sessions cannot end a start.

// ---- 1: an untargeted start decides from the live list ----

func TestUntargetedStartWithSeveralActiveUsersIsTargetRequiredAndLaunchesNothing(t *testing.T) {
	for _, mode := range []string{"ask", "no_prompt"} {
		t.Run(mode, func(t *testing.T) {
			m, up, l := newTargetTest(t, granted) // rdsUsers: three active users
			startT(t, m, "r1", "s_1", mode, nil)
			res := up.waitRes(t, "r1")
			if res["ok"] != false || res["error"] != "target_required" {
				t.Fatalf("res = %v", res)
			}
			if l.launches() != 0 || len(l.wins()) != 0 || l.plainUsed != 0 {
				t.Fatalf("launched: %d helpers, wins %v, plain %d", l.launches(), l.wins(), l.plainUsed)
			}
			waitFor(t, 2*time.Second, "idle", func() bool { return !m.Active() })
			if up.count("session_ended") != 0 {
				t.Fatal("a refused start was reported as an ended session")
			}
			// the manager is free: a targeted start goes through
			startT(t, m, "r2", "s_2", "ask", tgt("1002", 18))
			if res := up.waitRes(t, "r2"); res["ok"] != true {
				t.Fatalf("targeted start after the refusal: %v", res)
			}
		})
	}
}

func TestUntargetedStartWithOneActiveUserPinsHimEvenWhenTheConsoleIsElsewhere(t *testing.T) {
	m, up, l := newTargetTest(t, granted)
	l.onlyActive(18)
	l.defWin, l.defOK = 1, true // the console is a login screen
	startT(t, m, "r1", "s_1", "ask", nil)
	res := up.waitRes(t, "r1")
	if res["ok"] != true {
		t.Fatalf("res = %v", res)
	}
	if got := l.wins(); !reflect.DeepEqual(got, []uint32{18}) {
		t.Fatalf("wins = %v, want the only active user's session [18]", got)
	}
	if tg := resTarget(t, res); tg["win_session"] != float64(18) || tg["sid"] != tsid+"1002" {
		t.Fatalf("res.target = %v", tg)
	}
}

func TestUntargetedStartTwoSessionsOfTheOnlyActiveUser(t *testing.T) {
	// "twice" is active in 2 and 30: the default session wins when it is one of them, else target_ambiguous
	m, up, l := newTargetTest(t, granted)
	l.onlyActive(2, 30)
	l.defWin = 30
	startT(t, m, "r1", "s_1", "ask", nil)
	if res := up.waitRes(t, "r1"); res["ok"] != true {
		t.Fatalf("res = %v", res)
	}
	if got := l.wins(); !reflect.DeepEqual(got, []uint32{30}) {
		t.Fatalf("wins = %v", got)
	}
	m.Shutdown("service_stop")

	l.defWin = 9
	startT(t, m, "r2", "s_2", "ask", nil)
	res := up.waitRes(t, "r2")
	if res["ok"] != false || res["error"] != "target_ambiguous" {
		t.Fatalf("res = %v", res)
	}
	if len(l.wins()) != 1 {
		t.Fatalf("wins = %v: the refused start launched", l.wins())
	}
}

func TestPickDefault(t *testing.T) {
	a, d := winusers.StateActive, winusers.StateDisconnected
	cases := []struct {
		name  string
		users []winusers.User
		def   uint32
		defOK bool
		win   uint32
		found bool
		code  string
	}{
		{"nobody", nil, 1, true, 0, false, ""},
		{"only disconnected", []winusers.User{wu(5, "1", "a", d), wu(6, "2", "b", d)}, 1, true, 0, false, ""},
		{"one active", []winusers.User{wu(5, "1", "a", a), wu(6, "2", "b", d)}, 1, true, 5, true, ""},
		{"two active users", []winusers.User{wu(5, "1", "a", a), wu(6, "2", "b", a)}, 5, true, 0, false, winusers.CodeRequired},
		{"two active users, one with two sessions", []winusers.User{wu(5, "1", "a", a), wu(6, "1", "a", a), wu(7, "2", "b", a)}, 5, true, 0, false, winusers.CodeRequired},
		{"SID case is not a different user", []winusers.User{{WinSession: 5, SID: "S-1-5-21-1-1-1-1", State: a}, {WinSession: 6, SID: "s-1-5-21-1-1-1-1", State: a}}, 6, true, 6, true, ""},
		{"one user two sessions, default is one", []winusers.User{wu(5, "1", "a", a), wu(6, "1", "a", a)}, 6, true, 6, true, ""},
		{"one user two sessions, default is not", []winusers.User{wu(5, "1", "a", a), wu(6, "1", "a", a)}, 1, true, 0, false, winusers.CodeAmbiguous},
		{"one user two sessions, no default", []winusers.User{wu(5, "1", "a", a), wu(6, "1", "a", a)}, 0, false, 0, false, winusers.CodeAmbiguous},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			u, found, r := winusers.PickDefault(c.users, c.def, c.defOK)
			code := ""
			if r != nil {
				code = r.Code
			}
			if code != c.code || found != c.found || (found && u.WinSession != c.win) {
				t.Fatalf("got win=%d found=%v code=%q, want win=%d found=%v code=%q", u.WinSession, found, code, c.win, c.found, c.code)
			}
		})
	}
}

// ---- 2: the launcher is told who the session is pinned to, and a mismatch ends / refuses ----

func TestLaunchInGetsThePinOnStartAndOnEveryRespawn(t *testing.T) {
	m, up, l := newTargetTest(t, granted)
	startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
	up.waitRes(t, "r1")
	_ = l.helper(0).Close()
	waitFor(t, 3*time.Second, "respawn", func() bool { return len(l.wins()) == 2 })
	l.tmu.Lock()
	pins := append([]string(nil), l.pins...)
	l.tmu.Unlock()
	if want := []string{tsid + "1002", tsid + "1002"}; !reflect.DeepEqual(pins, want) {
		t.Fatalf("pins = %v, want %v", pins, want)
	}
}

func TestRespawnIntoASessionNowHeldByAnotherUserEndsHelperLost(t *testing.T) {
	m, up, l := newTargetTest(t, granted)
	l.tokens = map[uint32]string{18: tsid + "1002"}
	startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
	if res := up.waitRes(t, "r1"); res["ok"] != true {
		t.Fatalf("res = %v", res)
	}
	// the Windows session id was reused: somebody else is in 18 now
	l.tmu.Lock()
	l.tokens[18] = tsid + "1099"
	l.tmu.Unlock()
	_ = l.helper(0).Close()
	waitFor(t, 3*time.Second, "session_ended", func() bool { return up.count("session_ended") == 1 })
	if e := up.find(func(m map[string]any) bool { return m["t"] == "session_ended" }); e["by"] != "helper_lost" {
		t.Fatalf("session_ended = %v, want helper_lost", e)
	}
	if l.launches() != 1 {
		t.Fatalf("%d helpers launched: nothing may start in the other user's session", l.launches())
	}
}

func TestStartIntoASessionWhoseTokenIsAnotherUserIsRefusedAndLaunchesNothing(t *testing.T) {
	// the list said 1002 at 18; by the time of the launch the token there is somebody else's (or nobody's)
	for name, tok := range map[string]string{"another user": tsid + "1099", "nobody": ""} {
		t.Run(name, func(t *testing.T) {
			m, up, l := newTargetTest(t, granted)
			l.tokens = map[uint32]string{18: tok}
			startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
			res := up.waitRes(t, "r1")
			if res["ok"] != false || res["error"] != "helper_failed" {
				t.Fatalf("res = %v", res)
			}
			if l.launches() != 0 {
				t.Fatal("a helper was launched")
			}
			waitFor(t, 2*time.Second, "idle", func() bool { return !m.Active() })
		})
	}
}

func TestCheckPin(t *testing.T) {
	cases := []struct {
		name, pinned, token string
		ok                  bool
	}{
		{"same", tsid + "1", tsid + "1", true},
		{"case differs", "S-1-5-21-1", "s-1-5-21-1", true},
		{"another user", tsid + "1", tsid + "2", false},
		{"the user is gone", tsid + "1", "", false},
		{"pinned at a login screen, still nobody", "", "", true},
		{"pinned at a login screen, a user is there now", "", tsid + "2", false},
	}
	for _, c := range cases {
		err := winusers.CheckPin(c.pinned, c.token)
		if (err == nil) != c.ok || (err != nil && !errors.Is(err, winusers.ErrWrongUser)) {
			t.Errorf("%s: CheckPin(%q, %q) = %v", c.name, c.pinned, c.token, err)
		}
	}
}

func TestExecTargetSIDPureHelper(t *testing.T) {
	if got := execTargetSID(&sess{}); got != "" {
		t.Fatalf("unpinned = %q", got)
	}
	if got := execTargetSID(&sess{win: 18, winSet: true, targetSID: tsid + "1002"}); got != tsid+"1002" {
		t.Fatalf("pinned = %q", got)
	}
	if got := execTargetSID(&sess{targetSID: tsid + "1002"}); got != "" {
		t.Fatalf("a SID without winSet must not count: %q", got)
	}
}

// ---- 3: other sessions' events cannot end a start that has not pinned yet ----

func TestForeignOSEventsDuringTheStartDoNotAbortIt(t *testing.T) {
	for _, target := range []map[string]any{tgt("1002", 18), nil} {
		m, up, l := newTargetTest(t, granted)
		if target == nil {
			l.onlyActive(18)
			l.defWin = 18
		}
		l.hold, l.entered = make(chan struct{}), make(chan struct{}, 8)
		startT(t, m, "r1", "s_1", "ask", target)
		select {
		case <-l.entered: // the session is in the map, the Windows session is not pinned yet
		case <-time.After(2 * time.Second):
			t.Fatal("start never reached the user list")
		}
		for _, ev := range []OSEvent{EvLogoff, EvDisconnect, EvLogon, EvConnect, EvLock, EvUnlock} {
			for _, w := range []uint32{9, 21, 1} {
				m.SessionEvent(ev, w)
			}
		}
		l.tmu.Lock()
		close(l.hold)
		l.hold = nil
		l.tmu.Unlock()
		res := up.waitRes(t, "r1")
		if res["ok"] != true {
			t.Fatalf("target %v: res = %v (another user's event aborted the start)", target, res)
		}
		if got := l.wins(); !reflect.DeepEqual(got, []uint32{18}) {
			t.Fatalf("wins = %v", got)
		}
		noEnd(t, up, 50*time.Millisecond)
		// once pinned, the target's own logoff still ends it
		m.SessionEvent(EvLogoff, 18)
		waitFor(t, 2*time.Second, "session_ended", func() bool { return up.count("session_ended") == 1 })
	}
}

// ---- 4: a logon in the pinned session is a new user, who never consented ----

func TestLogonIntoASessionPinnedAtTheLoginScreenEndsIt(t *testing.T) {
	m, up, l := newTargetTest(t, grantedNoPrompt)
	l.onlyActive()
	l.defWin = 1 // the console, nobody on it
	startT(t, m, "r1", "s_1", "no_prompt", nil)
	up.waitRes(t, "r1")
	m.SessionEvent(EvLogon, 7) // somebody else's session: ignored
	noEnd(t, up, 50*time.Millisecond)
	m.SessionEvent(EvLogon, 1)
	waitFor(t, 2*time.Second, "session_ended", func() bool { return up.count("session_ended") == 1 })
	if e := up.find(func(m map[string]any) bool { return m["t"] == "session_ended" }); e["by"] != "user_logoff" {
		t.Fatalf("session_ended = %v", e)
	}
	if len(l.wins()) != 1 {
		t.Fatalf("wins = %v: the logon respawned a helper for a user who never consented", l.wins())
	}
}

func TestLogonOfAnotherUserIntoThePinnedSessionEnds(t *testing.T) {
	cases := []struct {
		name  string
		users func(l *fakeTL)
		ends  bool
	}{
		{"another SID", func(l *fakeTL) {
			l.users[1] = wu(18, "1099", `EXAMPLE\mallory`, winusers.StateActive)
		}, true},
		{"the session is not in the list", func(l *fakeTL) {
			l.users = append(l.users[:1], l.users[2:]...)
		}, true},
		{"the target itself (same SID, other case)", func(l *fakeTL) {
			l.users[1].SID = "s-1-5-21-1-1-1-1002"
		}, false},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			m, up, l := newTargetTest(t, granted)
			startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
			up.waitRes(t, "r1")
			l.tmu.Lock()
			if l.users[1].WinSession != 18 {
				t.Fatalf("fixture: users[1] = %v", l.users[1])
			}
			c.users(l)
			l.tmu.Unlock()
			m.SessionEvent(EvLogon, 18)
			if c.ends {
				waitFor(t, 2*time.Second, "session_ended", func() bool { return up.count("session_ended") == 1 })
				if e := up.find(func(m map[string]any) bool { return m["t"] == "session_ended" }); e["by"] != "user_logoff" {
					t.Fatalf("session_ended = %v", e)
				}
				if len(l.wins()) != 1 {
					t.Fatalf("wins = %v: respawned for a user who never consented", l.wins())
				}
				return
			}
			waitFor(t, 3*time.Second, "respawn", func() bool { return len(l.wins()) == 2 })
			noEnd(t, up, 50*time.Millisecond)
		})
	}
}
