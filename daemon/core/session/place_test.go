// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"encoding/json"
	"os"
	"reflect"
	"slices"
	"sync/atomic"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/google/uuid"
)

// The service's part of the indicator's place (feature "indicator_place"; PROTOCOL.md "Place of the session
// indicator"): the relay's `indicator_place`, the helper's verdict, the lock screen and the 30 s limit.

var placeEpoch = time.Unix(1767000000, 0)

// frozen stops the manager's clock at placeEpoch; pass moves it on. Call it before the first message.
func frozen(m *Manager) (pass func(time.Duration)) {
	var ahead atomic.Int64
	m.now = func() time.Time { return placeEpoch.Add(time.Duration(ahead.Load())) }
	return func(d time.Duration) { ahead.Add(int64(d)) }
}

// placeTest is an active session s_1 on a frozen clock; place is the Place timeout (0: the default).
func placeTest(t *testing.T, place time.Duration, sc ...script) (*Manager, *fakeUp, *fakeLauncher, *fakeHelper, func(time.Duration)) {
	t.Helper()
	up := newFakeUp()
	l := &fakeLauncher{scripts: sc}
	to := testTimeouts
	to.Place = place
	m := New(up, l, to, t.Logf)
	t.Cleanup(m.Close)
	pass := frozen(m)
	activate(t, m, up, l, "s_1")
	return m, up, l, l.helper(0), pass
}

// sendPlace sends the relay's request for s_1 and returns its id.
func sendPlace(t *testing.T, m *Manager, corner string, a any) string {
	t.Helper()
	id := nextID()
	f := map[string]any{"t": "indicator_place", "id": id, "session_id": "s_1", "corner": corner}
	if a != nil {
		f["ai_action"] = a
	}
	m.OnMessage(msg(t, f))
	return id
}

// waitAsk waits for the n-th (from 1) indicator_place the helper got.
func waitAsk(t *testing.T, h *fakeHelper, n int) map[string]any {
	t.Helper()
	waitFor(t, 5*time.Second, "indicator_place to the helper", func() bool { return len(h.sentOf("indicator_place")) >= n })
	return h.sentOf("indicator_place")[n-1]
}

// idle waits until the earlier request is wholly done: its answer can be seen a moment before the next one is admitted.
func idle(t *testing.T, m *Manager) {
	t.Helper()
	inState(t, m, "no request in flight", func(s *sess) bool {
		free := s.placeMu.TryLock()
		if free {
			s.placeMu.Unlock()
		}
		return free
	})
}

func answerAsk(h *fakeHelper, ask map[string]any, result, reason string) {
	v := map[string]any{"t": "indicator_place_result", "req": ask["req"], "result": result}
	if reason != "" {
		v["reason"] = reason
	}
	h.push(v)
}

// doPlace is one request from end to end: what the helper got and what the relay got.
func doPlace(t *testing.T, m *Manager, up *fakeUp, h *fakeHelper, result, reason string, a any) (ask, res map[string]any) {
	t.Helper()
	idle(t, m)
	n := len(h.sentOf("indicator_place")) + 1
	id := sendPlace(t, m, "top_left", a)
	ask = waitAsk(t, h, n)
	answerAsk(h, ask, result, reason)
	return ask, up.waitRes(t, id)
}

func wantPlaceRes(t *testing.T, res map[string]any, result, reason string, waitS int) {
	t.Helper()
	want := map[string]any{"t": "res", "id": res["id"], "ok": true, "result": result}
	if reason != "" {
		want["reason"] = reason
	}
	if waitS != 0 {
		want["wait_s"] = float64(waitS)
	}
	if !reflect.DeepEqual(res, want) {
		t.Errorf("res = %v, want %v", res, want)
	}
}

func wantWaitS(t *testing.T, ask map[string]any, want int) {
	t.Helper()
	got, ok := ask["wait_s"]
	if want == 0 && ok || want != 0 && got != float64(want) {
		t.Errorf("wait_s = %v, want %d (0: absent)", got, want)
	}
}

func wantPlaceErr(t *testing.T, res map[string]any, code string) {
	t.Helper()
	if res["ok"] != false || res["error"] != code {
		t.Errorf("res = %v, want error %q", res, code)
	}
}

// inState waits until pred holds for the only session, read under the manager's lock.
func inState(t *testing.T, m *Manager, what string, pred func(*sess) bool) {
	t.Helper()
	waitFor(t, 5*time.Second, what, func() bool {
		m.mu.Lock()
		defer m.mu.Unlock()
		s := curSess(m)
		return s != nil && pred(s)
	})
}

