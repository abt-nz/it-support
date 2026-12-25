// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"context"
	"encoding/json"
	"fmt"
	"reflect"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// The PC's consent requirement (PROTOCOL.md "Consent required by the PC"): while it is on, nobody gets in without
// the PC user's Allow, whatever mode the relay sends. It comes on at once and goes off only with a new process.

const testPolicySource = `HKLM\test\RequireConsent`

// fakePolicy is the PC's policy value as the tests move it.
type fakePolicy struct {
	mu      sync.Mutex
	on      bool
	reads   int
	armed   bool   // the next read returns the old value; every later one returns on
	inRead  func() // runs inside every read, outside mu
	offNote string // the note of an off read ("" = "not set")
}

func (p *fakePolicy) read() (bool, string) {
	p.mu.Lock()
	p.reads++
	on, hook, note := p.on, p.inRead, p.offNote
	if p.armed {
		p.armed, p.on = false, true
	}
	p.mu.Unlock()
	if hook != nil {
		hook()
	}
	if on {
		return true, "REG_DWORD 1"
	}
	if note == "" {
		note = "not set"
	}
	return false, note
}

func (p *fakePolicy) set(on bool) { p.mu.Lock(); p.on = on; p.mu.Unlock() }

// turnOnAfterNextRead turns the policy on between a request's first look (the mode decision) and any later one.
func (p *fakePolicy) turnOnAfterNextRead() { p.mu.Lock(); p.armed = true; p.mu.Unlock() }

func (p *fakePolicy) count() int { p.mu.Lock(); defer p.mu.Unlock(); return p.reads }

func usePolicy(m *Manager, p *fakePolicy) {
	m.SetConsentPolicy(ConsentPolicy{Source: testPolicySource, Read: p.read})
}

func newBanTest(t *testing.T, on bool, sc ...script) (*Manager, *fakeUp, *fakeLauncher, *fakePolicy) {
	t.Helper()
	m, up, l := newTest(t, sc...)
	p := &fakePolicy{on: on}
	usePolicy(m, p)
	return m, up, l, p
}

// slowTimeouts leaves a test time to act while the daemon waits for a helper it answers by hand.
func slowTimeouts() Timeouts {
	to := logonTimeouts()
	to.Indicator, to.Respawn, to.FollowWait = 10*time.Second, 10*time.Second, 10*time.Second
	return to
}

func newSlowTest(t *testing.T, sc ...script) (*Manager, *fakeUp, *fakeLauncher, *fakePolicy) {
	t.Helper()
	up := newFakeUp()
	l := &fakeLauncher{scripts: sc}
	m := New(up, l, slowTimeouts(), t.Logf)
	t.Cleanup(m.Close)
	p := &fakePolicy{}
	usePolicy(m, p)
	return m, up, l, p
}

func newSlowLogonTest(t *testing.T, sc ...script) (*Manager, *fakeUp, *fakeConsoleTL, *fakePolicy) {
	t.Helper()
	up := newFakeUp()
	tl := &fakeTL{fakeLauncher: &fakeLauncher{scripts: sc}, gone: map[uint32]bool{}, tokens: map[uint32]string{}}
	l := &fakeConsoleTL{fakeTL: tl, console: 3, consoleOK: true}
	m := New(up, l, slowTimeouts(), t.Logf)
	t.Cleanup(m.Close)
	p := &fakePolicy{}
	usePolicy(m, p)
	return m, up, l, p
}

// wantRefused checks a refusal; with ours, its detail names the PC's requirement.
func wantRefused(t *testing.T, res map[string]any, code string, ours bool) {
	t.Helper()
	if res["ok"] != false || res["error"] != code {
		t.Fatalf("res = %v, want %s", res, code)
	}
	if d, _ := res["detail"].(string); ours && !strings.HasPrefix(d, DetailConsentRequired) {
		t.Fatalf("detail = %q, want it to start with %q", d, DetailConsentRequired)
	}
}

func wantOK(t *testing.T, res map[string]any, consent string) {
	t.Helper()
	if res["ok"] != true || res["consent"] != consent {
		t.Fatalf("res = %v, want ok with consent %s", res, consent)
	}
}

func waitIdle(t *testing.T, m *Manager) {
	t.Helper()
	waitFor(t, 3*time.Second, "no session left", func() bool { return !m.Active() })
}

func waitClosed(t *testing.T, h *fakeHelper) {
	t.Helper()
	waitFor(t, 3*time.Second, "helper closed", h.isClosed)
}

// wantPolicyEnd waits for the one end of a session the requirement does not allow.
func wantPolicyEnd(t *testing.T, m *Manager, up *fakeUp, sid string) {
	t.Helper()
	e := waitEnded(t, up)
	if e["session_id"] != sid || e["by"] != "client_abort" || e["detail"] != "consent_required" {
		t.Fatalf("session_ended = %v", e)
	}
	waitIdle(t, m)
	if n := up.count("session_ended"); n != 1 {
		t.Fatalf("session_ended sent %d times", n)
	}
}

func wantStillActive(t *testing.T, m *Manager, up *fakeUp) {
	t.Helper()
	if n := up.count("session_ended"); n != 0 {
		t.Fatalf("the session ended: %v", up.ended())
	}
	m.mu.Lock()
	active := sessActive(m)
	m.mu.Unlock()
	if !active {
		t.Fatal("the session is not active")
	}
}

// everNamed reports whether any indicator the helper was told to show listed name.
func everNamed(h *fakeHelper, name string) bool {
	for _, x := range h.sentOf("indicator_show") {
		ops, _ := x["operators"].([]any)
		for _, o := range ops {
			if o.(map[string]any)["name"] == name {
				return true
			}
		}
	}
	return false
}

// ---- 1: without the requirement nothing changes ----

func consentTranscript(t *testing.T, p *fakePolicy) []string {
	t.Helper()
	m, up, l := newTest(t, granted)
	if p != nil {
		usePolicy(m, p)
	}
	startWith(t, m, "r1", "s_1", "no_prompt", "p1", "Ivan Petrov")
	wantOK(t, up.waitRes(t, "r1"), "not_required")
	sendJoin(t, m, "j1", "s_1", "no_prompt", "p2", "Anna", "manual")
	wantOK(t, up.waitRes(t, "j1"), "not_required")
	h := l.helper(0)
	waitIndicatorNames(t, h, []string{"Ivan Petrov", "Anna"})
	sendJoin(t, m, "j2", "s_1", "ask", "p3", "Boris", "manual")
	wantOK(t, up.waitRes(t, "j2"), "granted")
	waitIndicatorNames(t, h, []string{"Ivan Petrov", "Anna", "Boris"})

	var out []string
	up.mu.Lock()
	for _, x := range up.msgs {
		out = append(out, "relay "+string(mustJSON(x)))
	}
	up.mu.Unlock()
	h.mu.Lock()
	for _, x := range h.sent {
		out = append(out, "helper "+string(mustJSON(x)))
	}
	h.mu.Unlock()
	return out
}

