// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package contracttest

import (
	"context"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/session"
	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// "Target user (multi-user PCs)" (PROTOCOL.md), black box over the exported API: session_start / session_join
// carry an optional target {sid, win_session}; the helper runs ONLY in the target user's Windows session; the res
// reports where; refusals are user_not_active (+reason), target_ambiguous and, for a join, busy_other_user.

const csid = "S-1-5-21-1-1-1-"

type targetLauncher struct {
	*fakeLauncher
	mu     sync.Mutex
	users  []winusers.User
	defWin uint32
	defOK  bool
	in     []uint32
	plain  int
}

func (l *targetLauncher) Users() []winusers.User {
	l.mu.Lock()
	defer l.mu.Unlock()
	return append([]winusers.User(nil), l.users...)
}
func (l *targetLauncher) DefaultSession() (uint32, bool) { return l.defWin, l.defOK }
func (l *targetLauncher) Launch(ctx context.Context, id string) (session.Helper, error) {
	l.mu.Lock()
	l.plain++
	l.mu.Unlock()
	return l.fakeLauncher.Launch(ctx, id)
}
func (l *targetLauncher) LaunchIn(ctx context.Context, id string, win uint32) (session.Helper, error) {
	l.mu.Lock()
	l.in = append(l.in, win)
	l.mu.Unlock()
	return l.fakeLauncher.Launch(ctx, id)
}
func (l *targetLauncher) wins() []uint32 {
	l.mu.Lock()
	defer l.mu.Unlock()
	return append([]uint32(nil), l.in...)
}

var _ session.TargetLauncher = (*targetLauncher)(nil)

func newTargetRig(t *testing.T, scripts ...helperScript) (*rig, *targetLauncher) {
	if len(scripts) == 0 {
		scripts = []helperScript{happy}
	}
	up := &fakeUplink{t: t}
	tl := &targetLauncher{fakeLauncher: &fakeLauncher{user: true, scripts: scripts}, defWin: 9, defOK: true,
		users: []winusers.User{
			{WinSession: 9, SID: csid + "1001", Login: `EXAMPLE\aaron`, State: "active", Console: true},
			{WinSession: 18, SID: csid + "1002", Login: `EXAMPLE\alice`, State: "active"},
			{WinSession: 21, SID: csid + "1003", Login: `EXAMPLE\bob`, State: "disconnected"},
			{WinSession: 30, SID: csid + "1004", Login: `EXAMPLE\twice`, State: "active"},
			{WinSession: 31, SID: csid + "1004", Login: `EXAMPLE\twice`, State: "active"},
		}}
	r := &rig{t: t, up: up, l: tl.fakeLauncher}
	r.m = session.New(up, tl, fastTimeouts(), t.Logf)
	t.Cleanup(r.m.Close)
	return r, tl
}

func target(tail string, win int) jm {
	m := jm{}
	if tail != "" {
		m["sid"] = csid + tail
	}
	if win != 0 {
		m["win_session"] = win
	}
	return m
}

func TestTargetStartLaunchesInTheTargetWindowsSession(t *testing.T) {
	r, tl := newTargetRig(t)
	r.start("r1", "s1", jm{"target": target("1002", 18)})
	res := r.waitRes("r1")
	if !isOK(res) || res["consent"] != "granted" {
		t.Fatalf("res = %v", res)
	}
	if got := tl.wins(); !reflect.DeepEqual(got, []uint32{18}) || tl.plain != 0 {
		t.Fatalf("helper started in %v (plain launches %d), want only Windows session 18", got, tl.plain)
	}
	tg, _ := res["target"].(map[string]any)
	if tg["win_session"] != float64(18) || tg["sid"] != csid+"1002" || tg["login"] != `EXAMPLE\alice` {
		t.Fatalf("res.target = %v", res["target"])
	}
	// consent and the indicator went to that helper before the relay heard ok
	h := r.l.helper(0)
	if len(h.got("consent_request")) != 1 || h.index("consent_request") > h.index("indicator_show") {
		t.Fatalf("helper got %v", h.received())
	}
}

func TestTargetStartWithoutTargetLandsInTheDefaultSession(t *testing.T) {
	r, tl := newTargetRig(t)
	tl.mu.Lock()
	for i := range tl.users {
		if tl.users[i].WinSession != 9 {
			tl.users[i].State = "disconnected" // one active user: the console one
		}
	}
	tl.mu.Unlock()
	r.start("r1", "s1", nil)
	res := r.waitRes("r1")
	if !isOK(res) {
		t.Fatalf("res = %v", res)
	}
	if got := tl.wins(); !reflect.DeepEqual(got, []uint32{9}) {
		t.Fatalf("wins = %v, want the default session [9]", got)
	}
	if tg, _ := res["target"].(map[string]any); tg["win_session"] != float64(9) || tg["sid"] != csid+"1001" {
		t.Fatalf("res.target = %v", res["target"])
	}
}

func TestUntargetedStartWithSeveralActiveUsersIsTargetRequired(t *testing.T) {
	// the relay's list may be stale (or an old relay sends no target): the daemon's own live list decides
	r, tl := newTargetRig(t) // users 1001, 1002, 1004 are active
	r.start("r1", "s1", nil)
	res := r.waitRes("r1")
	if isOK(res) || res["error"] != "target_required" {
		t.Fatalf("res = %v", res)
	}
	if got := tl.wins(); len(got) != 0 || tl.plain != 0 || r.l.launches() != 0 {
		t.Fatalf("launched: wins %v plain %d helpers %d", got, tl.plain, r.l.launches())
	}
}

func TestTargetRefusalsCarryCodeAndReason(t *testing.T) {
	cases := []struct {
		name, mode   string
		target       jm
		code, reason string
	}{
		{"disconnected user in ask mode", "ask", target("1003", 21), "user_not_active", "disconnected"},
		{"user not logged on", "ask", target("7777", 0), "user_not_active", "not_logged_on"},
		{"no such Windows session", "no_prompt", target("", 99), "user_not_active", "not_logged_on"},
		{"two active sessions of the user", "ask", target("1004", 0), "target_ambiguous", ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			r, tl := newTargetRig(t)
			r.start("r1", "s1", jm{"mode": tc.mode, "target": tc.target})
			res := r.waitRes("r1")
			if isOK(res) || res["error"] != tc.code {
				t.Fatalf("res = %v, want %s", res, tc.code)
			}
			if tc.reason == "" {
				if _, has := res["reason"]; has {
					t.Fatalf("unexpected reason: %v", res)
				}
			} else if res["reason"] != tc.reason {
				t.Fatalf("reason = %v, want %s", res["reason"], tc.reason)
			}
			if r.l.launches() != 0 || len(tl.wins()) != 0 || tl.plain != 0 {
				t.Fatal("a helper was launched for a refused target")
			}
			if r.up.count("consent_request") != 0 {
				t.Fatal("prompted")
			}
			waitFor(t, 2*time.Second, "idle", func() bool { return !r.m.Active() })
			// and the PC is free for the next session
			r.start("r2", "s2", jm{"target": target("1002", 18)})
			if res := r.waitRes("r2"); !isOK(res) {
				t.Fatalf("next start: %v", res)
			}
		})
	}
}

