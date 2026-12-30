// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"context"
	"encoding/binary"
	"encoding/json"
	"io"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/abt-nz/it-support/daemon/core/ipc"
	"github.com/abt-nz/it-support/daemon/core/link"
)

// How late the viewer's picture gets on a slow line: the real Manager and the real flow-control window, a scripted
// helper, and a model of the socket and of the relay on the clock of the bubble.
//
// These tests assert TODAY'S FAULTS on purpose: the lag has no limit worth the name, and dropped tiles leave a picture
// made of old and new parts. The fix turns the assertions round.
//
// Nothing here sleeps or blocks while it holds a mutex (a bubble cannot wait on one); the line is held by a channel.

// ---- the helper ----

const (
	modelFPS      = 15
	modelTileSize = 2500
)

// frameHelper captures modelFPS frames a second of `tiles` tiles each: the first frame of a stream is a full picture,
// the others are differences. Every tile carries the frame number and the capture time behind the JPEG marker.
type frameHelper struct {
	tiles   int
	in      chan ipc.Frame
	closed  chan struct{}
	once    sync.Once
	started chan struct{} // cap 1: a stream_start arrived
	full    atomic.Bool   // the next frame is a full picture
}

func newFrameHelper(tiles int) *frameHelper {
	return &frameHelper{tiles: tiles, in: make(chan ipc.Frame, 64), closed: make(chan struct{}), started: make(chan struct{}, 1)}
}

func (h *frameHelper) PID() int          { return 2000 }
func (h *frameHelper) OSSession() uint32 { return 1 }

func (h *frameHelper) put(f ipc.Frame) {
	select {
	case h.in <- f:
	case <-h.closed:
	}
}

func (h *frameHelper) push(v any) {
	b, _ := json.Marshal(v)
	h.put(ipc.Frame{Kind: ipc.KindJSON, Payload: b})
}

func (h *frameHelper) Send(v any) error {
	select {
	case <-h.closed:
		return io.ErrClosedPipe
	default:
	}
	b, _ := json.Marshal(v)
	var m map[string]any
	_ = json.Unmarshal(b, &m)
	switch m["t"] {
	case "consent_request":
		go h.push(map[string]any{"t": "consent_result", "result": "granted"})
	case "indicator_show":
		go h.push(map[string]any{"t": "indicator_state", "shown": true})
	case "stream_start":
		if m["keyframe"] != false {
			h.full.Store(true)
		}
		select {
		case h.started <- struct{}{}:
		default:
		}
	}
	return nil
}

func (h *frameHelper) Recv() (ipc.Frame, error) {
	select {
	case f := <-h.in:
		return f, nil
	case <-h.closed:
		return ipc.Frame{}, io.EOF
	}
}

func (h *frameHelper) Close() error {
	h.once.Do(func() { close(h.closed) })
	return nil
}

func (h *frameHelper) capture() {
	select {
	case <-h.started:
	case <-h.closed:
		return
	}
	tick := time.NewTicker(time.Second / modelFPS)
	defer tick.Stop()
	for n := uint32(1); ; n++ {
		var flags byte
		if h.full.Swap(false) {
			flags = link.TileFlagKeyframe
		}
		now := time.Now().UnixNano()
		for i := range h.tiles {
			jpeg := make([]byte, modelTileSize-link.TileHeaderLen)
			jpeg[0], jpeg[1] = 0xff, 0xd8
			binary.BigEndian.PutUint32(jpeg[2:6], n)
			binary.BigEndian.PutUint64(jpeg[6:14], uint64(now))
			f := flags
			if i == h.tiles-1 {
				f |= link.TileFlagEndOfFrame
			}
			h.put(ipc.Frame{Kind: ipc.KindTile, Payload: link.EncodeTile(link.Tile{Flags: f, W: 64, H: 64, ScreenW: 1920, ScreenH: 1080, JPEG: jpeg})})
		}
		select {
		case <-tick.C:
		case <-h.closed:
			return
		}
	}
}

type frameLauncher struct {
	tiles int
}

func (l *frameLauncher) UserPresent() bool { return true }

func (l *frameLauncher) Launch(ctx context.Context, sessionID string) (Helper, error) {
	h := newFrameHelper(l.tiles)
	h.push(map[string]any{"t": "hello", "pid": h.PID(), "session_id": sessionID, "desktop": "default",
		"monitors": []map[string]any{{"i": 0, "x": 0, "y": 0, "w": 1920, "h": 1080, "primary": true}}})
	go h.capture()
	return h, nil
}

// ---- the relay's side ----

// picture is what the viewer has: built from the tiles in the order they arrive.
type picture struct {
	tiles int // of one frame

	mu       sync.Mutex
	cur      uint32 // the frame that is arriving
	got      int    // its tiles so far
	full     bool
	last     uint32    // the last complete frame
	captured time.Time // when it was captured
	whole    bool      // every difference followed its predecessor or a full picture
	brokenAt time.Time // the first time it was not whole
}

func (p *picture) brokeLocked() {
	p.whole = false
	if p.brokenAt.IsZero() {
		p.brokenAt = time.Now()
	}
}

