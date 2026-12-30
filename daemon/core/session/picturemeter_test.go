// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// What the service counts about its pictures on their way out, and the lines about it in its log. The clock is that of
// the bubble. Nothing here sleeps or blocks while it holds a mutex: a bubble cannot wait on one.

// heldUp is a fakeUp whose SendBinary can be held back or made to fail. It has no ScreenStats.
type heldUp struct {
	*fakeUp
	smu   sync.Mutex
	gate  chan struct{} // nil: a send goes through
	fail  bool          // the next send fails
	resAt time.Time     // when the last `res` was sent: the session became active then
}

func newHeldUp() *heldUp { return &heldUp{fakeUp: newFakeUp()} }

func (u *heldUp) Send(v any) error {
	if b, err := json.Marshal(v); err == nil && bytes.Contains(b, []byte(`"t":"res"`)) {
		u.smu.Lock()
		u.resAt = time.Now()
		u.smu.Unlock()
	}
	return u.fakeUp.Send(v)
}

func (u *heldUp) SendBinary(f []byte) error {
	u.smu.Lock()
	gate, fail := u.gate, u.fail
	u.fail = false
	u.smu.Unlock()
	if gate != nil {
		<-gate
	}
	if fail {
		return errors.New("write failed")
	}
	return u.fakeUp.SendBinary(f)
}

func (u *heldUp) hold() {
	u.smu.Lock()
	defer u.smu.Unlock()
	u.gate = make(chan struct{})
}

func (u *heldUp) release() {
	u.smu.Lock()
	defer u.smu.Unlock()
	if u.gate != nil {
		close(u.gate)
		u.gate = nil
	}
}

func (u *heldUp) failNext() {
	u.smu.Lock()
	defer u.smu.Unlock()
	u.fail = true
}

func (u *heldUp) activeSince() time.Time {
	u.smu.Lock()
	defer u.smu.Unlock()
	return u.resAt
}

// endBubble leaves no goroutine of the manager behind, also after a failed test: the clock of a bubble stops when the
// test function has returned.
func endBubble(t *testing.T, m *Manager, release func()) {
	t.Cleanup(func() {
		release()
		m.OnDisconnected(nil)
		m.Close()
		m.teardown.Wait()
		time.Sleep(time.Minute)
		synctest.Wait()
	})
}

type picRig struct {
	m    *Manager
	up   *heldUp
	l    *fakeLauncher
	h    *fakeHelper
	logs *logLines
}

// newPicRig is an active session s_1 with a running stream. It must be made inside a bubble.
func newPicRig(t *testing.T) *picRig {
	t.Helper()
	return newPicRigWith(t, testTimeouts)
}

func newPicRigWith(t *testing.T, tm Timeouts) *picRig {
	t.Helper()
	logs := newLogLines(t)
	up := newHeldUp()
	l := &fakeLauncher{scripts: []script{granted}}
	m := New(up, l, tm, logs.logf)
	endBubble(t, m, up.release)
	h := activate(t, m, up.fakeUp, l, "s_1")
	m.OnMessage(streamMsg(t, "s_1", 0))
	waitFor(t, time.Second, "stream_start", func() bool { return h.hasSent("stream_start") })
	synctest.Wait()
	return &picRig{m: m, up: up, l: l, h: h, logs: logs}
}

func picTile(size int, flags byte) []byte {
	f := make([]byte, size)
	f[0] = link.FrameScreenTile
	f[1] = flags
	return f
}

// picFrame is one frame of n tiles of size bytes; key marks every tile as part of a full picture.
func picFrame(n, size int, key bool) [][]byte {
	var fl byte
	if key {
		fl = link.TileFlagKeyframe
	}
	out := make([][]byte, n)
	for i := range out {
		f := fl
		if i == n-1 {
			f |= link.TileFlagEndOfFrame
		}
		out[i] = picTile(size, f)
	}
	return out
}

