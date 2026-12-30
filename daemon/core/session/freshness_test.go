// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"context"
	"encoding/binary"
	"slices"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// How fresh the picture that leaves the PC is: a frame that waited over FrameMaxWait is not sent, a full picture goes
// instead; a frame whose sending has begun is finished; the helper is told when a frame has left. The clock is that of
// the bubble. Nothing here sleeps or blocks while it holds a mutex: a bubble cannot wait on one.

// ---- an uplink whose window the test holds by hand ----

type sentTile struct {
	tag           uint32 // the helper's seq
	flags, stream byte
}

type freshUp struct {
	*fakeUp
	wmu     sync.Mutex
	taken   map[byte]bool // the path of the stream is taken: a new frame must wait
	changed chan struct{} // closed and replaced when a path is freed
	writes  chan struct{} // nil: a tile is written at once
	waiting int           // calls inside WaitScreen
	resets  map[byte]int
	tiles   []sentTile
	wire    uint32
}

var _ ScreenUplink = (*freshUp)(nil)

func newFreshUp() *freshUp {
	return &freshUp{fakeUp: newFakeUp(), taken: map[byte]bool{}, changed: make(chan struct{}), resets: map[byte]int{}}
}

func (u *freshUp) SendBinary(f []byte) error {
	if len(f) < link.TileHeaderLen || f[0] != link.FrameScreenTile {
		return u.fakeUp.SendBinary(f)
	}
	u.wmu.Lock()
	gate := u.writes
	u.wmu.Unlock()
	if gate != nil {
		<-gate
	}
	u.wmu.Lock()
	u.tiles = append(u.tiles, sentTile{binary.BigEndian.Uint32(f[4:8]), f[1], f[3]})
	u.wire++
	// the link writes its own seq over the helper's
	binary.BigEndian.PutUint32(f[4:8], u.wire)
	u.wmu.Unlock()
	return u.fakeUp.SendBinary(f)
}

func (u *freshUp) WaitScreen(ctx context.Context, stream byte) error {
	for {
		u.wmu.Lock()
		if !u.taken[stream] {
			u.wmu.Unlock()
			return ctx.Err()
		}
		changed := u.changed
		u.waiting++
		u.wmu.Unlock()
		select {
		case <-changed:
		case <-ctx.Done():
		}
		u.wmu.Lock()
		u.waiting--
		u.wmu.Unlock()
		if err := ctx.Err(); err != nil {
			return err
		}
	}
}

// ResetScreen forgets the unacked frames of the stream, so its path is free.
func (u *freshUp) ResetScreen(stream byte) {
	u.wmu.Lock()
	u.resets[stream]++
	u.wmu.Unlock()
	u.free(stream)
}

func (u *freshUp) take(stream byte) {
	u.wmu.Lock()
	defer u.wmu.Unlock()
	u.taken[stream] = true
}

func (u *freshUp) free(stream byte) {
	u.wmu.Lock()
	defer u.wmu.Unlock()
	delete(u.taken, stream)
	close(u.changed)
	u.changed = make(chan struct{})
}

func (u *freshUp) holdWrites() {
	u.wmu.Lock()
	defer u.wmu.Unlock()
	u.writes = make(chan struct{})
}

func (u *freshUp) releaseWrites() {
	u.wmu.Lock()
	defer u.wmu.Unlock()
	if u.writes != nil {
		close(u.writes)
		u.writes = nil
	}
}

// open lets everything through: the end of a test.
func (u *freshUp) open() {
	u.releaseWrites()
	u.wmu.Lock()
	clear(u.taken)
	close(u.changed)
	u.changed = make(chan struct{})
	u.wmu.Unlock()
}

func (u *freshUp) sent() []sentTile {
	u.wmu.Lock()
	defer u.wmu.Unlock()
	return slices.Clone(u.tiles)
}

func (u *freshUp) tags() []uint32 {
	var out []uint32
	for _, s := range u.sent() {
		out = append(out, s.tag)
	}
	return out
}

