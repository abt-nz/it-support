// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"context"
	"sync"
	"time"
)

// Screen flow control (§A screen_ack), one window per stream (byte 3 of the tile header; 0 without multi_session).
// A frame is the run of SCREEN_TILEs up to and including the one flagged end-of-frame; the relay acks the seq of that
// tile. A new frame of a stream may start when nothing of the stream is unacked, or when fewer than MaxUnackedFrames
// frames are and they hold at most the limit: what the line carries in PipelineTime by the measured rate of acked
// bytes, never under PipelineBytes and never over MaxPipelineBytes. The rate is never read above that of the line, so a
// slow line stays at PipelineBytes and large frames go one at a time there. The limit only shrinks with time, so a
// waiter needs no timer for it. The window gates only at a frame START, so a frame is never split by a wait. Seqs are
// assigned here, one counter per connection, so a respawned helper restarting its own counter cannot confuse the acks,
// and one ack covers the frames of every stream up to it.
const (
	MaxUnackedFrames = 4
	// The bytes of a stream that may be unacked when a new frame starts: PipelineTime of the measured rate, within
	// these bounds.
	PipelineBytes    = 64 << 10
	MaxPipelineBytes = 256 << 10
	PipelineTime     = 500 * time.Millisecond
	// RateMemory is how long a measured rate counts.
	RateMemory = 2 * time.Second
	// LateAck: while the oldest unacked frame was written longer ago than this, the limit is PipelineBytes.
	LateAck = time.Second
	// StallTimeout frees a stream's window when its oldest unacked frame is this old (the relay acks only while
	// a session is active, so a stray frame around a state change must not freeze the stream forever).
	StallTimeout = 15 * time.Second
)

// AckBounds are the upper limits of ScreenStats.Acks; the last bucket has none. The bucket 4.5 s to 6 s is where acks land that the
// relay holds back for its longest time.
var AckBounds = [...]time.Duration{
	100 * time.Millisecond, 250 * time.Millisecond, 500 * time.Millisecond, time.Second, 2 * time.Second,
	4500 * time.Millisecond, 6 * time.Second,
}

// ScreenStats is what the flow-control window has seen of one stream's pictures on one connection.
type ScreenStats struct {
	AckWait, Write           time.Duration              // waiting for a slot, writing to the socket; the one that runs now included
	WrittenBytes, AckedBytes uint64                     // of SCREEN_TILE frames, header included
	Acks                     [len(AckBounds) + 1]uint64 // frames by the time from the end of writing them to their ack
	AckMax                   time.Duration
	Unacked                  int           // frames written and not acked now
	OldestUnacked            time.Duration // since the oldest of them was written
	StallClears              uint64        // times StallTimeout threw away frames of the stream (they are not acks)
	Limit                    int           // bytes that may be unacked when a new frame starts, now
	Rate                     int64         // the measured rate behind it, bytes per second; 0: none
	MaxUnackedBytes          int           // the most that was unacked at once
}

// Sub returns what happened since o: the counters only; Unacked, OldestUnacked, AckMax, Limit, Rate and
// MaxUnackedBytes stay those of s.
func (s ScreenStats) Sub(o ScreenStats) ScreenStats {
	s.AckWait -= o.AckWait
	s.Write -= o.Write
	s.WrittenBytes -= o.WrittenBytes
	s.AckedBytes -= o.AckedBytes
	for i := range s.Acks {
		s.Acks[i] -= o.Acks[i]
	}
	s.StallClears -= o.StallClears
	return s
}

type flight struct {
	seq    uint32
	at     time.Time // the end of writing it
	stream byte
	bytes  int
	first  time.Time // its first tile
	from   time.Time // the start of its rate sample; zero: it gives none
	sample int       // bytes of the stream from there to its end
}

type rateSample struct {
	at   time.Time // of the ack
	rate float64   // bytes per second
}