func (r *picRig) push(n, size int, key bool) {
	for _, f := range picFrame(n, size, key) {
		r.h.pushBin(f)
	}
	synctest.Wait()
}

func meterOf(t *testing.T, m *Manager, sid string) meterSnap {
	t.Helper()
	m.mu.Lock()
	s := m.lookupLocked(sid)
	m.mu.Unlock()
	if s == nil {
		t.Fatalf("no session %s", sid)
	}
	return s.meter.snapshot(time.Now())
}

func sleepUntil(at time.Time) {
	time.Sleep(time.Until(at))
	synctest.Wait()
}

// lineField is the value of name=value in a log line.
func lineField(t *testing.T, line, name string) string {
	t.Helper()
	_, rest, ok := strings.Cut(line, " "+name+"=")
	if !ok {
		t.Fatalf("no %s= in %q", name, line)
	}
	if i := strings.IndexAny(rest, " ;,"); i >= 0 {
		rest = rest[:i]
	}
	return rest
}

func lineDuration(t *testing.T, line, name string) time.Duration {
	t.Helper()
	d, err := time.ParseDuration(lineField(t, line, name))
	if err != nil {
		t.Fatalf("%s in %q: %v", name, line, err)
	}
	return d
}

func lineQueueTiles(t *testing.T, line string) int {
	t.Helper()
	var n int
	if _, err := fmt.Sscanf(lineField(t, line, "queue"), "%dt", &n); err != nil {
		t.Fatalf("queue in %q: %v", line, err)
	}
	return n
}

// A fast line with a long round trip: the lines show the limit in force, the measured rate and the most that was unacked.
func TestPictureLinesShowTheLimitAndTheRate(t *testing.T) {
	for _, sockBuf := range []int{0, 1 << 20} {
		t.Run(fmt.Sprintf("buffer %d", sockBuf), func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				up := newLineUp(2_500_000, sockBuf, 250*time.Millisecond)
				m, logs := startSlowLogged(t, up, 28, false) // frames of 70 kB
				sleepUntil(time.Now().Add(62 * time.Second))
				lines := logs.with("session s_1: pictures so far: ")
				if len(lines) != 1 {
					t.Fatalf("after a minute: %q", lines)
				}
				line := lines[0]
				found := regexp.MustCompile(` cleared=\S+ limit=262kB est_rate=(\d+)kB/s max_unacked=280kB .*late_age=`).FindStringSubmatch(line)
				if found == nil {
					t.Fatalf("no `limit=262kB est_rate=..kB/s max_unacked=280kB` between cleared= and late_age= in %q", line)
				}
				if rate, err := strconv.Atoi(found[1]); err != nil || rate < 400 || rate > 2500 {
					t.Errorf("est_rate %s kB/s on a line of 2500 kB/s, in %q", found[1], line)
				}

				m.OnMessage(stopMsg(t, "s_1"))
				m.teardown.Wait()
				synctest.Wait()
				closing := logs.with("session s_1: pictures: ")
				if len(closing) != 1 {
					t.Fatalf("closing lines: %q", closing)
				}
				if !regexp.MustCompile(` cleared=\S+ max_unacked=280kB restarts\[`).MatchString(closing[0]) {
					t.Errorf("no `max_unacked=280kB` between cleared= and restarts in %q", closing[0])
				}
				if strings.Contains(closing[0], " limit=") || strings.Contains(closing[0], " est_rate=") {
					t.Errorf("the closing line holds a gauge of the moment: %q", closing[0])
				}
			})
		})
	}
}

// ---- the meter alone ----