func TestConsentPolicyOffBehavesAsWithoutAPolicy(t *testing.T) {
	want := consentTranscript(t, nil)
	for _, note := range []string{"not set", "REG_DWORD 0"} {
		t.Run(note, func(t *testing.T) {
			p := &fakePolicy{offNote: note}
			if got := consentTranscript(t, p); !reflect.DeepEqual(got, want) {
				t.Fatalf("transcript differs from a daemon without a policy:\n got %q\nwant %q", got, want)
			}
			if p.count() == 0 {
				t.Fatal("the policy was never read")
			}
		})
	}
}

func TestConsentPolicyOffKeepsTheLogonScreen(t *testing.T) {
	for _, withPolicy := range []bool{false, true} {
		t.Run(fmt.Sprintf("policy=%v", withPolicy), func(t *testing.T) {
			m, up, l := newLogonTest(t, grantedNoPrompt)
			if withPolicy {
				usePolicy(m, &fakePolicy{})
			}
			l.setUsers()
			startLogon(t, m, "r1", "s_1", "no_prompt", nil)
			res := up.waitRes(t, "r1")
			wantOK(t, res, "not_required")
			if res["screen"] != "logon" {
				t.Fatalf("res = %v", res)
			}
			waitTarget(t, up, 3, "logon")
			if l.helper(0).hasSent("consent_request") {
				t.Fatal("asked without a requirement")
			}
		})
	}
}

func TestNoConsentPolicyIsNeverRequired(t *testing.T) {
	m, _, _ := newTest(t, granted)
	if m.CheckConsentPolicy() {
		t.Fatal("required without a policy")
	}
}

// ---- 3: no_prompt with a user present asks ----

func TestConsentBanNoPromptStartAsks(t *testing.T) {
	answers := []struct {
		name string
		sc   script
		code string // "" = allowed
	}{
		{"allow", script{consent: "granted", indicator: "yes"}, ""},
		{"deny", script{consent: "denied", indicator: "yes"}, "denied"},
		{"prompt timed out", script{consent: "timeout", indicator: "yes"}, "timeout"},
		{"no answer", script{noConsent: true, indicator: "yes"}, "timeout"},
	}
	for _, a := range answers {
		t.Run(a.name, func(t *testing.T) {
			m, up, l, _ := newBanTest(t, true, a.sc)
			m.OnMessage(startMsg(t, "r1", "s_1", "no_prompt"))
			res := up.waitRes(t, "r1")
			h := l.helper(0)
			if h == nil || !h.hasSent("consent_request") {
				t.Fatalf("no consent_request; res = %v", res)
			}
			if a.code == "" {
				wantOK(t, res, "granted")
				types := h.sentTypes()
				if slices.Index(types, "consent_request") > slices.Index(types, "indicator_show") {
					t.Fatalf("the indicator came before the prompt: %v", types)
				}
				wantStillActive(t, m, up)
				return
			}
			wantRefused(t, res, a.code, false)
			waitIdle(t, m)
			waitClosed(t, h)
			if h.hasSent("indicator_show") {
				t.Fatal("a session that was not allowed showed its indicator")
			}
		})
	}
}

func TestConsentBanAsksWhateverModeTheRelaySends(t *testing.T) {
	for _, mode := range []string{"no_prompt", "ask", "", "-", "weird", "NO_PROMPT"} {
		t.Run("mode "+mode, func(t *testing.T) {
			m, up, l, _ := newBanTest(t, true, granted)
			m.OnMessage(startMsg(t, "r1", "s_1", mode))
			wantOK(t, up.waitRes(t, "r1"), "granted")
			reqs := l.helper(0).sentOf("consent_request")
			if len(reqs) != 1 {
				t.Fatalf("consent_request sent %d times", len(reqs))
			}
		})
	}
}

// ---- 4: the logon screen is refused ----

func TestConsentBanLogonStartIsRefused(t *testing.T) {
	a, d := winusers.StateActive, winusers.StateDisconnected
	cases := []struct {
		name   string
		mode   string
		users  []winusers.User
		target map[string]any
		code   string
		ours   bool
	}{
		{"nobody", "no_prompt", nil, nil, "no_user", true},
		{"nobody, relay asks", "ask", nil, nil, "no_user", true},
		{"locked console user", "no_prompt", []winusers.User{lw(3, "1001", `EXAMPLE\aaron`, a, true)}, nil, "no_user", true},
		{"locked target", "no_prompt", []winusers.User{lw(3, "1001", `EXAMPLE\aaron`, a, true)}, tgt("1001", 3), "no_user", true},
		{"disconnected target, nobody at the console", "no_prompt", []winusers.User{lw(21, "1003", `EXAMPLE\bob`, d, false)}, tgt("1003", 21), "no_user", true},
		{"only a disconnected user elsewhere", "no_prompt", []winusers.User{lw(21, "1003", `EXAMPLE\bob`, d, false)}, nil, "no_user", true},
		// a logon start is refused even where its target could be asked: the relay said nobody was there
		{"unlocked target", "no_prompt", []winusers.User{lw(9, "1001", `EXAMPLE\aaron`, a, false)}, tgt("1001", 9), "no_user", true},
		{"unlocked console user", "no_prompt", []winusers.User{lw(3, "1001", `EXAMPLE\aaron`, a, false)}, nil, "someone_present", false},
		{"disconnected user on the console", "no_prompt", []winusers.User{lw(3, "1003", `EXAMPLE\bob`, d, false)}, nil, "user_not_active", false},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			m, up, l := newLogonTest(t, granted)
			usePolicy(m, &fakePolicy{on: true})
			l.setUsers(c.users...)
			startLogon(t, m, "r1", "s_1", c.mode, c.target)
			wantRefused(t, up.waitRes(t, "r1"), c.code, c.ours)
			waitIdle(t, m)
			if got := l.wins(); len(got) != 0 || l.launches() != 0 {
				t.Fatalf("a helper was launched: %v", got)
			}
			if up.count("session_ended") != 0 || up.count("session_target") != 0 {
				t.Fatalf("a refused start reported a session: %v", up.ended())
			}
		})
	}
}

func TestConsentBanLogonFlagWithoutAConsoleLauncherAsks(t *testing.T) {
	m, up, l := newTargetTest(t, granted)
	usePolicy(m, &fakePolicy{on: true})
	indStart(t, m, "r1", "s_1", "no_prompt", true, tgt("1002", 18))
	wantOK(t, up.waitRes(t, "r1"), "granted")
	if !l.helper(0).hasSent("consent_request") {
		t.Fatal("not asked")
	}
}

// ---- 5: a start that nobody could answer ----

