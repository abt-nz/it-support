// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/uuid"

	"github.com/abt-nz/it-support/daemon/core/ipc"
	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// A session is marked active only for a helper that is still there and shows its indicator. These tests put the end of
// a helper, or its `indicator_state {shown:false}`, between its confirmation and the activation.

// ---- start ----

// gapWait is waitFor for a goroutine that is not the test's own.
func gapWait(t *testing.T, what string, pred func() bool) {
	end := time.Now().Add(3 * time.Second)
	for !pred() {
		if time.Now().After(end) {
			t.Errorf("timed out waiting for %s", what)
			return
		}
		time.Sleep(time.Millisecond)
	}
}

// startWithGap runs a no_prompt start with gap between the confirmation of the indicator and the activation (start()
// reads the consent policy there) and returns the answer.
func startWithGap(t *testing.T, gap func(m *Manager, s *sess, hc *helperConn, h *fakeHelper)) (*Manager, *fakeUp, *fakeLauncher, map[string]any) {
	t.Helper()
	m, up, l := newTest(t, grantedNoPrompt)
	var once sync.Once
	ran := make(chan struct{})
	usePolicy(m, &fakePolicy{inRead: func() {
		h := l.helper(0)
		if h == nil || !h.hasSent("indicator_show") {
			return // the reads before the helper is up
		}
		once.Do(func() {
			defer close(ran)
			m.mu.Lock()
			s := curSess(m)
			var hc *helperConn
			if s != nil {
				hc = s.hc
			}
			m.mu.Unlock()
			if hc == nil {
				t.Error("no session in the gap")
				return
			}
			gap(m, s, hc, h)
		})
	}})
	m.OnMessage(startMsg(t, "r1", "s_1", "no_prompt"))
	res := up.waitRes(t, "r1")
	select {
	case <-ran:
	default:
		t.Fatal("the gap was not reached")
	}
	m.teardown.Wait()
	return m, up, l, res
}

// wantStartRefused wants helper_failed, no session_ended and no session.
func wantStartRefused(t *testing.T, m *Manager, up *fakeUp, l *fakeLauncher, res map[string]any) {
	t.Helper()
	if res["ok"] != false || res["error"] != "helper_failed" {
		t.Fatalf("res = %v, want helper_failed", res)
	}
	if m.Active() {
		t.Fatal("a refused start leaves no session")
	}
	if n := up.count("session_ended"); n != 0 {
		t.Fatalf("%d session_ended for a refused start", n)
	}
	if n := l.launches(); n != 1 {
		t.Fatalf("launches = %d, want 1", n)
	}
}

func TestStartRefusedWhenTheHelperEndsBeforeTheActivation(t *testing.T) {
	m, up, l, res := startWithGap(t, func(_ *Manager, _ *sess, hc *helperConn, h *fakeHelper) {
		_ = h.Close()
		select {
		case <-hc.lost:
		case <-time.After(3 * time.Second):
			t.Error("helper loss not seen")
		}
	})
	wantStartRefused(t, m, up, l, res)
}

func TestStartRefusedWhenTheIndicatorGoesBeforeTheActivation(t *testing.T) {
	m, up, l, res := startWithGap(t, func(m *Manager, s *sess, _ *helperConn, h *fakeHelper) {
		h.push(notShown)
		// the reader takes one frame after another: once the list behind the report is here, the report is handled
		h.push(map[string]any{"t": "monitors", "list": []any{map[string]any{"i": 7}}})
		gapWait(t, "the frames to be handled", func() bool {
			m.mu.Lock()
			defer m.mu.Unlock()
			return string(s.monitors) == `[{"i":7}]`
		})
	})
	wantStartRefused(t, m, up, l, res)
}

func TestStartAbortBeforeTheActivationStaysClientAbort(t *testing.T) {
	for name, report := range map[string]bool{"abort": false, "report and abort": true} {
		t.Run(name, func(t *testing.T) {
			m, _, _, res := startWithGap(t, func(m *Manager, s *sess, _ *helperConn, h *fakeHelper) {
				if report {
					h.push(notShown)
				}
				h.push(map[string]any{"t": "abort"})
				gapWait(t, "the abort", func() bool {
					m.mu.Lock()
					defer m.mu.Unlock()
					return s.abortReq
				})
			})
			if res["ok"] != false || res["error"] != "client_abort" {
				t.Fatalf("res = %v, want client_abort", res)
			}
			if m.Active() {
				t.Fatal("session still there")
			}
		})
	}
}

