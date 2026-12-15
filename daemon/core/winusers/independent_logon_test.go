// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package winusers_test

import (
	"encoding/json"
	"testing"

	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// Independent checks of the logon-screen design: rule f never pins a disconnected session, the console fallback,
// and `locked` on the wire. Written from the design and PROTOCOL.md, not from the implementation.

const isid = "S-1-5-21-9-9-9-"

func iu(win uint32, tail, state string, locked bool) winusers.User {
	return winusers.User{WinSession: win, SID: isid + tail, Login: `D\u` + tail, State: state, Locked: locked}
}

func TestIndRuleFNeverPinsDisconnected(t *testing.T) {
	d := winusers.StateDisconnected
	for _, mode := range []string{"ask", "no_prompt"} {
		for _, tgt := range []winusers.Target{{SID: isid + "1"}, {WinSession: 21}, {}} {
			u, r := winusers.Pick([]winusers.User{iu(21, "1", d, false)}, tgt, mode)
			if r == nil {
				t.Fatalf("mode=%s target=%+v: picked %+v, want a refusal", mode, tgt, u)
			}
			if tgt.Empty() {
				continue // an untargeted start is the caller's rule (target_required or the default pick)
			}
			if r.Code != winusers.CodeNotActive || r.Reason != winusers.ReasonDisconnected {
				t.Fatalf("mode=%s target=%+v: refusal = %+v", mode, tgt, r)
			}
		}
	}
}

func TestIndRuleFStillPicksTheActiveOne(t *testing.T) {
	a, d := winusers.StateActive, winusers.StateDisconnected
	us := []winusers.User{iu(21, "1", d, false), iu(9, "1", a, false)}
	u, r := winusers.Pick(us, winusers.Target{SID: isid + "1"}, "no_prompt")
	if r != nil || u.WinSession != 9 {
		t.Fatalf("got %+v / %v, want the active session 9", u, r)
	}
}

func TestIndConsoleFallback(t *testing.T) {
	a, d := winusers.StateActive, winusers.StateDisconnected
	// nobody: the console, nobody's pin
	u, r := winusers.ConsolePick(nil, 4)
	if r != nil || u.WinSession != 4 || u.SID != "" {
		t.Fatalf("empty list: %+v / %v", u, r)
	}
	// the only user is disconnected elsewhere: still the console, never his session
	u, r = winusers.ConsolePick([]winusers.User{iu(21, "1", d, false)}, 4)
	if r != nil || u.WinSession != 4 || u.SID != "" {
		t.Fatalf("disconnected elsewhere: %+v / %v", u, r)
	}
	// a locked user at the console: that user (pin on his SID)
	u, r = winusers.ConsolePick([]winusers.User{iu(4, "2", a, true)}, 4)
	if r != nil || u.WinSession != 4 || u.SID != isid+"2" {
		t.Fatalf("locked console user: %+v / %v", u, r)
	}
	// an RDS bystander is never taken
	u, r = winusers.ConsolePick([]winusers.User{iu(12, "3", a, false)}, 4)
	if r != nil || u.WinSession != 4 || u.SID != "" {
		t.Fatalf("bystander: %+v / %v", u, r)
	}
}

func TestIndLockedOnTheWire(t *testing.T) {
	b, err := json.Marshal(iu(3, "1", winusers.StateActive, true))
	if err != nil {
		t.Fatal(err)
	}
	var m map[string]any
	_ = json.Unmarshal(b, &m)
	if m["locked"] != true {
		t.Fatalf("locked user marshals as %s", b)
	}
	b, _ = json.Marshal(iu(3, "1", winusers.StateActive, false))
	m = map[string]any{}
	_ = json.Unmarshal(b, &m)
	if v, ok := m["locked"]; ok && v != false {
		t.Fatalf("unlocked user marshals as %s", b)
	}
}

func TestIndEqualSeesLocked(t *testing.T) {
	a := []winusers.User{iu(3, "1", winusers.StateActive, false)}
	b := []winusers.User{iu(3, "1", winusers.StateActive, true)}
	if winusers.Equal(a, b) {
		t.Fatal("a lock must change the list, or the relay is never told")
	}
}