func TestConsentBanStartWithNobodyToAskIsRefused(t *testing.T) {
	check := func(t *testing.T, m *Manager, up *fakeUp, l *fakeTL, codes ...string) {
		t.Helper()
		res := up.waitRes(t, "r1")
		code, _ := res["error"].(string)
		if res["ok"] != false || !slices.Contains(codes, code) {
			t.Fatalf("res = %v, want %v", res, codes)
		}
		if d, _ := res["detail"].(string); code == "no_user" && !strings.HasPrefix(d, DetailConsentRequired) {
			t.Fatalf("detail = %q", d)
		}
		waitIdle(t, m)
		if l.launches() != 0 || up.count("session_ended") != 0 {
			t.Fatalf("launches = %v, ended = %v", l.wins(), up.ended())
		}
	}
	for _, mode := range []string{"no_prompt", "ask"} {
		t.Run("login screen, "+mode, func(t *testing.T) {
			m, up, l := newTargetTest(t, granted)
			usePolicy(m, &fakePolicy{on: true})
			l.defWin = 1
			l.onlyActive()
			startT(t, m, "r1", "s_1", mode, nil)
			check(t, m, up, l, "no_user")
		})
	}
	t.Run("default session holds a disconnected user", func(t *testing.T) {
		m, up, l := newTargetTest(t, granted)
		usePolicy(m, &fakePolicy{on: true})
		l.defWin = 21
		l.onlyActive()
		startT(t, m, "r1", "s_1", "no_prompt", nil)
		check(t, m, up, l, "no_user", "user_not_active")
	})
	t.Run("disconnected target", func(t *testing.T) {
		m, up, l := newTargetTest(t, granted)
		usePolicy(m, &fakePolicy{on: true})
		l.onlyActive(9)
		startT(t, m, "r1", "s_1", "no_prompt", tgt("1003", 21))
		check(t, m, up, l, "user_not_active")
	})
	t.Run("plain launcher without a user", func(t *testing.T) {
		m, up, l, _ := newBanTest(t, true, granted)
		l.noUser = true
		m.OnMessage(startMsg(t, "r1", "s_1", "no_prompt"))
		wantRefused(t, up.waitRes(t, "r1"), "no_user", true)
		waitIdle(t, m)
		if l.launches() != 0 {
			t.Fatal("a helper was launched")
		}
	})
}

func TestConsentBanLockedUserIsNotAsked(t *testing.T) {
	m, up, l := newTargetTest(t, script{noConsent: true, indicator: "yes"})
	usePolicy(m, &fakePolicy{on: true})
	l.users = []winusers.User{lw(9, "1001", `EXAMPLE\aaron`, winusers.StateActive, true)}
	startT(t, m, "r1", "s_1", "no_prompt", tgt("1001", 9))
	wantRefused(t, up.waitRes(t, "r1"), "no_user", true)
	waitIdle(t, m)
	if l.launches() != 0 || up.count("session_ended") != 0 {
		t.Fatalf("launches = %v, ended = %v", l.wins(), up.ended())
	}
}

// ---- 6: joins ----

func TestConsentBanJoinIsAsked(t *testing.T) {
	for _, mode := range []string{"no_prompt", "ask", "", "weird"} {
		for _, a := range []struct{ answer, code string }{{"granted", ""}, {"denied", "denied"}, {"timeout", "timeout"}} {
			t.Run("mode "+mode+" "+a.answer, func(t *testing.T) {
				m, up, l, _ := newBanTest(t, true, granted)
				h := activeMulti(t, m, up, l, "s_1")
				h.sc.consent = a.answer
				sendJoin(t, m, "j1", "s_1", mode, "p2", "Anna", "manual")
				res := up.waitRes(t, "j1")
				if n := countSent(h, "consent_request"); n != 2 {
					t.Fatalf("consent_request sent %d times, want the opener's and the joiner's", n)
				}
				want := []string{"Ivan Petrov", "Anna"}
				if a.code == "" {
					wantOK(t, res, "granted")
				} else {
					wantRefused(t, res, a.code, false)
					want = want[:1]
					if everNamed(h, "Anna") {
						t.Fatal("the refused joiner was on the indicator")
					}
				}
				if got := names(m); !reflect.DeepEqual(got, want) {
					t.Fatalf("operators = %v, want %v", got, want)
				}
				wantStillActive(t, m, up)
			})
		}
	}
}

// The policy is read at every join: switched on with no poll running, the next joiner is asked.
func TestConsentBanComesOnAtTheNextJoin(t *testing.T) {
	m, up, l, p := newBanTest(t, false, granted)
	h := activeMulti(t, m, up, l, "s_1")
	p.set(true)
	sendJoin(t, m, "j1", "s_1", "no_prompt", "p2", "Anna", "manual")
	wantOK(t, up.waitRes(t, "j1"), "granted")
	if n := countSent(h, "consent_request"); n != 2 {
		t.Fatalf("consent_request sent %d times", n)
	}
}

// The policy is read at every start too.
func TestConsentBanComesOnAtTheNextStart(t *testing.T) {
	m, up, l, p := newBanTest(t, false, granted)
	p.set(true)
	m.OnMessage(startMsg(t, "r1", "s_1", "no_prompt"))
	wantOK(t, up.waitRes(t, "r1"), "granted")
	if !l.helper(0).hasSent("consent_request") {
		t.Fatal("not asked")
	}
}

func TestConsentBanSecondPlaceOfAllowedOperatorIsNotAsked(t *testing.T) {
	cases := []struct{ startMode, opener, second string }{
		{"ask", "ai", "manual"},
		{"ask", "manual", "ai"},
		{"no_prompt", "ai", "manual"}, // asked because of the requirement, and allowed
	}
	for _, c := range cases {
		t.Run(c.startMode+" "+c.opener, func(t *testing.T) {
			m, up, l, _ := newBanTest(t, true, granted)
			startKind(t, m, "r1", "s_1", c.startMode, "p1", "Ivan", c.opener)
			wantOK(t, up.waitRes(t, "r1"), "granted")
			h := l.helper(0)
			sendJoin(t, m, "j1", "s_1", "no_prompt", "p2", "Ivan", c.second)
			wantOK(t, up.waitRes(t, "j1"), "not_required")
			if n := countSent(h, "consent_request"); n != 1 {
				t.Fatalf("consent_request sent %d times", n)
			}
			m.CheckConsentPolicy()
			wantStillActive(t, m, up)
		})
	}
	t.Run("an allowed joiner", func(t *testing.T) {
		m, up, l, _ := newBanTest(t, true, granted)
		h := activeMulti(t, m, up, l, "s_1")
		sendJoin(t, m, "j1", "s_1", "no_prompt", "p2", "Anna", "ai")
		wantOK(t, up.waitRes(t, "j1"), "granted")
		sendJoin(t, m, "j2", "s_1", "no_prompt", "p3", "Anna", "manual")
		wantOK(t, up.waitRes(t, "j2"), "not_required")
		if n := countSent(h, "consent_request"); n != 2 {
			t.Fatalf("consent_request sent %d times", n)
		}
	})
}