// ---- the activation step of a respawn and of a move ----

// swapHelper gives the session a new helper generation that nothing reads, prepared by prep under m.mu. With lost, its
// pipe is reported closed and helperGone has not run for it. The helper records what it is sent.
func swapHelper(t *testing.T, m *Manager, lost bool, prep func(s *sess)) (*sess, *helperConn, *fakeHelper) {
	t.Helper()
	h := &fakeHelper{pid: 2000, sc: script{noConsent: true}, in: make(chan ipc.Frame, 64), closed: make(chan struct{})}
	m.mu.Lock()
	s := curSess(m)
	if s == nil || s.hc == nil {
		m.mu.Unlock()
		t.Fatal("no session with a helper")
	}
	old := s.hc
	s.gen++
	hc := newHelperConn(h, s.gen)
	if lost {
		close(hc.lost)
	}
	s.hc = hc
	if prep != nil {
		prep(s)
	}
	m.mu.Unlock()
	old.close() // its reader finds a replaced generation
	return s, hc, h
}

func respawning(s *sess) { s.state, s.indicatorOK = stRespawning, false }

var upCases = []struct {
	name         string
	lost, hidden bool
	want         upResult
}{
	{"helper lost", true, false, upLost},
	{"indicator not shown", false, true, upHidden},
	{"helper lost, indicator not shown", true, true, upHidden}, // the report decides: no new helper
	{"live helper", false, false, upActive},
}

// reportNotShown hands the manager the helper's `indicator_state {shown:false}`.
func reportNotShown(t *testing.T, m *Manager, s *sess, hc *helperConn) {
	t.Helper()
	raw, err := json.Marshal(notShown)
	if err != nil {
		t.Fatal(err)
	}
	m.onHelperJSON(s, hc, raw)
}

var gapStream = streamCfg{Monitor: 0, FPSMax: 5, Quality: 60}

func TestRespawnUpActivatesOnlyALiveShownHelper(t *testing.T) {
	for _, c := range upCases {
		t.Run(c.name, func(t *testing.T) {
			m, up, l := newTest(t, granted)
			activate(t, m, up, l, "s_1")
			s, hc, h := swapHelper(t, m, c.lost, respawning)
			if c.hidden {
				reportNotShown(t, m, s, hc)
			}
			cfg := gapStream
			m.mu.Lock()
			s.cfg = &cfg
			m.mu.Unlock()
			if got := m.respawnUp(s, hc); got != c.want {
				t.Errorf("respawnUp = %d, want %d", got, c.want)
			}
			active := c.want == upActive
			wantState := stRespawning
			if active {
				wantState = stActive
			}
			m.mu.Lock()
			st, ok := s.state, s.indicatorOK
			m.mu.Unlock()
			if st != wantState || ok != active {
				t.Errorf("state = %v, indicatorOK = %v", st, ok)
			}
			if h.hasSent("stream_start") != active {
				t.Errorf("sent to the helper: %v", h.sentTypes())
			}
			if n := up.count("session_ended"); n != 0 {
				t.Errorf("%d session_ended: the caller decides", n)
			}
		})
	}
}

