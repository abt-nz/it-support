// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

// `input_refused` from the helper to the relay, and the `viewer` mark of `input` on its way to the helper
// (PROTOCOL.md section A).

func (u *fakeUp) refusals() []map[string]any {
	u.mu.Lock()
	defer u.mu.Unlock()
	var out []map[string]any
	for _, m := range u.msgs {
		if m["t"] == "input_refused" {
			out = append(out, m)
		}
	}
	return out
}

func waitRefusals(t *testing.T, u *fakeUp, n int) []map[string]any {
	t.Helper()
	waitFor(t, screenWait, fmt.Sprintf("%d input_refused on the uplink", n), func() bool { return len(u.refusals()) >= n })
	return u.refusals()
}

func refusal(window, by string, count int) map[string]any {
	return map[string]any{"t": "input_refused", "window": window, "by": by, "count": count}
}

func refusalUp(sid, window, by string, count int) map[string]any {
	return map[string]any{"t": "input_refused", "session_id": sid, "window": window, "by": by, "count": float64(count)}
}

type refusedCase struct {
	Name   string         `json:"name"`
	Report map[string]any `json:"report"`
}

// refusedVectors are the relay's vectors: server/tests/vectors/input_guard_v1.json.
func refusedVectors(t *testing.T) (valid, invalid []refusedCase) {
	t.Helper()
	b, err := os.ReadFile(filepath.Join("..", "..", "..", "server", "tests", "vectors", "input_guard_v1.json"))
	if err != nil {
		t.Fatalf("parity vector input_guard_v1.json missing: %v", err)
	}
	var v struct {
		Valid   []refusedCase `json:"valid"`
		Invalid []refusedCase `json:"invalid"`
	}
	if err := json.Unmarshal(b, &v); err != nil {
		t.Fatalf("parse input_guard_v1.json: %v", err)
	}
	if len(v.Valid) == 0 || len(v.Invalid) == 0 {
		t.Fatal("the vector lists no report")
	}
	return v.Valid, v.Invalid
}

func TestInputRefusedIsForwardedWithTheServicesOwnSessionID(t *testing.T) {
	up := newFakeUp()
	_, h, logs := screenSession(t, up, up, screenTimeouts())

	forged := refusal("prompt", "agent", 3)
	forged["session_id"], forged["text"], forged["id"], forged["x"] = "s_other", "free text", "x1", 10
	h.push(forged)
	h.push(forged) // every time: the limit is the helper's
	h.push(refusal("indicator", "viewer", 1))
	got := waitRefusals(t, up, 3)
	want := []map[string]any{
		refusalUp("s_1", "prompt", "agent", 3), refusalUp("s_1", "prompt", "agent", 3),
		refusalUp("s_1", "indicator", "viewer", 1),
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("on the uplink %v, want %v", got, want)
	}
	logs.waitWith(t, "session s_1: remote input refused: window=prompt by=agent count=3", 1)
	logs.waitWith(t, "session s_1: remote input refused: window=indicator by=viewer count=1", 1)
	if up.count("session_ended") != 0 {
		t.Fatal("the session ended")
	}
}

func TestInputRefusedOutsideTheListsIsNotForwarded(t *testing.T) {
	valid, invalid := refusedVectors(t)
	up := newFakeUp()
	_, h, _ := screenSession(t, up, up, screenTimeouts())
	push := func(c refusedCase) {
		m := map[string]any{"t": "input_refused"}
		for k, v := range c.Report {
			m[k] = v
		}
		h.push(m)
	}

	for _, c := range invalid {
		push(c)
	}
	// the helper's messages are handled in order: the valid ones behind are the markers
	var want []map[string]any
	for _, c := range valid {
		push(c)
		w := map[string]any{"t": "input_refused", "session_id": "s_1"}
		for k, v := range c.Report {
			w[k] = v
		}
		want = append(want, w)
	}
	got := waitRefusals(t, up, len(want))
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("on the uplink %v, want only %v", got, want)
	}
}

func TestInputRefusedBeforeTheIndicatorIsNotForwarded(t *testing.T) {
	up := newFakeUp()
	l := &fakeLauncher{scripts: []script{{consent: "granted", indicator: ""}}} // the test confirms it
	m := New(up, l, screenTimeouts(), t.Logf)
	t.Cleanup(m.Close)
	m.OnMessage(startMsg(t, "r1", "s_1", "ask"))
	waitFor(t, screenWait, "indicator_show", func() bool { h := l.helper(0); return h != nil && h.hasSent("indicator_show") })
	h := l.helper(0)
	h.push(refusal("prompt", "agent", 1))
	h.push(map[string]any{"t": "indicator_state", "shown": true})
	if res := up.waitRes(t, "r1"); res["ok"] != true {
		t.Fatalf("start: %v", res)
	}
	h.push(refusal("prompt", "agent", 2))
	got := waitRefusals(t, up, 1)
	if want := []map[string]any{refusalUp("s_1", "prompt", "agent", 2)}; !reflect.DeepEqual(got, want) {
		t.Fatalf("on the uplink %v, want only %v", got, want)
	}
}

