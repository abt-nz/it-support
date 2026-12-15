// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"fmt"
	"reflect"
	"sync"
	"testing"
	"time"
)

// Several operators on one PC (feature multi_operator): session_join / session_leave, at most MaxOperators,
// one join prompt at a time, the indicator always names everyone connected.

func startWith(t *testing.T, m *Manager, id, sid, mode, pid, name string) {
	t.Helper()
	m.OnMessage(msg(t, map[string]any{"t": "session_start", "id": id, "session_id": sid, "kind": "manual", "mode": mode,
		"participant_id": pid, "operator": map[string]any{"name": name}, "purpose": "printer", "consent_timeout_s": 1}))
}

func sendJoin(t *testing.T, m *Manager, id, sid, mode, pid, name, kind string) {
	t.Helper()
	m.OnMessage(msg(t, map[string]any{"t": "session_join", "id": id, "session_id": sid, "participant_id": pid, "mode": mode,
		"kind": kind, "operator": map[string]any{"name": name}, "purpose": "second pair of eyes", "consent_timeout_s": 1}))
}

func sendLeave(t *testing.T, m *Manager, id, sid, pid string) {
	t.Helper()
	m.OnMessage(msg(t, map[string]any{"t": "session_leave", "id": id, "session_id": sid, "participant_id": pid, "reason": "operator_close"}))
}

// activeMulti opens a session of "Ivan Petrov" (pid p1, ask) and returns its helper.
func activeMulti(t *testing.T, m *Manager, up *fakeUp, l *fakeLauncher, sid string) *fakeHelper {
	t.Helper()
	startWith(t, m, "r1", sid, "ask", "p1", "Ivan Petrov")
	if res := up.waitRes(t, "r1"); res["ok"] != true || res["consent"] != "granted" {
		t.Fatalf("start res = %v", res)
	}
	return l.helper(0)
}

// sentOf returns a copy of every message of type typ the helper was sent, oldest first.
func (h *fakeHelper) sentOf(typ string) []map[string]any {
	h.mu.Lock()
	defer h.mu.Unlock()
	var out []map[string]any
	for _, m := range h.sent {
		if m["t"] == typ {
			out = append(out, m)
		}
	}
	return out
}

// lastIndicatorNames is the operator names of the newest indicator_show sent to h.
func lastIndicatorNames(t *testing.T, h *fakeHelper) []string {
	t.Helper()
	all := h.sentOf("indicator_show")
	if len(all) == 0 {
		t.Fatal("no indicator_show sent")
	}
	raw, _ := all[len(all)-1]["operators"].([]any)
	var names []string
	for _, o := range raw {
		names = append(names, o.(map[string]any)["name"].(string))
	}
	return names
}

func waitIndicatorNames(t *testing.T, h *fakeHelper, want []string) {
	t.Helper()
	waitFor(t, 2*time.Second, fmt.Sprintf("indicator naming %v", want), func() bool {
		all := h.sentOf("indicator_show")
		if len(all) == 0 {
			return false
		}
		raw, _ := all[len(all)-1]["operators"].([]any)
		var names []string
		for _, o := range raw {
			names = append(names, o.(map[string]any)["name"].(string))
		}
		return reflect.DeepEqual(names, want)
	})
}

func names(m *Manager) []string {
	m.mu.Lock()
	s := curSess(m)
	m.mu.Unlock()
	if s == nil {
		return nil
	}
	return m.operatorNames(s)
}

func TestMultiOpenerIsListedWithItsNameAndKind(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activeMulti(t, m, up, l, "s_1")
	if got := lastIndicatorNames(t, h); !reflect.DeepEqual(got, []string{"Ivan Petrov"}) {
		t.Fatalf("indicator operators = %v", got)
	}
	first := h.sentOf("indicator_show")[0]
	if first["operator"] != "Ivan Petrov" || first["kind"] != "manual" {
		t.Fatalf("the old single-name fields must stay: %v", first)
	}
	if first["operators"].([]any)[0].(map[string]any)["kind"] != "manual" {
		t.Fatalf("operators entry carries no kind: %v", first)
	}
}