func TestPictureMeterCountsTheQueue(t *testing.T) {
	var p pictureMeter
	at := time.Unix(1000, 0)
	p.queued(at, 100, false)
	p.queued(at, 100, true)
	p.queued(at.Add(time.Second), 50, true)
	check := func(when string, now time.Time, tiles, frames, size int, age time.Duration, out, outBytes uint64) {
		t.Helper()
		s := p.snapshot(now)
		if s.tiles != tiles || s.frames != frames || s.bytes != size || s.age != age || s.framesIn != 2 || s.framesOut != out ||
			s.bytesOut != outBytes {
			t.Fatalf("%s: %+v", when, s)
		}
	}
	check("queued", at.Add(3*time.Second), 3, 2, 250, 3*time.Second, 0, 0)
	p.done(100, false, true)
	p.done(100, true, true)
	check("one frame gone", at.Add(3*time.Second), 1, 1, 50, 2*time.Second, 1, 200)
	p.done(50, true, false) // dropped by the pump: it leaves the queue and is not a picture that went out
	check("empty", at.Add(4*time.Second), 0, 0, 0, 0, 1, 200)
	if s := p.snapshot(at.Add(4 * time.Second)); s.maxTiles != 3 || s.maxBytes != 250 || s.maxAge < 2*time.Second {
		t.Errorf("maxima: %+v", s)
	}
}

func TestPictureMeterARefusedTileLeavesNoTrace(t *testing.T) {
	var p pictureMeter
	at := time.Unix(1000, 0)
	queue := func(when string, tiles, frames, size int) {
		t.Helper()
		if s := p.snapshot(at); s.tiles != tiles || s.frames != frames || s.bytes != size {
			t.Fatalf("%s: %+v", when, s)
		}
	}
	p.queued(at, 100, true)
	p.queued(at, 70, true) // a frame of its own
	p.undo(70, true)
	queue("a refused frame", 1, 1, 100)
	if s := p.snapshot(at); s.maxTiles != 1 || s.maxBytes != 100 {
		t.Errorf("the refused tile stayed in the maxima: %+v", s)
	}
	p.done(100, true, true)
	queue("after it", 0, 0, 0)

	p.queued(at, 100, false)
	p.queued(at, 70, false) // refused in the middle of a frame
	p.undo(70, false)
	queue("a refused middle tile", 1, 1, 100)
	// the service drops the rest of the cut frame, so the next tile it queues starts a new one
	p.queued(at, 30, true)
	queue("the next frame is its own", 2, 2, 130)
	p.done(100, false, true)
	p.done(30, true, true)
	queue("all accepted tiles add up", 0, 0, 0)
}

// ---- the meter in the service ----

func TestPictureQueueWhileASendIsBlocked(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newPicRig(t)
		r.up.hold()
		// differences behind the full picture: a newer full picture would replace one that has not begun
		for i := range 3 {
			r.push(4, 100_000, i == 0)
		}
		time.Sleep(3 * time.Second)
		synctest.Wait()
		s := meterOf(t, r.m, "s_1")
		if s.tiles != 12 || s.frames != 3 || s.bytes != 1_200_000 || s.age != 3*time.Second || s.framesIn != 3 || s.framesOut != 0 {
			t.Fatalf("while the send is blocked: %+v", s)
		}
		r.up.release()
		synctest.Wait()
		s = meterOf(t, r.m, "s_1")
		if s.tiles != 0 || s.frames != 0 || s.bytes != 0 || s.age != 0 || s.framesIn != 3 || s.framesOut != 3 || s.bytesOut != 1_200_000 {
			t.Fatalf("after it: %+v", s)
		}
		if s.maxTiles != 12 || s.maxBytes != 1_200_000 || s.maxAge < 2*time.Second || s.maxAge > 3*time.Second {
			t.Errorf("maxima: %+v", s)
		}
	})
}

// dropOne fills the queue of a held uplink with one-tile differences until the service drops some of them.
func (r *picRig) dropOne(t *testing.T) {
	t.Helper()
	before := picCounts(t, r.m, "s_1").dropped
	for range tileQueueCap + 2 {
		r.push(1, 100, false)
		if picCounts(t, r.m, "s_1").dropped > before {
			return
		}
	}
	t.Fatal("the queue took more than tileQueueCap tiles and dropped nothing")
}