type streamStats struct {
	ScreenStats               // the counters; the gauges are computed by Stats
	waitFrom    time.Time     // zero: no wait for a slot runs
	writeFrom   time.Time     // zero: no tile is being written
	frameBytes  int           // written tiles of the frame whose end-of-frame tile is not written yet
	open        bool          // a tile of a frame has its seq, the end-of-frame tile is not written yet
	ackPeak     time.Duration // the longest an ack took since AckPeak
	first, from time.Time     // of the open frame: its first tile, the start of its rate sample (see flight)
	before      int           // bytes that were unacked when it began
	rates       []rateSample  // the samples that can still be the largest: falling rates, rising times
}

// addRate notes a sample; the older ones that are not larger can never count again.
func (s *streamStats) addRate(now time.Time, rate float64) {
	s.rate(now) // those too old go, also when nothing reads the rate
	n := len(s.rates)
	for n > 0 && s.rates[n-1].rate <= rate {
		n--
	}
	s.rates = append(s.rates[:n], rateSample{at: now, rate: rate})
}

// rate is the largest sample of the last RateMemory, 0 without one.
func (s *streamStats) rate(now time.Time) float64 {
	for len(s.rates) > 0 && now.Sub(s.rates[0].at) > RateMemory {
		s.rates = s.rates[1:]
	}
	if len(s.rates) == 0 {
		return 0
	}
	return s.rates[0].rate
}

func (s *streamStats) endWait(now time.Time) {
	if !s.waitFrom.IsZero() {
		s.AckWait += now.Sub(s.waitFrom)
		s.waitFrom = time.Time{}
	}
}

func (s *streamStats) endWrite(now time.Time) {
	if !s.writeFrom.IsZero() {
		s.Write += now.Sub(s.writeFrom)
		s.writeFrom = time.Time{}
	}
}

// ScreenWindow is the flow-control window of one connection: the unacked frames and the statistics by stream (byte 3
// of the tile header). Safe for concurrent use; the statistics assume one tile of a stream is between Assign and Sent
// at a time (Link holds tileMu there).
type ScreenWindow struct {
	mu       sync.Mutex
	streams  map[byte]*streamStats
	inflight []flight // of every stream, in the order the frames were written
	seq      uint32
	closed   bool
	wake     chan struct{}
	now      func() time.Time
	stall    time.Duration
}

// NewScreenWindow returns the window of a new connection.
func NewScreenWindow() *ScreenWindow {
	return &ScreenWindow{streams: map[byte]*streamStats{}, wake: make(chan struct{}), now: time.Now, stall: StallTimeout}
}

func (w *ScreenWindow) streamLocked(stream byte) *streamStats {
	st := w.streams[stream]
	if st == nil {
		st = &streamStats{}
		w.streams[stream] = st
	}
	return st
}

// unackedLocked is what stream has in flight: the frames, their bytes, and when the oldest was written.
func (w *ScreenWindow) unackedLocked(stream byte) (frames, bytes int, oldest time.Time) {
	for _, f := range w.inflight {
		if f.stream != stream {
			continue
		}
		if frames == 0 {
			oldest = f.at
		}
		frames++
		bytes += f.bytes
	}
	return frames, bytes, oldest
}

// limitLocked is how many bytes of stream may be unacked when a new frame of it starts.
func (w *ScreenWindow) limitLocked(stream byte, now time.Time) int {
	if frames, _, oldest := w.unackedLocked(stream); frames > 0 && now.Sub(oldest) > LateAck {
		return PipelineBytes
	}
	rate := w.streamLocked(stream).rate(now)
	return max(PipelineBytes, int(min(rate*PipelineTime.Seconds(), MaxPipelineBytes))) // min in float: no overflow
}

// readyLocked reports whether a new frame of stream may start.
func (w *ScreenWindow) readyLocked(stream byte) bool {
	if w.streamLocked(stream).open {
		return false
	}
	frames, bytes, _ := w.unackedLocked(stream)
	return frames == 0 || (frames < MaxUnackedFrames && bytes <= w.limitLocked(stream, w.now()))
}

// expireLocked throws stream's unacked frames away once the oldest is StallTimeout old, and counts that once.
func (w *ScreenWindow) expireLocked(stream byte) {
	frames, _, oldest := w.unackedLocked(stream)
	if frames == 0 || w.now().Sub(oldest) < w.stall {
		return
	}
	w.dropLocked(stream)
	w.streamLocked(stream).StallClears++
	w.broadcastLocked()
}

