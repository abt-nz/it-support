// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package contracttest

import (
	"reflect"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/ipc"
	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/session"
)

// "Parallel sessions (feature multi_session)" (PROTOCOL.md), black box over the exported API: the real manager
// runs one support session per Windows user at once. session_start carries a stream number (1..255); every
// SCREEN_TILE leaving the PC carries it in header byte 3; session_stop / logoff of one leaves the other active.

func streamStart(r *rig, id, sid string, win int, tail string, stream any) jm {
	r.start(id, sid, jm{"target": target(tail, win), "stream": stream})
	return r.waitRes(id)
}

func tileWithSeq(seq uint32) ipc.Frame {
	return ipc.Frame{Kind: ipc.KindTile, Payload: link.EncodeTile(link.Tile{Flags: link.TileFlagKeyframe | link.TileFlagEndOfFrame, Seq: seq,
		W: 64, H: 64, ScreenW: 1920, ScreenH: 1080, JPEG: []byte{0xff, 0xd8, 0xff, 0xd9}})}
}

// streamsBySeq maps the seq each helper wrote to the stream byte the PC sent (the fake uplink does not renumber).
func streamsBySeq(t *testing.T, r *rig) map[uint32]byte {
	t.Helper()
	out := map[uint32]byte{}
	for _, b := range r.up.binaries() {
		tl, err := link.DecodeTile(b)
		if err != nil {
			t.Fatalf("relay frame is not a §B tile: %v", err)
		}
		out[tl.Seq] = tl.Stream
	}
	return out
}

func twoRunning(t *testing.T) (*rig, *targetLauncher, *fakeHelper, *fakeHelper) {
	t.Helper()
	r, tl := newTargetRig(t)
	if res := streamStart(r, "r1", "s1", 9, "1001", 1); !isOK(res) {
		t.Fatalf("s1: %v", res)
	}
	if res := streamStart(r, "r2", "s2", 18, "1002", 2); !isOK(res) {
		t.Fatalf("s2: %v", res)
	}
	return r, tl, r.l.helper(0), r.l.helper(1)
}

func TestTwoUsersRunTwoSessionsAtOnce(t *testing.T) {
	r, tl, h1, h2 := twoRunning(t)
	if got := tl.wins(); !reflect.DeepEqual(got, []uint32{9, 18}) || tl.plain != 0 {
		t.Fatalf("helpers started in %v (plain %d), want Windows sessions 9 and 18", got, tl.plain)
	}
	if tg, _ := r.up.find("res", "r1")["target"].(jm); tg["win_session"] != float64(9) || tg["sid"] != csid+"1001" {
		t.Fatalf("s1 target = %v", tg)
	}
	if tg, _ := r.up.find("res", "r2")["target"].(jm); tg["win_session"] != float64(18) || tg["sid"] != csid+"1002" {
		t.Fatalf("s2 target = %v", tg)
	}
	for _, h := range []*fakeHelper{h1, h2} {
		if len(h.got("consent_request")) != 1 || len(h.got("indicator_show")) != 1 {
			t.Fatalf("helper got %v", h.received())
		}
	}
	// each session streams with its own number, input and cursor stay with their own helper / session id
	h1.pushFrame(tileWithSeq(11))
	h2.pushFrame(tileWithSeq(22))
	waitFor(t, 3*time.Second, "two tiles", func() bool { return len(r.up.binaries()) >= 2 })
	if got := streamsBySeq(t, r); !reflect.DeepEqual(got, map[uint32]byte{11: 1, 22: 2}) {
		t.Fatalf("stream byte per session = %v, want s1 -> 1, s2 -> 2", got)
	}
	r.deliver(jm{"t": "input", "session_id": "s2", "ev": []jm{{"k": "move", "x": 5, "y": 6}}})
	waitFor(t, 2*time.Second, "input at s2's helper", func() bool { return len(h2.got("input")) == 1 })
	time.Sleep(50 * time.Millisecond)
	if len(h1.got("input")) != 0 {
		t.Fatal("input of s2 reached s1's helper")
	}
	h1.push(jm{"t": "cursor", "x": 1, "y": 2})
	h2.push(jm{"t": "cursor", "x": 3, "y": 4})
	waitFor(t, 2*time.Second, "two cursors", func() bool { return r.up.count("cursor") == 2 })
	got := map[any]float64{}
	for _, m := range r.up.snapshot() {
		if m["t"] == "cursor" {
			got[m["session_id"]] = m["x"].(float64)
		}
	}
	if !reflect.DeepEqual(got, map[any]float64{"s1": 1, "s2": 3}) {
		t.Fatalf("cursors by session = %v", got)
	}
}

