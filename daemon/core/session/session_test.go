// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"encoding/base64"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/google/uuid"
)

var granted = script{consent: "granted", indicator: "yes"}

func TestAskGrantedRequiresIndicatorBeforeRes(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activate(t, m, up, l, "s_1")
	types := h.sentTypes()
	ci, ii := -1, -1
	for i, x := range types {
		if x == "consent_request" && ci < 0 {
			ci = i
		}
		if x == "indicator_show" && ii < 0 {
			ii = i
		}
	}
	if ci < 0 || ii < 0 || ci > ii {
		t.Fatalf("want consent_request before indicator_show, got %v", types)
	}
	if !m.Active() || m.SessionID() != "s_1" {
		t.Fatal("session not active")
	}
}

func TestConsentFailClosed(t *testing.T) {
	cases := []struct {
		name string
		sc   script
		want string
	}{
		{"denied", script{consent: "denied", indicator: "yes"}, "denied"},
		{"timeout from helper", script{consent: "timeout", indicator: "yes"}, "timeout"},
		{"no answer (own timer)", script{noConsent: true, indicator: "yes"}, "timeout"},
		{"empty value", script{consent: "", indicator: "yes"}, "denied"},
		{"unknown value", script{consent: "yes", indicator: "yes"}, "denied"},
		{"case variant", script{consent: "Granted", indicator: "yes"}, "denied"},
		{"abort during prompt", script{consent: "x", noConsent: true, indicator: "abort"}, ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			m, up, l := newTest(t, tc.sc)
			if tc.name == "abort during prompt" {
				m.OnMessage(startMsg(t, "r1", "s_1", "ask"))
				waitFor(t, 2*time.Second, "helper", func() bool { return l.helper(0) != nil && l.helper(0).hasSent("consent_request") })
				l.helper(0).push(map[string]any{"t": "abort"})
				tc.want = "denied"
			} else {
				m.OnMessage(startMsg(t, "r1", "s_1", "ask"))
			}
			res := up.waitRes(t, "r1")
			if res["ok"] != false || res["error"] != tc.want {
				t.Fatalf("res = %v, want error %q", res, tc.want)
			}
			h := l.helper(0)
			if h.hasSent("indicator_show") {
				t.Fatal("indicator_show sent although consent was not granted")
			}
			m.teardown.Wait() // the helper teardown runs on its own goroutine
			if !h.isClosed() {
				t.Fatal("helper left running after refusal")
			}
			if m.Active() {
				t.Fatal("manager still holds a session")
			}
			if up.count("session_ended") != 0 {
				t.Fatal("a refused open must not send session_ended")
			}
		})
	}
}

func TestModeDefaultsToAsk(t *testing.T) {
	for _, mode := range []string{"-", "", "silent", "NO_PROMPT"} {
		t.Run(mode, func(t *testing.T) {
			m, up, l := newTest(t, granted)
			m.OnMessage(startMsg(t, "r1", "s_1", mode))
			res := up.waitRes(t, "r1")
			if res["ok"] != true || res["consent"] != "granted" {
				t.Fatalf("res = %v", res)
			}
			if !l.helper(0).hasSent("consent_request") {
				t.Fatal("no consent prompt for a missing/unknown mode")
			}
		})
	}
}

func TestNoPromptSkipsConsentButNotIndicator(t *testing.T) {
	m, up, l := newTest(t, script{indicator: "yes"})
	m.OnMessage(startMsg(t, "r1", "s_1", "no_prompt"))
	res := up.waitRes(t, "r1")
	if res["ok"] != true || res["consent"] != "not_required" {
		t.Fatalf("res = %v", res)
	}
	h := l.helper(0)
	if h.hasSent("consent_request") {
		t.Fatal("no_prompt asked for consent")
	}
	if !h.hasSent("indicator_show") {
		t.Fatal("no_prompt skipped the indicator")
	}
}

