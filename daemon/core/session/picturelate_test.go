// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"context"
	"encoding/binary"
	"encoding/json"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// The `picture_late` report (PROTOCOL.md §A). The clock is that of the bubble. Nothing here sleeps or blocks while it
// holds a mutex: a bubble cannot wait on one.

// lates are the picture_late messages on the uplink.
func lates(u *fakeUp) []map[string]any {
	u.mu.Lock()
	defer u.mu.Unlock()
	var out []map[string]any
	for _, m := range u.msgs {
		if m["t"] == "picture_late" {
			out = append(out, m)
		}
	}
	return out
}

func lateAge(m map[string]any) int64 {
	v, _ := m["age_ms"].(float64)
	return int64(v)
}

// overs counts the reports that say the picture is not late any more.
func overs(all []map[string]any) int {
	n := 0
	for _, m := range all {
		if lateAge(m) == 0 {
			n++
		}
	}
	return n
}

func TestLateStateStep(t *testing.T) {
	const ms = time.Millisecond
	var l lateState
	start := time.Unix(1000, 0)
	step := func(at, age time.Duration, wantSend bool, wantMS int64) {
		t.Helper()
		got, send := l.step(start.Add(at), age)
		if send != wantSend || (send && got != wantMS) {
			t.Fatalf("at %v with an age of %v: (%d, %v), want (%d, %v)", at, age, got, send, wantMS, wantSend)
		}
	}
	step(0, 0, false, 0)
	step(500*ms, 5000*ms, false, 0) // 5 s is not late
	step(1000*ms, 5001*ms, true, 5001)
	step(2000*ms, 6000*ms, false, 0) // repeats every 2 s
	step(2499*ms, 7000*ms, false, 0) // half a look before the 2 s is the limit
	step(3000*ms, 7000*ms, true, 7000)
	step(4000*ms, 0, false, 0)
	step(8499*ms, 5000*ms, false, 0) // 5.499 s without a late second: not over
	step(8499*ms+500*time.Microsecond, 5500*ms, true, 5500)
	last := 8499*ms + 500*time.Microsecond
	step(last+time.Second, 0, false, 0)
	step(last+5500*ms-ms, 0, false, 0)
	step(last+5500*ms, 0, true, 0)
	step(last+7*time.Second, 0, false, 0) // exactly one 0
	step(last+60*time.Second, 0, false, 0)
	step(last+61*time.Second, 8*time.Second, true, 8000) // late again

	// looks that come a little early: the report still every second one, and the 0 at the sixth without a late one
	const early = time.Second - 100*time.Microsecond
	base := last + 61*time.Second
	step(base+early, 8*time.Second, false, 0)
	step(base+2*early, 8*time.Second, true, 8000)
	for i := time.Duration(3); i < 8; i++ {
		step(base+i*early, 0, false, 0)
	}
	step(base+8*early, 0, true, 0)
}

// lateRig is an active session s_1 with a running stream over the given uplink. Inside a bubble.
func lateRig(t *testing.T, up Uplink, fu *fakeUp, release func()) (*Manager, *fakeHelper, *logLines) {
	t.Helper()
	logs := newLogLines(t)
	l := &fakeLauncher{scripts: []script{granted}}
	m := New(up, l, testTimeouts, logs.logf)
	endBubble(t, m, release)
	h := activate(t, m, fu, l, "s_1")
	m.OnMessage(streamMsg(t, "s_1", 0))
	waitFor(t, time.Second, "stream_start", func() bool { return h.hasSent("stream_start") })
	synctest.Wait()
	return m, h, logs
}