func TestPictureQueueDroppedTilesAreNotInIt(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newPicRig(t)
		r.up.hold()
		r.push(1, 100, true)
		r.dropOne(t)
		for range 20 {
			r.push(1, 100, false)
		}
		c, s := picCounts(t, r.m, "s_1"), meterOf(t, r.m, "s_1")
		queued := int(c.in - c.dropped - c.sent - c.failed)
		if s.tiles != queued || s.frames != queued || s.bytes != 100*queued {
			t.Fatalf("counters %+v, queue %+v", c, s)
		}
		// the queue held tileQueueCap tiles, then every frame that had not begun was dropped
		if queued != 1 || s.maxTiles < tileQueueCap || s.maxTiles > tileQueueCap+2 {
			t.Fatalf("%d tiles queued and %d at most, want the one being sent and about %d", queued, s.maxTiles, tileQueueCap)
		}
		r.up.release()
		synctest.Wait()
		c, s = picCounts(t, r.m, "s_1"), meterOf(t, r.m, "s_1")
		if c.in != c.dropped+c.sent+c.failed || s.tiles != 0 || s.frames != 0 || s.bytes != 0 || s.age != 0 {
			t.Fatalf("after the drain: counters %+v, queue %+v", c, s)
		}
		if s.framesOut != c.sent || s.bytesOut != 100*c.sent {
			t.Errorf("out %d frames/%d bytes, sent %d tiles", s.framesOut, s.bytesOut, c.sent)
		}
	})
}

func TestPictureLateLines(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newPicRig(t)
		start := r.up.activeSince()
		at := func(d time.Duration) { sleepUntil(start.Add(d)) }
		count := func(when string, late, over int) {
			t.Helper()
			l, o := r.logs.with("session s_1: picture late: "), r.logs.with("session s_1: picture no longer late: ")
			if len(l) != late || len(o) != over {
				t.Fatalf("%s: %d `picture late` and %d `no longer late` lines, want %d and %d: %q %q", when, len(l), len(o), late, over, l, o)
			}
		}
		at(10 * time.Second)
		r.up.hold()
		r.push(1, 1000, true)
		// the line of 16 s shows an age of exactly 6 s, so there was a look at exactly 5 s, and it said nothing
		at(15 * time.Second)
		count("5 s old", 0, 0)
		at(16 * time.Second)
		count("6 s old", 1, 0)
		at(20 * time.Second)
		count("before the next one is due", 1, 0)
		at(21 * time.Second)
		count("5 s later", 2, 0)
		at(26 * time.Second)
		count("10 s later", 3, 0)
		for i, line := range r.logs.with("session s_1: picture late: ") {
			want := []string{
				"session s_1: picture late: age=6.0s queue=1t/1f/0.0MB period=16.0s ",
				"session s_1: picture late: age=11.0s queue=1t/1f/0.0MB period=5.0s ",
				"session s_1: picture late: age=16.0s queue=1t/1f/0.0MB period=5.0s ",
			}[i]
			if !strings.HasPrefix(line, want) {
				t.Errorf("line %d is %q, want it to begin %q", i, line, want)
			}
		}

		at(28*time.Second + 500*time.Millisecond)
		r.up.release()
		synctest.Wait()
		at(29 * time.Second)
		count("after the picture left", 3, 1)
		line := r.logs.with("session s_1: picture no longer late: ")[0]
		m := regexp.MustCompile(`^session s_1: picture no longer late: lasted ([0-9hms.]+), largest age ([0-9hms.]+)$`).FindStringSubmatch(line)
		if m == nil {
			t.Fatalf("line %q", line)
		}
		lasted, err1 := time.ParseDuration(m[1])
		largest, err2 := time.ParseDuration(m[2])
		if err1 != nil || err2 != nil || lasted < 12*time.Second || lasted > 15*time.Second || largest < 18*time.Second || largest > 19*time.Second {
			t.Errorf("late from about 15 s to 29 s, at most 18.5 s old: %q", line)
		}
		at(50 * time.Second)
		count("long after", 3, 1)
	})
}