func TestPlaceWordsMatchTheVectors(t *testing.T) {
	b, err := os.ReadFile("../../../server/tests/vectors/indicator_place_v1.json")
	if err != nil {
		t.Fatal(err)
	}
	var v struct {
		Feature                   string
		Corners, Results, Reasons []string
	}
	if err := json.Unmarshal(b, &v); err != nil {
		t.Fatal(err)
	}
	if v.Feature != link.FeatureIndicatorPlace {
		t.Errorf("feature = %q, want %q", link.FeatureIndicatorPlace, v.Feature)
	}
	for name, c := range map[string][2][]string{"corners": {placeCorners, v.Corners}, "results": {placeResults, v.Results},
		"reasons": {placeReasons, v.Reasons}} {
		if !slices.Equal(c[0], c[1]) {
			t.Errorf("%s = %v, the vectors have %v", name, c[0], c[1])
		}
	}
}

func TestPlaceAsksTheHelper(t *testing.T) {
	m, up, _, h, _ := placeTest(t, 0, granted)
	for i, corner := range []string{"top_left", "top_right", "bottom_left", "bottom_right"} {
		idle(t, m)
		id := sendPlace(t, m, corner, nil)
		ask := waitAsk(t, h, i+1)
		req, _ := ask["req"].(string)
		if _, err := uuid.Parse(req); err != nil {
			t.Errorf("req = %q: %v", req, err)
		}
		// 2.5 s of the PC's clock: before the service gives up at 3 s
		want := map[string]any{"t": "indicator_place", "req": req, "corner": corner,
			"expires": float64(placeEpoch.Add(2500 * time.Millisecond).UnixMilli())}
		if !reflect.DeepEqual(ask, want) {
			t.Errorf("to the helper: %v, want %v", ask, want)
		}
		answerAsk(h, ask, "unchanged", "")
		wantPlaceRes(t, up.waitRes(t, id), "unchanged", "", 0)
	}
}

func TestPlacePassesTheResultOn(t *testing.T) {
	m, up, _, h, _ := placeTest(t, 0, granted)
	for _, c := range []struct{ result, reason, wantResult, wantReason string }{
		{"unchanged", "", "unchanged", ""},
		{"busy", "", "busy", ""},
		{"refused", "screen_locked", "refused", "screen_locked"},
		{"refused", "being_dragged", "refused", "being_dragged"},
		{"refused", "person_placed", "refused", "person_placed"},
		{"refused", "prompt_open", "refused", "prompt_open"},
		{"refused", "pointer_near", "refused", "pointer_near"},
		{"unchanged", "person_placed", "unchanged", ""}, // a reason only with refused
		{"teleported", "", "busy", ""},
		{"refused", "made_up", "busy", ""},
		{"refused", "", "busy", ""},
		{"moved", "", "moved", ""},
	} {
		_, res := doPlace(t, m, up, h, c.result, c.reason, nil)
		wantPlaceRes(t, res, c.wantResult, c.wantReason, 0)
	}
}

func TestPlaceRefusesABadRequestWithoutAskingTheHelper(t *testing.T) {
	m, up, _, h, _ := placeTest(t, 0, granted)
	for _, corner := range []string{"", "middle", "TOP_LEFT"} {
		wantPlaceErr(t, up.waitRes(t, sendPlace(t, m, corner, nil)), "bad_request: unknown corner")
	}
	id := nextID()
	m.OnMessage(msg(t, map[string]any{"t": "indicator_place", "id": id, "session_id": "s_other", "corner": "top_left"}))
	wantPlaceErr(t, up.waitRes(t, id), "no_session: no such session on this PC")
	if h.hasSent("indicator_place") {
		t.Fatalf("the helper was asked: %v", h.sentOf("indicator_place"))
	}
}

func TestPlaceIsUnsupportedOnAQuickPC(t *testing.T) {
	m, up, l, _ := newQuick(t, grantedNoPrompt)
	if res := startQuick(t, m, up, "r1", "s_1"); res["ok"] != true {
		t.Fatalf("start: %v", res)
	}
	wantPlaceErr(t, up.waitRes(t, sendPlace(t, m, "top_left", nil)), "unsupported: indicator_place")
	if l.helper(0).hasSent("indicator_place") {
		t.Fatal("the quick helper was asked")
	}
}

// ---- the lock screen ----

// refusedAsLocked asks once: refused by the service itself, the helper not asked.
func refusedAsLocked(t *testing.T, m *Manager, up *fakeUp, h *fakeHelper) {
	t.Helper()
	n := len(h.sentOf("indicator_place"))
	wantPlaceRes(t, up.waitRes(t, sendPlace(t, m, "top_left", nil)), "refused", "screen_locked", 0)
	if len(h.sentOf("indicator_place")) != n {
		t.Error("the helper was asked behind the lock screen")
	}
}