// Rule f: a disconnected session has no display, so even a no_prompt start does not pin it (the logon screen is the
// way to a PC with nobody at it: PROTOCOL.md "Logon screen").
func TestTargetDisconnectedUserIsRefusedEvenWithNoPrompt(t *testing.T) {
	r, tl := newTargetRig(t)
	r.start("r1", "s1", jm{"mode": "no_prompt", "target": target("1003", 21)})
	res := r.waitRes("r1")
	if isOK(res) || res["error"] != "user_not_active" || res["reason"] != "disconnected" {
		t.Fatalf("res = %v", res)
	}
	if len(tl.wins()) != 0 || tl.plain != 0 {
		t.Fatalf("a helper was launched: wins = %v", tl.wins())
	}
}

func TestTargetOnAPlainLauncherIsABadRequest(t *testing.T) {
	r := newRig(t)
	r.start("r1", "s1", jm{"target": target("1002", 18)})
	res := r.waitRes("r1")
	if isOK(res) {
		t.Fatalf("accepted: %v", res)
	}
	e, _ := res["error"].(string)
	d, _ := res["detail"].(string)
	if !strings.HasPrefix(e, "bad_request") || !strings.Contains(e+d, "target unsupported") {
		t.Fatalf("error %q detail %q", e, d)
	}
	if r.l.launches() != 0 {
		t.Fatal("launched")
	}
}

