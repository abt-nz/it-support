// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"context"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// A consent prompt goes only to a signed-in, unlocked user (PROTOCOL.md "Session start/join"): a start or join
// that would ask a user behind the lock screen is refused with no_user, and an Allow counts only while unlocked.

// setLocked moves the lock flag of one Windows session in the live user list.
func (l *fakeTL) setLocked(win uint32, on bool) {
	l.tmu.Lock()
	defer l.tmu.Unlock()
	for i := range l.users {
		if l.users[i].WinSession == win {
			l.users[i].Locked = on
		}
	}
}

// dropUser removes one Windows session from the live user list.
func (l *fakeTL) dropUser(win uint32) {
	l.tmu.Lock()
	defer l.tmu.Unlock()
	var keep []winusers.User
	for _, u := range l.users {
		if u.WinSession != win {
			keep = append(keep, u)
		}
	}
	l.users = keep
}

// holdUsers blocks every following Users() call until release is called; entered receives when one arrives.
func (l *fakeTL) holdUsers(t *testing.T) (entered <-chan struct{}, release func()) {
	t.Helper()
	hold, in := make(chan struct{}), make(chan struct{}, 8)
	l.tmu.Lock()
	l.hold, l.entered = hold, in
	l.tmu.Unlock()
	done := false
	release = func() {
		if done {
			return
		}
		done = true
		l.tmu.Lock()
		l.hold = nil
		l.tmu.Unlock()
		close(hold)
	}
	t.Cleanup(release) // runs before the Manager's Close
	return in, release
}

func waitEntered(t *testing.T, entered <-chan struct{}) {
	t.Helper()
	select {
	case <-entered:
	case <-time.After(2 * time.Second):
		t.Fatal("the user list was not read")
	}
}

// wantLockedRefusal checks the refusal of a locked user; the detail's prefix says whether the PC requires consent.
func wantLockedRefusal(t *testing.T, res map[string]any, policy bool) {
	t.Helper()
	want := DetailUserLocked
	if policy {
		want = DetailConsentRequired
	}
	wantRefused(t, res, "no_user", false)
	if d, _ := res["detail"].(string); !strings.HasPrefix(d, want) {
		t.Fatalf("detail = %q, want it to start with %q", d, want)
	}
}

func countRes(up *fakeUp, id string) int {
	up.mu.Lock()
	defer up.mu.Unlock()
	n := 0
	for _, m := range up.msgs {
		if m["t"] == "res" && m["id"] == id {
			n++
		}
	}
	return n
}

// waitPrompt waits until the helper has been sent its n-th consent prompt.
func waitPrompt(t *testing.T, l *fakeLauncher, n int) *fakeHelper {
	t.Helper()
	waitFor(t, 2*time.Second, "consent_request", func() bool {
		h := l.helper(0)
		return h != nil && countSent(h, "consent_request") >= n
	})
	return l.helper(0)
}

func allow(h *fakeHelper) { h.push(map[string]any{"t": "consent_result", "result": "granted"}) }

var unanswered = script{noConsent: true, indicator: "yes"}

// ---- start ----

func TestLockedUserStartIsRefusedBeforeAHelperIsLaunched(t *testing.T) {
	targets := []struct {
		name   string
		target map[string]any
	}{
		{"sid and win_session", tgt("1002", 18)},
		{"sid only", tgt("1002", 0)},
		{"win_session only", tgt("", 18)},
		{"no target", nil},
	}
	modes := []struct {
		name, mode string
		policy     bool
	}{
		{"ask", "ask", false},
		{"no mode", "", false},
		{"ask under the policy", "ask", true},
		{"no_prompt under the policy", "no_prompt", true},
	}
	for _, tc := range targets {
		for _, md := range modes {
			t.Run(tc.name+", "+md.name, func(t *testing.T) {
				m, up, l := newTargetTest(t, granted)
				usePolicy(m, &fakePolicy{on: md.policy})
				l.onlyActive(18)
				l.defWin = 18
				l.setLocked(18, true)
				startT(t, m, "r1", "s_1", md.mode, tc.target)
				wantLockedRefusal(t, up.waitRes(t, "r1"), md.policy)
				waitIdle(t, m)
				if l.launches() != 0 || up.count("session_ended") != 0 {
					t.Fatalf("launches = %v, ended = %v", l.wins(), up.ended())
				}

				l.setLocked(18, false) // unlocked: asked as usual
				startT(t, m, "r2", "s_2", md.mode, tc.target)
				wantOK(t, up.waitRes(t, "r2"), "granted")
				if !l.helper(0).hasSent("consent_request") {
					t.Fatal("not asked")
				}
			})
		}
	}
}