func TestIndicatorGate(t *testing.T) {
	for _, ind := range []string{"", "no", "abort"} {
		t.Run("indicator="+ind, func(t *testing.T) {
			for _, mode := range []string{"ask", "no_prompt"} {
				m, up, l := newTest(t, script{consent: "granted", indicator: ind})
				m.OnMessage(startMsg(t, "r1", "s_1", mode))
				// tiles and cursor sent by the helper before the indicator is confirmed
				waitFor(t, 2*time.Second, "indicator_show", func() bool { return l.helper(0) != nil && l.helper(0).hasSent("indicator_show") })
				h := l.helper(0)
				h.pushBin(tile(1, link.TileFlagEndOfFrame))
				h.push(map[string]any{"t": "cursor", "x": 5, "y": 5})
				res := up.waitRes(t, "r1")
				if res["ok"] != false || res["error"] != "helper_failed" {
					t.Fatalf("%s: res = %v", mode, res)
				}
				time.Sleep(60 * time.Millisecond)
				if up.binCount() != 0 || up.count("cursor") != 0 {
					t.Fatalf("%s: tile/cursor leaked before the indicator was confirmed", mode)
				}
				m.teardown.Wait()
				if !h.isClosed() || m.Active() {
					t.Fatalf("%s: session not torn down", mode)
				}
				// requests for the refused session are refused
				m.OnMessage(msg(t, map[string]any{"t": "exec", "id": "x1", "session_id": "s_1", "command": "echo hi"}))
				if r := up.waitRes(t, "x1"); r["ok"] != false || !strings.HasPrefix(r["error"].(string), "no_session") {
					t.Fatalf("%s: exec res = %v", mode, r)
				}
			}
		})
	}
}

func TestNothingServedWhileIndicatorPending(t *testing.T) {
	m, up, l := newTest(t, script{consent: "granted"}) // indicator: silence
	m.OnMessage(startMsg(t, "r1", "s_1", "ask"))
	waitFor(t, 2*time.Second, "indicator_show", func() bool { return l.helper(0) != nil && l.helper(0).hasSent("indicator_show") })
	m.OnMessage(msg(t, map[string]any{"t": "screen_config", "session_id": "s_1", "monitor": 0, "fps_max": 15, "quality": 60, "keyframe": true}))
	m.OnMessage(msg(t, map[string]any{"t": "input", "session_id": "s_1", "ev": []map[string]any{{"k": "move", "x": 1, "y": 1}}}))
	m.OnMessage(msg(t, map[string]any{"t": "clip_get", "id": "c1", "session_id": "s_1"}))
	if r := up.waitRes(t, "c1"); r["ok"] != false || !strings.HasPrefix(r["error"].(string), "not_active") {
		t.Fatalf("clip_get res = %v", r)
	}
	h := l.helper(0)
	if h.hasSent("stream_start") || h.hasSent("input") || h.hasSent("clip_get") {
		t.Fatalf("helper got %v before the indicator was confirmed", h.sentTypes())
	}
	up.waitRes(t, "r1")
}

func TestStreamAndCursorAfterActivation(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activate(t, m, up, l, "s_1")
	m.OnMessage(msg(t, map[string]any{"t": "screen_config", "session_id": "s_1", "monitor": 0, "fps_max": 15, "quality": 60, "keyframe": true}))
	waitFor(t, time.Second, "stream_start", func() bool { return h.hasSent("stream_start") })
	h.pushBin(tile(7, link.TileFlagKeyframe))                         // not end-of-frame
	h.pushBin(tile(8, link.TileFlagKeyframe|link.TileFlagEndOfFrame)) // end
	h.pushBin(tile(9, 0))                                             // a run that stops without EOF
	waitFor(t, time.Second, "3 tiles", func() bool { return up.binCount() == 3 })
	if f := up.lastBin(); f[1]&link.TileFlagEndOfFrame == 0 {
		t.Fatal("a tile run without end-of-frame was not closed with the flag")
	}
	h.push(map[string]any{"t": "cursor", "x": 10, "y": 20})
	waitFor(t, time.Second, "cursor", func() bool { return up.count("cursor") == 1 })
	c := up.find(func(m map[string]any) bool { return m["t"] == "cursor" })
	if c["session_id"] != "s_1" || c["x"] != float64(10) || c["y"] != float64(20) {
		t.Fatalf("cursor = %v", c)
	}
	m.OnMessage(msg(t, map[string]any{"t": "input", "session_id": "s_1", "ev": []map[string]any{{"k": "move", "x": 1, "y": 1}}}))
	waitFor(t, time.Second, "input", func() bool { return h.hasSent("input") })
}