func TestConsentBanSecondPlaceNeedsTheSameNameTheOtherKindAndNoPrompt(t *testing.T) {
	cases := []struct{ label, mode, name, kind string }{
		{"the same kind", "no_prompt", "Ivan", "manual"},
		{"another name", "no_prompt", "Anna", "ai"},
		{"name differs in case", "no_prompt", "ivan", "ai"},
		{"the relay asks", "ask", "Ivan", "ai"},
		{"no mode", "", "Ivan", "ai"},
		{"unknown mode", "weird", "Ivan", "ai"},
	}
	for _, c := range cases {
		t.Run(c.label, func(t *testing.T) {
			m, up, l, _ := newBanTest(t, true, granted)
			startKind(t, m, "r1", "s_1", "ask", "p1", "Ivan", "manual")
			wantOK(t, up.waitRes(t, "r1"), "granted")
			h := l.helper(0)
			h.sc.consent = "denied"
			sendJoin(t, m, "j1", "s_1", c.mode, "p2", c.name, c.kind)
			wantRefused(t, up.waitRes(t, "j1"), "denied", false)
			if n := countSent(h, "consent_request"); n != 2 {
				t.Fatalf("consent_request sent %d times", n)
			}
		})
	}
}

// The right lasts only while a place the user allowed is still connected, and a place that was itself let in
// without a prompt passes nothing on.
func TestConsentBanSecondPlaceNeedsADirectAllowStillConnected(t *testing.T) {
	t.Run("the allowed place left", func(t *testing.T) {
		m, up, l, _ := newBanTest(t, true, granted)
		startKind(t, m, "r1", "s_1", "ask", "p1", "Ivan", "manual")
		up.waitRes(t, "r1")
		sendJoin(t, m, "j1", "s_1", "no_prompt", "p2", "Anna", "manual")
		wantOK(t, up.waitRes(t, "j1"), "granted")
		sendLeave(t, m, "l1", "s_1", "p1")
		up.waitRes(t, "l1")
		sendJoin(t, m, "j2", "s_1", "no_prompt", "p3", "Ivan", "ai")
		wantOK(t, up.waitRes(t, "j2"), "granted")
		if n := countSent(l.helper(0), "consent_request"); n != 3 {
			t.Fatalf("consent_request sent %d times", n)
		}
	})
	t.Run("only the exempt place is left", func(t *testing.T) {
		m, up, l, _ := newBanTest(t, true, granted)
		startKind(t, m, "r1", "s_1", "ask", "p1", "Ivan", "manual")
		up.waitRes(t, "r1")
		sendJoin(t, m, "j1", "s_1", "no_prompt", "p2", "Ivan", "ai")
		wantOK(t, up.waitRes(t, "j1"), "not_required")
		sendLeave(t, m, "l1", "s_1", "p1")
		up.waitRes(t, "l1")
		sendJoin(t, m, "j2", "s_1", "no_prompt", "p3", "Ivan", "manual")
		wantOK(t, up.waitRes(t, "j2"), "granted")
		if n := countSent(l.helper(0), "consent_request"); n != 2 {
			t.Fatalf("consent_request sent %d times", n)
		}
	})
}

func TestGrantedSecondPlace(t *testing.T) {
	op := func(name, kind string, granted, covered bool) opRec {
		return opRec{pid: name + kind, name: name, kind: kind, granted: granted, covered: covered}
	}
	cases := []struct {
		label      string
		openerOK   bool
		ops        []opRec
		name, kind string
		want       bool
	}{
		{"the other kind of an allowed operator", true, []opRec{op("A", "manual", true, true)}, "A", "ai", true},
		{"an allowed joiner", true, []opRec{op("A", "manual", true, true), op("B", "ai", true, true)}, "B", "manual", true},
		{"the same kind", true, []opRec{op("A", "manual", true, true)}, "A", "manual", false},
		{"another name", true, []opRec{op("A", "manual", true, true)}, "B", "ai", false},
		{"session opened without consent", false, []opRec{op("A", "manual", true, true)}, "A", "ai", false},
		{"the place was not allowed", true, []opRec{op("A", "manual", false, false)}, "A", "ai", false},
		{"the place was itself exempt", true, []opRec{op("A", "ai", false, true)}, "A", "manual", false},
		{"both places exist", true, []opRec{op("A", "manual", true, true), op("A", "ai", false, true)}, "A", "ai", false},
		{"nobody connected", true, nil, "A", "ai", false},
	}
	for _, c := range cases {
		s := &sess{openGranted: c.openerOK, operators: c.ops}
		if got := s.grantedSecondPlace(c.name, c.kind); got != c.want {
			t.Errorf("%s: %v, want %v", c.label, got, c.want)
		}
	}
}

// ---- 7: nothing becomes active or is added without consent, also when the policy comes on in between ----

func TestConsentBanComingOnBeforeActivationRefusesTheStart(t *testing.T) {
	refused := func(t *testing.T, m *Manager, up *fakeUp, h *fakeHelper) {
		t.Helper()
		wantRefused(t, up.waitRes(t, "r1"), "denied", true)
		waitIdle(t, m)
		waitClosed(t, h)
		if up.count("session_ended") != 0 {
			t.Fatalf("a session that never started was ended: %v", up.ended())
		}
	}
	t.Run("seen by the start itself", func(t *testing.T) {
		m, up, l, p := newBanTest(t, false, grantedNoPrompt)
		p.turnOnAfterNextRead()
		m.OnMessage(startMsg(t, "r1", "s_1", "no_prompt"))
		up.waitRes(t, "r1")
		refused(t, m, up, l.helper(0))
	})
	t.Run("logon screen", func(t *testing.T) {
		m, up, l := newLogonTest(t, grantedNoPrompt)
		p := &fakePolicy{}
		usePolicy(m, p)
		l.setUsers()
		p.turnOnAfterNextRead()
		startLogon(t, m, "r1", "s_1", "no_prompt", nil)
		up.waitRes(t, "r1")
		refused(t, m, up, l.helper(0))
		if up.count("session_target") != 0 {
			t.Fatal("session_target for a refused start")
		}
	})
	// the poll latched it while the helper had not confirmed yet, and the value is gone again
	t.Run("latched by the poll", func(t *testing.T) {
		m, up, l, p := newSlowTest(t, script{})
		m.OnMessage(startMsg(t, "r1", "s_1", "no_prompt"))
		waitFor(t, 3*time.Second, "indicator_show", func() bool { h := l.helper(0); return h != nil && h.hasSent("indicator_show") })
		p.set(true)
		if !m.CheckConsentPolicy() {
			t.Fatal("not latched")
		}
		p.set(false)
		h := l.helper(0)
		h.push(map[string]any{"t": "indicator_state", "shown": true})
		refused(t, m, up, h)
	})
}

