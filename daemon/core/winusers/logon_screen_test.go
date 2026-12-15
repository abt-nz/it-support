// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package winusers_test

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// The logon-screen pick and the `locked` flag (PROTOCOL.md "Logon screen").

func usr(win uint32, tail, state string, locked bool) winusers.User {
	return winusers.User{WinSession: win, SID: "S-1-5-21-1-1-1-" + tail, Login: `EXAMPLE\u` + tail, State: state, Locked: locked}
}

func TestConsolePick(t *testing.T) {
	a, d := winusers.StateActive, winusers.StateDisconnected
	disc := &winusers.Refusal{Code: winusers.CodeNotActive, Reason: winusers.ReasonDisconnected}
	cases := []struct {
		name    string
		users   []winusers.User
		console uint32
		want    winusers.User
		refusal *winusers.Refusal
	}{
		{"nobody at all: the bare console session", nil, 3, winusers.User{WinSession: 3, Console: true}, nil},
		{"only a disconnected user elsewhere: the console is the logon screen", []winusers.User{usr(2, "1", d, false)}, 3,
			winusers.User{WinSession: 3, Console: true}, nil},
		{"a locked user at the console is the pick", []winusers.User{usr(3, "1", a, true)}, 3, usr(3, "1", a, true), nil},
		{"an unlocked user at the console (just signed in) is the pick", []winusers.User{usr(3, "1", a, false)}, 3, usr(3, "1", a, false), nil},
		{"an RDS user elsewhere is never picked", []winusers.User{usr(9, "2", a, false)}, 3, winusers.User{WinSession: 3, Console: true}, nil},
		{"the console id names a disconnected entry: lists disagree", []winusers.User{usr(3, "1", d, false)}, 3, winusers.User{}, disc},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got, r := winusers.ConsolePick(tc.users, tc.console)
			if tc.refusal != nil {
				if r == nil || *r != *tc.refusal {
					t.Fatalf("refusal = %v, want %v", r, tc.refusal)
				}
				return
			}
			if r != nil || got != tc.want {
				t.Fatalf("got %+v / %v, want %+v", got, r, tc.want)
			}
		})
	}
}

func TestStartConsolePick(t *testing.T) {
	a, d := winusers.StateActive, winusers.StateDisconnected
	someone := &winusers.Refusal{Code: winusers.CodeSomeonePresent}
	cases := []struct {
		name    string
		users   []winusers.User
		want    winusers.User
		refusal *winusers.Refusal
	}{
		{"nobody: the bare console", nil, winusers.User{WinSession: 3, Console: true}, nil},
		{"a locked user at the console is the pick", []winusers.User{usr(3, "1", a, true)}, usr(3, "1", a, true), nil},
		{"an unlocked user at the console is somebody present", []winusers.User{usr(3, "1", a, false)}, winusers.User{}, someone},
		{"an unlocked RDS user elsewhere does not matter to the console pick", []winusers.User{usr(9, "2", a, false)}, winusers.User{WinSession: 3, Console: true}, nil},
		{"a disconnected entry at the console stays the disconnected refusal", []winusers.User{usr(3, "1", d, false)}, winusers.User{},
			&winusers.Refusal{Code: winusers.CodeNotActive, Reason: winusers.ReasonDisconnected}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got, r := winusers.StartConsolePick(tc.users, 3)
			if tc.refusal != nil {
				if r == nil || *r != *tc.refusal {
					t.Fatalf("refusal = %v, want %v", r, tc.refusal)
				}
				return
			}
			if r != nil || got != tc.want {
				t.Fatalf("got %+v / %v, want %+v", got, r, tc.want)
			}
		})
	}
}

func TestRefusalIsDisconnected(t *testing.T) {
	_, r := winusers.Pick([]winusers.User{usr(21, "3", winusers.StateDisconnected, false)}, winusers.Target{SID: "S-1-5-21-1-1-1-3"}, "no_prompt")
	if !r.IsDisconnected() {
		t.Fatalf("refusal = %v", r)
	}
	if (*winusers.Refusal)(nil).IsDisconnected() {
		t.Fatal("nil is not a refusal")
	}
	if (&winusers.Refusal{Code: winusers.CodeNotActive, Reason: winusers.ReasonNotLoggedOn}).IsDisconnected() {
		t.Fatal("not_logged_on is not disconnected")
	}
}

func TestLockedIsOnTheWireOnlyWhenTrue(t *testing.T) {
	b, _ := json.Marshal(usr(2, "1", winusers.StateActive, false))
	if strings.Contains(string(b), "locked") {
		t.Fatalf("an unlocked user carries no locked key (old relays): %s", b)
	}
	b, _ = json.Marshal(usr(2, "1", winusers.StateActive, true))
	if !strings.Contains(string(b), `"locked":true`) {
		t.Fatalf("locked missing: %s", b)
	}
}

func TestLockChangeIsAChangeForTheReporter(t *testing.T) {
	if winusers.Equal([]winusers.User{usr(2, "1", winusers.StateActive, false)}, []winusers.User{usr(2, "1", winusers.StateActive, true)}) {
		t.Fatal("a lock must make the list differ, so the reporter sends it")
	}
	r := newRec(usr(2, "1", winusers.StateActive, false))
	rp := r.reporter()
	rp.Connected()
	r.waitSent(t, 1)
	r.set(usr(2, "1", winusers.StateActive, true))
	rp.Kick()
	for _, s := range r.takePending() {
		s.f()
	}
	r.waitSent(t, 2)
}