func TestAbortEndsSessionAndHidesIndicatorLast(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activate(t, m, up, l, "s_1")
	h.push(map[string]any{"t": "abort"})
	waitFor(t, time.Second, "session_ended", func() bool { return up.count("session_ended") == 1 })
	e := up.find(func(m map[string]any) bool { return m["t"] == "session_ended" })
	if e["by"] != "client_abort" || e["session_id"] != "s_1" {
		t.Fatalf("session_ended = %v", e)
	}
	m.teardown.Wait() // stream_stop, indicator_hide and the close run on the teardown goroutine
	types := h.sentTypes()
	si, hi := -1, -1
	for i, x := range types {
		if x == "stream_stop" {
			si = i
		}
		if x == "indicator_hide" {
			hi = i
		}
	}
	if si < 0 || hi < 0 || si > hi {
		t.Fatalf("want stream_stop before indicator_hide, got %v", types)
	}
	if !h.isClosed() || m.Active() {
		t.Fatal("not torn down")
	}
	// after Abort nothing more leaves the PC
	n := up.binCount()
	m.OnMessage(msg(t, map[string]any{"t": "exec", "id": "x", "session_id": "s_1", "command": "echo"}))
	if r := up.waitRes(t, "x"); r["ok"] != false {
		t.Fatalf("exec after abort: %v", r)
	}
	if up.binCount() != n {
		t.Fatal("frames after abort")
	}
}

func TestRespawnNeedsIndicatorAgain(t *testing.T) {
	m, up, l := newTest(t, granted, script{indicator: ""}) // 2nd helper never confirms
	h := activate(t, m, up, l, "s_1")
	_ = h.Close() // helper crash
	waitFor(t, 2*time.Second, "session_ended", func() bool { return up.count("session_ended") == 1 })
	e := up.find(func(m map[string]any) bool { return m["t"] == "session_ended" })
	if e["by"] != "helper_lost" {
		t.Fatalf("session_ended = %v", e)
	}
	if l.launches() != 2 {
		t.Fatalf("launches = %d, want a respawn", l.launches())
	}
}

func TestRespawnRestoresStream(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activate(t, m, up, l, "s_1")
	m.OnMessage(msg(t, map[string]any{"t": "screen_config", "session_id": "s_1", "monitor": 0, "fps_max": 5, "quality": 60}))
	waitFor(t, time.Second, "stream_start", func() bool { return h.hasSent("stream_start") })
	_ = h.Close()
	waitFor(t, 2*time.Second, "respawn", func() bool { return l.helper(1) != nil && l.helper(1).hasSent("stream_start") })
	h2 := l.helper(1)
	types := h2.sentTypes()
	if types[0] != "indicator_show" {
		t.Fatalf("respawned helper got %v first, want indicator_show", types)
	}
	if !m.Active() || up.count("session_ended") != 0 {
		t.Fatal("session should survive a confirmed respawn")
	}
}

func TestBusyAndHold(t *testing.T) {
	m, up, l := newTest(t, granted)
	activate(t, m, up, l, "s_1")
	m.OnMessage(startMsg(t, "r2", "s_2", "ask"))
	if r := up.waitRes(t, "r2"); r["error"] != "busy" {
		t.Fatalf("second start = %v", r)
	}
	if _, ok := m.HoldIdle(); ok {
		t.Fatal("HoldIdle ok during a session")
	}
	m.OnMessage(msg(t, map[string]any{"t": "session_stop", "session_id": "s_1", "reason": "operator_close"}))
	waitFor(t, time.Second, "stop", func() bool { return !m.Active() })
	if up.count("session_ended") != 0 {
		t.Fatal("session_stop must not echo session_ended")
	}
	release, ok := m.HoldIdle()
	if !ok {
		t.Fatal("HoldIdle refused while idle")
	}
	m.OnMessage(startMsg(t, "r3", "s_3", "ask"))
	if r := up.waitRes(t, "r3"); r["error"] != "busy" {
		t.Fatalf("start during update hold = %v", r)
	}
	release()
	m.OnMessage(startMsg(t, "r4", "s_4", "ask"))
	if r := up.waitRes(t, "r4"); r["ok"] != true {
		t.Fatalf("start after release = %v", r)
	}
}