func TestConsentBanComingOnDuringAnAllowedStartKeepsIt(t *testing.T) {
	m, up, _, p := newBanTest(t, false, granted)
	p.turnOnAfterNextRead()
	m.OnMessage(startMsg(t, "r1", "s_1", "ask"))
	wantOK(t, up.waitRes(t, "r1"), "granted")
	if !m.CheckConsentPolicy() {
		t.Fatal("not on")
	}
	wantStillActive(t, m, up)
}

func TestConsentBanComingOnBeforeAJoinerIsAddedRefusesIt(t *testing.T) {
	m, up, l, p := newBanTest(t, false, granted)
	h := activeMulti(t, m, up, l, "s_1")
	p.turnOnAfterNextRead()
	sendJoin(t, m, "j1", "s_1", "no_prompt", "p2", "Anna", "manual")
	wantRefused(t, up.waitRes(t, "j1"), "denied", true)
	if got := names(m); !reflect.DeepEqual(got, []string{"Ivan Petrov"}) {
		t.Fatalf("operators = %v", got)
	}
	if everNamed(h, "Anna") {
		t.Fatal("the refused joiner was on the indicator")
	}
	wantStillActive(t, m, up)
}

func TestConsentBanComingOnDuringAJoinKeepsTheSecondPlace(t *testing.T) {
	m, up, l, p := newBanTest(t, false, granted)
	activeMulti(t, m, up, l, "s_1")
	p.turnOnAfterNextRead()
	sendJoin(t, m, "j1", "s_1", "no_prompt", "p2", "Ivan Petrov", "ai")
	wantOK(t, up.waitRes(t, "j1"), "not_required")
	m.CheckConsentPolicy()
	wantStillActive(t, m, up)
}

func TestConsentBanComingOnDuringAJoinOfAnUnallowedSession(t *testing.T) {
	m, up, l, p := newBanTest(t, false, grantedNoPrompt)
	startWith(t, m, "r1", "s_1", "no_prompt", "p1", "Ivan Petrov")
	wantOK(t, up.waitRes(t, "r1"), "not_required")
	p.turnOnAfterNextRead()
	sendJoin(t, m, "j1", "s_1", "no_prompt", "p2", "Anna", "manual")
	if res := up.waitRes(t, "j1"); res["ok"] != false {
		t.Fatalf("join = %v", res)
	}
	wantPolicyEnd(t, m, up, "s_1")
	if everNamed(l.helper(0), "Anna") {
		t.Fatal("the refused joiner was on the indicator")
	}
}

// The activation check of a respawn stands on its own: here the latch is set and no sweep runs.
func TestConsentBanRespawnDoesNotReactivate(t *testing.T) {
	m, up, l, _ := newSlowTest(t, grantedNoPrompt, script{})
	m.OnMessage(startMsg(t, "r1", "s_1", "no_prompt"))
	wantOK(t, up.waitRes(t, "r1"), "not_required")
	m.mu.Lock()
	m.consentOn = true
	m.mu.Unlock()
	_ = l.helper(0).Close() // helper crash
	waitFor(t, 3*time.Second, "respawn", func() bool {
		h := l.helper(1)
		return up.ended() != nil || (h != nil && h.hasSent("indicator_show"))
	})
	if h := l.helper(1); h != nil {
		h.push(map[string]any{"t": "indicator_state", "shown": true})
	}
	wantPolicyEnd(t, m, up, "s_1")
	if h := l.helper(1); h != nil {
		waitClosed(t, h)
	}
}

// The same for a session that follows the console: the check before the relocated session is active again.
func TestConsentBanRelocationDoesNotReactivate(t *testing.T) {
	m, up, l, _ := newSlowLogonTest(t, grantedNoPrompt, script{})
	l.setConsole(2, true)
	l.setUsers(lw(2, "1001", `EXAMPLE\aaron`, winusers.StateActive, true))
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	wantOK(t, up.waitRes(t, "r1"), "not_required")
	l.setUsers()
	l.setConsole(0, false)
	l.setGone(2)
	m.SessionEvent(EvLogoff, 2)
	l.setConsole(7, true)
	waitFor(t, 3*time.Second, "relocated helper", func() bool { h := l.helper(1); return h != nil && h.hasSent("indicator_show") })
	m.mu.Lock()
	m.consentOn = true
	m.mu.Unlock()
	l.helper(1).push(map[string]any{"t": "indicator_state", "shown": true})
	wantPolicyEnd(t, m, up, "s_1")
	waitClosed(t, l.helper(1))
	for _, f := range up.targets() {
		if tg, _ := f["target"].(map[string]any); tg["win_session"] == float64(7) {
			t.Fatalf("the relay was told of the new place: %v", f)
		}
	}
}

// ---- 8: the policy comes on while sessions run ----

func TestConsentBanEndsSessionsOpenedWithoutConsent(t *testing.T) {
	t.Run("no_prompt", func(t *testing.T) {
		m, up, l, p := newBanTest(t, false, grantedNoPrompt)
		m.OnMessage(startMsg(t, "r1", "s_1", "no_prompt"))
		wantOK(t, up.waitRes(t, "r1"), "not_required")
		p.set(true)
		if !m.CheckConsentPolicy() {
			t.Fatal("not on")
		}
		wantPolicyEnd(t, m, up, "s_1")
		waitClosed(t, l.helper(0))
		m.CheckConsentPolicy()
		if n := up.count("session_ended"); n != 1 {
			t.Fatalf("session_ended sent %d times", n)
		}
	})
	t.Run("logon screen", func(t *testing.T) {
		m, up, l := newLogonTest(t, grantedNoPrompt)
		p := &fakePolicy{}
		usePolicy(m, p)
		l.setUsers()
		startLogon(t, m, "r1", "s_1", "no_prompt", nil)
		up.waitRes(t, "r1")
		p.set(true)
		m.CheckConsentPolicy()
		wantPolicyEnd(t, m, up, "s_1")
		waitClosed(t, l.helper(0))
	})
	t.Run("respawning", func(t *testing.T) {
		m, up, l, p := newSlowTest(t, grantedNoPrompt, script{})
		m.OnMessage(startMsg(t, "r1", "s_1", "no_prompt"))
		up.waitRes(t, "r1")
		_ = l.helper(0).Close()
		waitFor(t, 3*time.Second, "respawn", func() bool { h := l.helper(1); return h != nil && h.hasSent("indicator_show") })
		p.set(true)
		m.CheckConsentPolicy()
		wantPolicyEnd(t, m, up, "s_1")
		waitClosed(t, l.helper(1))
	})
}