// vectorKeys are the keys of the accepted report of that name in the vectors the relay is tested with.
func vectorKeys(t *testing.T, name string) (keys []string, ageMax int64) {
	t.Helper()
	b, err := os.ReadFile(filepath.Join("..", "..", "..", "server", "tests", "vectors", "picture_late_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var v struct {
		AgeMax   int64 `json:"age_max_ms"`
		Accepted []struct {
			Name    string         `json:"name"`
			Message map[string]any `json:"message"`
		} `json:"accepted"`
	}
	if err := json.Unmarshal(b, &v); err != nil {
		t.Fatal(err)
	}
	for _, c := range v.Accepted {
		if c.Name == name {
			return slices.Sorted(maps.Keys(c.Message)), v.AgeMax
		}
	}
	t.Fatalf("no accepted vector %q", name)
	return nil, 0
}

// The age is looked at by a timer: the report comes and goes while nothing is sent and nothing new is captured.
func TestLateReportAppearsAndClearsWhileNothingIsSent(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		keys, ageMax := vectorKeys(t, "late") // read before the clock matters
		up := newHeldUp()
		_, h, _ := lateRig(t, up, up.fakeUp, up.release)
		up.hold()
		start := time.Now()
		h.pushBin(picTile(1000, fullTile))
		synctest.Wait()
		sleepUntil(start.Add(5 * time.Second))
		if got := lates(up.fakeUp); len(got) != 0 {
			t.Fatalf("5 s old: %v", got)
		}
		sleepUntil(start.Add(7 * time.Second))
		got := lates(up.fakeUp)
		if len(got) == 0 {
			t.Fatal("no report 7 s into a send that does not return")
		}
		first := got[0]
		if first["session_id"] != "s_1" || lateAge(first) <= 5000 || lateAge(first) > ageMax || first["dropped"] != float64(0) {
			t.Errorf("first report %v", first)
		}
		if have := slices.Sorted(maps.Keys(first)); !slices.Equal(have, keys) {
			t.Errorf("keys %q, the relay's vectors have %q", have, keys)
		}
		sleepUntil(start.Add(20500 * time.Millisecond))
		got = lates(up.fakeUp)
		if len(got) < 7 || len(got) > 8 {
			t.Fatalf("%d reports after 20 s, want one every 2 s from 5 s on: %v", len(got), got)
		}
		for i := 1; i < len(got); i++ {
			if d := lateAge(got[i]) - lateAge(got[i-1]); d != 2000 {
				t.Fatalf("ages of report %d and the one before differ by %d ms", i, d)
			}
		}

		released := time.Now()
		up.release()
		synctest.Wait()
		sleepUntil(released.Add(4500 * time.Millisecond))
		if n := overs(lates(up.fakeUp)); n != 0 {
			t.Fatalf("over after less than 6 s without a late second: %v", lates(up.fakeUp))
		}
		sleepUntil(released.Add(7500 * time.Millisecond))
		got = lates(up.fakeUp)
		if overs(got) != 1 || lateAge(got[len(got)-1]) != 0 {
			t.Fatalf("want one report with age_ms 0 at the end: %v", got)
		}
		sleepUntil(released.Add(time.Minute))
		if more := lates(up.fakeUp); len(more) != len(got) {
			t.Errorf("reports after it was over: %v", more[len(got):])
		}
	})
}

// windowUp has the real flow-control window and tells its statistics; the test acks by hand.
type windowUp struct {
	*fakeUp
	win  *link.ScreenWindow
	amu  sync.Mutex
	last uint32
}

func (u *windowUp) SendBinary(f []byte) error {
	stream := f[3]
	seq := u.win.Assign(stream)
	binary.BigEndian.PutUint32(f[4:8], seq)
	u.win.Sent(stream, seq, len(f), f[1]&link.TileFlagEndOfFrame != 0)
	u.amu.Lock()
	u.last = seq
	u.amu.Unlock()
	return u.fakeUp.SendBinary(f)
}

func (u *windowUp) WaitScreen(ctx context.Context, stream byte) error {
	return u.win.WaitFrame(ctx, stream)
}
func (u *windowUp) ResetScreen(stream byte)                  { u.win.Reset(stream) }
func (u *windowUp) ResetScreenWindow()                       { u.win.ResetAll() }
func (u *windowUp) ScreenStats(stream byte) link.ScreenStats { return u.win.Stats(stream) }
func (u *windowUp) AckPeak(stream byte) time.Duration        { return u.win.AckPeak(stream) }
func (u *windowUp) ack() {
	u.amu.Lock()
	seq := u.last
	u.amu.Unlock()
	u.win.Ack(seq)
}

