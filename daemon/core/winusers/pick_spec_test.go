// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package winusers_test

import (
	"encoding/json"
	"fmt"
	"testing"

	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// Written from the spec of PROTOCOL.md "Target user (multi-user PCs)": pick rules a, b, d, e, f. The list L and the
// vectors are the SAME as the relay's targets.resolve table (minus the login rows: the daemon gets sid/win_session).

const sidPrefix = "S-1-5-21-1-1-1-"

func u(win uint32, sidTail, login, state string, console bool) winusers.User {
	return winusers.User{WinSession: win, SID: sidPrefix + sidTail, Login: login, State: state, Console: console}
}

func listL() []winusers.User {
	a, d := winusers.StateActive, winusers.StateDisconnected
	return []winusers.User{
		u(9, "1001", `EXAMPLE\aaron`, a, false),
		u(18, "1002", `EXAMPLE\alice`, a, false),
		u(21, "1003", `EXAMPLE\bob`, d, false),
		u(2, "1004", `EXAMPLE\twice`, a, true),
		u(30, "1004", `EXAMPLE\twice`, a, false),
		u(31, "1005", `EXAMPLE\half`, d, false),
		u(32, "1005", `EXAMPLE\half`, a, false),
		u(40, "1006", `EXAMPLE\gone`, d, false),
		u(41, "1006", `EXAMPLE\gone`, d, false),
		{WinSession: 50, SID: "S-1-5-21-9-9-9-1002", Login: `OTHER\alice`, State: a},
	}
}

func byWin(l []winusers.User, w uint32) winusers.User {
	for _, x := range l {
		if x.WinSession == w {
			return x
		}
	}
	panic(fmt.Sprintf("no win %d in the list", w))
}

func TestPickTable(t *testing.T) {
	L := listL()
	const ask, np = "ask", "no_prompt"
	type want struct {
		win    uint32 // 0 = a refusal
		code   string
		reason string
	}
	pick := func(w uint32) want { return want{win: w} }
	refuse := func(code, reason string) want { return want{code: code, reason: reason} }
	nli := refuse(winusers.CodeNotActive, winusers.ReasonNotLoggedOn)
	disc := refuse(winusers.CodeNotActive, winusers.ReasonDisconnected)
	amb := refuse(winusers.CodeAmbiguous, "")
	sid := func(tail string) string { return sidPrefix + tail }

	cases := []struct {
		name   string
		list   []winusers.User
		target winusers.Target
		mode   string
		want   want
	}{
		{"active user by sid", L, winusers.Target{SID: sid("1002")}, ask, pick(18)},
		{"lowercase sid matches (rule b is case-insensitive)", L, winusers.Target{SID: "s-1-5-21-1-1-1-1002"}, ask, pick(18)},
		{"the same tail under another domain is another user", L, winusers.Target{SID: "S-1-5-21-9-9-9-1002"}, ask, pick(50)},
		{"disconnected user, ask", L, winusers.Target{SID: sid("1003")}, ask, disc},
		{"disconnected user, no_prompt (rule f: never a disconnected session)", L, winusers.Target{SID: sid("1003")}, np, disc},
		{"sid not logged on", L, winusers.Target{SID: sid("9999")}, ask, nli},
		{"sid not logged on, no_prompt", L, winusers.Target{SID: sid("9999")}, np, nli},
		{"two active sessions of one user, ask", L, winusers.Target{SID: sid("1004")}, ask, amb},
		{"two active sessions of one user, no_prompt", L, winusers.Target{SID: sid("1004")}, np, amb},
		{"two active sessions, win_session breaks the tie", L, winusers.Target{SID: sid("1004"), WinSession: 30}, ask, pick(30)},
		{"two active sessions, the console one by win_session", L, winusers.Target{SID: sid("1004"), WinSession: 2}, ask, pick(2)},
		{"one active + one disconnected session: the active one wins (ask)", L, winusers.Target{SID: sid("1005")}, ask, pick(32)},
		{"one active + one disconnected session: the active one wins (no_prompt)", L, winusers.Target{SID: sid("1005")}, np, pick(32)},
		{"two disconnected sessions, no_prompt", L, winusers.Target{SID: sid("1006")}, np, disc},
		{"two disconnected sessions, ask", L, winusers.Target{SID: sid("1006")}, ask, disc},
		{"two disconnected sessions, win_session, no_prompt", L, winusers.Target{SID: sid("1006"), WinSession: 41}, np, disc},
		{"two disconnected sessions, win_session, ask", L, winusers.Target{SID: sid("1006"), WinSession: 41}, ask, disc},
		{"win_session alone", L, winusers.Target{WinSession: 9}, ask, pick(9)},
		{"win_session alone, unknown", L, winusers.Target{WinSession: 99}, ask, nli},
		{"win_session alone, disconnected, ask", L, winusers.Target{WinSession: 21}, ask, disc},
		{"win_session alone, disconnected, no_prompt", L, winusers.Target{WinSession: 21}, np, disc},
		{"win_session of another user: falls back to the sid (rule a)", L, winusers.Target{SID: sid("1001"), WinSession: 18}, ask, pick(9)},
		{"win_session gone: falls back to the sid", L, winusers.Target{SID: sid("1001"), WinSession: 99}, ask, pick(9)},
		{"win_session of another user, the sid is ambiguous: falls back, then ambiguous", L, winusers.Target{SID: sid("1004"), WinSession: 31}, ask, amb},
		{"win_session of another user, the sid is unknown", L, winusers.Target{SID: sid("9999"), WinSession: 18}, ask, nli},
		{"sid + win_session of a disconnected session, ask", L, winusers.Target{SID: sid("1005"), WinSession: 31}, ask, disc},
		{"sid + win_session of a disconnected session, no_prompt", L, winusers.Target{SID: sid("1005"), WinSession: 31}, np, disc},
		{"sid case-insensitive together with win_session", L, winusers.Target{SID: "s-1-5-21-1-1-1-1004", WinSession: 30}, ask, pick(30)},
		{"unknown mode is treated as ask (disconnected refused)", L, winusers.Target{SID: sid("1003")}, "wat", disc},
		{"empty mode is treated as ask (disconnected refused)", L, winusers.Target{SID: sid("1003")}, "", disc},
		{"mode case is not folded: NO_PROMPT is ask", L, winusers.Target{SID: sid("1003")}, "NO_PROMPT", disc},
		{"unknown mode, active user is fine", L, winusers.Target{SID: sid("1002")}, "wat", pick(18)},
		{"empty list", nil, winusers.Target{SID: sid("1002")}, ask, nli},
		{"empty list, win_session", []winusers.User{}, winusers.Target{WinSession: 9}, np, nli},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got, ref := winusers.Pick(tc.list, tc.target, tc.mode)
			if tc.want.win == 0 {
				if ref == nil {
					t.Fatalf("picked %+v, want refusal %s/%s", got, tc.want.code, tc.want.reason)
				}
				if ref.Code != tc.want.code || ref.Reason != tc.want.reason {
					t.Fatalf("refusal = %+v, want %s/%q", *ref, tc.want.code, tc.want.reason)
				}
				return
			}
			if ref != nil {
				t.Fatalf("refused %+v, want win %d", *ref, tc.want.win)
			}
			if exp := byWin(L, tc.want.win); got != exp {
				t.Fatalf("picked %+v, want %+v", got, exp)
			}
		})
	}
}