func TestJoinUpToThreeThenBusy(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activeMulti(t, m, up, l, "s_1")

	sendJoin(t, m, "j2", "s_1", "ask", "p2", "Anna Smirnova", "manual")
	if res := up.waitRes(t, "j2"); res["ok"] != true || res["consent"] != "granted" {
		t.Fatalf("2nd operator: %v", res)
	}
	sendJoin(t, m, "j3", "s_1", "ask", "p3", "AI of Boris", "ai")
	if res := up.waitRes(t, "j3"); res["ok"] != true || res["consent"] != "granted" {
		t.Fatalf("3rd operator: %v", res)
	}
	want := []string{"Ivan Petrov", "Anna Smirnova", "AI of Boris"}
	if got := lastIndicatorNames(t, h); !reflect.DeepEqual(got, want) {
		t.Fatalf("indicator operators = %v, want %v", got, want)
	}
	ind := h.sentOf("indicator_show")
	if k := ind[len(ind)-1]["operators"].([]any)[2].(map[string]any)["kind"]; k != "ai" {
		t.Fatalf("3rd operator kind on the indicator = %v", k)
	}

	prompts := len(h.sentOf("consent_request"))
	sendJoin(t, m, "j4", "s_1", "ask", "p4", "Denis", "manual")
	if res := up.waitRes(t, "j4"); res["ok"] != false || res["error"] != "busy" {
		t.Fatalf("4th operator: %v", res)
	}
	if n := len(h.sentOf("consent_request")); n != prompts {
		t.Fatalf("the 4th operator got a prompt (%d -> %d)", prompts, n)
	}
	if got := names(m); !reflect.DeepEqual(got, want) {
		t.Fatalf("connected = %v", got)
	}
	if up.count("session_ended") != 0 || !m.Active() {
		t.Fatal("a refused 4th join must not touch the session")
	}
}

func TestJoinerGetsItsOwnPromptNamingWhoIsConnected(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activeMulti(t, m, up, l, "s_1")
	first := h.sentOf("consent_request")[0]
	if first["join"] == true || first["connected"] != nil {
		t.Fatalf("the opener's prompt is not a join prompt: %v", first)
	}

	sendJoin(t, m, "j2", "s_1", "ask", "p2", "Anna Smirnova", "manual")
	up.waitRes(t, "j2")
	p2 := h.sentOf("consent_request")[1]
	if p2["join"] != true || p2["operator"] != "Anna Smirnova" || p2["kind"] != "manual" {
		t.Fatalf("join prompt = %v", p2)
	}
	if !reflect.DeepEqual(p2["connected"], []any{"Ivan Petrov"}) {
		t.Fatalf("join prompt names %v, want the opener", p2["connected"])
	}

	sendJoin(t, m, "j3", "s_1", "ask", "p3", "Boris", "manual")
	up.waitRes(t, "j3")
	p3 := h.sentOf("consent_request")[2]
	if !reflect.DeepEqual(p3["connected"], []any{"Ivan Petrov", "Anna Smirnova"}) {
		t.Fatalf("3rd prompt names %v", p3["connected"])
	}
}

func TestNoPromptJoinerGetsNoPromptButIsOnTheIndicator(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activeMulti(t, m, up, l, "s_1")
	sendJoin(t, m, "j2", "s_1", "no_prompt", "p2", "Anna Smirnova", "manual")
	if res := up.waitRes(t, "j2"); res["ok"] != true || res["consent"] != "not_required" {
		t.Fatalf("res = %v", res)
	}
	if n := len(h.sentOf("consent_request")); n != 1 {
		t.Fatalf("no_prompt joiner was prompted (%d prompts)", n)
	}
	waitIndicatorNames(t, h, []string{"Ivan Petrov", "Anna Smirnova"})
}