// A small frame has left and nothing waits, but its ack does not come: the picture is late all the same.
func TestLateReportOfAFrameThatIsNotAcked(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		up := &windowUp{fakeUp: newFakeUp(), win: link.NewScreenWindow()}
		_, h, _ := lateRig(t, up, up.fakeUp, up.win.Close)
		start := time.Now()
		h.pushBin(picTile(1000, fullTile))
		synctest.Wait()
		sleepUntil(start.Add(4500 * time.Millisecond))
		if got := lates(up.fakeUp); len(got) != 0 {
			t.Fatalf("4.5 s without an ack: %v", got)
		}
		sleepUntil(start.Add(7 * time.Second))
		got := lates(up.fakeUp)
		if len(got) == 0 || lateAge(got[0]) <= 5000 {
			t.Fatalf("7 s without an ack: %v", got)
		}
		sleepUntil(start.Add(8 * time.Second))
		up.ack()
		synctest.Wait()
		sleepUntil(start.Add(16 * time.Second))
		if got = lates(up.fakeUp); overs(got) != 1 || lateAge(got[len(got)-1]) != 0 {
			t.Errorf("after the ack: %v", got)
		}
	})
}

// The window of a connection outlives a session: a late ack of the one that had the stream before is not reported.
func TestLateAckOfTheSessionBeforeIsNotReported(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		up := &windowUp{fakeUp: newFakeUp(), win: link.NewScreenWindow()}
		seq := up.win.Assign(0)
		up.win.Sent(0, seq, 1000, true)
		time.Sleep(8 * time.Second)
		up.win.Ack(seq)
		lateRig(t, up, up.fakeUp, up.win.Close)
		freshSleep(3 * time.Second)
		if got := lates(up.fakeUp); len(got) != 0 {
			t.Errorf("reported late: %v", got)
		}
	})
}

// lateStuckUp holds every picture_late in Send.
type lateStuckUp struct {
	*heldUp
	lmu     sync.Mutex
	stuck   chan struct{}
	entered int
}

func (u *lateStuckUp) Send(v any) error {
	if b, err := json.Marshal(v); err == nil {
		var m struct{ T string }
		if json.Unmarshal(b, &m) == nil && m.T == "picture_late" {
			u.lmu.Lock()
			u.entered++
			stuck := u.stuck
			u.lmu.Unlock()
			if stuck != nil {
				<-stuck
			}
		}
	}
	return u.heldUp.Send(v)
}

func (u *lateStuckUp) count() int {
	u.lmu.Lock()
	defer u.lmu.Unlock()
	return u.entered
}

func (u *lateStuckUp) unstick() {
	u.lmu.Lock()
	defer u.lmu.Unlock()
	if u.stuck != nil {
		close(u.stuck)
		u.stuck = nil
	}
}

func TestLateReportStuckInSendDoesNotStopTheTick(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		up := &lateStuckUp{heldUp: newHeldUp(), stuck: make(chan struct{})}
		_, h, logs := lateRig(t, up, up.fakeUp, func() { up.unstick(); up.release() })
		up.hold()
		start := time.Now()
		h.pushBin(picTile(1000, fullTile))
		synctest.Wait()
		sleepUntil(start.Add(20500 * time.Millisecond))
		if n := up.count(); n != 1 {
			t.Fatalf("%d sends of picture_late while the first is stuck, want 1", n)
		}
		if late := logs.with("session s_1: picture late: "); len(late) < 3 {
			t.Fatalf("the tick stopped: %q", late)
		}
		up.unstick()
		synctest.Wait()
		if got := lates(up.fakeUp); len(got) != 1 {
			t.Fatalf("reports were queued up: %v", got)
		}
		freshSleep(time.Second)
		got := lates(up.fakeUp)
		if len(got) != 2 || lateAge(got[1]) < 19000 {
			t.Fatalf("after the next tick: %v, want one more with the age of now", got)
		}
	})
}