func TestTargetJoinMismatchIsBusyOtherUser(t *testing.T) {
	r, _ := newTargetRig(t)
	r.start("r1", "s1", jm{"target": target("1002", 18), "participant_id": "p1"})
	if !isOK(r.waitRes("r1")) {
		t.Fatal("open")
	}
	h := r.l.helper(0)
	join := func(id, mode string, tg jm) jm {
		m := jm{"t": "session_join", "id": id, "session_id": "s1", "participant_id": "p-" + id, "mode": mode, "kind": "manual",
			"operator": jm{"name": "Anna " + id}, "purpose": "help", "consent_timeout_s": 1}
		if tg != nil {
			m["target"] = tg
		}
		r.deliver(m)
		return r.waitRes(id)
	}
	prompts := len(h.got("consent_request"))
	res := join("j1", "ask", target("1001", 9))
	if isOK(res) || res["error"] != "busy_other_user" {
		t.Fatalf("res = %v", res)
	}
	if len(h.got("consent_request")) != prompts {
		t.Fatal("the refused joiner was prompted")
	}
	if !r.m.Active() || r.up.count("session_ended") != 0 {
		t.Fatal("the running session was disturbed")
	}
	// the running user's own target, or no target at all, joins
	if res := join("j2", "ask", target("1002", 18)); !isOK(res) {
		t.Fatalf("matching join: %v", res)
	}
	if res := join("j3", "no_prompt", nil); !isOK(res) {
		t.Fatalf("join without a target: %v", res)
	}
	if got := r.m.OperatorNames(); len(got) != 3 {
		t.Fatalf("operators = %v", got)
	}
}

func TestTargetSessionOnlyEndsWithTheTargetsOwnLogoff(t *testing.T) {
	r, tl := newTargetRig(t)
	r.start("r1", "s1", jm{"target": target("1002", 18)})
	if !isOK(r.waitRes("r1")) {
		t.Fatal("open")
	}
	// other users come and go on the RDS host: ignored
	for _, ev := range []session.OSEvent{session.EvLogon, session.EvConnect, session.EvLogoff, session.EvDisconnect} {
		r.m.SessionEvent(ev, 9)
		r.m.SessionEvent(ev, 30)
	}
	never(t, 150*time.Millisecond, "the session ended because other users logged on/off", func() bool { return r.up.count("session_ended") > 0 })
	// the target reconnects: the helper is brought up again in the same session
	r.m.SessionEvent(session.EvConnect, 18)
	waitFor(t, 3*time.Second, "respawn", func() bool { return len(tl.wins()) == 2 })
	if got := tl.wins(); !reflect.DeepEqual(got, []uint32{18, 18}) {
		t.Fatalf("wins = %v", got)
	}
	waitFor(t, 3*time.Second, "indicator confirmed again", func() bool { return r.l.helper(1) != nil && len(r.l.helper(1).got("indicator_show")) > 0 })
	// the target disconnects: the session ends
	r.m.SessionEvent(session.EvDisconnect, 18)
	waitFor(t, 3*time.Second, "session_ended", func() bool { return r.up.count("session_ended") == 1 })
	if end := r.up.find("session_ended", ""); end["by"] != "user_logoff" {
		t.Fatalf("by = %v, want user_logoff", end["by"])
	}
}

func TestTargetLockedUserIsRefusedInsteadOfAsked(t *testing.T) {
	r, tl := newTargetRig(t)
	tl.mu.Lock()
	for i := range tl.users {
		tl.users[i].Locked = tl.users[i].WinSession == 18
	}
	tl.mu.Unlock()
	r.start("r1", "s1", jm{"target": target("1002", 18)})
	res := r.waitRes("r1")
	if d, _ := res["detail"].(string); isOK(res) || res["error"] != "no_user" || !strings.HasPrefix(d, "user_locked") {
		t.Fatalf("res = %v", res)
	}
	if got := tl.wins(); len(got) != 0 {
		t.Fatalf("a helper was started in %v", got)
	}
}