// The indicator is confirmed BEFORE the relay hears ok: at the moment of the answer the new name is already shown.
func TestJoinIndicatorShownBeforeOk(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activeMulti(t, m, up, l, "s_1")
	sendJoin(t, m, "j2", "s_1", "no_prompt", "p2", "Anna Smirnova", "manual")
	up.waitRes(t, "j2")
	if got := lastIndicatorNames(t, h); !reflect.DeepEqual(got, []string{"Ivan Petrov", "Anna Smirnova"}) {
		t.Fatalf("ok sent before the indicator named the joiner: %v", got)
	}
}

func TestJoinRefusalsRefuseOnlyTheJoiner(t *testing.T) {
	cases := []struct {
		name, result, want string
		silent             bool
	}{
		{"denied", "denied", "denied", false},
		{"helper timeout", "timeout", "timeout", false},
		{"no user at the PC", "no_user", "denied", false},
		{"unknown value is a denial", "yes", "denied", false},
		{"no answer", "", "timeout", true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			m, up, l := newTest(t, granted)
			h := activeMulti(t, m, up, l, "s_1")
			h.sc.consent, h.sc.noConsent = tc.result, tc.silent
			sendJoin(t, m, "j2", "s_1", "ask", "p2", "Anna Smirnova", "manual")
			res := up.waitRes(t, "j2")
			if res["ok"] != false || res["error"] != tc.want {
				t.Fatalf("res = %v, want error %q", res, tc.want)
			}
			if got := names(m); !reflect.DeepEqual(got, []string{"Ivan Petrov"}) {
				t.Fatalf("connected = %v", got)
			}
			if !m.Active() || up.count("session_ended") != 0 || h.isClosed() {
				t.Fatal("a refused join must leave the session and its helper alone")
			}
			if got := lastIndicatorNames(t, h); !reflect.DeepEqual(got, []string{"Ivan Petrov"}) {
				t.Fatalf("a refused joiner reached the indicator: %v", got)
			}
			// the place is free again: the same operator may ask once more and be let in
			h.sc.consent, h.sc.noConsent = "granted", false
			sendJoin(t, m, "j2b", "s_1", "ask", "p2", "Anna Smirnova", "manual")
			if res := up.waitRes(t, "j2b"); res["ok"] != true {
				t.Fatalf("retry after refusal: %v", res)
			}
		})
	}
}

// A consent_result left in the channel by an earlier prompt must never answer a later join prompt.
func TestStaleConsentIsDrainedBeforeAJoinPrompt(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activeMulti(t, m, up, l, "s_1")
	h.push(map[string]any{"t": "consent_result", "result": "granted"}) // stale: nobody is waiting for it
	time.Sleep(60 * time.Millisecond)                                  // let the reader park it in the channel
	h.sc.consent = "denied"
	sendJoin(t, m, "j2", "s_1", "ask", "p2", "Anna Smirnova", "manual")
	res := up.waitRes(t, "j2")
	if res["ok"] != false || res["error"] != "denied" {
		t.Fatalf("a stale grant answered the join prompt: %v", res)
	}
	if got := names(m); !reflect.DeepEqual(got, []string{"Ivan Petrov"}) {
		t.Fatalf("connected = %v", got)
	}
}

func TestJoinsAreSerialized(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activeMulti(t, m, up, l, "s_1")
	h.sc.noConsent = true // the first joiner's prompt stays on screen
	sendJoin(t, m, "j2", "s_1", "ask", "p2", "Anna Smirnova", "manual")
	waitFor(t, 2*time.Second, "join prompt", func() bool { return len(h.sentOf("consent_request")) == 2 })

	sendJoin(t, m, "j3", "s_1", "ask", "p3", "Boris", "manual")
	if res := up.waitRes(t, "j3"); res["ok"] != false || res["error"] != "busy" {
		t.Fatalf("a second join while a prompt is up: %v", res)
	}
	if n := len(h.sentOf("consent_request")); n != 2 {
		t.Fatalf("the second joiner got a prompt too (%d)", n)
	}
	if up.find(func(m map[string]any) bool { return m["t"] == "res" && m["id"] == "j2" }) != nil {
		t.Fatal("the first join was answered before the PC user did")
	}

	h.push(map[string]any{"t": "consent_result", "result": "granted"})
	if res := up.waitRes(t, "j2"); res["ok"] != true {
		t.Fatalf("first join: %v", res)
	}
	// the flag is released: a later join is served
	h.sc.noConsent = false
	sendJoin(t, m, "j3b", "s_1", "ask", "p3", "Boris", "manual")
	if res := up.waitRes(t, "j3b"); res["ok"] != true {
		t.Fatalf("join after the first finished: %v", res)
	}
}