func TestFollowUpActivatesOnlyALiveShownHelper(t *testing.T) {
	for _, c := range upCases {
		t.Run(c.name, func(t *testing.T) {
			m, up, l := newLogonTest(t, grantedNoPrompt)
			r := hookAccess(m)
			l.setUsers()
			startLogon(t, m, "r1", "s_1", "no_prompt", nil)
			up.waitRes(t, "r1")
			waitTarget(t, up, 3, "logon")
			r.wait(t, AccessConnected)
			s, hc, h := swapHelper(t, m, c.lost, func(s *sess) {
				respawning(s)
				s.moving = true
				s.win = 7 // pinned to the new place, as repin leaves it
			})
			l.setConsole(7, true)
			if c.hidden {
				reportNotShown(t, m, s, hc)
			}
			cfg := gapStream
			m.mu.Lock()
			s.cfg = &cfg
			m.mu.Unlock()
			if got := m.followUp(s, hc); got != c.want {
				t.Errorf("followUp = %d, want %d", got, c.want)
			}
			active := c.want == upActive
			wantState, targets, told := stRespawning, 1, []AccessKind{AccessConnected}
			if active {
				wantState, targets, told = stActive, 2, []AccessKind{AccessConnected, AccessNow}
			}
			m.mu.Lock()
			st, ok, moving := s.state, s.indicatorOK, s.moving
			m.mu.Unlock()
			if st != wantState || ok != active || moving == active {
				t.Errorf("state = %v, indicatorOK = %v, moving = %v", st, ok, moving)
			}
			if h.hasSent("stream_start") != active {
				t.Errorf("sent to the helper: %v", h.sentTypes())
			}
			if n := len(up.targets()); n != targets {
				t.Errorf("%d session_target, want %d", n, targets)
			}
			if got := r.kinds(); !reflect.DeepEqual(got, told) {
				t.Errorf("access kinds = %v, want %v", got, told)
			}
			if n := up.count("session_ended"); n != 0 {
				t.Errorf("%d session_ended: the caller decides", n)
			}
		})
	}
}

// ---- end to end ----

// confirmAndEnd answers indicator_show and ends the helper's run, all before the sender looks for the confirmation: its
// pipe is reported closed and helperGone has had its turn. The confirmation and the loss are then both ready, and
// confirmIndicator takes either.
func (h *fakeHelper) confirmAndEnd(t *testing.T, m *Manager) {
	m.mu.Lock()
	var hc *helperConn
	if s := curSess(m); s != nil && s.hc != nil && s.hc.h == Helper(h) {
		hc = s.hc
	}
	m.mu.Unlock()
	if hc == nil {
		return // the session ended meanwhile
	}
	h.push(map[string]any{"t": "indicator_state", "shown": true})
	gapWait(t, "the confirmation to be read", func() bool { return len(h.in) == 0 || h.isClosed() })
	_ = h.Close()
	select {
	case <-hc.lost:
	case <-time.After(3 * time.Second):
		t.Error("helper loss not seen")
	}
	time.Sleep(10 * time.Millisecond) // helperGone follows the close of lost
}

// endingHelper is a script of confirmAndEnd; ran is closed once the first such helper has ended.
func endingHelper(t *testing.T, m **Manager) (sc script, ran <-chan struct{}) {
	done := make(chan struct{})
	var once sync.Once
	return script{consent: "granted", onShow: func(h *fakeHelper) {
		h.confirmAndEnd(t, *m)
		once.Do(func() { close(done) })
	}}, done
}

// settled waits, once ran is closed, until the session is active or gone, wants a live helper behind an active one and
// reports whether it is active.
func settled(t *testing.T, m *Manager, ran <-chan struct{}) (active bool) {
	t.Helper()
	select {
	case <-ran:
	case <-time.After(5 * time.Second):
		t.Fatal("no helper was shown the indicator")
	}
	dead := false
	waitFor(t, 10*time.Second, "session active or gone", func() bool {
		m.mu.Lock()
		defer m.mu.Unlock()
		s := curSess(m)
		if s == nil {
			return true
		}
		if s.state != stActive || s.moving {
			return false
		}
		active = true
		select {
		case <-s.hc.lost:
			dead = true
		default:
		}
		return true
	})
	if dead {
		t.Fatal("the session is active with a helper that is gone")
	}
	return active
}

// Which of the two confirmIndicator takes is random and the outcome is the same either way, hence the repeats.
func TestRespawnedHelperThatEndsBehindItsConfirmation(t *testing.T) {
	for i := 0; i < 20; i++ {
		var m *Manager
		ending, ran := endingHelper(t, &m)
		m, up, l, _ := newSlowTest(t, granted, ending, granted)
		h := activate(t, m, up, l, "s_1")
		_ = h.Close()
		if !settled(t, m, ran) {
			t.Fatal("the session ended: another helper was to be brought up")
		}
		if n := up.count("session_ended"); n != 0 || l.launches() != 3 {
			t.Fatalf("active with %d session_ended, launches = %d", n, l.launches())
		}
		m.Close()
	}
}