func TestLockedUserDoesNotStopAnotherUserOfThePCBeingAsked(t *testing.T) {
	m, up, l := newTargetTest(t, granted)
	l.setLocked(18, true)
	startT(t, m, "r1", "s_1", "ask", tgt("1001", 9))
	wantOK(t, up.waitRes(t, "r1"), "granted")
	startT(t, m, "r2", "s_2", "ask", tgt("1002", 18))
	wantLockedRefusal(t, up.waitRes(t, "r2"), false)
	if got := l.wins(); !reflect.DeepEqual(got, []uint32{9}) {
		t.Fatalf("LaunchIn wins = %v, want [9]", got)
	}
}

func TestLockedUserNoPromptWithoutThePolicyIsUnchanged(t *testing.T) {
	m, up, l := newTargetTest(t, grantedNoPrompt)
	l.setLocked(18, true)
	startT(t, m, "r1", "s_1", "no_prompt", tgt("1002", 18))
	wantOK(t, up.waitRes(t, "r1"), "not_required")
	if l.helper(0).hasSent("consent_request") {
		t.Fatal("asked")
	}
}

func TestLockingDuringARunningSessionEndsNothing(t *testing.T) {
	m, up, l := newTargetTest(t, granted)
	startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
	wantOK(t, up.waitRes(t, "r1"), "granted")
	l.setLocked(18, true)
	m.SessionEvent(EvLock, 18)
	noEnd(t, up, 50*time.Millisecond)
	if !m.Active() {
		t.Fatal("the session is gone")
	}
}

// lockOnLaunch locks the Windows session while its helper is being launched.
type lockOnLaunch struct{ *fakeTL }

func (l *lockOnLaunch) LaunchIn(ctx context.Context, id string, win uint32) (Helper, error) {
	h, err := l.fakeTL.LaunchIn(ctx, id, win)
	l.setLocked(win, true)
	return h, err
}

func TestLockedWhileTheHelperStartsIsNotAsked(t *testing.T) {
	up := newFakeUp()
	tl := &fakeTL{fakeLauncher: &fakeLauncher{scripts: []script{granted}}, users: rdsUsers(), defWin: 9, defOK: true, gone: map[uint32]bool{}}
	m := New(up, &lockOnLaunch{tl}, testTimeouts, t.Logf)
	t.Cleanup(m.Close)
	startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
	wantLockedRefusal(t, up.waitRes(t, "r1"), false)
	waitIdle(t, m)
	h := tl.helper(0)
	if h == nil || h.hasSent("consent_request") || h.hasSent("indicator_show") {
		t.Fatalf("the helper was asked or showed the indicator")
	}
	waitClosed(t, h)
}

func TestAllowOnALockedScreenDoesNotStartTheSession(t *testing.T) {
	cases := []struct {
		name          string
		mode          string
		before, after bool // the policy before and while the prompt is open
	}{
		{"ask", "ask", false, false},
		{"ask under the policy", "ask", true, true},
		{"no_prompt under the policy", "no_prompt", true, true},
		{"the policy comes on while the prompt is open", "ask", false, true},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			m, up, l := newTargetTest(t, unanswered)
			p := &fakePolicy{on: c.before}
			usePolicy(m, p)
			startT(t, m, "r1", "s_1", c.mode, tgt("1002", 18))
			h := waitPrompt(t, l.fakeLauncher, 1)
			l.setLocked(18, true)
			p.set(c.after)
			m.CheckConsentPolicy() // the running service's poll reads it
			allow(h)
			wantLockedRefusal(t, up.waitRes(t, "r1"), c.after)
			waitIdle(t, m)
			waitClosed(t, h)
			if h.hasSent("indicator_show") || up.count("session_ended") != 0 {
				t.Fatalf("helper got %v, ended = %v", h.sentTypes(), up.ended())
			}
		})
	}
}

func TestLockedAndUnlockedAgainBeforeAllowIsGranted(t *testing.T) {
	m, up, l := newTargetTest(t, unanswered)
	startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
	h := waitPrompt(t, l.fakeLauncher, 1)
	l.setLocked(18, true)
	l.setLocked(18, false)
	allow(h)
	wantOK(t, up.waitRes(t, "r1"), "granted")
}

func TestLockedWhileThePromptIsOpenDenyAndTimeoutAreUnchanged(t *testing.T) {
	for _, answer := range []string{"denied", "timeout"} {
		t.Run(answer, func(t *testing.T) {
			m, up, l := newTargetTest(t, unanswered)
			startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
			h := waitPrompt(t, l.fakeLauncher, 1)
			l.setLocked(18, true)
			h.push(map[string]any{"t": "consent_result", "result": answer})
			wantRefused(t, up.waitRes(t, "r1"), answer, false)
			waitIdle(t, m)
		})
	}
}