func (u *freshUp) flagsOf(t *testing.T, tag uint32) byte {
	t.Helper()
	for _, s := range u.sent() {
		if s.tag == tag {
			return s.flags
		}
	}
	t.Fatalf("tile %d was not sent: %v", tag, u.tags())
	return 0
}

func (u *freshUp) resetsOf(stream byte) int {
	u.wmu.Lock()
	defer u.wmu.Unlock()
	return u.resets[stream]
}

func (u *freshUp) waiters() int {
	u.wmu.Lock()
	defer u.wmu.Unlock()
	return u.waiting
}

// ---- the rig ----

// freshTile is one tile of the helper with its seq (tag) at column x.
func freshTile(tag uint32, flags byte, x uint16) []byte {
	f := picTile(100, flags)
	binary.BigEndian.PutUint32(f[4:8], tag)
	binary.BigEndian.PutUint16(f[8:10], x)
	return f
}

const (
	eofTile  = link.TileFlagEndOfFrame
	keyTile  = link.TileFlagKeyframe
	fullTile = link.TileFlagKeyframe | link.TileFlagEndOfFrame
)

type freshRig struct {
	m    *Manager
	up   *freshUp
	l    *fakeLauncher
	h    *fakeHelper // the current helper
	logs *logLines
}

// newFreshRig is an active session s_1 whose first full picture (tile 1) has left. Inside a bubble.
func newFreshRig(t *testing.T, sc script) *freshRig {
	t.Helper()
	logs := newLogLines(t)
	up := newFreshUp()
	l := &fakeLauncher{scripts: []script{sc}}
	m := New(up, l, DefaultTimeouts, logs.logf)
	endBubble(t, m, up.open)
	h := activate(t, m, up.fakeUp, l, "s_1")
	m.OnMessage(streamMsg(t, "s_1", 0))
	waitFor(t, time.Second, "stream_start", func() bool { return h.hasSent("stream_start") })
	r := &freshRig{m: m, up: up, l: l, h: h, logs: logs}
	r.full(1)
	return r
}

// tile pushes one tile and lets the service settle.
func (r *freshRig) tile(tag uint32, flags byte, x uint16) {
	r.h.pushBin(freshTile(tag, flags, x))
	synctest.Wait()
}

// diff is a difference frame of one tile, full a full picture of one tile.
func (r *freshRig) diff(tag uint32) { r.tile(tag, eofTile, 0) }
func (r *freshRig) full(tag uint32) { r.tile(tag, fullTile, 0) }

// leftsOf are the seqs of the `frame_left` messages a helper got.
func leftsOf(h *fakeHelper) []uint32 {
	h.mu.Lock()
	defer h.mu.Unlock()
	var out []uint32
	for _, m := range h.sent {
		if m["t"] == "frame_left" {
			seq, _ := m["seq"].(float64)
			out = append(out, uint32(seq))
		}
	}
	return out
}

func (r *freshRig) lefts() []uint32 { return leftsOf(r.h) }

func (r *freshRig) leftCount(seq uint32) int {
	n := 0
	for _, s := range r.lefts() {
		if s == seq {
			n++
		}
	}
	return n
}

// asks counts the stream_start messages that ask the current helper for a full picture.
func (r *freshRig) asks() int {
	n := 0
	for _, m := range streamStarts(r.h) {
		if m["keyframe"] == true {
			n++
		}
	}
	return n
}

func (r *freshRig) lastStart(t *testing.T) map[string]any {
	t.Helper()
	all := streamStarts(r.h)
	if len(all) == 0 {
		t.Fatal("no stream_start")
	}
	return all[len(all)-1]
}

func (r *freshRig) wantSent(t *testing.T, when string, tags ...uint32) {
	t.Helper()
	if got := r.up.tags(); !slices.Equal(got, tags) {
		t.Fatalf("%s: sent %v, want %v", when, got, tags)
	}
}