func TestConsentBanKeepsAnAllowedSession(t *testing.T) {
	m, up, l, p := newBanTest(t, false, granted)
	h := activeMulti(t, m, up, l, "s_1")
	// let in while the requirement was off: one asked, one the second place of the allowed opener
	sendJoin(t, m, "j1", "s_1", "ask", "p2", "Anna", "manual")
	wantOK(t, up.waitRes(t, "j1"), "granted")
	sendJoin(t, m, "j2", "s_1", "no_prompt", "p3", "Ivan Petrov", "ai")
	wantOK(t, up.waitRes(t, "j2"), "not_required")
	p.set(true)
	m.CheckConsentPolicy()
	wantStillActive(t, m, up)
	// the first place leaving takes nothing from the second one
	sendLeave(t, m, "l1", "s_1", "p1")
	up.waitRes(t, "l1")
	m.CheckConsentPolicy()
	m.CheckConsentPolicy()
	wantStillActive(t, m, up)
	if h.isClosed() {
		t.Fatal("the helper was closed")
	}
}

// Frames carry no participant, so one participant who was never allowed ends the session for all.
func TestConsentBanEndsASessionWithAnUnallowedParticipant(t *testing.T) {
	for _, left := range []bool{false, true} {
		t.Run(fmt.Sprintf("left=%v", left), func(t *testing.T) {
			m, up, l, p := newBanTest(t, false, granted)
			activeMulti(t, m, up, l, "s_1")
			sendJoin(t, m, "j1", "s_1", "no_prompt", "p2", "Anna", "manual")
			wantOK(t, up.waitRes(t, "j1"), "not_required")
			if left {
				sendLeave(t, m, "l1", "s_1", "p2")
				up.waitRes(t, "l1")
			}
			p.set(true)
			m.CheckConsentPolicy()
			if left {
				wantStillActive(t, m, up)
				return
			}
			wantPolicyEnd(t, m, up, "s_1")
			waitClosed(t, l.helper(0))
		})
	}
}

// Nobody stays in as the second place of a place that was itself never allowed.
func TestConsentBanEndsAChainOfSecondPlaces(t *testing.T) {
	m, up, l, p := newBanTest(t, false, granted)
	startKind(t, m, "r1", "s_1", "ask", "p1", "Ivan", "manual")
	up.waitRes(t, "r1")
	sendJoin(t, m, "j1", "s_1", "no_prompt", "p2", "Ivan", "ai")
	wantOK(t, up.waitRes(t, "j1"), "not_required")
	sendLeave(t, m, "l1", "s_1", "p1")
	up.waitRes(t, "l1")
	sendJoin(t, m, "j2", "s_1", "no_prompt", "p3", "Ivan", "manual")
	wantOK(t, up.waitRes(t, "j2"), "not_required")
	p.set(true)
	m.CheckConsentPolicy()
	wantPolicyEnd(t, m, up, "s_1")
	waitClosed(t, l.helper(0))
}

func TestConsentBanEndsASessionOpenedWithoutConsentAfterTheOpenerLeft(t *testing.T) {
	m, up, l, p := newBanTest(t, false, granted)
	startWith(t, m, "r1", "s_1", "no_prompt", "p1", "Ivan Petrov")
	wantOK(t, up.waitRes(t, "r1"), "not_required")
	sendJoin(t, m, "j1", "s_1", "ask", "p2", "Anna", "manual")
	wantOK(t, up.waitRes(t, "j1"), "granted")
	sendLeave(t, m, "l1", "s_1", "p1")
	up.waitRes(t, "l1")
	p.set(true)
	m.CheckConsentPolicy()
	wantPolicyEnd(t, m, up, "s_1")
	waitClosed(t, l.helper(0))
}

// ---- 9: on at once, off only with a new process ----

func TestConsentBanIsLatched(t *testing.T) {
	m, up, l, p := newBanTest(t, true, granted)
	p.set(false)
	if !m.CheckConsentPolicy() {
		t.Fatal("removing the value switched the requirement off")
	}
	m.OnMessage(startMsg(t, "r1", "s_1", "no_prompt"))
	wantOK(t, up.waitRes(t, "r1"), "granted")
	sendJoin(t, m, "j1", "s_1", "no_prompt", "p2", "Anna", "manual")
	wantOK(t, up.waitRes(t, "j1"), "granted")
	if n := countSent(l.helper(0), "consent_request"); n != 2 {
		t.Fatalf("consent_request sent %d times", n)
	}

	lm, lup, ll := newLogonTest(t, grantedNoPrompt)
	lp := &fakePolicy{on: true}
	usePolicy(lm, lp)
	lp.set(false)
	ll.setUsers()
	startLogon(t, lm, "r1", "s_1", "no_prompt", nil)
	wantRefused(t, lup.waitRes(t, "r1"), "no_user", true)

	// a restarted service starts from the value
	m2, up2, _, _ := newBanTest(t, false, grantedNoPrompt)
	m2.OnMessage(startMsg(t, "r1", "s_1", "no_prompt"))
	wantOK(t, up2.waitRes(t, "r1"), "not_required")
}

func watchInBackground(m *Manager, ctx context.Context, every time.Duration) <-chan struct{} {
	done := make(chan struct{})
	go func() { m.WatchConsentPolicy(ctx, every); close(done) }()
	return done
}

func wantReturns(t *testing.T, what string, done <-chan struct{}) {
	t.Helper()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatalf("%s did not return", what)
	}
}

func TestWatchConsentPolicyEndsRunningSessions(t *testing.T) {
	m, up, l, p := newBanTest(t, false, grantedNoPrompt)
	m.OnMessage(startMsg(t, "r1", "s_1", "no_prompt"))
	wantOK(t, up.waitRes(t, "r1"), "not_required")
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := watchInBackground(m, ctx, 5*time.Millisecond)
	p.set(true)
	wantPolicyEnd(t, m, up, "s_1")
	waitClosed(t, l.helper(0))
	cancel()
	wantReturns(t, "WatchConsentPolicy after its context", done)
}

func TestWatchConsentPolicyStops(t *testing.T) {
	if DefaultConsentPoll != 15*time.Second {
		t.Fatalf("DefaultConsentPoll = %v", DefaultConsentPoll)
	}
	t.Run("context", func(t *testing.T) {
		m, _, _, _ := newBanTest(t, false, granted)
		ctx, cancel := context.WithCancel(context.Background())
		done := watchInBackground(m, ctx, 0) // 0 = the default
		cancel()
		wantReturns(t, "WatchConsentPolicy", done)
	})
	t.Run("manager closed", func(t *testing.T) {
		m, _, _, p := newBanTest(t, false, granted)
		done := watchInBackground(m, context.Background(), 5*time.Millisecond)
		waitFor(t, 3*time.Second, "two polls", func() bool { return p.count() >= 3 })
		m.Close()
		wantReturns(t, "WatchConsentPolicy", done)
	})
	t.Run("no policy", func(t *testing.T) {
		m, _, _ := newTest(t, granted)
		wantReturns(t, "WatchConsentPolicy", watchInBackground(m, context.Background(), 5*time.Millisecond))
	})
}

// ---- 10: a quick-support session ----

