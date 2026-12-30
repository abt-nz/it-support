// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"context"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"io"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/abt-nz/it-support/daemon/core/ipc"
	"github.com/abt-nz/it-support/daemon/core/link"
)

// The viewer's picture stays fresh on a slow line: the real Manager and the real flow-control window, a scripted
// helper, and a model of the socket and of the relay on the clock of the bubble.
//
// Two numbers are checked. The LAG of a frame is the time from its capture to its arrival whole. The AGE of what the
// viewer shows is the time since the capture of the last whole frame; it also holds the transfer of the frame that
// follows.
//
// Nothing here sleeps or blocks while it holds a mutex (a bubble cannot wait on one); the line is held by a channel.

// ---- the helper ----

const (
	modelFPS      = 15
	modelTileSize = 2500
	modelBackstop = 60 * time.Second
)

// frameHelper captures at most modelFPS frames a second of `tiles` tiles each: the first frame of a stream is a full
// picture, the others are differences. A `paced` stream captures only when the frame before has left (`frame_left`);
// an old helper knows nothing of this and runs free. Every tile carries the frame number, the capture time and the
// tiles of its frame behind the JPEG marker.
type frameHelper struct {
	tiles     int
	fullTiles int // of a full picture; 0: as `tiles`
	old       bool
	onAsk     func() // a stream_start that asks for a full picture
	in        chan ipc.Frame
	closed    chan struct{}
	once      sync.Once
	started   chan struct{} // cap 1: a stream_start arrived
	freed     chan struct{} // cap 1: the capture may go on
	full      atomic.Bool   // the next frame is a full picture

	mu             sync.Mutex
	paced, waiting bool
	waitSeq        uint32 // of the last tile of the frame that is waited for
	since          time.Time
}