func TestPlaceRefusedOnTheSecureDesktop(t *testing.T) {
	m, up, _, h, _ := placeTest(t, 0, script{consent: "granted", indicator: "yes", reportsDesktop: true})
	h.push(map[string]any{"t": "desktop", "desktop": "winlogon"})
	inState(t, m, "winlogon", func(s *sess) bool { return s.desktop == "winlogon" })
	refusedAsLocked(t, m, up, h)
	h.push(map[string]any{"t": "desktop", "desktop": "default"})
	inState(t, m, "default", func(s *sess) bool { return s.desktop == "default" })
	ask, res := doPlace(t, m, up, h, "moved", "", nil)
	wantWaitS(t, ask, 0) // the refusal did not start the clock
	wantPlaceRes(t, res, "moved", "", 0)
}

func TestPlaceRefusedWhileTheUserHasLockedTheScreen(t *testing.T) {
	m, up, l := newTargetTest(t, granted)
	startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
	if res := up.waitRes(t, "r1"); res["ok"] != true {
		t.Fatalf("start: %v", res)
	}
	h := l.helper(0)
	lock := func(locked bool) {
		l.tmu.Lock()
		defer l.tmu.Unlock()
		for i := range l.users {
			if l.users[i].WinSession == 18 {
				l.users[i].Locked = locked
			}
		}
	}
	lock(true)
	refusedAsLocked(t, m, up, h)
	lock(false)
	_, res := doPlace(t, m, up, h, "moved", "", nil)
	wantPlaceRes(t, res, "moved", "", 0)
}

func TestPlaceRefusedOnTheLogonScreen(t *testing.T) {
	m, up, l := newLogonTest(t, grantedNoPrompt)
	l.setUsers()
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	if res := up.waitRes(t, "r1"); res["ok"] != true {
		t.Fatalf("start: %v", res)
	}
	refusedAsLocked(t, m, up, l.helper(0))
}

// ---- the limit ----

func TestPlaceSendsTheSecondsLeftOfTheLimit(t *testing.T) {
	m, up, _, h, pass := placeTest(t, 0, granted)
	ask, _ := doPlace(t, m, up, h, "moved", "", nil)
	wantWaitS(t, ask, 0)
	at := time.Duration(0)
	for _, c := range []struct {
		at   time.Duration
		want int
	}{{0, 30}, {time.Millisecond, 30}, {10 * time.Second, 20}, {10500 * time.Millisecond, 20}, {29 * time.Second, 1},
		{29999 * time.Millisecond, 1}, {30 * time.Second, 0}, {45 * time.Second, 0}} {
		pass(c.at - at)
		at = c.at
		// the helper's verdict: a request that would move nothing is fine inside the limit too
		ask, res := doPlace(t, m, up, h, "unchanged", "", nil)
		wantWaitS(t, ask, c.want)
		wantPlaceRes(t, res, "unchanged", "", 0)
		if c.want != 0 {
			ask, res = doPlace(t, m, up, h, "refused", "too_soon", nil)
			wantWaitS(t, ask, c.want)
			wantPlaceRes(t, res, "refused", "too_soon", c.want)
		}
	}
}

func TestPlaceOnlyAMoveStartsTheClock(t *testing.T) {
	m, up, _, h, _ := placeTest(t, 0, granted)
	for _, c := range [][2]string{{"unchanged", ""}, {"busy", ""}, {"refused", "person_placed"}, {"refused", "pointer_near"},
		{"refused", "prompt_open"}, {"refused", "being_dragged"}, {"refused", "screen_locked"}, {"teleported", ""}} {
		doPlace(t, m, up, h, c[0], c[1], nil)
		ask, _ := doPlace(t, m, up, h, "unchanged", "", nil)
		wantWaitS(t, ask, 0)
	}
}

func TestPlaceLimitOutlivesTheHelper(t *testing.T) {
	m, up, l, h, pass := placeTest(t, 0, granted)
	doPlace(t, m, up, h, "moved", "", nil)
	pass(5 * time.Second)
	h.Close()
	waitFor(t, 5*time.Second, "a new helper, active", func() bool {
		if l.helper(1) == nil {
			return false
		}
		_, _, code := m.gate("s_1")
		return code == ""
	})
	ask, _ := doPlace(t, m, up, l.helper(1), "unchanged", "", nil)
	wantWaitS(t, ask, 25)
}

// ---- busy ----