func TestPickAmbiguousOnlyWhenSeveralActive(t *testing.T) {
	// one user, three sessions: two disconnected, one active -> the active one, in either mode
	l := []winusers.User{
		u(5, "7", `D\x`, winusers.StateDisconnected, false),
		u(6, "7", `D\x`, winusers.StateActive, false),
		u(7, "7", `D\x`, winusers.StateDisconnected, false),
	}
	for _, mode := range []string{"ask", "no_prompt"} {
		got, ref := winusers.Pick(l, winusers.Target{SID: sidPrefix + "7"}, mode)
		if ref != nil || got.WinSession != 6 {
			t.Fatalf("mode %s: got %+v / %v", mode, got, ref)
		}
	}
	// three active ones: ambiguous
	l[0].State, l[2].State = winusers.StateActive, winusers.StateActive
	if _, ref := winusers.Pick(l, winusers.Target{SID: sidPrefix + "7"}, "ask"); ref == nil || ref.Code != winusers.CodeAmbiguous {
		t.Fatalf("refusal = %v", ref)
	}
}

func TestPickDoesNotModifyItsInput(t *testing.T) {
	L := listL()
	before, _ := json.Marshal(L)
	winusers.Pick(L, winusers.Target{SID: sidPrefix + "1004"}, "ask")
	winusers.Pick(L, winusers.Target{SID: sidPrefix + "1003"}, "no_prompt")
	if after, _ := json.Marshal(L); string(before) != string(after) {
		t.Fatal("Pick changed the list")
	}
}

func TestRefusalReasonOnlyForNotActive(t *testing.T) {
	L := listL()
	_, ref := winusers.Pick(L, winusers.Target{SID: sidPrefix + "1004"}, "ask")
	if ref == nil || ref.Reason != "" {
		t.Fatalf("target_ambiguous carries a reason: %+v", ref)
	}
}

// ---- Canonical / Equal ----

func TestCanonicalSortsByWinSessionAndCopies(t *testing.T) {
	in := []winusers.User{
		u(30, "3", `D\c`, winusers.StateActive, false),
		u(2, "1", `D\a`, winusers.StateActive, true),
		u(18, "2", `D\b`, winusers.StateDisconnected, false),
	}
	orig := append([]winusers.User(nil), in...)
	out := winusers.Canonical(in)
	var wins []uint32
	for _, x := range out {
		wins = append(wins, x.WinSession)
	}
	if fmt.Sprint(wins) != "[2 18 30]" {
		t.Fatalf("order %v", wins)
	}
	for i := range in {
		if in[i] != orig[i] {
			t.Fatal("the input slice was reordered: Canonical must return a copy")
		}
	}
	out[0].Login = "mutated"
	if in[1].Login == "mutated" {
		t.Fatal("the result shares memory with the input")
	}
}