func newFrameHelper(tiles int, old bool) *frameHelper {
	return &frameHelper{tiles: tiles, old: old, in: make(chan ipc.Frame, 64), closed: make(chan struct{}),
		started: make(chan struct{}, 1), freed: make(chan struct{}, 1)}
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

func signal(c chan struct{}) {
	select {
	case c <- struct{}{}:
	default:
	}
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
		key := m["keyframe"] != false
		h.mu.Lock()
		h.paced = !h.old && m["paced"] == true
		if key {
			h.waiting = false // a new stream starts free
		}
		h.mu.Unlock()
		if key {
			if h.onAsk != nil {
				h.onAsk()
			}
			h.full.Store(true)
		}
		signal(h.started)
		signal(h.freed)
	case "frame_left":
		seq, _ := m["seq"].(float64)
		h.mu.Lock()
		if h.waiting && int32(uint32(seq)-h.waitSeq) >= 0 {
			h.waiting = false
		}
		h.mu.Unlock()
		signal(h.freed)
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

func (h *frameHelper) blocked(now time.Time) bool {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.paced && h.waiting && now.Sub(h.since) <= modelBackstop
}

func (h *frameHelper) capture() {
	select {
	case <-h.started:
	case <-h.closed:
		return
	}
	const interval = time.Second / modelFPS
	tick := time.NewTicker(interval)
	defer tick.Stop()
	var last time.Time
	var n, seq uint32
	for {
		if now := time.Now(); (last.IsZero() || now.Sub(last) >= interval) && !h.blocked(now) {
			last = now
			n++
			var flags byte
			count := h.tiles
			if h.full.Swap(false) {
				flags = link.TileFlagKeyframe
				if h.fullTiles > 0 {
					count = h.fullTiles
				}
			}
			h.mu.Lock()
			h.waiting, h.waitSeq, h.since = h.paced, seq+uint32(count), now
			h.mu.Unlock()
			for i := range count {
				jpeg := make([]byte, modelTileSize-link.TileHeaderLen)
				jpeg[0], jpeg[1] = 0xff, 0xd8
				binary.BigEndian.PutUint32(jpeg[2:6], n)
				binary.BigEndian.PutUint64(jpeg[6:14], uint64(now.UnixNano()))
				binary.BigEndian.PutUint16(jpeg[14:16], uint16(count))
				f := flags
				if i == count-1 {
					f |= link.TileFlagEndOfFrame
				}
				seq++
				h.put(ipc.Frame{Kind: ipc.KindTile, Payload: link.EncodeTile(link.Tile{Flags: f, Seq: seq, X: uint16(i % 30 * 64),
					Y: uint16(i / 30 * 64), W: 64, H: 64, ScreenW: 1920, ScreenH: 1080, JPEG: jpeg})})
			}
		}
		select {
		case <-tick.C:
		case <-h.freed:
		case <-h.closed:
			return
		}
	}
}

// startModel says hello for a launched helper and lets it capture.
func startModel(h *frameHelper, sessionID string) Helper {
	h.push(map[string]any{"t": "hello", "pid": h.PID(), "session_id": sessionID, "desktop": "default",
		"monitors": []map[string]any{{"i": 0, "x": 0, "y": 0, "w": 1920, "h": 1080, "primary": true}}})
	go h.capture()
	return h
}

type frameLauncher struct {
	tiles     int
	fullTiles int // of a full picture; 0: as `tiles`
	old       bool
	up        *lineUp
}

func (l *frameLauncher) UserPresent() bool { return true }

func (l *frameLauncher) Launch(ctx context.Context, sessionID string) (Helper, error) {
	h := newFrameHelper(l.tiles, l.old)
	h.fullTiles = l.fullTiles
	h.onAsk = func() { l.up.asked(0) }
	return startModel(h, sessionID), nil
}

// frameTL is parTL with a model helper in each Windows session.
type frameTL struct {
	*parTL
	tiles map[uint32]int // by Windows session
}

func (l *frameTL) Launch(ctx context.Context, id string) (Helper, error) {
	return l.LaunchIn(ctx, id, 2)
}

func (l *frameTL) LaunchIn(_ context.Context, id string, win uint32) (Helper, error) {
	return startModel(newFrameHelper(l.tiles[win], false), id), nil
}

// ---- the relay's side ----

// picture is what the viewer has of one session: built from the tiles in the order they arrive.
type picture struct {
	mu       sync.Mutex
	cur      uint32 // the frame that is arriving
	got      int    // its tiles so far
	need     int    // its tiles in all
	full     bool
	last     uint32        // the last complete frame
	captured time.Time     // when it was captured
	whole    bool          // every difference followed its predecessor or a full picture
	brokenAt time.Time     // the first time it was not whole
	complete int           // frames that arrived whole
	fulls    int           // full pictures among them
	maxLag   time.Duration // the longest time from a capture to the arrival of that frame whole
	lagPeak  time.Duration // the same since the last takeLag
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
		if p.cur != 0 && p.got < p.need {
			p.brokeLocked() // the frame before never got all its tiles
		}
		p.cur, p.got, p.need, p.full = n, 0, int(binary.BigEndian.Uint16(tile.JPEG[14:16])), tile.Keyframe()
		if !p.full && (p.last != n-1 || !p.whole) {
			p.brokeLocked()
		}
	}
	p.got++
	if p.got == p.need {
		p.last, p.captured = n, captured
		p.complete++
		p.maxLag = max(p.maxLag, time.Since(captured))
		p.lagPeak = max(p.lagPeak, time.Since(captured))
		if p.full {
			p.whole = true
			p.fulls++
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

// takeLag is the longest lag since the call before.
func (p *picture) takeLag() time.Duration {
	p.mu.Lock()
	defer p.mu.Unlock()
	lag := p.lagPeak
	p.lagPeak = 0
	return lag
}

type pictureState struct {
	complete, fulls int
	brokenAt        time.Time
	maxLag          time.Duration
}

func (p *picture) state() pictureState {
	p.mu.Lock()
	defer p.mu.Unlock()
	return pictureState{p.complete, p.fulls, p.brokenAt, p.maxLag}
}

// ---- the line ----

// lineMark is when the last byte of one write arrives; setRate moves it while it is under way. Under lineUp.fmu.
type lineMark struct{ at time.Time }

type lineArrival struct {
	mark  *lineMark
	seq   uint32
	frame []byte
}

type lineAck struct {
	at     time.Time
	seq    uint32
	stream byte
}

type lateReport struct {
	at      time.Time
	sid     string
	age     time.Duration
	dropped uint64
}

// lineUp is the Uplink: the real flow-control window in front of a line of `rate` bytes per second (0: no limit). The
// first sockBuf bytes that wait are taken at once, as the OS buffer does. Acks come ackDelay after a frame arrived,
// with `bunch` set only on its multiples. setRate changes the rate, also for what is under way.
type lineUp struct {
	*fakeUp // keeps the JSON messages

	win      *link.ScreenWindow
	rate     int
	sockBuf  int
	ackDelay time.Duration
	bunch    time.Duration // acks leave together, at multiples of it since `began`; 0: each on its own
	began    time.Time

	ctx    context.Context
	cancel context.CancelFunc
	line   chan struct{} // cap 1: held while a tile is written

	fmu        sync.Mutex
	freeAt     time.Time     // when the line has sent all it was given
	marks      []*lineMark   // the writes that are under way
	changed    chan struct{} // closed when the rate changes
	open       map[byte]bool // a frame of the stream is being written
	pics       map[byte]*picture
	muted      map[byte]bool // no acks for these streams
	stallUntil time.Time     // no ack before it
	asks       map[byte]int  // full pictures asked of the helper
	twice      int           // times one was asked for while the one before had not arrived
	reports    []lateReport

	arrivals chan lineArrival
	acks     chan lineAck
}

var _ ScreenUplink = (*lineUp)(nil)

func newLineUp(rate, sockBuf int, ackDelay time.Duration) *lineUp {
	ctx, cancel := context.WithCancel(context.Background())
	u := &lineUp{fakeUp: newFakeUp(), win: link.NewScreenWindow(), rate: rate, sockBuf: sockBuf, ackDelay: ackDelay, ctx: ctx, cancel: cancel,
		began: time.Now(), changed: make(chan struct{}),
		line: make(chan struct{}, 1), open: map[byte]bool{}, pics: map[byte]*picture{}, muted: map[byte]bool{}, asks: map[byte]int{},
		arrivals: make(chan lineArrival, 1<<14), acks: make(chan lineAck, 1<<14)}
	go u.relay()
	go u.acker()
	return u
}

func (u *lineUp) pic(stream byte) *picture {
	u.fmu.Lock()
	defer u.fmu.Unlock()
	if u.pics[stream] == nil {
		u.pics[stream] = &picture{}
	}
	return u.pics[stream]
}

func (u *lineUp) asked(stream byte) {
	fulls := u.pic(stream).state().fulls
	u.fmu.Lock()
	defer u.fmu.Unlock()
	if u.asks[stream] > fulls {
		u.twice++
	}
	u.asks[stream]++
}

func (u *lineUp) asksOf(stream byte) (asks, twice int) {
	u.fmu.Lock()
	defer u.fmu.Unlock()
	return u.asks[stream], u.twice
}

// stall holds every ack back for d.
func (u *lineUp) stall(d time.Duration) {
	u.fmu.Lock()
	defer u.fmu.Unlock()
	u.stallUntil = time.Now().Add(d)
}

// mute ends the acks of one stream.
func (u *lineUp) mute(stream byte) {
	u.fmu.Lock()
	defer u.fmu.Unlock()
	u.muted[stream] = true
}

func (u *lineUp) lates() []lateReport {
	u.fmu.Lock()
	defer u.fmu.Unlock()
	return append([]lateReport(nil), u.reports...)
}

// reserve puts n bytes on the line; the mark says when the last of them arrives.
func (u *lineUp) reserve(n int) *lineMark {
	u.fmu.Lock()
	defer u.fmu.Unlock()
	now := time.Now()
	if u.freeAt.Before(now) {
		u.freeAt = now
	}
	if u.rate > 0 {
		u.freeAt = u.freeAt.Add(time.Duration(n) * time.Second / time.Duration(u.rate))
	}
	u.marks = slices.DeleteFunc(u.marks, func(m *lineMark) bool { return !m.at.After(now) })
	m := &lineMark{at: u.freeAt}
	u.marks = append(u.marks, m)
	return m
}

// setRate changes the rate of the line, also for the bytes that are under way. 0: no limit. The line is busy without a
// gap from now to freeAt, so every time to come scales with the old rate over the new one.
func (u *lineUp) setRate(rate int) {
	u.fmu.Lock()
	defer u.fmu.Unlock()
	now := time.Now()
	move := func(at time.Time) time.Time {
		left := at.Sub(now)
		if left <= 0 {
			return at
		}
		if rate == 0 {
			return now
		}
		return now.Add(time.Duration(float64(left) * float64(u.rate) / float64(rate)))
	}
	for _, m := range u.marks {
		m.at = move(m.at)
	}
	u.freeAt, u.rate = move(u.freeAt), rate
	close(u.changed)
	u.changed = make(chan struct{})
}

// waitMark sleeps until all but the last `ahead` bytes before m have arrived; false when the line was shut.
func (u *lineUp) waitMark(m *lineMark, ahead int) bool {
	for {
		u.fmu.Lock()
		at, changed := m.at, u.changed
		if u.rate > 0 {
			at = at.Add(-onLine(ahead, u.rate))
		}
		u.fmu.Unlock()
		d := time.Until(at)
		if d <= 0 {
			return u.ctx.Err() == nil
		}
		select {
		case <-time.After(d):
		case <-changed:
		case <-u.ctx.Done():
			return false
		}
	}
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
		var m struct {
			T         string `json:"t"`
			SessionID string `json:"session_id"`
			AgeMS     int64  `json:"age_ms"`
			Dropped   uint64 `json:"dropped"`
		}
		if json.Unmarshal(b, &m) == nil && m.T == "picture_late" {
			u.fmu.Lock()
			u.reports = append(u.reports, lateReport{time.Now(), m.SessionID, time.Duration(m.AgeMS) * time.Millisecond, m.Dropped})
			u.fmu.Unlock()
		}
	}
	return u.fakeUp.Send(v)
}

// SendBinary is the real link's: the wait for a place in the window comes before the line is taken.
func (u *lineUp) SendBinary(f []byte) error {
	if len(f) < link.TileHeaderLen || f[0] != link.FrameScreenTile {
		u.reserve(len(f))
		return nil
	}
	stream := f[3]
	u.fmu.Lock()
	open := u.open[stream]
	u.fmu.Unlock()
	if !open {
		if err := u.win.WaitFrame(u.ctx, stream); err != nil {
			return err
		}
	}
	select {
	case u.line <- struct{}{}:
	case <-u.ctx.Done():
		return link.ErrNotConnected
	}
	defer func() { <-u.line }()
	seq := u.win.Assign(stream)
	binary.BigEndian.PutUint32(f[4:8], seq)
	mark := u.reserve(len(f))
	if !u.waitMark(mark, u.sockBuf) {
		return link.ErrNotConnected
	}
	eof := f[1]&link.TileFlagEndOfFrame != 0
	u.win.Sent(stream, seq, len(f), eof)
	u.fmu.Lock()
	u.open[stream] = !eof
	u.fmu.Unlock()
	select {
	case u.arrivals <- lineArrival{mark: mark, seq: seq, frame: append([]byte(nil), f...)}:
	case <-u.ctx.Done():
		return link.ErrNotConnected
	}
	return nil
}

func (u *lineUp) WaitScreen(ctx context.Context, stream byte) error {
	return u.win.WaitFrame(ctx, stream)
}

func (u *lineUp) ResetScreen(stream byte) {
	u.fmu.Lock()
	delete(u.open, stream)
	u.fmu.Unlock()
	u.win.Reset(stream)
}

func (u *lineUp) ResetScreenWindow() {
	u.fmu.Lock()
	clear(u.open)
	u.fmu.Unlock()
	u.win.ResetAll()
}

func (u *lineUp) ScreenStats(stream byte) link.ScreenStats { return u.win.Stats(stream) }
func (u *lineUp) AckPeak(stream byte) time.Duration        { return u.win.AckPeak(stream) }

func (u *lineUp) relay() {
	for {
		select {
		case <-u.ctx.Done():
			return
		case a := <-u.arrivals:
			if !u.waitMark(a.mark, 0) {
				return
			}
			tile, err := link.DecodeTile(a.frame)
			if err != nil {
				continue
			}
			u.pic(tile.Stream).take(tile)
			if tile.EndOfFrame() {
				at := time.Now().Add(u.ackDelay)
				if u.bunch > 0 {
					at = u.began.Add((at.Sub(u.began) + u.bunch - 1) / u.bunch * u.bunch)
				}
				select {
				case u.acks <- lineAck{at: at, seq: a.seq, stream: tile.Stream}:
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
			u.fmu.Lock()
			until, muted := u.stallUntil, u.muted[a.stream]
			u.fmu.Unlock()
			if !u.wait(until) {
				return
			}
			if !muted {
				u.win.Ack(a.seq)
			}
		}
	}
}

func (u *lineUp) shut() {
	u.cancel()
	u.win.Close()
}

// ---- the tests ----

// The model itself: a rate that changes moves what is under way, and wakes whoever waits for it.
func TestLineModelSlowsWhatIsUnderWay(t *testing.T) {
	// run writes 100 000 bytes on a line of 1 MB/s, slows it to 100 kB/s at 50 ms, lets `then` happen and says when
	// the whole write and all but its last 20 000 bytes had arrived.
	run := func(t *testing.T, then func(up *lineUp), whole, part time.Duration) {
		synctest.Test(t, func(t *testing.T) {
			up := newLineUp(1_000_000, 0, 0)
			defer up.shut()
			start := time.Now()
			mark := up.reserve(100_000)
			arrives := func(ahead int) <-chan time.Duration {
				done := make(chan time.Duration, 1)
				go func() {
					if up.waitMark(mark, ahead) {
						done <- time.Since(start)
					}
				}()
				return done
			}
			all, most := arrives(0), arrives(20_000)
			synctest.Wait()
			time.Sleep(50 * time.Millisecond)
			up.setRate(100_000)
			then(up)
			if got := <-most; got != part {
				t.Errorf("all but 20 000 bytes arrived at %v, want %v", got, part)
			}
			if got := <-all; got != whole {
				t.Errorf("the write arrived at %v, want %v", got, whole)
			}
		})
	}
	t.Run("slower", func(t *testing.T) {
		run(t, func(*lineUp) {}, 550*time.Millisecond, 350*time.Millisecond)
	})
	t.Run("then no limit", func(t *testing.T) {
		run(t, func(up *lineUp) {
			time.Sleep(50 * time.Millisecond)
			up.setRate(0)
		}, 100*time.Millisecond, 100*time.Millisecond)
	})
}

// slowManager is a manager on the line, taken down with the test. It must be called inside a bubble.
func slowManager(t *testing.T, up *lineUp, l Launcher) (*Manager, *logLines) {
	t.Helper()
	logs := newLogLines(t)
	m := New(up, l, DefaultTimeouts, logs.logf)
	t.Cleanup(func() {
		m.OnDisconnected(nil)
		up.shut()
		m.Close()
		m.teardown.Wait()
		time.Sleep(time.Minute)
		synctest.Wait()
	})
	return m, logs
}

// startSlow opens session s_1 on the line and asks for its stream.
func startSlow(t *testing.T, up *lineUp, tiles int, old bool) *Manager {
	t.Helper()
	m, _ := startSlowLogged(t, up, tiles, old)
	return m
}

// startSlowLogged is startSlow with the lines of the service log.
func startSlowLogged(t *testing.T, up *lineUp, tiles int, old bool) (*Manager, *logLines) {
	t.Helper()
	m, logs := slowManager(t, up, &frameLauncher{tiles: tiles, old: old, up: up})
	m.OnMessage(startMsg(t, "r1", "s_1", "ask"))
	if res := up.waitRes(t, "r1"); res["ok"] != true {
		t.Fatalf("start: %v", res)
	}
	m.OnMessage(streamMsg(t, "s_1", 0))
	return m, logs
}

// watchAge looks at what the viewer shows every 100 ms between from and to and gives the oldest it saw.
func watchAge(t *testing.T, p *picture, from, to time.Time) time.Duration {
	t.Helper()
	var oldest time.Duration
	for at := from; !at.After(to); at = at.Add(100 * time.Millisecond) {
		sleepUntil(at)
		oldest = max(oldest, p.age(t))
	}
	return oldest
}

// onLine is the time n bytes take at rate.
func onLine(n, rate int) time.Duration {
	return time.Duration(n) * time.Second / time.Duration(rate)
}

func wantWhole(t *testing.T, st pictureState) {
	t.Helper()
	if !st.brokenAt.IsZero() {
		t.Errorf("the picture was not whole at %v", st.brokenAt)
	}
}

func TestSlowLineStaysFresh(t *testing.T) {
	const tiles = 40 // 100 kB a frame
	const frame = tiles * modelTileSize
	for _, rate := range []int{125_000, 32_000} {
		for _, sockBuf := range []int{0, 1 << 20} {
			t.Run(fmt.Sprintf("%d B/s, buffer %d", rate, sockBuf), func(t *testing.T) {
				synctest.Test(t, func(t *testing.T) {
					up := newLineUp(rate, sockBuf, 50*time.Millisecond)
					m := startSlow(t, up, tiles, false)
					start := time.Now()
					steady := onLine(link.PipelineBytes+2*frame, rate) + 200*time.Millisecond
					if got := watchAge(t, up.pic(0), start.Add(10*time.Second), start.Add(40*time.Second)); got > steady {
						t.Errorf("the viewer showed a picture %v old, want at most %v", got, steady)
					}
					if st, c := up.pic(0).state(), picCounts(t, m, "s_1"); st.fulls != 1 || c.dropped != 0 {
						t.Errorf("%d full pictures and %d tiles dropped: all frames but the first are differences", st.fulls, c.dropped)
					}
					m.OnMessage(streamMsg(t, "s_1", 0)) // somebody asks
					if got := watchAge(t, up.pic(0), start.Add(40*time.Second), start.Add(60*time.Second)); got > steady {
						t.Errorf("after a request: a picture %v old, want at most %v", got, steady)
					}
					st := up.pic(0).state()
					wantWhole(t, st)
					if lim := 3*time.Second + onLine(frame, rate) + 100*time.Millisecond; st.maxLag > lim {
						t.Errorf("a frame arrived %v after its capture, want at most %v", st.maxLag, lim)
					}
					if asks, twice := up.asksOf(0); st.fulls != 2 || asks != 2 || twice != 0 {
						t.Errorf("%d full pictures arrived, %d asked for, %d while one was on its way", st.fulls, asks, twice)
					}
					if least := int(40 * time.Second / (onLine(frame, rate) + 200*time.Millisecond)); st.complete < least {
						t.Errorf("only %d frames in 60 s, want at least %d", st.complete, least)
					}
					if r := up.lates(); len(r) != 0 {
						t.Errorf("reported late: %v", r)
					}
				})
			})
		}
	}
}

// slowAcks runs a line with no limit whose acks take ackDelay: no frame is late, and what the viewer shows is at most
// that old.
func slowAcks(t *testing.T, ackDelay time.Duration, tiles, least int) {
	synctest.Test(t, func(t *testing.T) {
		up := newLineUp(0, 0, ackDelay)
		m := startSlow(t, up, tiles, false)
		start := time.Now()
		if got := watchAge(t, up.pic(0), start.Add(10*time.Second), start.Add(60*time.Second)); got > ackDelay+300*time.Millisecond {
			t.Errorf("the viewer showed a picture %v old with acks after %v", got, ackDelay)
		}
		st := up.pic(0).state()
		wantWhole(t, st)
		if st.maxLag > 100*time.Millisecond || st.fulls != 1 || st.complete < least {
			t.Errorf("lag %v, %d full pictures, %d frames (want at least %d)", st.maxLag, st.fulls, st.complete, least)
		}
		if c := picCounts(t, m, "s_1"); c.dropped != 0 {
			t.Errorf("%d tiles dropped", c.dropped)
		}
		if r := up.lates(); len(r) != 0 {
			t.Errorf("reported late: %v", r)
		}
	})
}

func TestSlowAcksStayFresh(t *testing.T) {
	t.Run("small frames", func(t *testing.T) { slowAcks(t, 3*time.Second, 4, 60) })
	t.Run("large frames", func(t *testing.T) { slowAcks(t, 3*time.Second, 40, 16) })
}

// The longest the relay holds an ack back is 5 s, and an age of just 5 s, as here, is not late; a real held ack takes
// slightly above 5 s and does count. On a slow line a large frame is late by the time it was on the line. The notice
// stands while the picture changes continuously and every frame is late; sparse changes while the relay holds acks, or
// frame times around 5 s, give separate periods.
func TestAcksHeldFiveSeconds(t *testing.T) {
	t.Run("small frames", func(t *testing.T) { slowAcks(t, 5*time.Second, 4, 35) })
	t.Run("large frames", func(t *testing.T) { slowAcks(t, 5*time.Second, 40, 10) })
	for _, rate := range []int{125_000, 32_000} {
		t.Run(fmt.Sprintf("large frames at %d B/s", rate), func(t *testing.T) { heldAcksOnALimitedLine(t, rate) })
	}
}

func heldAcksOnALimitedLine(t *testing.T, rate int) {
	oneStandingNotice(t, rate, 40, 5*time.Second)
}

// Small frames leave at once, so only the ack tells that they are late, and until it comes for a moment only: the
// notice counts every late ack, so it does not end and start again.
func TestLateAcksOfSmallFramesGiveOneNotice(t *testing.T) {
	for _, ackDelay := range []time.Duration{5110 * time.Millisecond, 5270 * time.Millisecond} {
		t.Run(ackDelay.String(), func(t *testing.T) { oneStandingNotice(t, 0, 4, ackDelay) })
	}
}

// oneStandingNotice runs a line on which the picture stays late: one late period, reported from start to end.
func oneStandingNotice(t *testing.T, rate, tiles int, ackDelay time.Duration) {
	synctest.Test(t, func(t *testing.T) {
		up := newLineUp(rate, 0, ackDelay)
		startSlow(t, up, tiles, false)
		start := time.Now()
		sleepUntil(start.Add(150 * time.Second))
		r := up.lates()
		if len(r) == 0 {
			t.Fatal("no report of a picture that is late")
		}
		// no age_ms 0, and never 10 s without a report, after which the relay would end the period itself
		for i, x := range r {
			if x.age <= 5*time.Second || (i > 0 && x.at.Sub(r[i-1].at) >= 10*time.Second) {
				t.Errorf("report %d at %v: %v", i, x.at.Sub(start), x)
			}
		}
		if at := r[len(r)-1].at.Sub(start); at <= 140*time.Second {
			t.Errorf("the last report came at %v", at)
		}
		wantWhole(t, up.pic(0).state())
	})
}

// An old helper captures whatever happens. The service drops what waited too long, asks for a full picture and keeps
// the viewer's picture whole.
func TestFreeRunningHelperOnASlowLine(t *testing.T) {
	const tiles = 40
	const frame = tiles * modelTileSize
	for _, rate := range []int{125_000, 32_000} {
		t.Run(fmt.Sprintf("%d B/s", rate), func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				up := newLineUp(rate, 0, 50*time.Millisecond)
				m := startSlow(t, up, tiles, true)
				start := time.Now()
				lim := 3*time.Second + 2*onLine(frame, rate) + 400*time.Millisecond
				if got := watchAge(t, up.pic(0), start.Add(10*time.Second), start.Add(60*time.Second)); got > lim {
					t.Errorf("the viewer showed a picture %v old, want at most %v", got, lim)
				}
				st := up.pic(0).state()
				wantWhole(t, st)
				if lim := 3*time.Second + onLine(frame, rate) + 100*time.Millisecond; st.maxLag > lim {
					t.Errorf("a frame arrived %v after its capture, want at most %v", st.maxLag, lim)
				}
				asks, twice := up.asksOf(0)
				if asks < 2 || twice != 0 {
					t.Errorf("%d full pictures asked for, %d while one was on its way", asks, twice)
				}
				if c := picCounts(t, m, "s_1"); c.dropped == 0 || c.sent == 0 || c.failed != 0 {
					t.Errorf("counters %+v: tiles are dropped and sent", c)
				}
			})
		})
	}
}

// twoSlow is s_1 with full motion (stream 1) and s_2 with small changes (stream 2) on one line of 125 kB/s.
func twoSlow(t *testing.T) *lineUp {
	t.Helper()
	up := newLineUp(125_000, 0, 50*time.Millisecond)
	m, _ := slowManager(t, up, &frameTL{parTL: newParTL(2), tiles: map[uint32]int{2: 40, 3: 1}})
	parStartOK(t, m, up.fakeUp, "s_1", 2, 1)
	parStartOK(t, m, up.fakeUp, "s_2", 3, 2)
	m.OnMessage(streamMsg(t, "s_1", 0))
	m.OnMessage(streamMsg(t, "s_2", 0))
	return up
}

func TestTwoSessionsOnASlowLine(t *testing.T) {
	check := func(t *testing.T, up *lineUp, start time.Time) {
		t.Helper()
		if got := watchAge(t, up.pic(2), start.Add(5*time.Second), start.Add(30*time.Second)); got > 3*time.Second {
			t.Errorf("small changes beside full motion: %v old", got)
		}
		one, two := up.pic(1).state(), up.pic(2).state()
		if got := watchAge(t, up.pic(2), start.Add(30*time.Second), start.Add(60*time.Second)); got > 3*time.Second {
			t.Errorf("small changes beside full motion: %v old", got)
		}
		st1, st2 := up.pic(1).state(), up.pic(2).state()
		wantWhole(t, st1)
		wantWhole(t, st2)
		if st1.complete-one.complete < 10 || st2.complete-two.complete < 300 {
			t.Errorf("frames in the last 30 s: %d and %d", st1.complete-one.complete, st2.complete-two.complete)
		}
		for _, r := range up.lates() {
			if r.sid != "s_1" {
				t.Errorf("reported late: %v", r)
			}
		}
	}
	t.Run("full motion beside small changes", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			up := twoSlow(t)
			check(t, up, time.Now())
		})
	})
	// acks count for every stream up to them, so the other one's free the muted one: neither waits for the other
	t.Run("the acks of one stop", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			up := twoSlow(t)
			start := time.Now()
			sleepUntil(start.Add(4 * time.Second))
			up.mute(1)
			check(t, up, start)
		})
	})
}