func (p *picture) take(tile link.Tile) {
	n := binary.BigEndian.Uint32(tile.JPEG[2:6])
	captured := time.Unix(0, int64(binary.BigEndian.Uint64(tile.JPEG[6:14])))
	p.mu.Lock()
	defer p.mu.Unlock()
	if n != p.cur {
		if p.cur != 0 && p.got < p.tiles {
			p.brokeLocked() // the frame before never got all its tiles
		}
		p.cur, p.got, p.full = n, 0, tile.Keyframe()
		if !p.full && (p.last != n-1 || !p.whole) {
			p.brokeLocked()
		}
	}
	p.got++
	if p.got == p.tiles {
		p.last, p.captured = n, captured
		if p.full {
			p.whole = true
		}
	}
}

// age is how old the content of the last complete frame is now.
func (p *picture) age(t *testing.T) time.Duration {
	t.Helper()
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.captured.IsZero() {
		t.Fatal("no complete frame reached the relay")
	}
	return time.Since(p.captured)
}

func (p *picture) state() (brokenAt time.Time, complete uint32) {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.brokenAt, p.last
}

// ---- the line ----

type lineArrival struct {
	at    time.Time
	seq   uint32
	frame []byte
}

type lineAck struct {
	at  time.Time
	seq uint32
}

// lineUp is the Uplink: the real flow-control window in front of a line of `rate` bytes per second (0: no limit). The
// first sockBuf bytes that wait are taken at once, as the OS buffer does. Acks come ackDelay after a frame arrived.
type lineUp struct {
	*fakeUp // keeps the JSON messages

	win      *link.ScreenWindow
	rate     int
	sockBuf  int
	ackDelay time.Duration

	ctx    context.Context
	cancel context.CancelFunc
	line   chan struct{} // cap 1: held while a tile is written

	fmu    sync.Mutex
	freeAt time.Time // when the line has sent all it was given

	arrivals chan lineArrival
	acks     chan lineAck
	pic      *picture
}

func newLineUp(tiles, rate, sockBuf int, ackDelay time.Duration) *lineUp {
	ctx, cancel := context.WithCancel(context.Background())
	u := &lineUp{fakeUp: newFakeUp(), win: link.NewScreenWindow(), rate: rate, sockBuf: sockBuf, ackDelay: ackDelay, ctx: ctx, cancel: cancel,
		line: make(chan struct{}, 1), arrivals: make(chan lineArrival, 1<<14), acks: make(chan lineAck, 1<<14), pic: &picture{tiles: tiles}}
	go u.relay()
	go u.acker()
	return u
}

// reserve puts n bytes on the line and says when the last of them arrives.
func (u *lineUp) reserve(n int) time.Time {
	u.fmu.Lock()
	defer u.fmu.Unlock()
	if now := time.Now(); u.freeAt.Before(now) {
		u.freeAt = now
	}
	if u.rate > 0 {
		u.freeAt = u.freeAt.Add(time.Duration(n) * time.Second / time.Duration(u.rate))
	}
	return u.freeAt
}

// wait sleeps until `at`; false when the line was shut.
func (u *lineUp) wait(at time.Time) bool {
	d := time.Until(at)
	if d <= 0 {
		return u.ctx.Err() == nil
	}
	select {
	case <-time.After(d):
		return true
	case <-u.ctx.Done():
		return false
	}
}

// Send shares the line with the tiles but does not wait for it: the service may hold a mutex here.
func (u *lineUp) Send(v any) error {
	if b, err := json.Marshal(v); err == nil {
		u.reserve(len(b))
	}
	return u.fakeUp.Send(v)
}

func (u *lineUp) SendBinary(f []byte) error {
	if len(f) < link.TileHeaderLen || f[0] != link.FrameScreenTile {
		u.reserve(len(f))
		return nil
	}
	select {
	case u.line <- struct{}{}:
	case <-u.ctx.Done():
		return link.ErrNotConnected
	}
	defer func() { <-u.line }()
	stream := f[3]
	seq, err := u.win.Acquire(u.ctx, stream)
	if err != nil {
		return err
	}
	binary.BigEndian.PutUint32(f[4:8], seq)
	at := u.reserve(len(f))
	var buffered time.Duration
	if u.rate > 0 {
		buffered = time.Duration(u.sockBuf) * time.Second / time.Duration(u.rate)
	}
	if !u.wait(at.Add(-buffered)) {
		return link.ErrNotConnected
	}
	u.win.Sent(stream, seq, len(f), f[1]&link.TileFlagEndOfFrame != 0)
	select {
	case u.arrivals <- lineArrival{at: at, seq: seq, frame: append([]byte(nil), f...)}:
	case <-u.ctx.Done():
		return link.ErrNotConnected
	}
	return nil
}

func (u *lineUp) ResetScreenWindow() { u.win.ResetAll() }

func (u *lineUp) ScreenStats(stream byte) link.ScreenStats { return u.win.Stats(stream) }