func TestUserMissingFromTheListAtTheAllowIsGranted(t *testing.T) {
	m, up, l := newTargetTest(t, unanswered)
	startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
	h := waitPrompt(t, l.fakeLauncher, 1)
	l.dropUser(18)
	allow(h)
	wantOK(t, up.waitRes(t, "r1"), "granted")
}

// The lock flag is read again after the Allow; a session ended during that read never becomes active.
func TestSessionEndedWhileTheLockFlagIsReadAgain(t *testing.T) {
	ends := []struct {
		name string
		end  func(m *Manager)
	}{
		{"the service ends the session", func(m *Manager) { m.Shutdown("client_abort") }},
		{"the user logs off", func(m *Manager) { m.SessionEvent(EvLogoff, 18) }},
	}
	for _, c := range ends {
		t.Run(c.name, func(t *testing.T) {
			m, up, l := newTargetTest(t, unanswered)
			startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
			h := waitPrompt(t, l.fakeLauncher, 1)
			entered, release := l.holdUsers(t)
			allow(h)
			waitEntered(t, entered)
			returnsSoon(t, "ending the session", func() { c.end(m) })
			waitClosed(t, h) // from here on the helper takes no indicator_show
			release()
			wantRefused(t, up.waitRes(t, "r1"), "helper_failed", false)
			waitIdle(t, m)
			time.Sleep(50 * time.Millisecond)
			if n := countRes(up, "r1"); n != 1 || h.hasSent("indicator_show") {
				t.Fatalf("%d answers, helper got %v", n, h.sentTypes())
			}
		})
	}
}

// An Abort on the PC that arrives while the lock flag is read again refuses the start.
func TestAbortWhileTheLockFlagIsReadAgain(t *testing.T) {
	m, up, l := newTargetTest(t, unanswered)
	startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
	h := waitPrompt(t, l.fakeLauncher, 1)
	entered, release := l.holdUsers(t)
	allow(h)
	waitEntered(t, entered)
	h.push(map[string]any{"t": "abort"})
	waitFor(t, 2*time.Second, "the abort is noted", func() bool {
		live := m.liveSnapshot()
		m.mu.Lock()
		defer m.mu.Unlock()
		// onAbort sets the flag first; its offer must be in too, or it lands on the indicator wait
		return len(live) == 1 && live[0].abortReq && len(live[0].hc.indicator) > 0
	})
	release()
	wantRefused(t, up.waitRes(t, "r1"), "client_abort", false)
	waitIdle(t, m)
	waitClosed(t, h)
	if n := countRes(up, "r1"); n != 1 {
		t.Fatalf("%d answers", n)
	}
}

// ---- join ----

// lockedJoinTest is an active session of "Ivan Petrov" (p1, manual, asked) in alice's Windows session 18.
func lockedJoinTest(t *testing.T, policy bool) (*Manager, *fakeUp, *fakeTL, *fakeHelper) {
	t.Helper()
	m, up, l := newTargetTest(t, granted)
	usePolicy(m, &fakePolicy{on: policy})
	startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
	wantOK(t, up.waitRes(t, "r1"), "granted")
	return m, up, l, l.helper(0)
}

func TestJoinOfALockedSessionIsRefusedAndTheSessionGoesOn(t *testing.T) {
	cases := []struct {
		name, mode string
		policy     bool
	}{
		{"ask", "ask", false},
		{"no mode", "", false},
		{"ask under the policy", "ask", true},
		{"no_prompt under the policy", "no_prompt", true},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			m, up, l, h := lockedJoinTest(t, c.policy)
			before := names(m)
			l.setLocked(18, true)
			// more refusals than there are places: none of them takes one
			for _, id := range []string{"j1", "j2", "j3", "j4"} {
				sendJoin(t, m, id, "s_1", c.mode, "p2", "Anna", "manual")
				wantLockedRefusal(t, up.waitRes(t, id), c.policy)
			}
			if n := countSent(h, "consent_request"); n != 1 {
				t.Fatalf("consent_request sent %d times, want only the opener's", n)
			}
			if got := names(m); !reflect.DeepEqual(got, before) || everNamed(h, "Anna") {
				t.Fatalf("operators = %v, want %v", got, before)
			}
			wantStillActive(t, m, up)

			l.setLocked(18, false)
			sendJoin(t, m, "j5", "s_1", c.mode, "p2", "Anna", "manual")
			wantOK(t, up.waitRes(t, "j5"), "granted")
		})
	}
}