func TestMovedHelperThatEndsBehindItsConfirmation(t *testing.T) {
	for i := 0; i < 20; i++ {
		var m *Manager
		ending, ran := endingHelper(t, &m)
		m, up, l, _ := newSlowLogonTest(t, grantedNoPrompt, ending, grantedNoPrompt)
		r := hookAccess(m)
		l.setUsers(lw(2, "1003", `EXAMPLE\bob`, winusers.StateDisconnected, false))
		startLogon(t, m, "r1", "s_1", "no_prompt", nil)
		up.waitRes(t, "r1")
		r.wait(t, AccessConnected)
		l.setUsers(lw(2, "1003", `EXAMPLE\bob`, winusers.StateActive, false))
		l.setConsole(2, true)
		m.SessionEvent(EvConnect, 2)
		if !settled(t, m, ran) {
			t.Fatal("the session ended: another helper was to be brought up")
		}
		waitTarget(t, up, 2, "desktop")
		if got := r.kinds(); !reflect.DeepEqual(got, []AccessKind{AccessConnected, AccessNow}) {
			t.Fatalf("access kinds = %v: one notice, for the helper that is there", got)
		}
		if n := up.count("session_ended"); n != 0 || len(l.wins()) != 3 {
			t.Fatalf("active with %d session_ended, launches = %v", n, l.wins())
		}
		m.Close()
	}
}

func TestRespawnEndsWhenEveryHelperEndsBehindItsConfirmation(t *testing.T) {
	for i := 0; i < 20; i++ {
		var m *Manager
		ending, ran := endingHelper(t, &m)
		m, up, l, _ := newSlowTest(t, granted, ending) // the last script repeats
		h := activate(t, m, up, l, "s_1")
		_ = h.Close()
		if settled(t, m, ran) {
			t.Fatal("no helper stayed: the session cannot be active")
		}
		wantHelperLost(t, m, up, l, 1+MaxRespawns)
		m.Close()
	}
}

// The move itself is not counted toward MaxRespawns, so it takes one helper more than a respawn does.
func TestMoveEndsWhenEveryHelperEndsBehindItsConfirmation(t *testing.T) {
	for i := 0; i < 5; i++ {
		var m *Manager
		ending, ran := endingHelper(t, &m)
		m, up, l, _ := newSlowLogonTest(t, grantedNoPrompt, ending) // the last script repeats
		l.setUsers(lw(2, "1003", `EXAMPLE\bob`, winusers.StateDisconnected, false))
		startLogon(t, m, "r1", "s_1", "no_prompt", nil)
		up.waitRes(t, "r1")
		l.setUsers(lw(2, "1003", `EXAMPLE\bob`, winusers.StateActive, false))
		l.setConsole(2, true)
		m.SessionEvent(EvConnect, 2)
		if settled(t, m, ran) {
			t.Fatal("no helper stayed: the session cannot be active")
		}
		wantHelperLost(t, m, up, l.fakeLauncher, 2+MaxRespawns)
		m.Close()
	}
}

func TestLostBeforeActiveEndsOverMaxRespawns(t *testing.T) {
	for name, c := range map[string]struct {
		before int
		again  bool
	}{"at the limit": {MaxRespawns - 1, true}, "over the limit": {MaxRespawns, false}} {
		t.Run(name, func(t *testing.T) {
			m, up, l := newTest(t, granted)
			activate(t, m, up, l, "s_1")
			s, hc, h := swapHelper(t, m, true, func(s *sess) {
				respawning(s)
				s.respawns = c.before
			})
			if got := m.lostBeforeActive(s, hc); got != c.again {
				t.Fatalf("lostBeforeActive = %v, want %v", got, c.again)
			}
			m.mu.Lock()
			n := s.respawns
			m.mu.Unlock()
			if n != c.before+1 {
				t.Errorf("respawns = %d, want %d", n, c.before+1)
			}
			if !c.again {
				wantHelperLost(t, m, up, l, 1)
				return
			}
			if !h.isClosed() {
				t.Error("the lost helper is not closed")
			}
			if n := up.count("session_ended"); n != 0 || !m.Active() {
				t.Errorf("%d session_ended, active = %v", n, m.Active())
			}
		})
	}
}

// ---- end to end: the indicator goes behind its confirmation ----