func TestInputRefusedOfAHelperThatIsNotCurrentIsDropped(t *testing.T) {
	up := newFakeUp()
	m, _, _ := screenSession(t, up, up, screenTimeouts())
	m.mu.Lock()
	s := m.lookupLocked("s_1")
	cur := s.hc
	m.mu.Unlock()
	raw, _ := json.Marshal(refusal("indicator", "agent", 5))

	m.onInputRefused(s, newHelperConn(cur.h, cur.gen+1), raw)
	if got := up.refusals(); len(got) != 0 {
		t.Fatalf("of another helper: %v", got)
	}
	m.onInputRefused(s, cur, raw)
	if got := up.refusals(); len(got) != 1 {
		t.Fatalf("of the current helper: %v", got)
	}
	m.OnMessage(stopMsg(t, "s_1"))
	waitFor(t, screenWait, "the end", func() bool { return !m.Active() })
	m.onInputRefused(s, cur, raw)
	if got := up.refusals(); len(got) != 1 {
		t.Fatalf("after the end: %v", got)
	}
}

// ---- the viewer mark of `input` ----

// notTrue are values of `viewer` that are not the mark: the input is served, without it.
var notTrue = []any{false, "x", "true", 1, 0, nil, map[string]any{}, []any{true}}

// waitHelperInputs returns the `input` messages of h once there are n of them.
func waitHelperInputs(t *testing.T, h *fakeHelper, n int) []map[string]any {
	t.Helper()
	waitFor(t, screenWait, fmt.Sprintf("%d input at the helper", n), func() bool { return len(h.sentOf("input")) >= n })
	got := h.sentOf("input")
	if len(got) != n {
		t.Fatalf("helper got %d input, want %d: %v", len(got), n, got)
	}
	return got
}

// checkViewerMarks sends input with every kind of `viewer` value and checks what the helper gets.
func checkViewerMarks(t *testing.T, m *Manager, h *fakeHelper) {
	t.Helper()
	ev := []any{map[string]any{"k": "move", "x": 1, "y": 2}}
	send := func(mark ...any) {
		f := map[string]any{"t": "input", "session_id": "s_1", "ev": ev}
		if len(mark) == 1 {
			f["viewer"] = mark[0]
		}
		m.OnMessage(msg(t, f))
	}
	wantEv := []any{map[string]any{"k": "move", "x": float64(1), "y": float64(2)}}
	marked := map[string]any{"t": "input", "ev": wantEv, "viewer": true}
	plain := map[string]any{"t": "input", "ev": wantEv}

	send(true)
	send()
	want := []map[string]any{marked, plain}
	for _, v := range notTrue {
		send(v)
		want = append(want, plain)
	}
	got := waitHelperInputs(t, h, len(want))
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("helper input = %v, want %v", got, want)
	}
}

func TestViewerMarkOfInputReachesTheHelper(t *testing.T) {
	up := newFakeUp()
	m, h, _ := screenSession(t, up, up, screenTimeouts())
	checkViewerMarks(t, m, h)
}

func TestViewerMarkReachesTheQuickHelper(t *testing.T) {
	m, up, l, _ := newQuick(t, granted)
	m.OnMessage(startMsg(t, "r1", "s_1", "ask"))
	if res := up.waitRes(t, "r1"); res["ok"] != true {
		t.Fatalf("start: %v", res)
	}
	checkViewerMarks(t, m, l.helper(0))
}

// With a Ctrl+Alt+Del in the batch the service sends the events around it in parts: each keeps the mark.
func TestViewerMarkStaysOnBothPartsAroundASAS(t *testing.T) {
	for _, mark := range []any{true, "x", nil} {
		t.Run(fmt.Sprint(mark), func(t *testing.T) {
			m, up, l := newLogonTest(t, grantedNoPrompt)
			l.setUsers()
			m.SetSAS(func() error { return nil })
			startLogon(t, m, "r1", "s_1", "no_prompt", nil)
			up.waitRes(t, "r1")
			h := l.helper(0)

			f := map[string]any{"t": "input", "session_id": "s_1", "ev": []any{
				map[string]any{"k": "move", "x": 5, "y": 6}, map[string]any{"k": "sas"}, map[string]any{"k": "text", "s": "pw"}}}
			if mark != nil {
				f["viewer"] = mark
			}
			m.OnMessage(msg(t, f))
			for i, got := range waitHelperInputs(t, h, 2) {
				v, has := got["viewer"]
				if mark == true && v != true {
					t.Fatalf("part %d without the mark: %v", i, got)
				}
				if mark != true && has {
					t.Fatalf("part %d is marked: %v", i, got)
				}
			}
		})
	}
}