// A manager given no policy (quick mode, the headless build) keeps the quick rules.
func TestConsentNoPolicyLeavesQuickAsItWas(t *testing.T) {
	m, up, l, _ := newQuick(t, granted)
	startKind(t, m, "r1", "s_1", "no_prompt", "p1", "Anna Operator", "ai")
	wantOK(t, up.waitRes(t, "r1"), "not_required")
	sendJoin(t, m, "j1", "s_1", "no_prompt", "p2", "Anna Operator", "manual")
	wantOK(t, up.waitRes(t, "j1"), "not_required")
	if l.helper(0).hasSent("consent_request") {
		t.Fatal("asked")
	}
}

// ---- 11: a session never reaches another Windows user ----

func TestConsentBanFollowSessionNeverMoves(t *testing.T) {
	places := []struct {
		name  string
		users []winusers.User
	}{
		{"the logon screen", nil},
		{"another user", []winusers.User{lw(7, "1002", `EXAMPLE\alice`, winusers.StateActive, false)}},
	}
	follow := func(t *testing.T) (*Manager, *fakeUp, *fakeConsoleTL, *fakePolicy) {
		t.Helper()
		m, up, l, p := newSlowLogonTest(t, grantedNoPrompt)
		l.setConsole(2, true)
		l.setUsers(lw(2, "1001", `EXAMPLE\aaron`, winusers.StateActive, true))
		startLogon(t, m, "r1", "s_1", "no_prompt", nil)
		wantOK(t, up.waitRes(t, "r1"), "not_required")
		return m, up, l, p
	}
	leave := func(m *Manager, l *fakeConsoleTL) {
		l.setUsers()
		l.setConsole(0, false)
		l.setGone(2)
		m.SessionEvent(EvLogoff, 2)
	}
	wantNoMove := func(t *testing.T, l *fakeConsoleTL) {
		t.Helper()
		if got := l.wins(); !reflect.DeepEqual(got, []uint32{2}) {
			t.Fatalf("launches = %v", got)
		}
	}
	for _, place := range places {
		t.Run("latched, then "+place.name, func(t *testing.T) {
			m, up, l, _ := follow(t)
			m.mu.Lock()
			m.consentOn = true // no sweep: the move itself must refuse
			m.mu.Unlock()
			leave(m, l)
			l.setUsers(place.users...)
			l.setConsole(7, true)
			wantPolicyEnd(t, m, up, "s_1")
			wantNoMove(t, l)
		})
	}
	t.Run("switched on while moving", func(t *testing.T) {
		m, up, l, p := follow(t)
		leave(m, l)
		p.set(true)
		m.CheckConsentPolicy()
		wantPolicyEnd(t, m, up, "s_1")
		l.setConsole(7, true)
		m.SessionEvent(EvConnect, 7)
		wantNoMove(t, l)
	})
	t.Run("repin", func(t *testing.T) {
		m, _, _, _ := follow(t)
		m.mu.Lock()
		m.consentOn = true
		s := curSess(m)
		win, sid := s.win, s.targetSID
		m.mu.Unlock()
		taken, banned := m.repin(s, lw(7, "1002", `EXAMPLE\alice`, winusers.StateActive, false), true)
		if taken || !banned {
			t.Fatalf("repin = taken %v, banned %v", taken, banned)
		}
		m.mu.Lock()
		defer m.mu.Unlock()
		if s.win != win || s.targetSID != sid {
			t.Fatalf("the pin moved: win %d sid %q", s.win, s.targetSID)
		}
	})
}

func TestConsentBanUserSigningInIsNotTakenIntoTheSession(t *testing.T) {
	m, up, l, _ := newSlowLogonTest(t, grantedNoPrompt)
	l.setUsers()
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	wantOK(t, up.waitRes(t, "r1"), "not_required")
	waitTarget(t, up, 3, "logon")
	m.mu.Lock()
	m.consentOn = true
	s := curSess(m)
	m.mu.Unlock()
	l.setUsers(lw(3, "1001", `EXAMPLE\aaron`, winusers.StateActive, false))
	m.followReconcile(s)
	m.mu.Lock()
	sid := s.targetSID
	m.mu.Unlock()
	if sid != "" {
		t.Fatalf("the signed-in user was taken into the pin: %q", sid)
	}
}

func TestConsentBanAllowedSessionStaysWithItsUser(t *testing.T) {
	m, up, l := newLogonTest(t, granted)
	usePolicy(m, &fakePolicy{on: true})
	l.setConsole(2, true)
	l.setUsers(lw(2, "1001", `EXAMPLE\aaron`, winusers.StateActive, false), lw(9, "1002", `EXAMPLE\alice`, winusers.StateActive, false))
	startT(t, m, "r1", "s_1", "no_prompt", tgt("1001", 2))
	wantOK(t, up.waitRes(t, "r1"), "granted")
	l.setConsole(9, true)
	m.SessionEvent(EvConnect, 9)
	m.SessionEvent(EvLogon, 9)
	wantStillActive(t, m, up)
	m.SessionEvent(EvLogoff, 2)
	if e := waitEnded(t, up); e["by"] != "user_logoff" {
		t.Fatalf("ended = %v", e)
	}
	if got := l.wins(); !reflect.DeepEqual(got, []uint32{2}) {
		t.Fatalf("launches = %v", got)
	}
}

// ---- 12: the log ----

type logBuf struct {
	mu    sync.Mutex
	lines []string
}

func (b *logBuf) logf(format string, args ...any) {
	b.mu.Lock()
	b.lines = append(b.lines, fmt.Sprintf(format, args...))
	b.mu.Unlock()
}

// with returns the lines that hold every one of subs.
func (b *logBuf) with(subs ...string) []string {
	b.mu.Lock()
	defer b.mu.Unlock()
	var out []string
next:
	for _, line := range b.lines {
		for _, s := range subs {
			if !strings.Contains(line, s) {
				continue next
			}
		}
		out = append(out, line)
	}
	return out
}

func TestConsentPolicyLogsItsStateAndTheModes(t *testing.T) {
	log := &logBuf{}
	up := newFakeUp()
	l := &fakeLauncher{scripts: []script{granted}}
	m := New(up, l, testTimeouts, log.logf)
	t.Cleanup(m.Close)
	p := &fakePolicy{}
	usePolicy(m, p)
	states := func() int { return len(log.with("consent policy:", testPolicySource)) }
	if states() != 1 || len(log.with(testPolicySource, ": off (not set)")) != 1 {
		t.Fatalf("start lines = %q", log.with("consent policy:"))
	}
	m.CheckConsentPolicy()
	m.CheckConsentPolicy()
	if states() != 1 {
		t.Fatalf("an unchanged state was logged again: %q", log.with("consent policy:"))
	}
	p.set(true)
	m.CheckConsentPolicy()
	m.CheckConsentPolicy()
	if states() != 2 || len(log.with(testPolicySource, ": on (REG_DWORD 1)")) != 1 {
		t.Fatalf("change lines = %q", log.with("consent policy:"))
	}

	m.OnMessage(startMsg(t, "r1", "s_1", "no_prompt"))
	wantOK(t, up.waitRes(t, "r1"), "granted")
	if len(log.with("s_1", "start", "mode=ask", `requested="no_prompt"`)) != 1 {
		t.Fatalf("start log = %q", log.with("s_1"))
	}
	sendJoin(t, m, "j1", "s_1", "no_prompt", "p2", "Anna", "manual")
	wantOK(t, up.waitRes(t, "j1"), "granted")
	if len(log.with("s_1", "join", "mode=ask", `requested="no_prompt"`)) != 1 {
		t.Fatalf("join log = %q", log.with("s_1"))
	}

	p.set(false)
	m.CheckConsentPolicy()
	if len(log.with(testPolicySource, "until the service restarts")) == 0 {
		t.Fatalf("latched lines = %q", log.with("consent policy:"))
	}
}

