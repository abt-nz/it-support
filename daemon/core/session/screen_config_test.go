// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"sync/atomic"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// resetUp counts ResetScreenWindow calls (a keyframe restart resets the relay flow-control window).
type resetUp struct {
	*fakeUp
	resets atomic.Int32
}

func (u *resetUp) ResetScreenWindow() { u.resets.Add(1) }

func newResetTest(t *testing.T, sc script) (*Manager, *resetUp, *fakeLauncher) {
	t.Helper()
	up := &resetUp{fakeUp: newFakeUp()}
	l := &fakeLauncher{scripts: []script{sc}}
	m := New(up, l, testTimeouts, t.Logf)
	t.Cleanup(m.Close)
	return m, up, l
}

func streamStarts(h *fakeHelper) []map[string]any {
	h.mu.Lock()
	defer h.mu.Unlock()
	var out []map[string]any
	for _, m := range h.sent {
		if m["t"] == "stream_start" {
			out = append(out, m)
		}
	}
	return out
}

func screenCfg(t *testing.T, fields map[string]any) link.Message {
	f := map[string]any{"t": "screen_config", "session_id": "s_1", "monitor": 0, "fps_max": 15, "quality": 60}
	for k, v := range fields {
		f[k] = v
	}
	return msg(t, f)
}

func waitStarts(t *testing.T, h *fakeHelper, n int) []map[string]any {
	t.Helper()
	waitFor(t, 2*time.Second, "stream_start count", func() bool { return len(streamStarts(h)) >= n })
	return streamStarts(h)
}

func TestFpsQualityOnlyConfigDoesNotRestartWithKeyframe(t *testing.T) {
	m, up, l := newResetTest(t, granted)
	h := activate(t, m, up.fakeUp, l, "s_1")

	resetsBefore := up.resets.Load() // activation may reset the window already
	m.OnMessage(screenCfg(t, map[string]any{"keyframe": true}))
	st := waitStarts(t, h, 1)
	if st[0]["keyframe"] != true {
		t.Fatalf("first config must start with a keyframe, got %v", st[0])
	}
	resetsAfterKey := up.resets.Load()
	if resetsAfterKey != resetsBefore+1 {
		t.Fatalf("keyframe start must reset the screen window once (%d -> %d)", resetsBefore, resetsAfterKey)
	}
	// let the keyframe through the gate so it is not waiting for one
	h.pushBin(tile(1, link.TileFlagKeyframe|link.TileFlagEndOfFrame))
	waitFor(t, time.Second, "keyframe forwarded", func() bool { return up.binCount() == 1 })

	// fps/quality only: no keyframe field
	m.OnMessage(screenCfg(t, map[string]any{"fps_max": 5, "quality": 30}))
	st = waitStarts(t, h, 2)
	if st[1]["keyframe"] != false || st[1]["fps_max"] != float64(5) || st[1]["quality"] != float64(30) {
		t.Fatalf("fps/quality-only config must carry keyframe:false and the new values, got %v", st[1])
	}
	// explicit keyframe:false behaves the same
	m.OnMessage(screenCfg(t, map[string]any{"fps_max": 8, "keyframe": false}))
	st = waitStarts(t, h, 3)
	if st[2]["keyframe"] != false {
		t.Fatalf("keyframe:false config restarted with a keyframe: %v", st[2])
	}
	if got := up.resets.Load(); got != resetsAfterKey {
		t.Fatalf("fps/quality-only config reset the flow-control window (%d -> %d)", resetsAfterKey, got)
	}
	// the gate was not restarted: a delta frame flows at once instead of being dropped while "waiting for a keyframe"
	h.pushBin(tile(2, link.TileFlagEndOfFrame))
	waitFor(t, time.Second, "delta forwarded right after the config change", func() bool { return up.binCount() == 2 })
}

func TestKeyframeTrueConfigRestartsStreamAndGate(t *testing.T) {
	m, up, l := newResetTest(t, granted)
	h := activate(t, m, up.fakeUp, l, "s_1")
	m.OnMessage(screenCfg(t, map[string]any{"keyframe": true}))
	waitStarts(t, h, 1)
	h.pushBin(tile(1, link.TileFlagKeyframe|link.TileFlagEndOfFrame))
	waitFor(t, time.Second, "keyframe forwarded", func() bool { return up.binCount() == 1 })
	resets := up.resets.Load()

	m.OnMessage(screenCfg(t, map[string]any{"keyframe": true}))
	st := waitStarts(t, h, 2)
	if st[1]["keyframe"] != true {
		t.Fatalf("keyframe=true config must restart with a keyframe, got %v", st[1])
	}
	if got := up.resets.Load(); got != resets+1 {
		t.Fatalf("keyframe restart must reset the flow-control window (%d -> %d)", resets, got)
	}
	// gate restarted: delta tiles are dropped until a keyframe tile arrives (within KeyWait)
	h.pushBin(tile(2, link.TileFlagEndOfFrame))
	time.Sleep(60 * time.Millisecond)
	if up.binCount() != 1 {
		t.Fatalf("a delta tile passed the restarted gate before a keyframe (%d frames)", up.binCount())
	}
	h.pushBin(tile(3, link.TileFlagKeyframe|link.TileFlagEndOfFrame))
	waitFor(t, time.Second, "new keyframe forwarded", func() bool { return up.binCount() == 2 })
}

func TestMonitorChangeConfigIsAKeyframeRestart(t *testing.T) {
	m, up, l := newResetTest(t, granted)
	h := activate(t, m, up.fakeUp, l, "s_1")
	m.OnMessage(screenCfg(t, map[string]any{"keyframe": true}))
	waitStarts(t, h, 1)
	m.OnMessage(screenCfg(t, map[string]any{"monitor": 1})) // no keyframe field, but another monitor
	st := waitStarts(t, h, 2)
	if st[1]["keyframe"] != true || st[1]["monitor"] != float64(1) {
		t.Fatalf("monitor change must restart with a keyframe, got %v", st[1])
	}
}

func TestFirstConfigWithoutKeyframeFieldStillStartsWithKeyframe(t *testing.T) {
	m, up, l := newResetTest(t, granted)
	h := activate(t, m, up.fakeUp, l, "s_1")
	m.OnMessage(screenCfg(t, nil)) // no stream configured yet: nothing to keep in place
	st := waitStarts(t, h, 1)
	if st[0]["keyframe"] != true {
		t.Fatalf("first config with no previous stream must carry keyframe:true, got %v", st[0])
	}
}