func TestCanonicalNilIsNonNilEmpty(t *testing.T) {
	out := winusers.Canonical(nil)
	if out == nil || len(out) != 0 {
		t.Fatalf("Canonical(nil) = %#v, want a non-nil empty slice", out)
	}
	b, _ := json.Marshal(out)
	if string(b) != "[]" {
		t.Fatalf("marshals as %s, want []", b)
	}
	if out := winusers.Canonical([]winusers.User{}); out == nil || len(out) != 0 {
		t.Fatalf("Canonical([]) = %#v", out)
	}
}

func TestCanonicalCapsAt200(t *testing.T) {
	if winusers.MaxUsers != 200 {
		t.Fatalf("MaxUsers = %d, want 200", winusers.MaxUsers)
	}
	var in []winusers.User
	for w := uint32(250); w >= 1; w-- { // descending: the cap must keep the lowest ids after sorting
		in = append(in, winusers.User{WinSession: w, SID: fmt.Sprintf("S-1-5-21-1-1-1-%d", 1000+w), Login: "D\\u", State: winusers.StateActive})
	}
	out := winusers.Canonical(in)
	if len(out) != 200 {
		t.Fatalf("len = %d, want 200", len(out))
	}
	if out[0].WinSession != 1 || out[199].WinSession != 200 {
		t.Fatalf("kept %d..%d, want 1..200", out[0].WinSession, out[199].WinSession)
	}
	// exactly 200 and 199 stay whole
	if n := len(winusers.Canonical(in[len(in)-200:])); n != 200 {
		t.Fatalf("200 in -> %d out", n)
	}
	if n := len(winusers.Canonical(in[len(in)-199:])); n != 199 {
		t.Fatalf("199 in -> %d out", n)
	}
}

func TestEqual(t *testing.T) {
	a := winusers.Canonical(listL())
	b := winusers.Canonical(listL())
	if !winusers.Equal(a, b) {
		t.Fatal("identical canonical lists are not Equal")
	}
	if !winusers.Equal(nil, nil) || !winusers.Equal(winusers.Canonical(nil), winusers.Canonical(nil)) {
		t.Fatal("two empty lists are not Equal")
	}
	flip := winusers.Canonical(listL())
	flip[0].State = winusers.StateDisconnected
	if winusers.Equal(a, flip) {
		t.Fatal("a state flip is not detected")
	}
	cons := winusers.Canonical(listL())
	cons[1].Console = !cons[1].Console
	if winusers.Equal(a, cons) {
		t.Fatal("a console flip is not detected")
	}
	login := winusers.Canonical(listL())
	login[2].Login += "x"
	if winusers.Equal(a, login) {
		t.Fatal("a login change is not detected")
	}
	sid := winusers.Canonical(listL())
	sid[2].SID += "0"
	if winusers.Equal(a, sid) {
		t.Fatal("a SID change is not detected")
	}
	if winusers.Equal(a, a[:len(a)-1]) || winusers.Equal(a[:len(a)-1], a) {
		t.Fatal("lists of different length are Equal")
	}
	if winusers.Equal(a, nil) || winusers.Equal(nil, a) {
		t.Fatal("a list equals nothing")
	}
	// order-sensitive on canonical input: a swapped pair is a different snapshot
	sw := winusers.Canonical(listL())
	sw[0], sw[1] = sw[1], sw[0]
	if winusers.Equal(a, sw) {
		t.Fatal("Equal ignores the order")
	}
}

func TestUserJSONKeys(t *testing.T) {
	b, err := json.Marshal(winusers.User{WinSession: 18, SID: "S-1-5-21-1-1-1-1002", Login: `EXAMPLE\alice`, State: "active", Console: true})
	if err != nil {
		t.Fatal(err)
	}
	var m map[string]any
	_ = json.Unmarshal(b, &m)
	if len(m) != 5 || m["win_session"] != float64(18) || m["sid"] != "S-1-5-21-1-1-1-1002" || m["login"] != `EXAMPLE\alice` ||
		m["state"] != "active" || m["console"] != true {
		t.Fatalf("wire form %s", b)
	}
	// Target: both keys optional on the wire
	var tg winusers.Target
	if err := json.Unmarshal([]byte(`{"sid":"S-1-5-21-1-1-1-1002","win_session":18}`), &tg); err != nil || tg.SID != "S-1-5-21-1-1-1-1002" || tg.WinSession != 18 {
		t.Fatalf("target %+v %v", tg, err)
	}
	tg = winusers.Target{}
	if err := json.Unmarshal([]byte(`{"win_session":7}`), &tg); err != nil || tg.SID != "" || tg.WinSession != 7 {
		t.Fatalf("target %+v %v", tg, err)
	}
}

func TestConstants(t *testing.T) {
	if winusers.StateActive != "active" || winusers.StateDisconnected != "disconnected" ||
		winusers.CodeNotActive != "user_not_active" || winusers.CodeAmbiguous != "target_ambiguous" ||
		winusers.ReasonNotLoggedOn != "not_logged_on" || winusers.ReasonDisconnected != "disconnected" ||
		winusers.MaxLoginRunes != 256 {
		t.Fatal("a wire constant differs from the spec")
	}
}