func (r *freshRig) dropped(t *testing.T) uint64 {
	t.Helper()
	return picCounts(t, r.m, "s_1").dropped
}

func freshSleep(d time.Duration) {
	time.Sleep(d)
	synctest.Wait()
}

// ---- the age limit ----

func TestFreshFrameOlderThanTheLimitIsNotSent(t *testing.T) {
	for _, c := range []struct {
		name string
		wait time.Duration
		goes bool
	}{
		{"waited exactly the limit", 3 * time.Second, true},
		{"waited over the limit", 3*time.Second + time.Millisecond, false},
	} {
		t.Run(c.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				r := newFreshRig(t, granted)
				r.up.take(0)
				r.diff(2) // written, and not left
				r.diff(3)
				freshSleep(time.Second)
				r.diff(4) // behind 3 and young
				freshSleep(c.wait - time.Second)
				r.up.free(0)
				synctest.Wait()
				if c.goes {
					r.wantSent(t, "after the wait", 1, 2, 3, 4)
					if n, d := r.asks(), r.dropped(t); n != 1 || d != 0 {
						t.Errorf("%d full pictures asked, %d tiles dropped", n, d)
					}
					return
				}
				r.wantSent(t, "after the wait", 1, 2)
				if n, d := r.asks(), r.dropped(t); n != 2 || d != 2 {
					t.Errorf("%d stream_start with a full picture (want 2), %d tiles dropped (want the old one and the one behind)", n, d)
				}
			})
		})
	}
}

func TestFreshFullPictureIsAskedOnlyWhenThePathIsFree(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newFreshRig(t, granted)
		r.up.take(0)
		r.diff(2)
		r.diff(3)
		freshSleep(10 * time.Second)
		if n := r.asks(); n != 1 {
			t.Fatalf("a full picture was asked for while the path was taken (%d)", n)
		}
		if d := r.dropped(t); d != 1 {
			t.Fatalf("%d tiles dropped, want the waiting one", d)
		}
		r.up.free(0)
		synctest.Wait()
		if n := r.asks(); n != 2 {
			t.Fatalf("%d stream_start with a full picture, want the first and one more", n)
		}
		if n := r.leftCount(2); n != 0 {
			t.Errorf("frame_left beside the request for a full picture: %v", r.lefts())
		}
		r.full(4)
		r.wantSent(t, "the full picture", 1, 2, 4)
		if r.leftCount(4) != 1 {
			t.Errorf("frame_left of the full picture: %v", r.lefts())
		}
	})
}

func TestFreshStartedFrameIsFinished(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newFreshRig(t, granted)
		r.up.holdWrites()
		r.tile(10, 0, 0)
		r.tile(11, 0, 64) // tile 10 is in the pump now: the frame has begun
		r.tile(12, eofTile, 128)
		r.diff(13)
		freshSleep(5 * time.Second)
		r.up.releaseWrites()
		synctest.Wait()
		r.wantSent(t, "a frame older than the limit that had begun", 1, 10, 11, 12)
		if n, d := r.asks(), r.dropped(t); n != 2 || d != 1 {
			t.Errorf("%d stream_start with a full picture, %d tiles dropped", n, d)
		}
	})
}

// A full picture is taken whatever the queue holds (before: it could be dropped and was not asked for again).
func TestFreshFullPictureIsSentWhileTheQueueIsOverItsLimit(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newFreshRig(t, granted)
		r.up.holdWrites()
		const tiles = tileQueueCap + 10
		want := []uint32{1}
		for i := range tiles {
			var flags byte
			if i == tiles-1 {
				flags = eofTile
			}
			r.h.pushBin(freshTile(uint32(100+i), flags, uint16(i%30*64)))
			want = append(want, uint32(100+i))
			if i == 1 {
				synctest.Wait() // tile 100 is in the pump now: the frame has begun
			}
		}
		synctest.Wait()
		r.full(9000)
		if d := r.dropped(t); d != 0 {
			t.Fatalf("%d tiles of a begun frame or of a full picture were dropped", d)
		}
		r.up.releaseWrites()
		synctest.Wait()
		want = append(want, 9000)
		if got := r.up.tags(); !slices.Equal(got, want) {
			t.Fatalf("sent %d tiles, the last %d; want %d, the last 9000", len(got), got[len(got)-1], len(want))
		}
	})
}