func TestPictureSessionEndsWhileLate(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newPicRig(t)
		sleepUntil(r.up.activeSince().Add(2 * time.Second))
		r.up.hold()
		r.push(1, 1000, true)
		time.Sleep(10*time.Second + 500*time.Millisecond)
		synctest.Wait()
		r.m.OnMessage(stopMsg(t, "s_1"))
		r.m.teardown.Wait()
		synctest.Wait()
		lines := r.logs.with("session s_1: pictures: ")
		if len(lines) != 1 {
			t.Fatalf("closing lines: %q", lines)
		}
		line := lines[0]
		if !strings.HasPrefix(line, "session s_1: pictures: from the helper 1, dropped 0, sent 0, send errors 0; max_age=") {
			t.Errorf("closing line %q", line)
		}
		if d := lineDuration(t, line, "max_age"); d < 10*time.Second || d > 10*time.Second+500*time.Millisecond {
			t.Errorf("max_age %v in %q", d, line)
		}
		if d := lineDuration(t, line, "late"); d < 4*time.Second || d > 6*time.Second {
			t.Errorf("late %v in %q", d, line)
		}
		if got := lineField(t, line, "max_queue"); got != "1t/0.0MB" {
			t.Errorf("max_queue %q in %q", got, line)
		}
		r.up.release()
		time.Sleep(30 * time.Second)
		synctest.Wait()
		if o := r.logs.with("picture no longer late"); len(o) != 0 {
			t.Errorf("an ended session logged %q", o)
		}
	})
}

func TestPicturesSoFarOnceAMinute(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newPicRig(t)
		start := r.up.activeSince()
		r.push(1, 1000, true)
		lines := func() []string { return r.logs.with("session s_1: pictures so far: ") }
		sleepUntil(start.Add(59 * time.Second))
		if got := lines(); len(got) != 0 {
			t.Fatalf("before a minute: %q", got)
		}
		sleepUntil(start.Add(61 * time.Second))
		if got := lines(); len(got) != 1 {
			t.Fatalf("after a minute: %q", got)
		}
		sleepUntil(start.Add(210 * time.Second))
		got := lines()
		if len(got) != 3 {
			t.Fatalf("after 3.5 minutes: %q", got)
		}
		for _, line := range got {
			if !strings.HasPrefix(line, "session s_1: pictures so far: age=0.0s queue=0t/0f/0.0MB period=60.0s ") {
				t.Errorf("line %q", line)
			}
			// this uplink has no ScreenStats
			for _, part := range []string{" ack_wait=- ", " writing=- ", " unacked=- ", " oldest_unacked=- ", " acks[-] ", " acked=- ", " ack_max=- ", " cleared=- ",
				" limit=- ", " est_rate=- ", " max_unacked=- "} {
				if !strings.Contains(line, part) {
					t.Errorf("no %q in %q", part, line)
				}
			}
		}
		if l := r.logs.with("picture late"); len(l) != 0 {
			t.Errorf("late lines of a picture that never waited: %q", l)
		}
	})
}