func TestConcurrentJoinsNeverExceedThree(t *testing.T) {
	m, up, l := newTest(t, granted)
	activeMulti(t, m, up, l, "s_1")
	const n = 8
	var wg sync.WaitGroup
	for i := 0; i < n; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			sendJoin(t, m, fmt.Sprintf("c%d", i), "s_1", "no_prompt", fmt.Sprintf("q%d", i), fmt.Sprintf("Op %d", i), "manual")
		}(i)
	}
	wg.Wait()
	okN, busyN := 0, 0
	for i := 0; i < n; i++ {
		res := up.waitRes(t, fmt.Sprintf("c%d", i))
		switch {
		case res["ok"] == true:
			okN++
		case res["error"] == "busy":
			busyN++
		default:
			t.Fatalf("unexpected answer %v", res)
		}
	}
	if okN > MaxOperators-1 || okN < 1 || okN+busyN != n {
		t.Fatalf("ok=%d busy=%d of %d", okN, busyN, n)
	}
	if got := names(m); len(got) != 1+okN || len(got) > MaxOperators {
		t.Fatalf("connected = %v with %d ok answers", got, okN)
	}
}

func TestJoinWithWrongOrBadSessionIsRefused(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activeMulti(t, m, up, l, "s_1")
	sendJoin(t, m, "j1", "s_other", "no_prompt", "p2", "Anna", "manual")
	if res := up.waitRes(t, "j1"); res["ok"] != false || res["error"] != "busy" {
		t.Fatalf("wrong session id: %v", res)
	}
	sendJoin(t, m, "j2", "bad id!", "no_prompt", "p2", "Anna", "manual")
	if res := up.waitRes(t, "j2"); res["ok"] != false || res["error"] == nil {
		t.Fatalf("malformed session id: %v", res)
	}
	sendJoin(t, m, "j3", "s_1", "no_prompt", "p1", "Ivan Petrov", "manual") // the opener's own pid again
	if res := up.waitRes(t, "j3"); res["ok"] != false || res["error"] != "busy" {
		t.Fatalf("a participant id already in the session: %v", res)
	}
	if got := names(m); !reflect.DeepEqual(got, []string{"Ivan Petrov"}) {
		t.Fatalf("connected = %v", got)
	}
	if len(h.sentOf("consent_request")) != 1 {
		t.Fatal("a refused join reached the PC user")
	}
}

func TestJoinWithoutAnActiveSessionIsBusy(t *testing.T) {
	m, up, _ := newTest(t, granted)
	sendJoin(t, m, "j1", "s_1", "no_prompt", "p2", "Anna", "manual")
	if res := up.waitRes(t, "j1"); res["ok"] != false || res["error"] != "busy" {
		t.Fatalf("join with no session: %v", res)
	}
}

func TestJoinNeedsNameAndParticipantID(t *testing.T) {
	m, up, l := newTest(t, granted)
	activeMulti(t, m, up, l, "s_1")
	m.OnMessage(msg(t, map[string]any{"t": "session_join", "id": "j1", "session_id": "s_1", "mode": "no_prompt", "kind": "manual",
		"operator": map[string]any{"name": "Anna"}}))
	if res := up.waitRes(t, "j1"); res["ok"] != false {
		t.Fatalf("no participant_id: %v", res)
	}
	m.OnMessage(msg(t, map[string]any{"t": "session_join", "id": "j2", "session_id": "s_1", "participant_id": "p2", "mode": "no_prompt",
		"kind": "manual", "operator": map[string]any{"name": "  "}}))
	if res := up.waitRes(t, "j2"); res["ok"] != false {
		t.Fatalf("no operator name: %v", res)
	}
	if got := names(m); !reflect.DeepEqual(got, []string{"Ivan Petrov"}) {
		t.Fatalf("connected = %v", got)
	}
}