// While a full picture is wanted no difference passes, however long it takes (before: after KeyWait they did). The
// request is repeated after 3, 6, 12 and then every 15 s.
func TestFreshNoDifferencePassesBeforeTheFullPicture(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newFreshRig(t, granted)
		r.up.take(0)
		r.diff(2)
		r.diff(3)
		freshSleep(4 * time.Second)
		r.up.free(0)
		synctest.Wait()
		asked := time.Now()
		if n := r.asks(); n != 2 {
			t.Fatalf("%d stream_start with a full picture, want 2", n)
		}
		const ms = time.Millisecond
		for i, c := range []struct {
			at   time.Duration
			want int
		}{
			{2900 * ms, 2}, {3100 * ms, 3}, {8900 * ms, 3}, {9100 * ms, 4}, {20900 * ms, 4}, {21100 * ms, 5},
			{35900 * ms, 5}, {36100 * ms, 6}, {50900 * ms, 6}, {51100 * ms, 7}, {60000 * ms, 7},
		} {
			sleepUntil(asked.Add(c.at))
			r.diff(uint32(100 + i))
			if n := r.asks(); n != c.want {
				t.Fatalf("%v after the request: %d stream_start with a full picture, want %d", c.at, n, c.want)
			}
			r.wantSent(t, "while the full picture is wanted", 1, 2)
		}
		r.full(200)
		r.diff(201)
		r.wantSent(t, "with the full picture", 1, 2, 200, 201)
		n := r.asks()
		freshSleep(time.Minute)
		if got := r.asks(); got != n {
			t.Errorf("still asking after the full picture came: %d, then %d", n, got)
		}
	})
}

func TestFreshRequestsDuringOneFullPictureGiveOneMore(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newFreshRig(t, granted)
		tenRequests := func() {
			for range 10 {
				r.m.OnMessage(streamMsg(t, "s_1", 0))
			}
			synctest.Wait()
		}
		tenRequests()
		if n := r.asks(); n != 2 {
			t.Fatalf("ten requests before the first tile: %d stream_start, want the first and one more", n)
		}
		r.up.holdWrites()
		r.tile(20, keyTile, 0)
		r.tile(21, fullTile, 64)
		tenRequests()
		if n := r.asks(); n != 2 {
			t.Fatalf("asked while the full picture was being sent: %d", n)
		}
		r.up.releaseWrites()
		synctest.Wait()
		if n := r.asks(); n != 3 {
			t.Fatalf("after it: %d stream_start with a full picture, want one more", n)
		}
		r.full(30)
		freshSleep(10 * time.Second)
		if n := r.asks(); n != 3 {
			t.Fatalf("more full pictures asked: %d", n)
		}

		// a full picture that waits in the queue answers the requests
		r.up.take(0)
		r.diff(40)
		r.full(41)
		tenRequests()
		r.up.free(0)
		synctest.Wait()
		freshSleep(time.Second)
		if n := r.asks(); n != 3 {
			t.Errorf("with a full picture queued: %d stream_start, want none more", n)
		}
		r.wantSent(t, "at the end", 1, 20, 21, 30, 40, 41)
	})
}

// ---- frame borders ----

func TestFreshFullPictureCutByEOFIdleArrivesWhole(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newFreshRig(t, granted)
		r.up.take(0)
		r.diff(2)
		r.tile(3, keyTile, 0)
		r.tile(4, keyTile, 64)
		freshSleep(2 * DefaultTimeouts.EOFIdle) // the run stops: tile 4 closes a frame
		r.tile(5, fullTile, 128)
		r.up.free(0)
		synctest.Wait()
		r.wantSent(t, "both halves", 1, 2, 3, 4, 5)
		if f := r.up.flagsOf(t, 4); f&eofTile == 0 {
			t.Errorf("the first half has no end-of-frame: flags %#x", f)
		}
		if n, d := r.asks(), r.dropped(t); n != 1 || d != 0 {
			t.Errorf("%d stream_start, %d tiles dropped", n, d)
		}
	})
}