func (u *lineUp) relay() {
	for {
		select {
		case <-u.ctx.Done():
			return
		case a := <-u.arrivals:
			if !u.wait(a.at) {
				return
			}
			tile, err := link.DecodeTile(a.frame)
			if err != nil {
				continue
			}
			u.pic.take(tile)
			if tile.EndOfFrame() {
				select {
				case u.acks <- lineAck{at: time.Now().Add(u.ackDelay), seq: a.seq}:
				case <-u.ctx.Done():
					return
				}
			}
		}
	}
}

func (u *lineUp) acker() {
	for {
		select {
		case <-u.ctx.Done():
			return
		case a := <-u.acks:
			if !u.wait(a.at) {
				return
			}
			u.win.Ack(a.seq)
		}
	}
}

func (u *lineUp) shut() {
	u.cancel()
	u.win.Close()
}

// ---- the tests ----

// startSlow opens session s_1 on the line and asks for its stream. It must be called inside a bubble.
func startSlow(t *testing.T, up *lineUp, tiles int) (*Manager, *logLines) {
	t.Helper()
	logs := newLogLines(t)
	m := New(up, &frameLauncher{tiles: tiles}, DefaultTimeouts, logs.logf)
	t.Cleanup(func() {
		m.OnDisconnected(nil)
		up.shut()
		m.Close()
		m.teardown.Wait()
		time.Sleep(time.Minute)
		synctest.Wait()
	})
	m.OnMessage(startMsg(t, "r1", "s_1", "ask"))
	if res := up.waitRes(t, "r1"); res["ok"] != true {
		t.Fatalf("start: %v", res)
	}
	m.OnMessage(streamMsg(t, "s_1", 0))
	return m, logs
}

// lagKeepsGrowing checks the content age over a minute and that the log saw it with a queue near half its capacity.
func lagKeepsGrowing(t *testing.T, up *lineUp, logs *logLines) {
	t.Helper()
	start := time.Now()
	sleepUntil(start.Add(20 * time.Second))
	at20 := up.pic.age(t)
	sleepUntil(start.Add(40 * time.Second))
	at40 := up.pic.age(t)
	sleepUntil(start.Add(60 * time.Second))
	at60 := up.pic.age(t)
	t.Logf("content age after 20, 40 and 60 s: %v, %v, %v", at20, at40, at60)
	if at40 < at20+5*time.Second {
		t.Errorf("the lag did not grow between 20 s (%v) and 40 s (%v)", at20, at40)
	}
	if at40 <= 20*time.Second || at60 <= 20*time.Second {
		t.Errorf("content age %v after 40 s and %v after 60 s, want more than 20 s", at40, at60)
	}
	late := logs.with("session s_1: picture late: ")
	if len(late) == 0 {
		t.Fatal("no `picture late` line")
	}
	most := 0
	for _, line := range late {
		most = max(most, lineQueueTiles(t, line))
	}
	// Less than half while the gate waits for a full picture. It decides at a frame start, so above half there are at
	// most that whole frame and the tile being sent.
	if most < 1850 || most > tileQueueCap/2+up.pic.tiles+1 {
		t.Errorf("the longest queue in the late lines is %d tiles, want about %d", most, tileQueueCap/2)
	}
}

func TestSlowLineLagGrowsWithoutALimit(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		const tiles = 40 // 100 kB a frame
		up := newLineUp(tiles, 125_000, 64<<10, 50*time.Millisecond)
		_, logs := startSlow(t, up, tiles)
		lagKeepsGrowing(t, up, logs)
	})
}

func TestSlowAcksOnAFastLineLagTheSameWay(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		// Small frames: the queue is bounded in TILES, and every restart for dropped tiles lets MaxUnackedFrames more
		// frames go, so with large frames that bound alone keeps the lag to a few seconds.
		const tiles = 4
		up := newLineUp(tiles, 0, 0, 3*time.Second)
		_, logs := startSlow(t, up, tiles)
		lagKeepsGrowing(t, up, logs)
		late := logs.with("session s_1: picture late: ")
		last := late[len(late)-1]
		if wait, write := lineDuration(t, last, "ack_wait"), lineDuration(t, last, "writing"); wait < 3*time.Second || write > 100*time.Millisecond {
			t.Errorf("ack_wait %v and writing %v: the time went into waiting for acks: %q", wait, write, last)
		}
	})
}

func TestDroppedFramesLeaveAMixedPicture(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		const tiles = 40
		up := newLineUp(tiles, 125_000, 0, 50*time.Millisecond)
		m, _ := startSlow(t, up, tiles)
		start := time.Now()
		sleepUntil(start.Add(3 * time.Second))
		if at, complete := up.pic.state(); !at.IsZero() || complete == 0 {
			t.Fatalf("before the queue is full: broken at %v, last complete frame %d", at, complete)
		}
		// what was queued before the first drop takes about 41 s to arrive
		sleepUntil(start.Add(60 * time.Second))
		if c := picCounts(t, m, "s_1"); c.dropped == 0 {
			t.Fatalf("nothing was dropped: %+v", c)
		}
		if at, _ := up.pic.state(); at.IsZero() {
			t.Error("the picture stayed whole after tiles were dropped: the fault is gone")
		}
	})
}