// confirmThenNotShown answers indicator_show with the confirmation and `shown:false` behind it, and with ends also
// ends the helper's run, all before the sender looks for the confirmation.
func (h *fakeHelper) confirmThenNotShown(t *testing.T, m *Manager, ends bool) {
	m.mu.Lock()
	var hc *helperConn
	if s := curSess(m); s != nil && s.hc != nil && s.hc.h == Helper(h) {
		hc = s.hc
	}
	m.mu.Unlock()
	if hc == nil {
		return // the session ended meanwhile
	}
	h.push(map[string]any{"t": "indicator_state", "shown": true})
	h.push(notShown)
	gapWait(t, "the report to be noted", func() bool {
		m.mu.Lock()
		defer m.mu.Unlock()
		return hc.notShown
	})
	if !ends {
		return
	}
	_ = h.Close()
	select {
	case <-hc.lost:
	case <-time.After(3 * time.Second):
		t.Error("helper loss not seen")
	}
}

var behindCases = map[string]bool{"helper stays": false, "helper ends": true}

func notShownBehind(t *testing.T, m **Manager, ends bool) script {
	return script{consent: "granted", onShow: func(h *fakeHelper) { h.confirmThenNotShown(t, *m, ends) }}
}

func TestRespawnEndsWhenTheIndicatorGoesBehindItsConfirmation(t *testing.T) {
	for name, ends := range behindCases {
		t.Run(name, func(t *testing.T) {
			var m *Manager
			m, up, l, _ := newSlowTest(t, granted, notShownBehind(t, &m, ends))
			h := activate(t, m, up, l, "s_1")
			_ = h.Close()
			wantHelperLost(t, m, up, l, 2)
		})
	}
}

func TestMoveEndsWhenTheIndicatorGoesBehindItsConfirmation(t *testing.T) {
	for name, ends := range behindCases {
		t.Run(name, func(t *testing.T) {
			var m *Manager
			m, up, l, _ := newSlowLogonTest(t, grantedNoPrompt, notShownBehind(t, &m, ends))
			r := hookAccess(m)
			l.setUsers(lw(2, "1003", `EXAMPLE\bob`, winusers.StateDisconnected, false))
			startLogon(t, m, "r1", "s_1", "no_prompt", nil)
			up.waitRes(t, "r1")
			r.wait(t, AccessConnected)
			l.setUsers(lw(2, "1003", `EXAMPLE\bob`, winusers.StateActive, false))
			l.setConsole(2, true)
			m.SessionEvent(EvConnect, 2)
			wantHelperLost(t, m, up, l.fakeLauncher, 2)
			if got := r.kinds(); slices.Contains(got, AccessNow) {
				t.Errorf("access kinds = %v: no notice for a helper without an indicator", got)
			}
			for _, tg := range up.targets() {
				if to, _ := tg["target"].(map[string]any); to != nil && to["win_session"] == float64(2) {
					t.Errorf("session_target for the new place: %v", tg)
				}
			}
		})
	}
}

// ---- requests ----

func TestNoRequestIsServedOnceTheHelperIsGone(t *testing.T) {
	m, up, l := newTest(t, granted)
	activeMulti(t, m, up, l, "s_1")
	sendJoin(t, m, "j2", "s_1", "no_prompt", "p2", "Anna Smirnova", "manual")
	wantOK(t, up.waitRes(t, "j2"), "not_required")
	_, _, h := swapHelper(t, m, true, nil) // still active: helperGone has not run

	refused := func(id, code string) {
		t.Helper()
		res := up.waitRes(t, id)
		if e, _ := res["error"].(string); res["ok"] != false || !strings.HasPrefix(e, code) {
			t.Errorf("%s: res = %v, want %s", id, res, code)
		}
	}
	if _, _, code := m.gate("s_1"); !strings.HasPrefix(code, "not_active") {
		t.Errorf("gate = %q, want not_active", code)
	}
	m.OnMessage(msg(t, map[string]any{"t": "exec", "id": "x1", "session_id": "s_1", "shell": "powershell",
		"command": "echo hi", "run_as": "user", "timeout_s": 10}))
	refused("x1", "not_active")
	jobStartMsg(t, m, "a1", "s_1", j1, "p1", "echo hi", 10)
	refused("a1", "not_active")
	m.OnMessage(msg(t, map[string]any{"t": "input", "session_id": "s_1", "ev": []any{map[string]any{"k": "move", "x": 1, "y": 2}}}))
	m.OnMessage(msg(t, map[string]any{"t": "screen_config", "session_id": "s_1", "monitor": 0, "fps_max": 5, "quality": 60}))
	sendJoin(t, m, "j3", "s_1", "ask", "p3", "Denis", "manual")
	refused("j3", "busy") // what a join of a session that is not active is answered
	sendLeave(t, m, "l1", "s_1", "p2")
	up.waitRes(t, "l1")
	for _, typ := range []string{"input", "stream_start", "consent_request", "indicator_show"} {
		if slices.Contains(h.sentTypes(), typ) {
			t.Errorf("%s sent to a helper that is gone", typ)
		}
	}
}