func TestPictureRestartsAreCountedByCause(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		tm := testTimeouts
		tm.KeyWait = 0 // the default: no request is repeated within a step
		r := newPicRigWith(t, tm)
		var want [restartCauses]uint64
		// step settles, sends the full picture that ends the gate's wait and compares the counts.
		step := func(what string, causes ...restartCause) {
			t.Helper()
			time.Sleep(time.Second)
			synctest.Wait()
			r.push(1, 100, true)
			for _, c := range causes {
				want[c]++
			}
			if got := meterOf(t, r.m, "s_1").restarts; got != want {
				t.Fatalf("%s: restarts %v, want %v", what, got, want)
			}
		}
		step("the first stream", restartFirst)
		r.m.OnMessage(screenCfg(t, map[string]any{"fps_max": 5, "quality": 30}))
		step("fps and quality in place")
		r.m.OnMessage(screenCfg(t, map[string]any{"keyframe": true}))
		step("the relay asks for a full picture", restartRelay)
		r.m.OnMessage(screenCfg(t, map[string]any{"monitor": 1}))
		step("another monitor", restartMonitor)
		r.up.failNext()
		r.push(1, 100, true)
		step("a tile could not be sent", restartSendError)
		r.up.hold()
		r.push(1, 100, true)
		r.dropOne(t)
		r.up.release()
		step("the service dropped tiles", restartDropped)

		_ = r.h.Close() // the helper dies
		waitFor(t, 5*time.Second, "respawn", func() bool { return r.l.helper(1) != nil && r.l.helper(1).hasSent("stream_start") })
		r.h = r.l.helper(1)
		step("a new helper", restartRespawn)
		if s := meterOf(t, r.m, "s_1"); s.tiles != 0 || s.frames != 0 || s.age != 0 {
			t.Errorf("tiles stayed in the meter: %+v", s)
		}

		r.m.OnMessage(stopMsg(t, "s_1"))
		r.m.teardown.Wait()
		synctest.Wait()
		lines := r.logs.with("session s_1: pictures: ")
		if len(lines) != 1 || !strings.Contains(lines[0], " restarts[first=1 relay=1 monitor=1 respawn=1 dropped=1 send_error=1]") {
			t.Errorf("closing line: %q", lines)
		}
	})
}

func TestPictureClosingLineKeepsTheOldTextAndDashesWithoutScreenStats(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		r := newPicRig(t)
		r.push(1, 600_000, true)
		r.push(1, 600_000, false)
		r.m.OnMessage(stopMsg(t, "s_1"))
		r.m.teardown.Wait()
		synctest.Wait()
		lines := r.logs.with("session s_1: pictures: ")
		if len(lines) != 1 {
			t.Fatalf("closing lines: %q", lines)
		}
		line := lines[0]
		if !strings.HasPrefix(line, "session s_1: pictures: from the helper 2, dropped 0, sent 2, send errors 0; max_age=") {
			t.Errorf("closing line %q", line)
		}
		for _, part := range []string{" max_queue=", " in=2f ", " out=2f/1.2MB ", " ack_wait=- ", " writing=- ", " acks[-] ", " acked=- ", " ack_max=- ",
			" cleared=- ", " max_unacked=- ", " restarts[first=1 relay=0 monitor=0 respawn=0 dropped=0 send_error=0]"} {
			if !strings.Contains(line, part) {
				t.Errorf("no %q in %q", part, line)
			}
		}
	})
}

func TestPictureNumbersOfTwoSessionsAreSeparate(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		logs := newLogLines(t)
		up := newHeldUp()
		l := newParTL(2)
		m := New(up, l, testTimeouts, logs.logf)
		endBubble(t, m, up.release)
		parStartOK(t, m, up.fakeUp, "s_1", 2, 1)
		parStartOK(t, m, up.fakeUp, "s_2", 3, 2)
		h1, h2 := l.h("s_1"), l.h("s_2")
		m.OnMessage(streamMsg(t, "s_1", 0))
		m.OnMessage(streamMsg(t, "s_2", 0))
		waitFor(t, time.Second, "both streams", func() bool { return h1.count("stream_start") == 1 && h2.count("stream_start") == 1 })

		up.hold()
		// one frame of three tiles: its sending has begun, so it stays however long it waits
		h1.pushTile(picTile(1000, link.TileFlagKeyframe))
		h1.pushTile(picTile(1000, link.TileFlagKeyframe))
		h1.pushTile(picTile(1000, link.TileFlagKeyframe|link.TileFlagEndOfFrame))
		h2.pushTile(picTile(2000, link.TileFlagKeyframe|link.TileFlagEndOfFrame))
		synctest.Wait()
		time.Sleep(8 * time.Second)
		synctest.Wait()
		s1, s2 := meterOf(t, m, "s_1"), meterOf(t, m, "s_2")
		if s1.tiles != 3 || s1.frames != 1 || s1.bytes != 3000 || s2.tiles != 1 || s2.frames != 1 || s2.bytes != 2000 {
			t.Fatalf("queues: s_1 %+v, s_2 %+v", s1, s2)
		}
		for sid, tiles := range map[string]int{"s_1": 3, "s_2": 1} {
			late := logs.with("session " + sid + ": picture late: ")
			if len(late) == 0 || lineQueueTiles(t, late[0]) != tiles {
				t.Errorf("%s with %d tiles queued logged %q", sid, tiles, late)
			}
		}
		up.release()
		synctest.Wait()
		m.OnMessage(streamMsg(t, "s_1", 0)) // the relay asks s_1 alone for a full picture
		synctest.Wait()
		s1, s2 = meterOf(t, m, "s_1"), meterOf(t, m, "s_2")
		if s1.framesOut != 1 || s2.framesOut != 1 || s1.bytesOut != 3000 || s2.bytesOut != 2000 {
			t.Errorf("out: s_1 %+v, s_2 %+v", s1, s2)
		}
		if s1.restarts[restartRelay] != 1 || s2.restarts[restartRelay] != 0 || s1.restarts[restartFirst] != 1 || s2.restarts[restartFirst] != 1 {
			t.Errorf("restarts: s_1 %v, s_2 %v", s1.restarts, s2.restarts)
		}
	})
}