// ---- 13: locks, goroutines, races ----

// returnsSoon fails when f blocks: a lock the daemon holds where it must not.
func returnsSoon(t *testing.T, what string, f func()) {
	t.Helper()
	done := make(chan struct{})
	go func() { f(); close(done) }()
	wantReturns(t, what, done)
}

func TestConsentPolicyIsReadWithoutLocks(t *testing.T) {
	m, up, l := newTest(t, granted)
	p := &fakePolicy{inRead: func() {
		m.Active()
		m.OperatorNames()
	}}
	returnsSoon(t, "SetConsentPolicy", func() { usePolicy(m, p) })
	m.OnMessage(startMsg(t, "r1", "s_1", "ask"))
	wantOK(t, up.waitRes(t, "r1"), "granted")
	sendJoin(t, m, "j1", "s_1", "no_prompt", "p2", "Anna", "manual")
	wantOK(t, up.waitRes(t, "j1"), "not_required")
	p.set(true)
	returnsSoon(t, "CheckConsentPolicy", func() { m.CheckConsentPolicy() })
	wantPolicyEnd(t, m, up, "s_1")
	waitClosed(t, l.helper(0))
}

func TestConsentPolicyASlowReadHoldsNothingUp(t *testing.T) {
	m, up, l, p := newBanTest(t, false, granted)
	activeMulti(t, m, up, l, "s_1")
	entered, release := make(chan struct{}), make(chan struct{})
	var once sync.Once
	p.mu.Lock()
	p.inRead = func() {
		first := false
		once.Do(func() { first = true })
		if first {
			close(entered)
			<-release
		}
	}
	p.mu.Unlock()
	checked := make(chan struct{})
	go func() { m.CheckConsentPolicy(); close(checked) }()
	wantReturns(t, "the read", entered)
	returnsSoon(t, "Active and OperatorNames", func() { m.Active(); m.OperatorNames() })
	sendJoin(t, m, "j1", "s_1", "ask", "p2", "Anna", "manual")
	wantOK(t, up.waitRes(t, "j1"), "granted")
	close(release)
	wantReturns(t, "CheckConsentPolicy", checked)
}

func TestConsentSweepHoldsNoLockWhileAHelperCloses(t *testing.T) {
	m, up, l := newParTest(t, 2)
	p := &fakePolicy{}
	usePolicy(m, p)
	block := make(chan struct{})
	var once sync.Once
	release := func() { once.Do(func() { close(block) }) }
	t.Cleanup(release)
	l.mu.Lock()
	l.block["s_1"] = block
	l.mu.Unlock()
	req(t, m, map[string]any{"t": "session_start", "id": "r1", "session_id": "s_1", "kind": "manual", "mode": "no_prompt",
		"participant_id": "p1", "operator": map[string]any{"name": "Ivan Petrov"}, "target": parTarget(2), "stream": 1})
	wantOK(t, up.waitRes(t, "r1"), "not_required")
	p.set(true)
	checked := make(chan struct{})
	go func() { m.CheckConsentPolicy(); close(checked) }()
	h := l.h("s_1")
	waitFor(t, 3*time.Second, "helper Close", h.closeCalled.Load)
	returnsSoon(t, "Active and a second check", func() { m.Active(); m.OperatorNames(); m.CheckConsentPolicy() })
	release()
	wantReturns(t, "CheckConsentPolicy", checked)
}

// Starts and joins racing the switch: whoever is still connected afterwards was allowed by the user.
func TestConsentBanRacingStartsAndJoins(t *testing.T) {
	const users = 4
	for round := 0; round < 6; round++ {
		m, up, _ := newParTest(t, users)
		p := &fakePolicy{}
		usePolicy(m, p)
		ctx, cancel := context.WithCancel(context.Background())
		watched := watchInBackground(m, ctx, time.Millisecond)

		send := func(frames []map[string]any, flip bool) {
			var wg sync.WaitGroup
			for i, f := range frames {
				b := msg(t, f)
				wg.Add(1)
				go func() { defer wg.Done(); m.OnMessage(b) }()
				if flip && i == round%len(frames) {
					wg.Add(1)
					go func() { defer wg.Done(); p.set(true); m.CheckConsentPolicy() }()
				}
			}
			wg.Wait()
		}
		sid := func(i int) string { return fmt.Sprintf("s_%d", i) }
		var starts, joins []map[string]any
		for i := 0; i < users; i++ {
			mode := []string{"no_prompt", "ask"}[i%2]
			starts = append(starts, map[string]any{"t": "session_start", "id": "r" + sid(i), "session_id": sid(i), "kind": "manual",
				"mode": mode, "participant_id": "p1", "operator": map[string]any{"name": "Ivan Petrov"}, "consent_timeout_s": 1,
				"target": parTarget(uint32(2 + i)), "stream": i + 1})
			joins = append(joins, map[string]any{"t": "session_join", "id": "j" + sid(i), "session_id": sid(i), "kind": "manual",
				"mode": "no_prompt", "participant_id": "p2", "operator": map[string]any{"name": "Anna"}, "consent_timeout_s": 1})
		}
		// even rounds switch while the sessions start, odd ones while the second operators join
		send(starts, round%2 == 0)
		startRes := make([]map[string]any, users)
		for i := range startRes {
			startRes[i] = up.waitRes(t, "r"+sid(i))
		}
		send(joins, round%2 == 1)
		joinRes := make([]map[string]any, users)
		for i := range joinRes {
			joinRes[i] = up.waitRes(t, "j"+sid(i))
		}
		m.CheckConsentPolicy()
		for i := 0; i < users; i++ {
			if !isLive(m, sid(i)) {
				continue
			}
			for _, res := range []map[string]any{startRes[i], joinRes[i]} {
				if res["ok"] == true && res["consent"] != "granted" {
					b, _ := json.Marshal(res)
					t.Errorf("round %d: %s is live with somebody who was never allowed: %s", round, sid(i), b)
				}
			}
		}
		cancel()
		wantReturns(t, "WatchConsentPolicy", watched)
		m.Close()
	}
}