// A job and a command accepted before the helper is lost go on over the respawn.
func TestAcceptedWorkGoesOnOverARespawn(t *testing.T) {
	m, up, l, _ := newSlowTest(t, granted) // no respawn deadline for a loaded machine to miss
	h := activeMulti(t, m, up, l, "s_1")
	jobStartMsg(t, m, "a1", "s_1", j1, "p1", "sleep 2; echo done", 30)
	if res := up.waitRes(t, "a1"); res["ok"] != true {
		t.Fatalf("job_start = %v", res)
	}
	marker := filepath.Join(t.TempDir(), "started")
	m.OnMessage(msg(t, map[string]any{"t": "exec", "id": "x1", "session_id": "s_1", "shell": "powershell",
		"command": fmt.Sprintf(`echo up > "%s"; sleep 2; echo done`, marker), "run_as": "user", "timeout_s": 30}))
	waitFor(t, 5*time.Second, "the command to run", func() bool { _, err := os.Stat(marker); return err == nil })

	_ = h.Close()
	waitFor(t, 3*time.Second, "active with the new helper", func() bool {
		next := l.helper(1)
		m.mu.Lock()
		defer m.mu.Unlock()
		return next != nil && sessActive(m) && curSess(m).hc.h == Helper(next)
	})

	if res := up.waitRes(t, "x1"); res["ok"] != true || res["exit_code"] != float64(0) {
		t.Fatalf("exec = %v", res)
	}
	waitFor(t, 8*time.Second, "job_event", func() bool { return up.jobEvent(j1) != nil })
	if ev := up.jobEvent(j1); ev["event"] != "exited" || ev["exit_code"] != float64(0) {
		t.Fatalf("job_event = %v", ev)
	}
	if n := up.count("session_ended"); n != 0 || l.launches() != 2 {
		t.Fatalf("%d session_ended, launches = %d", n, l.launches())
	}
}

// ---- what the service does itself ----