func TestStartValidation(t *testing.T) {
	m, up, l := newTest(t, granted)
	m.OnMessage(msg(t, map[string]any{"t": "session_start", "id": "a", "session_id": "s_1", "mode": "ask", "operator": map[string]any{"name": "  "}}))
	if r := up.waitRes(t, "a"); r["ok"] != false || !strings.HasPrefix(r["error"].(string), "bad_request") {
		t.Fatalf("no operator name: %v", r)
	}
	m.OnMessage(msg(t, map[string]any{"t": "session_start", "id": "b", "session_id": `..\evil`, "operator": map[string]any{"name": "x"}}))
	if r := up.waitRes(t, "b"); r["ok"] != false {
		t.Fatalf("bad session id: %v", r)
	}
	if l.launches() != 0 {
		t.Fatal("helper launched for an invalid request")
	}
	l.noUser = true
	m.OnMessage(startMsg(t, "c", "s_1", "ask"))
	if r := up.waitRes(t, "c"); r["error"] != "no_user" {
		t.Fatalf("ask with nobody logged on: %v", r)
	}
	m.OnMessage(startMsg(t, "d", "s_2", "no_prompt"))
	if r := up.waitRes(t, "d"); r["ok"] != true {
		t.Fatalf("no_prompt with nobody logged on should run (indicator still shown): %v", r)
	}
}

func TestHelloForOtherSessionRefused(t *testing.T) {
	m, up, _ := newTest(t, script{consent: "granted", indicator: "yes", wrongSessionID: true})
	m.OnMessage(startMsg(t, "r1", "s_1", "ask"))
	if r := up.waitRes(t, "r1"); r["error"] != "helper_failed" {
		t.Fatalf("res = %v", r)
	}
}

func TestLogoffEndsSession(t *testing.T) {
	m, up, l := newTest(t, granted)
	activate(t, m, up, l, "s_1")
	m.SessionEvent(EvLogoff, 1)
	waitFor(t, time.Second, "session_ended", func() bool { return up.count("session_ended") == 1 })
	if e := up.find(func(m map[string]any) bool { return m["t"] == "session_ended" }); e["by"] != "user_logoff" {
		t.Fatalf("%v", e)
	}
}

func TestTunnelLossEndsSession(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activate(t, m, up, l, "s_1")
	m.OnDisconnected(nil)
	m.teardown.Wait() // the helper teardown runs on its own goroutine
	if m.Active() || !h.isClosed() {
		t.Fatal("session survived the tunnel")
	}
}

func TestOpsThroughGate(t *testing.T) {
	m, up, l := newTest(t, granted)
	activate(t, m, up, l, "s_1")

	m.OnMessage(msg(t, map[string]any{"t": "exec", "id": "e1", "session_id": "s_1", "shell": "powershell", "command": "echo hello", "run_as": "system", "timeout_s": 10, "max_output": 1048576}))
	r := up.waitRes(t, "e1")
	if r["ok"] != true || strings.TrimSpace(r["stdout"].(string)) != "hello" || r["exit_code"] != float64(0) {
		t.Fatalf("exec = %v", r)
	}

	m.OnMessage(msg(t, map[string]any{"t": "clip_set", "id": "c1", "session_id": "s_1", "text": "abc"}))
	if r := up.waitRes(t, "c1"); r["ok"] != true {
		t.Fatalf("clip_set = %v", r)
	}
	m.OnMessage(msg(t, map[string]any{"t": "clip_get", "id": "c2", "session_id": "s_1"}))
	if r := up.waitRes(t, "c2"); r["text"] != "from-pc" {
		t.Fatalf("clip_get = %v", r)
	}

	dir := t.TempDir()
	data := []byte(strings.Repeat("x", 300000))
	sum := sha256Hex(data)
	tid := uuid.New()
	dest := filepath.Join(dir, "in.bin")
	m.OnMessage(msg(t, map[string]any{"t": "file_put", "id": "p1", "session_id": "s_1", "transfer_id": tid.String(), "path": dest, "size": len(data), "sha256": sum, "overwrite": false}))
	c1, _ := link.EncodeChunk([16]byte(tid), 0, data[:262144], false)
	c2, _ := link.EncodeChunk([16]byte(tid), 262144, data[262144:], true)
	m.OnBinary(c1)
	m.OnBinary(c2)
	if r := up.waitRes(t, "p1"); r["ok"] != true || r["path"] != dest {
		t.Fatalf("file_put = %v", r)
	}
	if got, _ := os.ReadFile(dest); string(got) != string(data) {
		t.Fatal("file_put content")
	}

	gid := uuid.New()
	m.OnMessage(msg(t, map[string]any{"t": "file_get", "id": "g1", "session_id": "s_1", "transfer_id": gid.String(), "path": dest, "max_bytes": 104857600}))
	if r := up.waitRes(t, "g1"); r["size"] != float64(len(data)) || r["sha256"] != sum {
		t.Fatalf("file_get = %v", r)
	}
	waitFor(t, time.Second, "chunks", func() bool { return up.binCount() >= 2 })
	last, err := link.DecodeChunk(up.lastBin())
	if err != nil || !last.Last() || last.TransferID != [16]byte(gid) {
		t.Fatalf("last chunk %v %v", last, err)
	}

	m.OnMessage(msg(t, map[string]any{"t": "file_list", "id": "l1", "session_id": "s_1", "path": dir}))
	if r := up.waitRes(t, "l1"); len(r["entries"].([]any)) != 1 {
		t.Fatalf("file_list = %v", r)
	}
}