// Without the indicator confirming the new name the join is undone and the session goes on.
func TestJoinWithUnconfirmedIndicatorIsUndone(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activeMulti(t, m, up, l, "s_1")
	h.sc.indicator = "" // the helper stays silent on the next indicator_show
	sendJoin(t, m, "j2", "s_1", "no_prompt", "p2", "Anna Smirnova", "manual")
	if res := up.waitRes(t, "j2"); res["ok"] != false || res["error"] != "helper_failed" {
		t.Fatalf("res = %v", res)
	}
	if got := names(m); !reflect.DeepEqual(got, []string{"Ivan Petrov"}) {
		t.Fatalf("connected = %v", got)
	}
	waitIndicatorNames(t, h, []string{"Ivan Petrov"}) // relabelled back
	if !m.Active() || up.count("session_ended") != 0 {
		t.Fatal("the session must go on")
	}
}

func TestLeaveRelabelsTheIndicatorAndTheSessionGoesOn(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activeMulti(t, m, up, l, "s_1")
	sendJoin(t, m, "j2", "s_1", "no_prompt", "p2", "Anna Smirnova", "manual")
	up.waitRes(t, "j2")
	sendJoin(t, m, "j3", "s_1", "no_prompt", "p3", "Boris", "manual")
	up.waitRes(t, "j3")

	sendLeave(t, m, "l2", "s_1", "p2")
	if res := up.waitRes(t, "l2"); res["ok"] != true {
		t.Fatalf("leave: %v", res)
	}
	if got := lastIndicatorNames(t, h); !reflect.DeepEqual(got, []string{"Ivan Petrov", "Boris"}) {
		t.Fatalf("indicator after a leave: %v", got)
	}
	if !m.Active() || up.count("session_ended") != 0 || h.isClosed() {
		t.Fatal("one operator leaving must not end the session")
	}
	// the place is free: a new operator fits
	sendJoin(t, m, "j4", "s_1", "no_prompt", "p4", "Denis", "manual")
	if res := up.waitRes(t, "j4"); res["ok"] != true {
		t.Fatalf("join into the freed place: %v", res)
	}
	if got := names(m); !reflect.DeepEqual(got, []string{"Ivan Petrov", "Boris", "Denis"}) {
		t.Fatalf("connected = %v", got)
	}
}

func TestOpenerMayLeaveWhileOthersStay(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activeMulti(t, m, up, l, "s_1")
	sendJoin(t, m, "j2", "s_1", "no_prompt", "p2", "Anna Smirnova", "manual")
	up.waitRes(t, "j2")
	sendLeave(t, m, "l1", "s_1", "p1")
	up.waitRes(t, "l1")
	if got := lastIndicatorNames(t, h); !reflect.DeepEqual(got, []string{"Anna Smirnova"}) {
		t.Fatalf("indicator after the opener left: %v", got)
	}
	first := h.sentOf("indicator_show")
	if last := first[len(first)-1]; last["operator"] != "Anna Smirnova" {
		t.Fatalf("the single-name field must follow the first remaining operator: %v", last)
	}
	if !m.Active() {
		t.Fatal("session ended")
	}
}

