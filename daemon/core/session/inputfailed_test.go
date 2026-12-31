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

// `input_failed` from the helper to the relay (PROTOCOL.md section A).

func (u *fakeUp) failures() []map[string]any {
	u.mu.Lock()
	defer u.mu.Unlock()
	var out []map[string]any
	for _, m := range u.msgs {
		if m["t"] == "input_failed" {
			out = append(out, m)
		}
	}
	return out
}

func waitFailures(t *testing.T, u *fakeUp, n int) []map[string]any {
	t.Helper()
	waitFor(t, screenWait, fmt.Sprintf("%d input_failed on the uplink", n), func() bool { return len(u.failures()) >= n })
	return u.failures()
}

func failure(kind, by string, count int, errno uint32) map[string]any {
	return map[string]any{"t": "input_failed", "kind": kind, "by": by, "count": count, "errno": errno}
}

func failureUp(sid, kind, by string, count int, errno uint32) map[string]any {
	return map[string]any{"t": "input_failed", "session_id": sid, "kind": kind, "by": by,
		"count": float64(count), "errno": float64(errno)}
}

func TestInputFailedIsForwardedWithTheServicesOwnSessionID(t *testing.T) {
	up := newFakeUp()
	_, h, logs := screenSession(t, up, up, screenTimeouts())

	forged := failure("text", "agent", 12, 5)
	forged["session_id"], forged["text"], forged["id"], forged["x"] = "s_other", "free text", "x1", 10
	h.push(forged)
	h.push(forged) // every time: the limit is the helper's
	h.push(failure("move", "viewer", 0, 0))
	h.push(failure("text", "viewer", 1000000, 4294967295))
	got := waitFailures(t, up, 4)
	want := []map[string]any{
		failureUp("s_1", "text", "agent", 12, 5), failureUp("s_1", "text", "agent", 12, 5),
		failureUp("s_1", "move", "viewer", 0, 0), // zeros stay on the wire
		failureUp("s_1", "text", "viewer", 1000000, 4294967295),
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("on the uplink %v, want %v", got, want)
	}
	logs.waitWith(t, "session s_1: remote input not entered: kind=text by=agent count=12 errno=5", 1)
	logs.waitWith(t, "session s_1: remote input not entered: kind=move by=viewer count=0 errno=0", 1)
	if up.count("session_ended") != 0 {
		t.Fatal("the session ended")
	}
}

// The relay's vectors: server/tests/vectors/input_failed_v1.json.
func TestABadInputFailedIsNotForwarded(t *testing.T) {
	b, err := os.ReadFile(filepath.Join("..", "..", "..", "server", "tests", "vectors", "input_failed_v1.json"))
	if err != nil {
		t.Fatalf("parity vector input_failed_v1.json missing: %v", err)
	}
	var v struct {
		Valid   []refusedCase `json:"valid"`
		Invalid []refusedCase `json:"invalid"`
	}
	if err := json.Unmarshal(b, &v); err != nil {
		t.Fatalf("parse input_failed_v1.json: %v", err)
	}
	if len(v.Valid) == 0 || len(v.Invalid) == 0 {
		t.Fatal("the vector lists no report")
	}
	up := newFakeUp()
	_, h, _ := screenSession(t, up, up, screenTimeouts())
	push := func(c refusedCase) {
		m := map[string]any{"t": "input_failed"}
		for k, val := range c.Report {
			m[k] = val
		}
		h.push(m)
	}

	for _, c := range v.Invalid {
		push(c)
	}
	// the helper's messages are handled in order: the valid ones behind are the markers
	var want []map[string]any
	for _, c := range v.Valid {
		push(c)
		w := map[string]any{"t": "input_failed", "session_id": "s_1"}
		for k, val := range c.Report {
			w[k] = val
		}
		want = append(want, w)
	}
	got := waitFailures(t, up, len(want))
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("on the uplink %v, want only %v", got, want)
	}
}

func TestInputFailedBeforeTheIndicatorIsNotForwarded(t *testing.T) {
	up := newFakeUp()
	l := &fakeLauncher{scripts: []script{{consent: "granted", indicator: ""}}} // the test confirms it
	m := New(up, l, screenTimeouts(), t.Logf)
	t.Cleanup(m.Close)
	m.OnMessage(startMsg(t, "r1", "s_1", "ask"))
	waitFor(t, screenWait, "indicator_show", func() bool { h := l.helper(0); return h != nil && h.hasSent("indicator_show") })
	h := l.helper(0)
	h.push(failure("key", "agent", 1, 5))
	h.push(map[string]any{"t": "indicator_state", "shown": true})
	if res := up.waitRes(t, "r1"); res["ok"] != true {
		t.Fatalf("start: %v", res)
	}
	h.push(failure("key", "agent", 2, 5))
	got := waitFailures(t, up, 1)
	if want := []map[string]any{failureUp("s_1", "key", "agent", 2, 5)}; !reflect.DeepEqual(got, want) {
		t.Fatalf("on the uplink %v, want only %v", got, want)
	}
}

func TestInputFailedOfAHelperThatIsNotCurrentIsDropped(t *testing.T) {
	up := newFakeUp()
	m, _, _ := screenSession(t, up, up, screenTimeouts())
	m.mu.Lock()
	s := m.lookupLocked("s_1")
	cur := s.hc
	m.mu.Unlock()
	raw, _ := json.Marshal(failure("wheel", "agent", 1, 5))

	m.onInputFailed(s, newHelperConn(cur.h, cur.gen+1), raw)
	if got := up.failures(); len(got) != 0 {
		t.Fatalf("of another helper: %v", got)
	}
	m.onInputFailed(s, cur, raw)
	if got := up.failures(); len(got) != 1 {
		t.Fatalf("of the current helper: %v", got)
	}
	m.OnMessage(stopMsg(t, "s_1"))
	waitFor(t, screenWait, "the end", func() bool { return !m.Active() })
	m.onInputFailed(s, cur, raw)
	if got := up.failures(); len(got) != 1 {
		t.Fatalf("after the end: %v", got)
	}
}