// dropLocked forgets stream's unacked frames and its measured rate; an open frame gives no sample.
func (w *ScreenWindow) dropLocked(stream byte) {
	keep := w.inflight[:0]
	for _, f := range w.inflight {
		if f.stream != stream {
			keep = append(keep, f)
		}
	}
	w.inflight = keep
	if st := w.streams[stream]; st != nil {
		st.rates, st.from = nil, time.Time{}
	}
}

func (w *ScreenWindow) broadcastLocked() {
	close(w.wake)
	w.wake = make(chan struct{})
}

// WaitFrame blocks until a new frame of stream may start (see ScreenWindow); after StallTimeout without an ack the
// stream's frames are thrown away. ErrNotConnected once the window is closed. The time counts as waiting for an ack.
func (w *ScreenWindow) WaitFrame(ctx context.Context, stream byte) error {
	for {
		w.mu.Lock()
		st := w.streamLocked(stream)
		if w.closed {
			w.mu.Unlock()
			return ErrNotConnected
		}
		if !w.readyLocked(stream) {
			w.expireLocked(stream)
		}
		if w.readyLocked(stream) {
			st.endWait(w.now())
			w.mu.Unlock()
			return nil
		}
		if st.waitFrom.IsZero() {
			st.waitFrom = w.now()
		}
		var stalled <-chan time.Time // nil while only an open frame holds the stream: Sent or Reset wakes it
		var t *time.Timer
		if frames, _, oldest := w.unackedLocked(stream); frames > 0 {
			t = time.NewTimer(w.stall - w.now().Sub(oldest))
			stalled = t.C
		}
		ch := w.wake
		w.mu.Unlock()
		var err error
		select {
		case <-ch:
		case <-stalled:
		case <-ctx.Done():
			err = ctx.Err()
		}
		if t != nil {
			t.Stop()
		}
		if err != nil {
			w.mu.Lock()
			st.endWait(w.now())
			w.mu.Unlock()
			return err
		}
	}
}

// Assign returns the seq for the next tile of stream and marks its frame open. It does not wait: the first tile of a
// frame calls WaitFrame before. The time until Sent counts as writing.
func (w *ScreenWindow) Assign(stream byte) uint32 {
	w.mu.Lock()
	defer w.mu.Unlock()
	st := w.streamLocked(stream)
	now := w.now()
	st.endWait(now)
	st.writeFrom = now
	if !st.open {
		st.open, st.frameBytes = true, 0 // a tile whose Sent came after a Reset may have left bytes
		st.first, st.from, st.before = now, now, 0
		found := false
		for _, f := range w.inflight {
			// One with a zero from was open at a reset or a clearing: its first is from before that, so no sample counts it.
			if f.stream != stream || f.from.IsZero() {
				continue
			}
			if !found {
				st.from, found = f.first, true // of the oldest one
			}
			st.before += f.bytes
		}
	}
	w.seq++
	return w.seq
}

// frameOpen reports whether a frame of stream is open: its next tile goes without a wait.
func (w *ScreenWindow) frameOpen(stream byte) bool {
	w.mu.Lock()
	defer w.mu.Unlock()
	st := w.streams[stream]
	return !w.closed && st != nil && st.open
}

func (w *ScreenWindow) isClosed() bool {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.closed
}

// Acquire is WaitFrame, when the tile starts a new frame, and Assign.
func (w *ScreenWindow) Acquire(ctx context.Context, stream byte) (uint32, error) {
	if !w.frameOpen(stream) {
		if err := w.WaitFrame(ctx, stream); err != nil {
			return 0, err
		}
	}
	if w.isClosed() {
		return 0, ErrNotConnected
	}
	return w.Assign(stream), nil
}

// Sent records a tile of n bytes that went out; an end-of-frame tile closes the frame, which is then unacked.
func (w *ScreenWindow) Sent(stream byte, seq uint32, n int, endOfFrame bool) {
	w.mu.Lock()
	defer w.mu.Unlock()
	now := w.now()
	st := w.streamLocked(stream)
	st.endWrite(now)
	st.WrittenBytes += uint64(n)
	st.frameBytes += n
	if endOfFrame {
		st.open = false
		w.inflight = append(w.inflight, flight{seq: seq, at: now, stream: stream, bytes: st.frameBytes,
			first: st.first, from: st.from, sample: st.before + st.frameBytes})
		st.frameBytes = 0
		_, unacked, _ := w.unackedLocked(stream)
		st.MaxUnackedBytes = max(st.MaxUnackedBytes, unacked)
		w.broadcastLocked()
	}
}