func TestLeaveIsIdempotentAndAnswersOk(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activeMulti(t, m, up, l, "s_1")
	shows := len(h.sentOf("indicator_show"))
	sendLeave(t, m, "l1", "s_1", "p-unknown")
	sendLeave(t, m, "l2", "s_other", "p1")
	sendLeave(t, m, "l3", "s_1", "")
	for _, id := range []string{"l1", "l2", "l3"} {
		if res := up.waitRes(t, id); res["ok"] != true {
			t.Fatalf("leave %s: %v", id, res)
		}
	}
	if got := names(m); !reflect.DeepEqual(got, []string{"Ivan Petrov"}) {
		t.Fatalf("a stray leave changed the list: %v", got)
	}
	if n := len(h.sentOf("indicator_show")); n != shows {
		t.Fatalf("a stray leave relabelled the indicator (%d -> %d)", shows, n)
	}
	sendLeave(t, m, "l4", "s_1", "p1") // twice for a real one
	up.waitRes(t, "l4")
	sendLeave(t, m, "l5", "s_1", "p1")
	if res := up.waitRes(t, "l5"); res["ok"] != true {
		t.Fatalf("second leave: %v", res)
	}
}

func TestRespawnShowsEveryNameAgain(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activeMulti(t, m, up, l, "s_1")
	sendJoin(t, m, "j2", "s_1", "no_prompt", "p2", "Anna Smirnova", "manual")
	up.waitRes(t, "j2")
	sendJoin(t, m, "j3", "s_1", "no_prompt", "p3", "AI of Boris", "ai")
	up.waitRes(t, "j3")

	h.Close() // the helper dies: the service brings up a new one
	waitFor(t, 3*time.Second, "respawned helper", func() bool { h2 := l.helper(1); return h2 != nil && h2.hasSent("indicator_show") })
	h2 := l.helper(1)
	want := []string{"Ivan Petrov", "Anna Smirnova", "AI of Boris"}
	waitIndicatorNames(t, h2, want)
	if k := h2.sentOf("indicator_show")[0]["operators"].([]any)[2].(map[string]any)["kind"]; k != "ai" {
		t.Fatalf("kind lost over the respawn: %v", k)
	}
	waitFor(t, 3*time.Second, "session active again", func() bool {
		m.mu.Lock()
		defer m.mu.Unlock()
		return sessActive(m)
	})
	if got := names(m); !reflect.DeepEqual(got, want) {
		t.Fatalf("connected after respawn = %v", got)
	}
	// a join works against the NEW helper (and no stale prompt channel of the old one is used)
	sendLeave(t, m, "l3", "s_1", "p3")
	up.waitRes(t, "l3")
	sendJoin(t, m, "j4", "s_1", "ask", "p4", "Denis", "manual")
	if res := up.waitRes(t, "j4"); res["ok"] != true {
		t.Fatalf("join after respawn: %v", res)
	}
	if len(h2.sentOf("consent_request")) != 1 {
		t.Fatalf("the join prompt did not go to the new helper: %v", h2.sentTypes())
	}
}

func TestAbortOnThePCEndsEverybody(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activeMulti(t, m, up, l, "s_1")
	sendJoin(t, m, "j2", "s_1", "no_prompt", "p2", "Anna Smirnova", "manual")
	up.waitRes(t, "j2")
	sendJoin(t, m, "j3", "s_1", "no_prompt", "p3", "Boris", "manual")
	up.waitRes(t, "j3")

	h.push(map[string]any{"t": "abort"})
	waitFor(t, 2*time.Second, "session_ended", func() bool { return up.count("session_ended") == 1 })
	if e := up.find(func(m map[string]any) bool { return m["t"] == "session_ended" }); e["by"] != "client_abort" || e["session_id"] != "s_1" {
		t.Fatalf("session_ended = %v", e)
	}
	m.teardown.Wait()
	if m.Active() || !h.isClosed() || !h.hasSent("indicator_hide") {
		t.Fatal("the session did not end for everybody")
	}
	// nobody can join the dead session, and the stale ids are gone
	sendJoin(t, m, "j4", "s_1", "no_prompt", "p4", "Denis", "manual")
	if res := up.waitRes(t, "j4"); res["ok"] != false || res["error"] != "busy" {
		t.Fatalf("join after abort: %v", res)
	}
	// a fresh session starts clean: only its own opener is listed
	startWith(t, m, "r2", "s_2", "no_prompt", "p9", "Eva")
	if res := up.waitRes(t, "r2"); res["ok"] != true {
		t.Fatalf("new session: %v", res)
	}
	if got := names(m); !reflect.DeepEqual(got, []string{"Eva"}) {
		t.Fatalf("operators of the new session = %v", got)
	}
}