func TestSecondStartForARunningUsersWindowsSessionIsBusy(t *testing.T) {
	r, tl, h1, _ := twoRunning(t)
	r.start("r3", "s3", jm{"target": target("1001", 9), "stream": 3})
	res := r.waitRes("r3")
	if isOK(res) || res["error"] != "busy" {
		t.Fatalf("res = %v, want busy", res)
	}
	if got := tl.wins(); !reflect.DeepEqual(got, []uint32{9, 18}) {
		t.Fatalf("a helper was launched for the refused start: %v", got)
	}
	if h1.closed() || r.up.count("session_ended") != 0 {
		t.Fatal("the refused start disturbed a running session")
	}
}

func TestStopOfOneSessionLeavesTheOtherActive(t *testing.T) {
	r, tl, h1, h2 := twoRunning(t)
	r.deliver(jm{"t": "session_stop", "session_id": "s1", "reason": "operator"})
	waitFor(t, 3*time.Second, "s1 helper closed", func() bool { return h1.closed() })
	si, hi := h1.index("stream_stop"), h1.index("indicator_hide")
	if si < 0 || hi < 0 || si > hi {
		t.Fatalf("s1 helper got %v: want stream_stop before indicator_hide", h1.received())
	}
	if h2.closed() || len(h2.got("stream_stop")) != 0 || len(h2.got("indicator_hide")) != 0 {
		t.Fatalf("s2's helper was touched: %v", h2.received())
	}
	// s2 still streams and takes input; s1's late tile and input go nowhere
	h1.pushFrame(tileWithSeq(11))
	h2.pushFrame(tileWithSeq(22))
	waitFor(t, 3*time.Second, "s2 tile", func() bool { return len(r.up.binaries()) >= 1 })
	time.Sleep(100 * time.Millisecond)
	if got := streamsBySeq(t, r); !reflect.DeepEqual(got, map[uint32]byte{22: 2}) {
		t.Fatalf("tiles after the stop of s1 = %v, want only s2's", got)
	}
	r.deliver(jm{"t": "input", "session_id": "s2", "ev": []jm{{"k": "move", "x": 1, "y": 1}}})
	waitFor(t, 2*time.Second, "input at s2", func() bool { return len(h2.got("input")) == 1 })
	if r.up.count("session_ended") != 0 {
		t.Fatal("session_ended for a relay stop")
	}
	// the user of s1 can be served again beside s2 (its stream number is free again)
	if res := streamStart(r, "r3", "s3", 9, "1001", 1); !isOK(res) {
		t.Fatalf("restart for s1's user: %v", res)
	}
	if got := tl.wins(); !reflect.DeepEqual(got, []uint32{9, 18, 9}) {
		t.Fatalf("helpers started in %v", got)
	}
}

func TestLogoffOfOneUserEndsOnlyHisSession(t *testing.T) {
	r, _, h1, h2 := twoRunning(t)
	r.m.SessionEvent(session.EvLogoff, 9)
	waitFor(t, 3*time.Second, "session_ended", func() bool { return r.up.count("session_ended") == 1 })
	if e := r.up.find("session_ended", ""); e["session_id"] != "s1" || e["by"] != "user_logoff" {
		t.Fatalf("session_ended = %v", e)
	}
	waitFor(t, 3*time.Second, "s1 helper closed", func() bool { return h1.closed() })
	if h2.closed() {
		t.Fatal("s2's helper was closed by the other user's logoff")
	}
	r.m.SessionEvent(session.EvLogon, 40) // somebody else logs on: nobody's session ends
	time.Sleep(100 * time.Millisecond)
	if r.up.count("session_ended") != 1 || h2.closed() {
		t.Fatal("a foreign logon ended a session")
	}
}

func TestStreamNumberIsValidatedAtTheContractLevel(t *testing.T) {
	r, _ := newTargetRig(t)
	if res := streamStart(r, "r1", "s1", 9, "1001", 5); !isOK(res) {
		t.Fatalf("%v", res)
	}
	for i, c := range []struct {
		stream any
		err    string
	}{{256, "bad_request: invalid stream"}, {-1, "bad_request: invalid stream"}, {5, "bad_request: stream in use"}} {
		id := "rb" + string(rune('a'+i))
		res := streamStart(r, id, "sb"+string(rune('a'+i)), 18, "1002", c.stream)
		if isOK(res) || res["error"] != c.err {
			t.Fatalf("stream %v: %v, want %s", c.stream, res, c.err)
		}
	}
}