// The first part of a full picture that EOFIdle cut waited too long: its rest is not a whole picture, and the full
// picture stays wanted.
func TestFreshRestOfADroppedFullPictureIsNotSentAsAWholeOne(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newFreshRig(t, granted)
		r.up.take(0)
		r.diff(2)
		r.tile(3, keyTile, 0)
		r.tile(4, keyTile, 64)
		freshSleep(4 * time.Second) // the run stops, and the first part expires
		r.tile(5, fullTile, 128)
		r.up.free(0)
		synctest.Wait()
		r.wantSent(t, "neither part", 1, 2)
		if n, d := r.asks(), r.dropped(t); n != 2 || d != 3 {
			t.Errorf("%d stream_start with a full picture (want 2), %d tiles dropped (want 3)", n, d)
		}
		r.full(6)
		r.wantSent(t, "the new full picture", 1, 2, 6)
	})
}

func TestFreshCutDifferenceBeforeAFullPicture(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newFreshRig(t, granted)
		r.tile(2, 0, 0)
		r.tile(3, 0, 64)
		r.full(4)
		r.wantSent(t, "the difference and the full picture", 1, 2, 3, 4)
		if a, b := r.up.flagsOf(t, 3), r.up.flagsOf(t, 4); a != eofTile || b != fullTile {
			t.Errorf("flags %#x and %#x: the difference ends before the full picture starts", a, b)
		}
		if r.leftCount(4) == 0 {
			t.Errorf("frame_left: %v", r.lefts())
		}
	})
}

// ---- what restarts the stream ----

func TestFreshMonitorChangeStartsAtOnce(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newFreshRig(t, granted)
		r.up.holdWrites()
		r.tile(2, 0, 0)
		r.tile(3, eofTile, 64)
		r.diff(4)
		r.m.OnMessage(screenCfg(t, map[string]any{"monitor": 1, "fps_max": 10}))
		synctest.Wait()
		if st := r.lastStart(t); st["monitor"] != float64(1) || st["keyframe"] != true || st["paced"] != true {
			t.Fatalf("stream_start at once, while a tile is being sent: %v", st)
		}
		r.diff(5) // of the old stream, or before the full picture
		r.up.releaseWrites()
		synctest.Wait()
		r.wantSent(t, "the begun frame only", 1, 2, 3)
		if d := r.dropped(t); d != 2 {
			t.Errorf("%d tiles dropped, want 2", d)
		}
		r.full(6)
		r.wantSent(t, "the new monitor", 1, 2, 3, 6)
		if r.leftCount(6) != 1 {
			t.Errorf("frame_left: %v", r.lefts())
		}
	})
}

// newHelperStartsFree is what follows a new helper (respawn, move): a full picture is asked at once, frames of the old
// one are gone and the new one never hears of them.
func newHelperStartsFree(t *testing.T, r *freshRig, resets int) {
	t.Helper()
	synctest.Wait()
	if st := r.lastStart(t); st["keyframe"] != true || st["paced"] != true {
		t.Fatalf("stream_start of the new helper: %v", st)
	}
	if n := r.up.resetsOf(0); n <= resets {
		t.Fatalf("the window of the stream was not reset (%d)", n)
	}
	freshSleep(3 * time.Second)
	r.full(1000)
	if got := r.up.tags(); slices.Contains(got, 501) || !slices.Contains(got, 1000) {
		t.Fatalf("sent %v: the queued frame of the old helper must be gone, the new picture there", got)
	}
	freshSleep(3 * time.Second)
	if got := r.lefts(); slices.Contains(got, 500) || slices.Contains(got, 501) || !slices.Contains(got, 1000) {
		t.Errorf("frame_left of the new helper: %v", got)
	}
}