func TestLateReportOnlyOfTheStalledSession(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		logs := newLogLines(t)
		up := newFreshUp()
		l := newParTL(2)
		m := New(up, l, testTimeouts, logs.logf)
		endBubble(t, m, up.open)
		parStartOK(t, m, up.fakeUp, "s_1", 2, 1)
		parStartOK(t, m, up.fakeUp, "s_2", 3, 2)
		h1, h2 := l.h("s_1"), l.h("s_2")
		m.OnMessage(streamMsg(t, "s_1", 0))
		m.OnMessage(streamMsg(t, "s_2", 0))
		waitFor(t, time.Second, "both streams", func() bool { return h1.count("stream_start") > 0 && h2.count("stream_start") > 0 })
		push := func(h *parHelper, tag uint32, flags byte) {
			h.pushTile(freshTile(tag, flags, 0))
			synctest.Wait()
		}
		push(h1, 1, fullTile)
		push(h2, 1, fullTile)

		up.take(1)
		push(h1, 2, eofTile)
		push(h1, 3, 0) // one frame of three tiles that will wait too long
		push(h1, 4, 0)
		push(h1, 5, eofTile)
		for i := range 12 {
			freshSleep(time.Second)
			push(h2, uint32(100+i), eofTile)
		}
		got := lates(up.fakeUp)
		if len(got) == 0 {
			t.Fatal("no report of the stalled session")
		}
		for _, r := range got {
			if r["session_id"] != "s_1" || lateAge(r) <= 5000 {
				t.Errorf("report %v", r)
			}
		}
		if d := got[len(got)-1]["dropped"]; d != float64(1) {
			t.Errorf("dropped = %v, want 1: frames, not tiles", d)
		}
		other := 0
		for _, s := range up.sent() {
			if s.stream == 2 {
				other++
			}
		}
		if other != 13 {
			t.Errorf("the other session sent %d tiles, want all 13", other)
		}
	})
}

// A dropped frame counts in the age until the full picture that replaces it has left, not only until it is written.
func TestLateDroppedFrameCountsUntilItsReplacementHasLeft(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newFreshRig(t, granted)
		r.up.take(0)
		r.diff(2)
		start := time.Now()
		r.diff(3)
		sleepUntil(start.Add(4 * time.Second))
		r.up.free(0) // tile 2 has left; 3 is too old and a full picture is asked for
		synctest.Wait()
		sleepUntil(start.Add(4500 * time.Millisecond))
		if got := lates(r.up.fakeUp); len(got) != 0 {
			t.Fatalf("4.5 s: %v", got)
		}
		sleepUntil(start.Add(7500 * time.Millisecond))
		got := lates(r.up.fakeUp)
		if len(got) == 0 || lateAge(got[len(got)-1]) <= 5000 || got[len(got)-1]["dropped"] != float64(1) {
			t.Fatalf("nothing waits and the picture still misses a frame: %v", got)
		}

		sleepUntil(start.Add(8 * time.Second))
		r.up.take(0)
		r.full(10) // written, not left
		sleepUntil(start.Add(12500 * time.Millisecond))
		got = lates(r.up.fakeUp)
		if a := lateAge(got[len(got)-1]); a < 10000 || overs(got) != 0 {
			t.Fatalf("the replacement is not acked yet: %v", got)
		}
		r.up.free(0)
		synctest.Wait()
		sleepUntil(start.Add(21 * time.Second))
		got = lates(r.up.fakeUp)
		if overs(got) != 1 || lateAge(got[len(got)-1]) != 0 {
			t.Fatalf("after the replacement left: %v", got)
		}
		sleepUntil(start.Add(40 * time.Second))
		if more := lates(r.up.fakeUp); len(more) != len(got) {
			t.Errorf("reports after it was over: %v", more[len(got):])
		}
	})
}