// Ack frees every frame whose end-of-frame seq is at or before seq (serial arithmetic, wrap-safe).
func (w *ScreenWindow) Ack(seq uint32) {
	w.mu.Lock()
	defer w.mu.Unlock()
	now := w.now()
	keep := w.inflight[:0]
	for _, f := range w.inflight {
		if int32(f.seq-seq) > 0 {
			keep = append(keep, f)
			continue
		}
		st := w.streamLocked(f.stream)
		took := now.Sub(f.at)
		bucket := 0
		for bucket < len(AckBounds) && took > AckBounds[bucket] {
			bucket++
		}
		st.Acks[bucket]++
		st.AckMax = max(st.AckMax, took)
		st.ackPeak = max(st.ackPeak, took)
		st.AckedBytes += uint64(f.bytes)
		// Every byte of the sample was handed to the line after from and has arrived: the rate is at most the line's.
		if span := now.Sub(f.from); !f.from.IsZero() && span > 0 {
			st.addRate(now, float64(f.sample)/span.Seconds())
		}
	}
	w.inflight = keep
	w.broadcastLocked()
}

// AckPeak returns the longest time from the writing of a frame of stream to its ack, of the acks that came since the
// call before; zero when none came. Stats shows such a time in OldestUnacked only until the ack.
func (w *ScreenWindow) AckPeak(stream byte) time.Duration {
	w.mu.Lock()
	defer w.mu.Unlock()
	st := w.streams[stream]
	if st == nil {
		return 0
	}
	peak := st.ackPeak
	st.ackPeak = 0
	return peak
}

// Reset forgets the unacked frames of one stream (its session starts, moves or ends) and its measured rate. The frames
// count neither as acked nor as cleared; the stream's counters stay.
func (w *ScreenWindow) Reset(stream byte) {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.dropLocked(stream)
	if st := w.streams[stream]; st != nil {
		st.open, st.frameBytes = false, 0
	}
	w.broadcastLocked()
}

// ResetAll is Reset for every stream.
func (w *ScreenWindow) ResetAll() {
	w.mu.Lock()
	defer w.mu.Unlock()
	for stream, st := range w.streams {
		w.dropLocked(stream)
		st.open, st.frameBytes = false, 0
	}
	w.broadcastLocked()
}

// Close ends the window of a connection that is gone: WaitFrame and Acquire return ErrNotConnected, running waits and writes end.
func (w *ScreenWindow) Close() {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.closed = true
	now := w.now()
	for _, st := range w.streams {
		st.endWait(now)
		st.endWrite(now)
	}
	w.broadcastLocked()
}

// Stats returns the numbers of stream; zero for a stream the window has not seen. Frames that are StallTimeout old are
// thrown away first: with nothing more to send nobody else would.
func (w *ScreenWindow) Stats(stream byte) ScreenStats {
	w.mu.Lock()
	defer w.mu.Unlock()
	st := w.streams[stream]
	if st == nil {
		return ScreenStats{}
	}
	if !w.closed {
		w.expireLocked(stream)
	}
	out, now := st.ScreenStats, w.now()
	out.Limit, out.Rate = w.limitLocked(stream, now), int64(st.rate(now))
	if !st.waitFrom.IsZero() {
		out.AckWait += now.Sub(st.waitFrom)
	}
	if !st.writeFrom.IsZero() {
		out.Write += now.Sub(st.writeFrom)
	}
	for _, f := range w.inflight {
		if f.stream == stream {
			out.Unacked++
			out.OldestUnacked = max(out.OldestUnacked, now.Sub(f.at))
		}
	}
	return out
}

func (w *ScreenWindow) unacked() int {
	w.mu.Lock()
	defer w.mu.Unlock()
	return len(w.inflight)
}