func TestFreshRespawnedHelperStartsFree(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newFreshRig(t, granted)
		r.up.take(0)
		r.diff(500)
		r.diff(501)
		resets := r.up.resetsOf(0)
		_ = r.h.Close()
		waitFor(t, 5*time.Second, "respawn", func() bool { return r.l.helper(1) != nil && r.l.helper(1).hasSent("stream_start") })
		r.h = r.l.helper(1)
		newHelperStartsFree(t, r, resets)
	})
}

func TestFreshMoveOfAFollowingSessionStartsFree(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		logs := newLogLines(t)
		up := newFreshUp()
		tl := &fakeTL{fakeLauncher: &fakeLauncher{scripts: []script{grantedNoPrompt}}, gone: map[uint32]bool{},
			tokens: map[uint32]string{}}
		l := &fakeConsoleTL{fakeTL: tl, console: 3, consoleOK: true}
		tm := DefaultTimeouts
		tm.FollowPoll, tm.FollowWait = time.Second, 10*time.Second
		m := New(up, l, tm, logs.logf)
		endBubble(t, m, up.open)
		l.setUsers(lw(2, "1003", `EXAMPLE\bob`, winusers.StateDisconnected, false))
		startLogon(t, m, "r1", "s_1", "no_prompt", nil)
		if res := up.waitRes(t, "r1"); res["ok"] != true {
			t.Fatalf("start: %v", res)
		}
		h := l.helper(0)
		m.OnMessage(streamMsg(t, "s_1", 0))
		waitFor(t, time.Second, "stream_start", func() bool { return h.hasSent("stream_start") })
		r := &freshRig{m: m, up: up, l: l.fakeLauncher, h: h, logs: logs}
		r.full(1)
		up.take(0)
		r.diff(500)
		r.diff(501)
		resets := up.resetsOf(0)

		l.setUsers(lw(2, "1003", `EXAMPLE\bob`, winusers.StateActive, false))
		l.setConsole(2, true)
		m.SessionEvent(EvConnect, 2)
		waitFor(t, 5*time.Second, "move", func() bool { return l.helper(1) != nil && l.helper(1).hasSent("stream_start") })
		r.h = l.helper(1)
		newHelperStartsFree(t, r, resets)
	})
}

func TestFreshFPSChangeKeepsTheHold(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newFreshRig(t, granted)
		r.up.take(0)
		r.diff(2)
		r.diff(3)
		resets := r.up.resetsOf(0)
		r.m.OnMessage(screenCfg(t, map[string]any{"fps_max": 5, "quality": 30}))
		synctest.Wait()
		if st := r.lastStart(t); st["keyframe"] != false || st["paced"] != true || st["fps_max"] != float64(5) {
			t.Fatalf("stream_start in place: %v", st)
		}
		if r.up.resetsOf(0) != resets || r.leftCount(2) != 0 {
			t.Fatalf("the hold did not stay: %d resets (was %d), frame_left %v", r.up.resetsOf(0), resets, r.lefts())
		}
		r.wantSent(t, "while held", 1, 2)
		r.up.free(0)
		synctest.Wait()
		r.wantSent(t, "after it", 1, 2, 3)
		if r.leftCount(3) != 1 {
			t.Errorf("frame_left: %v", r.lefts())
		}
	})
}

// A desktop switch the helper follows itself changes nothing: the hold goes on.
func TestFreshDesktopSwitchKeepsTheHold(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newFreshRig(t, script{consent: "granted", indicator: "yes", reportsDesktop: true})
		r.up.take(0)
		r.diff(2)
		r.diff(3)
		resets, starts := r.up.resetsOf(0), len(streamStarts(r.h))
		r.h.push(map[string]any{"t": "desktop", "desktop": "winlogon"})
		synctest.Wait()
		if r.up.resetsOf(0) != resets || len(streamStarts(r.h)) != starts || r.leftCount(2) != 0 {
			t.Fatalf("after the switch: %d resets, %d stream_start, frame_left %v", r.up.resetsOf(0), len(streamStarts(r.h)), r.lefts())
		}
		r.up.free(0)
		synctest.Wait()
		r.wantSent(t, "after the hold", 1, 2, 3)
	})
}