func TestPlaceSilentHelperIsBusyAndALateMoveStillCounts(t *testing.T) {
	const wait = 500 * time.Millisecond
	m, up, _, h, _ := placeTest(t, wait, granted)
	began := time.Now()
	id := sendPlace(t, m, "top_left", nil)
	first := waitAsk(t, h, 1)
	wantPlaceRes(t, up.waitRes(t, id), "busy", "", 0)
	if d := time.Since(began); d < wait || d >= DefaultTimeouts.Place {
		t.Errorf("busy after %v, want the Place timeout %v", d, wait)
	}
	answerAsk(h, first, "moved", "")
	inState(t, m, "the late move", func(s *sess) bool { return !s.movedAt.IsZero() })
	// the late answer is not the answer to the next request
	ask, res := doPlace(t, m, up, h, "unchanged", "", nil)
	wantWaitS(t, ask, 30)
	wantPlaceRes(t, res, "unchanged", "", 0)
}

func TestPlaceTakesOnlyTheAnswerToItsRequest(t *testing.T) {
	m, up, _, h, _ := placeTest(t, 500*time.Millisecond, granted)
	id := sendPlace(t, m, "top_left", nil)
	waitAsk(t, h, 1)
	answerAsk(h, map[string]any{"req": uuid.NewString()}, "unchanged", "")
	wantPlaceRes(t, up.waitRes(t, id), "busy", "", 0)
}

func TestPlaceSecondRequestInFlightIsBusy(t *testing.T) {
	m, up, _, h, _ := placeTest(t, 10*time.Second, granted)
	first := sendPlace(t, m, "top_left", nil)
	ask := waitAsk(t, h, 1)
	wantPlaceRes(t, up.waitRes(t, sendPlace(t, m, "bottom_right", nil)), "busy", "", 0)
	if n := len(h.sentOf("indicator_place")); n != 1 {
		t.Fatalf("the helper was asked %d times", n)
	}
	answerAsk(h, ask, "moved", "")
	wantPlaceRes(t, up.waitRes(t, first), "moved", "", 0)
	_, res := doPlace(t, m, up, h, "unchanged", "", nil) // and the next one is served again
	wantPlaceRes(t, res, "unchanged", "", 0)
}

func TestPlaceIsBusyWhenItsHelperOrSessionGoes(t *testing.T) {
	for name, gone := range map[string]func(*testing.T, *Manager, *fakeHelper){
		"helper lost": func(_ *testing.T, _ *Manager, h *fakeHelper) { h.Close() },
		"session stopped": func(t *testing.T, m *Manager, _ *fakeHelper) {
			m.OnMessage(msg(t, map[string]any{"t": "session_stop", "session_id": "s_1", "reason": "close"}))
		},
	} {
		t.Run(name, func(t *testing.T) {
			m, up, _, h, _ := placeTest(t, time.Minute, granted) // waitRes gives up long before the timeout
			id := sendPlace(t, m, "top_left", nil)
			waitAsk(t, h, 1)
			gone(t, m, h)
			wantPlaceRes(t, up.waitRes(t, id), "busy", "", 0)
		})
	}
}

func TestPlaceIsBusyWhileTheHelperIsBroughtUp(t *testing.T) {
	up := newFakeUp()
	l := &fakeLauncher{scripts: []script{granted, {}}} // the second helper never confirms its indicator
	to := testTimeouts
	to.Indicator, to.Respawn = 30*time.Second, time.Minute
	m := New(up, l, to, t.Logf)
	t.Cleanup(m.Close)
	activate(t, m, up, l, "s_1")
	l.helper(0).Close()
	waitFor(t, 5*time.Second, "the second helper", func() bool { h := l.helper(1); return h != nil && h.hasSent("indicator_show") })
	wantPlaceRes(t, up.waitRes(t, sendPlace(t, m, "top_left", nil)), "busy", "", 0)
	if l.helper(1).hasSent("indicator_place") {
		t.Fatal("a helper without a confirmed indicator was asked")
	}
}

// ---- the indicator's row ----

func TestPlaceShowsARowOnlyForAMove(t *testing.T) {
	m, up, _, h := aiAlone(t)
	a := aiAct("move_indicator", "p_ai")
	for _, c := range [][2]string{{"unchanged", ""}, {"busy", ""}, {"refused", "person_placed"}, {"refused", "pointer_near"}} {
		doPlace(t, m, up, h, c[0], c[1], a)
	}
	click(t, m, "s_1", aiAct("click", "p_ai"))
	waitCodes(t, h, "click")
	doPlace(t, m, up, h, "moved", "", a)
	snap := waitCodes(t, h, "move_indicator", "click")
	if p := past(snap)[0]; p["count"] != float64(1) || p["file"] != nil || p["note"] != nil {
		t.Fatalf("past = %v", p)
	}
	doPlace(t, m, up, h, "moved", "", nil) // no ai_action: moved, no line
	click(t, m, "s_1", aiAct("scroll", "p_ai"))
	waitCodes(t, h, "scroll", "move_indicator", "click")
}