func TestJoinThatIsNotAskedIgnoresTheLock(t *testing.T) {
	t.Run("no_prompt without the policy", func(t *testing.T) {
		m, up, l, h := lockedJoinTest(t, false)
		l.setLocked(18, true)
		sendJoin(t, m, "j1", "s_1", "no_prompt", "p2", "Anna", "manual")
		wantOK(t, up.waitRes(t, "j1"), "not_required")
		if n := countSent(h, "consent_request"); n != 1 {
			t.Fatalf("consent_request sent %d times", n)
		}
	})
	t.Run("second place of the allowed operator", func(t *testing.T) {
		m, up, l, h := lockedJoinTest(t, true)
		l.setLocked(18, true)
		sendJoin(t, m, "j1", "s_1", "no_prompt", "p2", "Ivan Petrov", "ai")
		wantOK(t, up.waitRes(t, "j1"), "not_required")
		if n := countSent(h, "consent_request"); n != 1 {
			t.Fatalf("consent_request sent %d times", n)
		}
	})
}

func TestAllowOfAJoinOnALockedScreenAddsNobody(t *testing.T) {
	for _, policy := range []bool{false, true} {
		name := "without the policy"
		if policy {
			name = "under the policy"
		}
		t.Run(name, func(t *testing.T) {
			m, up, l, h := lockedJoinTest(t, policy)
			before := names(m)
			h.sc.noConsent = true
			sendJoin(t, m, "j1", "s_1", "ask", "p2", "Anna", "manual")
			waitPrompt(t, l.fakeLauncher, 2)
			l.setLocked(18, true)
			allow(h)
			wantLockedRefusal(t, up.waitRes(t, "j1"), policy)
			if got := names(m); !reflect.DeepEqual(got, before) || everNamed(h, "Anna") {
				t.Fatalf("operators = %v, want %v", got, before)
			}
			wantStillActive(t, m, up)

			l.setLocked(18, false)
			sendJoin(t, m, "j2", "s_1", "ask", "p2", "Anna", "manual")
			waitPrompt(t, l.fakeLauncher, 3)
			allow(h)
			wantOK(t, up.waitRes(t, "j2"), "granted")
		})
	}
}

func TestJoinLockedWhileThePromptIsOpenDenyAndTimeoutAreUnchanged(t *testing.T) {
	for _, answer := range []string{"denied", "timeout"} {
		t.Run(answer, func(t *testing.T) {
			m, up, l, h := lockedJoinTest(t, false)
			h.sc.noConsent = true
			sendJoin(t, m, "j1", "s_1", "ask", "p2", "Anna", "manual")
			waitPrompt(t, l.fakeLauncher, 2)
			l.setLocked(18, true)
			h.push(map[string]any{"t": "consent_result", "result": answer})
			wantRefused(t, up.waitRes(t, "j1"), answer, false)
			wantStillActive(t, m, up)
		})
	}
}

func TestJoinIsAskedWhenTheSessionsOwnUserIsNotKnownToBeLocked(t *testing.T) {
	cases := []struct {
		name string
		set  func(l *fakeTL)
	}{
		{"another user of the PC is locked", func(l *fakeTL) { l.setLocked(9, true) }},
		{"the session's user is not in the list", func(l *fakeTL) { l.dropUser(18) }},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			m, up, l, h := lockedJoinTest(t, false)
			c.set(l)
			sendJoin(t, m, "j1", "s_1", "ask", "p2", "Anna", "manual")
			wantOK(t, up.waitRes(t, "j1"), "granted")
			if n := countSent(h, "consent_request"); n != 2 {
				t.Fatalf("consent_request sent %d times", n)
			}
		})
	}
}

func TestJoinRefusalsThatComeBeforeTheLock(t *testing.T) {
	m, up, l, _ := lockedJoinTest(t, false)
	l.setLocked(18, true)
	joinT(t, m, "j1", "s_1", "ask", "p2", tgt("1001", 9))
	wantRefused(t, up.waitRes(t, "j1"), "busy_other_user", false)
	joinT(t, m, "j2", "s_1", "ask", "p1", nil) // a participant id already in the session
	wantRefused(t, up.waitRes(t, "j2"), "busy", false)
}

// The join reads the user list without holding the Manager's lock.
func TestJoinReadsTheUserListWithoutTheManagerLock(t *testing.T) {
	m, up, l, h := lockedJoinTest(t, false)
	entered, release := l.holdUsers(t)
	go sendJoin(t, m, "j1", "s_1", "ask", "p2", "Anna", "manual")
	waitEntered(t, entered)
	returnsSoon(t, "Active and OperatorNames", func() {
		m.Active()
		m.OperatorNames()
	})
	returnsSoon(t, "ending the session", func() { m.Shutdown("client_abort") })
	release()
	res := up.waitRes(t, "j1")
	if res["ok"] != false {
		t.Fatalf("res = %v: joined a session that had ended", res)
	}
	if n := countSent(h, "consent_request"); n != 1 {
		t.Fatalf("consent_request sent %d times", n)
	}
}