// ---- frame_left ----

func TestFreshFrameLeftOncePerFrameAndAgainByTheTick(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newFreshRig(t, granted)
		if st := r.lastStart(t); st["paced"] != true {
			t.Fatalf("stream_start without paced: %v", st)
		}
		r.tile(7, 0, 0)
		r.tile(8, 0, 64)
		r.tile(9, eofTile, 128)
		if n := r.leftCount(9); n != 1 || r.leftCount(7) != 0 || r.leftCount(8) != 0 {
			t.Fatalf("frame_left of a frame of three tiles: %v", r.lefts())
		}
		freshSleep(3 * time.Second)
		if n := r.leftCount(9); n < 3 || n > 5 {
			t.Errorf("frame_left of the last frame %d times in 3 s, want again each second", n)
		}

		r.up.take(0)
		r.diff(20)
		n := r.leftCount(9)
		freshSleep(2 * time.Second)
		if r.leftCount(20) != 0 || r.leftCount(9) != n {
			t.Fatalf("frame_left while a frame has not left: %v", r.lefts())
		}
		r.up.free(0)
		synctest.Wait()
		if r.leftCount(20) != 1 {
			t.Errorf("frame_left once it left: %v", r.lefts())
		}
	})
}

// Without a window per stream a frame has left when SendBinary returned.
func TestFreshFrameLeftWithoutAScreenUplink(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newPicRig(t)
		r.up.hold()
		r.h.pushBin(freshTile(5, fullTile, 0))
		synctest.Wait()
		if got := leftsOf(r.h); len(got) != 0 {
			t.Fatalf("frame_left while SendBinary runs: %v", got)
		}
		r.up.release()
		synctest.Wait()
		if got := leftsOf(r.h); !slices.Equal(got, []uint32{5}) {
			t.Errorf("frame_left = %v, want the helper's seq once", got)
		}
	})
}

// ---- the end ----

// The bubble fails when a goroutine of the service is left.
func TestFreshEndWhileAFrameWaitsToLeave(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newFreshRig(t, granted)
		r.up.take(0)
		r.diff(2)
		r.diff(3)
		if n := r.up.waiters(); n != 1 {
			t.Fatalf("%d calls wait for the path, want the pump", n)
		}
		r.m.OnMessage(stopMsg(t, "s_1"))
		r.m.teardown.Wait()
		synctest.Wait()
		if n := r.up.waiters(); n != 0 {
			t.Errorf("WaitScreen still runs after the end (%d)", n)
		}
		r.wantSent(t, "after the end", 1, 2)
	})
}

func TestFreshEndWhileATileIsBeingSent(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newFreshRig(t, granted)
		r.m.mu.Lock()
		s := r.m.lookupLocked("s_1")
		r.m.mu.Unlock()
		r.up.holdWrites()
		r.tile(2, 0, 0)
		r.tile(3, 0, 64)
		r.tile(4, eofTile, 128)
		r.m.OnMessage(stopMsg(t, "s_1"))
		synctest.Wait()
		r.up.releaseWrites()
		r.m.teardown.Wait()
		freshSleep(time.Second)
		if got := r.up.tags(); slices.Contains(got, 3) || slices.Contains(got, 4) {
			t.Errorf("sent after the end: %v, at most the tile that was being sent", got)
		}
		in, sum := s.pics.in.Load(), s.pics.dropped.Load()+s.pics.sent.Load()+s.pics.failed.Load()
		if in != 4 || sum != in {
			t.Errorf("from the helper %d, counted %d", in, sum)
		}
	})
}