// 12 s without acks: the picture is reported late, then not, and is whole and fresh afterwards.
func TestLineStallsAndRecovers(t *testing.T) {
	for _, c := range []struct {
		name  string
		tiles int
		old   bool
	}{
		{"paced helper", 40, false},
		{"free running helper", 16, true},
	} {
		t.Run(c.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				const rate = 125_000
				up := newLineUp(rate, 0, 50*time.Millisecond)
				m, logs := startSlowLogged(t, up, c.tiles, c.old)
				start := time.Now()
				sleepUntil(start.Add(10 * time.Second))
				up.stall(12 * time.Second)
				sleepUntil(start.Add(13500 * time.Millisecond))
				if r := up.lates(); len(r) != 0 {
					t.Fatalf("reported before it was late: %v", r)
				}
				sleepUntil(start.Add(17 * time.Second))
				if len(up.lates()) == 0 {
					t.Fatal("no report 7 s into the stall")
				}
				frame := c.tiles * modelTileSize
				lim := onLine(link.PipelineBytes+2*frame, rate) + 200*time.Millisecond
				if c.old {
					lim = 3*time.Second + 2*onLine(frame, rate) + 400*time.Millisecond
				}
				sleepUntil(start.Add(30 * time.Second))
				if got := watchAge(t, up.pic(0), start.Add(30*time.Second), start.Add(45*time.Second)); got > lim {
					t.Errorf("after the stall the viewer showed a picture %v old, want at most %v", got, lim)
				}

				r := up.lates()
				if len(r) < 4 {
					t.Fatalf("reports: %v", r)
				}
				last := r[len(r)-1]
				if at := last.at.Sub(start); last.age != 0 || at < 26500*time.Millisecond || at > 29500*time.Millisecond {
					t.Errorf("the last report, at %v, has the age %v: want one 0 about 6 s after the stall", at, last.age)
				}
				var most time.Duration
				for i, x := range r[:len(r)-1] {
					most = max(most, x.age)
					if x.age <= 5*time.Second || x.sid != "s_1" || (i > 0 && x.at.Sub(r[i-1].at) > 3*time.Second) {
						t.Errorf("report %d at %v: %v", i, x.at.Sub(start), x)
					}
				}
				if most < 9*time.Second || most > 15*time.Second {
					t.Errorf("the largest age reported is %v after a stall of 12 s", most)
				}
				st := up.pic(0).state()
				wantWhole(t, st)
				dropped := picCounts(t, m, "s_1").dropped
				if c.old {
					if dropped == 0 || r[len(r)-2].dropped == 0 {
						t.Errorf("%d tiles dropped, reported %d frames", dropped, r[len(r)-2].dropped)
					}
				} else if dropped != 0 || st.fulls != 1 || r[len(r)-2].dropped != 0 {
					t.Errorf("%d tiles dropped, %d full pictures: a paced helper loses nothing", dropped, st.fulls)
				}
				if n := up.win.Stats(0).StallClears; n != 0 {
					t.Errorf("the window was cleared %d times", n)
				}

				// the service log says it too, also when a paced helper leaves nothing queued
				lines, over := logs.with("session s_1: picture late: "), logs.with("session s_1: picture no longer late: ")
				if len(lines) == 0 || len(over) != 1 {
					t.Fatalf("`picture late` %q, `no longer late` %q", lines, over)
				}
				if d := lineDuration(t, lines[0], "late_age"); d <= 5*time.Second {
					t.Errorf("late_age %v in %q", d, lines[0])
				}
				_, largest, _ := strings.Cut(over[0], "largest age ")
				oldest, err := time.ParseDuration(largest)
				if err != nil || oldest < 9*time.Second {
					t.Errorf("the largest age after a stall of 12 s: %q", over[0])
				}
				m.OnMessage(stopMsg(t, "s_1"))
				m.teardown.Wait()
				synctest.Wait()
				closing := logs.with("session s_1: pictures: ")
				if len(closing) != 1 {
					t.Fatalf("closing lines: %q", closing)
				}
				if d := lineDuration(t, closing[0], "late"); d < 5*time.Second || d > 10*time.Second {
					t.Errorf("late %v in %q", d, closing[0])
				}
				if d := lineDuration(t, closing[0], "max_late_age"); d < oldest {
					t.Errorf("max_late_age %v in %q, below that of %q", d, closing[0], over[0])
				}
			})
		})
	}
}

// Holding the helper back costs a fast line nothing: 15 fps of 20 kB frames with a round trip of 60 ms.
func TestFastLineKeepsTheFrameRate(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		up := newLineUp(2_000_000, 0, 50*time.Millisecond)
		startSlow(t, up, 8, false)
		start := time.Now()
		sleepUntil(start.Add(10 * time.Second))
		before := up.pic(0).state().complete
		sleepUntil(start.Add(20 * time.Second))
		st := up.pic(0).state()
		if got := st.complete - before; got < 140 {
			t.Errorf("%d frames in 10 s, want at least 140", got)
		}
		wantWhole(t, st)
		if st.fulls != 1 {
			t.Errorf("%d full pictures", st.fulls)
		}
		if r := up.lates(); len(r) != 0 {
			t.Errorf("reported late: %v", r)
		}
	})
}