func TestPictureLinesHoldNoLoginPathOrTitle(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		users := rdsUsers()
		for i := range users {
			if users[i].WinSession == 18 {
				users[i].Login = logLogin
			}
		}
		logs := loginFreeLog(t)
		up := newHeldUp()
		l := &fakeTL{fakeLauncher: &fakeLauncher{scripts: []script{granted}}, users: users,
			defWin: 9, defOK: true, gone: map[uint32]bool{}}
		m := New(up, l, testTimeouts, logs.logf)
		endBubble(t, m, up.release)
		startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
		if res := up.waitRes(t, "r1"); res["ok"] != true {
			t.Fatalf("start: %v", res)
		}
		h := l.helper(0)
		h.push(map[string]any{"t": "monitors", "list": []map[string]any{
			{"i": 0, "x": 0, "y": 0, "w": 1280, "h": 720, "primary": true, "name": `C:\zq7path\zq7title`}}})
		m.OnMessage(streamMsg(t, "s_1", 0))
		waitFor(t, time.Second, "stream_start", func() bool { return h.hasSent("stream_start") })
		up.hold()
		h.pushBin(picTile(1000, link.TileFlagKeyframe|link.TileFlagEndOfFrame))
		synctest.Wait()
		time.Sleep(70 * time.Second)
		synctest.Wait()
		up.release()
		time.Sleep(3 * time.Second)
		synctest.Wait()
		m.OnMessage(stopMsg(t, "s_1"))
		m.teardown.Wait()
		synctest.Wait()

		// every word of a picture line is one of the fixed ones: the rest is numbers
		known := map[string]bool{}
		for _, w := range strings.Fields("picture pictures late no longer lasted largest age so far from the helper dropped sent send errors " +
			"max_age max_late_age max_queue queue period in out out_rate ack_wait writing unacked oldest_unacked acks acked ack_max cleared late_age restarts " +
			"limit est_rate max_unacked " +
			"first relay monitor respawn send_error fps t f s m h ms MB kB") {
			known[w] = true
		}
		word := regexp.MustCompile(`[A-Za-z_]+`)
		for _, kind := range []string{"picture late: ", "picture no longer late: ", "pictures so far: ", "pictures: "} {
			lines := logs.with("session s_1: " + kind)
			if len(lines) == 0 {
				t.Errorf("no %q line", kind)
			}
			for _, line := range lines {
				for _, w := range word.FindAllString(strings.TrimPrefix(line, "session s_1: "), -1) {
					if !known[w] {
						t.Errorf("%q in %q", w, line)
					}
				}
			}
		}
	})
}