// Abort pressed while a joiner's prompt is up ends the session for everybody and answers the pending join.
func TestAbortDuringAJoinPromptEndsTheSessionAndAnswersTheJoin(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activeMulti(t, m, up, l, "s_1")
	h.sc.noConsent = true
	sendJoin(t, m, "j2", "s_1", "ask", "p2", "Anna Smirnova", "manual")
	waitFor(t, 2*time.Second, "join prompt", func() bool { return len(h.sentOf("consent_request")) == 2 })
	h.push(map[string]any{"t": "abort"})
	res := up.waitRes(t, "j2")
	if res["ok"] != false {
		t.Fatalf("join answered ok after an abort: %v", res)
	}
	waitFor(t, 2*time.Second, "session_ended", func() bool { return up.count("session_ended") == 1 })
	if m.Active() {
		t.Fatal("session still active")
	}
}

func TestTunnelLossAndRelayStopEndEverybody(t *testing.T) {
	for _, how := range []string{"tunnel lost", "session_stop"} {
		t.Run(how, func(t *testing.T) {
			m, up, l := newTest(t, granted)
			h := activeMulti(t, m, up, l, "s_1")
			sendJoin(t, m, "j2", "s_1", "no_prompt", "p2", "Anna Smirnova", "manual")
			up.waitRes(t, "j2")
			if how == "tunnel lost" {
				m.OnDisconnected(nil)
			} else {
				m.OnMessage(msg(t, map[string]any{"t": "session_stop", "session_id": "s_1", "reason": "operator_close"}))
			}
			waitFor(t, 2*time.Second, "helper closed", h.isClosed)
			if m.Active() {
				t.Fatal("session still active")
			}
			sendJoin(t, m, "j3", "s_1", "no_prompt", "p3", "Boris", "manual")
			if res := up.waitRes(t, "j3"); res["ok"] != false || res["error"] != "busy" {
				t.Fatalf("join after the end: %v", res)
			}
		})
	}
}

// A session_stop for another session id never ends this one.
func TestStopWithAnotherSessionIDKeepsTheSession(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activeMulti(t, m, up, l, "s_1")
	sendJoin(t, m, "j2", "s_1", "no_prompt", "p2", "Anna Smirnova", "manual")
	up.waitRes(t, "j2")
	m.OnMessage(msg(t, map[string]any{"t": "session_stop", "session_id": "s_other", "reason": "operator_close"}))
	time.Sleep(50 * time.Millisecond)
	if !m.Active() || h.isClosed() {
		t.Fatal("a stop for another session ended this one")
	}
}

// The relay gives up on a join (client timeout / cancel) and sends session_leave while the user is still in the prompt:
// a later "yes" must not append an operator the relay no longer knows.
func TestLeaveDuringAJoinPromptStopsTheLateAppend(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activeMulti(t, m, up, l, "s_1")
	h.sc.noConsent = true
	sendJoin(t, m, "j2", "s_1", "ask", "p2", "Anna Smirnova", "manual")
	waitFor(t, 2*time.Second, "join prompt", func() bool { return len(h.sentOf("consent_request")) == 2 })
	sendLeave(t, m, "l2", "s_1", "p2") // nothing to remove yet
	up.waitRes(t, "l2")
	h.push(map[string]any{"t": "consent_result", "result": "granted"})
	res := up.waitRes(t, "j2")
	if res["ok"] != false || res["error"] != "busy" {
		t.Fatalf("a join cancelled before the answer was admitted: %v", res)
	}
	if got := names(m); !reflect.DeepEqual(got, []string{"Ivan Petrov"}) {
		t.Fatalf("connected = %v", got)
	}
	if got := lastIndicatorNames(t, h); !reflect.DeepEqual(got, []string{"Ivan Petrov"}) {
		t.Fatalf("the cancelled joiner reached the indicator: %v", got)
	}
}