func TestScreenshotForwardsChunks(t *testing.T) {
	m, up, l := newTest(t, granted)
	h := activate(t, m, up, l, "s_1")
	tid := uuid.New()
	m.OnMessage(msg(t, map[string]any{"t": "screenshot", "id": "x", "session_id": "s_1", "monitor": 0, "transfer_id": tid.String()}))
	waitFor(t, time.Second, "screenshot", func() bool { return h.hasSent("screenshot") })
	png, _ := base64.StdEncoding.DecodeString("iVBORw0KGgoAAAANSUhEUgAAAAIAAAADCAYAAAC56t6BAAAAEUlEQVR4nGNgYGD4z4AEMAEAEPQBALl0JwkAAAAASUVORK5CYII=")
	c, _ := link.EncodeChunk([16]byte(tid), 0, png, true)
	h.pushBin(c)
	r := up.waitRes(t, "x")
	if r["ok"] != true || r["w"] != float64(2) || r["h"] != float64(3) || r["size"] != float64(len(png)) || r["sha256"] != sha256Hex(png) {
		t.Fatalf("screenshot res = %v", r)
	}
	if up.binCount() != 1 {
		t.Fatal("chunk not forwarded")
	}
}

// clip_get caps the PC's clipboard at 1 MiB (the clip_set limit): a bigger text is answered too_large and
// never reaches the relay.
func TestClipGetTooLarge(t *testing.T) {
	big := strings.Repeat("x", MaxClipBytes+1)
	m, up, l := newTest(t, script{consent: "granted", indicator: "yes", clipText: big})
	activate(t, m, up, l, "s_1")
	m.OnMessage(msg(t, map[string]any{"t": "clip_get", "id": "c1", "session_id": "s_1"}))
	r := up.waitRes(t, "c1")
	if r["ok"] != false || !strings.HasPrefix(fmt.Sprint(r["error"]), "too_large") || r["text"] != nil {
		t.Fatalf("clip_get of %d bytes = ok:%v error:%v", len(big), r["ok"], r["error"])
	}
}

// A helper-side too_large clip error maps to too_large, not to an empty text.
func TestClipGetHelperError(t *testing.T) {
	m, up, l := newTest(t, script{consent: "granted", indicator: "yes", clipErr: "too_large"})
	activate(t, m, up, l, "s_1")
	m.OnMessage(msg(t, map[string]any{"t": "clip_get", "id": "c1", "session_id": "s_1"}))
	r := up.waitRes(t, "c1")
	if r["ok"] != false || !strings.HasPrefix(fmt.Sprint(r["error"]), "too_large") || r["text"] != nil {
		t.Fatalf("helper clip error = ok:%v error:%v", r["ok"], r["error"])
	}
}