// A helper that has closed its pipe may stay unnoticed while its reader waits for the relay. Commands, files and
// Ctrl+Alt+Del are the service's own work: none of it is to start in that time.
func TestNoOwnWorkOnceTheHelperHasClosedItsPipe(t *testing.T) {
	up := &holdUp{fakeUp: newFakeUp()}
	tl := &fakeTL{fakeLauncher: &fakeLauncher{scripts: []script{grantedNoPrompt}}, gone: map[uint32]bool{},
		tokens: map[uint32]string{}}
	l := &indConsole{fakeTL: tl, id: 3, ok: true}
	m := New(up, l, replaceTimeouts(), t.Logf)
	t.Cleanup(m.Close)
	var sas atomic.Int32
	m.SetSAS(func() error { sas.Add(1); return nil })
	l.users(indUser(3, "1002", winusers.StateActive, false))
	// pinned to the console's user: Ctrl+Alt+Del can be sent, and a lost helper is replaced in place
	indStart(t, m, "r1", "s_1", "no_prompt", false, tgt("1002", 3))
	if res := up.waitRes(t, "r1"); res["ok"] != true {
		t.Fatalf("start = %v", res)
	}
	h := l.helper(0)

	dir := t.TempDir()
	source := filepath.Join(dir, "source.txt")
	if err := os.WriteFile(source, []byte("abc"), 0o600); err != nil {
		t.Fatal(err)
	}
	data := []byte("uploaded")
	// work sends one of each; the names of what they leave behind begin with tag.
	work := func(tag string) (ran, job, put string, transfer uuid.UUID) {
		t.Helper()
		ran, job = filepath.Join(dir, tag+"-exec"), filepath.Join(dir, tag+"-job")
		put, transfer = filepath.Join(dir, tag+"-put"), uuid.New()
		m.OnMessage(msg(t, map[string]any{"t": "exec", "id": tag + "x", "session_id": "s_1", "shell": "powershell",
			"command": fmt.Sprintf(`echo up > "%s"`, ran), "run_as": "user", "timeout_s": 10}))
		jid := map[string]string{"before": j1, "gone": j2, "after": j3}[tag] // an id of another form is refused
		jobStartMsg(t, m, tag+"a", "s_1", jid, "p1", fmt.Sprintf(`echo up > "%s"`, job), 10)
		m.OnMessage(msg(t, map[string]any{"t": "file_list", "id": tag + "l", "session_id": "s_1", "path": dir}))
		m.OnMessage(msg(t, map[string]any{"t": "file_get", "id": tag + "g", "session_id": "s_1",
			"transfer_id": uuid.NewString(), "path": source, "max_bytes": 1 << 20}))
		m.OnMessage(msg(t, map[string]any{"t": "file_put", "id": tag + "p", "session_id": "s_1",
			"transfer_id": transfer.String(), "path": put, "size": len(data), "sha256": sha256Hex(data),
			"overwrite": false}))
		m.OnMessage(msg(t, map[string]any{"t": "input", "session_id": "s_1", "ev": []any{map[string]any{"k": "sas"}}}))
		return ran, job, put, transfer
	}
	served := func(tag string, sasWant int32) {
		t.Helper()
		ran, job, put, transfer := work(tag)
		chunk, err := link.EncodeChunk([16]byte(transfer), 0, data, true)
		if err != nil {
			t.Fatal(err)
		}
		m.OnBinary(chunk)
		for _, id := range []string{"x", "a", "l", "g", "p"} {
			if res := up.waitRes(t, tag+id); res["ok"] != true {
				t.Fatalf("%s%s: res = %v, want served", tag, id, res)
			}
		}
		for _, path := range []string{ran, job, put} {
			waitFor(t, 5*time.Second, path, func() bool { _, err := os.Stat(path); return err == nil })
		}
		waitFor(t, 2*time.Second, "SendSAS", func() bool { return sas.Load() == sasWant })
	}

	entered, release := up.arm(t, func(m map[string]any) bool { return m["t"] == "monitors" })
	h.push(map[string]any{"t": "monitors", "list": []any{map[string]any{"i": 0}}})
	recvWithin(t, entered, "the helper's reader to be held")

	// The control: the reader is held and the helper is there, so all of it is done.
	served("before", 1)
	waitFor(t, 5*time.Second, "the download", func() bool { return up.binCount() > 0 })
	bins := up.binCount()

	_ = h.Close()
	ran, job, put, _ := work("gone")
	for _, id := range []string{"x", "a", "l", "g", "p"} {
		res := up.waitRes(t, "gone"+id)
		if e, _ := res["error"].(string); res["ok"] != false || !strings.HasPrefix(e, "not_active") {
			t.Errorf("gone%s: res = %v, want not_active", id, res)
		}
	}
	// Ctrl+Alt+Del is dropped before OnMessage returns, and what was refused started nothing.
	if n := sas.Load(); n != 1 {
		t.Errorf("SendSAS called %d times, want the one of before", n)
	}
	if n := up.binCount(); n != bins {
		t.Errorf("%d pieces of a file were sent after the helper closed its pipe", n-bins)
	}
	for _, path := range []string{ran, job, put} {
		if _, err := os.Stat(path); err == nil {
			t.Errorf("%s exists: work started without a helper", path)
		}
	}

	release()
	waitFor(t, 5*time.Second, "active with the new helper", func() bool {
		next := l.helper(1)
		m.mu.Lock()
		defer m.mu.Unlock()
		return next != nil && sessActive(m) && curSess(m).hc.h == Helper(next)
	})
	served("after", 2)
}

// A helper that takes nothing leaves the write hanging: after stillThereWait it counts as not there. A batch with
// several Ctrl+Alt+Del waits for that once.
func TestNoOwnWorkForAHelperThatTakesNothing(t *testing.T) {
	stuck := make(chan struct{})
	sc := grantedNoPrompt
	sc.notTaken = stuck
	m, up, l := indMgr(t, sc)
	defer close(stuck)
	l.users(indUser(3, "1002", winusers.StateActive, false))
	var sas atomic.Int32
	m.SetSAS(func() error { sas.Add(1); return nil })
	// pinned to the console's user: a command can be run and Ctrl+Alt+Del can be sent
	indStart(t, m, "r1", "s_1", "no_prompt", false, tgt("1002", 3))
	if res := up.waitRes(t, "r1"); res["ok"] != true {
		t.Fatalf("start = %v", res)
	}
	h := l.helper(0)

	// handled gives OnMessage a goroutine of its own: without a limit it does not return.
	handled := func(req map[string]any) <-chan struct{} {
		in, done := msg(t, req), make(chan struct{})
		go func() {
			defer close(done)
			m.OnMessage(in)
		}()
		return done
	}
	marker := filepath.Join(t.TempDir(), "exec")
	start := time.Now()
	handled(map[string]any{"t": "exec", "id": "x1", "session_id": "s_1", "shell": "powershell",
		"command": fmt.Sprintf(`echo up > "%s"`, marker), "run_as": "user", "timeout_s": 10})
	res := up.waitRes(t, "x1")
	if e, _ := res["error"].(string); res["ok"] != false || !strings.HasPrefix(e, "not_active") {
		t.Fatalf("res = %v, want not_active", res)
	}
	if took := time.Since(start); took < stillThereWait {
		t.Errorf("refused after %v, before the limit of %v", took, stillThereWait)
	}
	if _, err := os.Stat(marker); err == nil {
		t.Error("the command ran")
	}

	asked := countSent(h, "still_there")
	sasEv := map[string]any{"k": "sas"}
	done := handled(map[string]any{"t": "input", "session_id": "s_1", "ev": []any{sasEv, sasEv, sasEv}})
	select {
	case <-done:
	case <-time.After(2 * stillThereWait):
		t.Fatal("the batch waits more than once")
	}
	if n := countSent(h, "still_there") - asked; n != 1 {
		t.Errorf("asked %d times for one batch", n)
	}
	if n := sas.Load(); n != 0 {
		t.Errorf("SendSAS called %d times", n)
	}
}

// Helpers that confirm the indicator, serve and then close their pipe without a word are replaced MaxRespawns times.
// Between one and the confirmation of the next nothing is served.
func TestHelpersLostInSessionAreReplacedMaxRespawnsTimes(t *testing.T) {
	shows := make(chan *fakeHelper, 4*MaxRespawns)
	held := script{consent: "granted", onShow: func(h *fakeHelper) { shows <- h }} // the test confirms
	m, up, l, _ := newSlowTest(t, held)
	dir := t.TempDir()
	list := func(id string) map[string]any {
		t.Helper()
		m.OnMessage(msg(t, map[string]any{"t": "file_list", "id": id, "session_id": "s_1", "path": dir}))
		return up.waitRes(t, id)
	}
	refused := func(id string) {
		t.Helper()
		res := list(id)
		if e, _ := res["error"].(string); res["ok"] != false || !strings.HasPrefix(e, "not_active") {
			t.Errorf("%s: res = %v, want not_active", id, res)
		}
	}
	m.OnMessage(startMsg(t, "r1", "s_1", "ask"))
	for i := 0; i <= MaxRespawns; i++ {
		h := recvWithin(t, shows, "the next helper to be shown its indicator")
		if i > 0 {
			refused(fmt.Sprintf("unconfirmed%d", i))
		}
		h.push(shownMsg)
		waitFor(t, 3*time.Second, "active", func() bool {
			m.mu.Lock()
			defer m.mu.Unlock()
			return sessActive(m) && curSess(m).hc.h == Helper(h)
		})
		if i == 0 {
			if res := up.waitRes(t, "r1"); res["ok"] != true {
				t.Fatalf("start = %v", res)
			}
		}
		if res := list(fmt.Sprintf("served%d", i)); res["ok"] != true {
			t.Fatalf("served%d: res = %v", i, res)
		}
		_ = h.Close()
		if i < MaxRespawns {
			refused(fmt.Sprintf("closed%d", i))
		}
	}
	wantHelperLost(t, m, up, l, 1+MaxRespawns)
}
