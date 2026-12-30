// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"context"
	"sync"
	"time"
)

// Screen flow control (§A screen_ack): at most MaxUnackedFrames frames in flight. A frame is the run of
// SCREEN_TILEs up to and including the one flagged end-of-frame; the relay acks the seq of that tile. The
// window gates only at a frame START, so a frame is never split by a wait. Seqs are assigned here, per
// connection, so a respawned helper restarting its own counter cannot confuse the acks.
const (
	MaxUnackedFrames = 4
	// StallTimeout frees the window when the oldest unacked frame is this old (the relay acks only while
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
}

// Sub returns what happened since o: the counters only; Unacked, OldestUnacked and AckMax stay those of s.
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
	at     time.Time
	stream byte
	bytes  int
}

type streamStats struct {
	ScreenStats           // the counters; the gauges are computed by Stats
	waitFrom    time.Time // zero: no wait for a slot runs
	writeFrom   time.Time // zero: no tile is being written
	frameBytes  int       // written tiles of the frame whose end-of-frame tile is not written yet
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

// ScreenWindow is the flow-control window of one connection, with statistics by stream (byte 3 of the tile header).
// Safe for concurrent use; the statistics assume one tile of a stream is between Acquire and Sent at a time (Link holds
// tileMu there).
type ScreenWindow struct {
	mu       sync.Mutex
	streams  map[byte]*streamStats
	inflight []flight
	open     bool // tiles of a frame were sent, its end-of-frame tile not yet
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

// clearStalledLocked throws every unacked frame away and counts that once for each stream that had one.
func (w *ScreenWindow) clearStalledLocked() {
	var counted [256]bool
	for _, f := range w.inflight {
		if !counted[f.stream] {
			counted[f.stream] = true
			w.streamLocked(f.stream).StallClears++
		}
	}
	w.inflight = w.inflight[:0]
}

func (w *ScreenWindow) broadcastLocked() {
	close(w.wake)
	w.wake = make(chan struct{})
}

// Acquire returns the seq for the next tile of stream, waiting for a free slot when the tile starts a new frame.
// The time until Sent counts as writing.
func (w *ScreenWindow) Acquire(ctx context.Context, stream byte) (uint32, error) {
	for {
		w.mu.Lock()
		st := w.streamLocked(stream)
		if w.closed {
			w.mu.Unlock()
			return 0, ErrNotConnected
		}
		if !w.open && len(w.inflight) >= MaxUnackedFrames {
			if age := w.now().Sub(w.inflight[0].at); age >= w.stall {
				w.clearStalledLocked()
			}
		}
		if w.open || len(w.inflight) < MaxUnackedFrames {
			now := w.now()
			st.endWait(now)
			st.writeFrom = now
			w.seq++
			s := w.seq
			w.open = true
			w.mu.Unlock()
			return s, nil
		}
		if st.waitFrom.IsZero() {
			st.waitFrom = w.now()
		}
		wait := w.stall - w.now().Sub(w.inflight[0].at)
		ch := w.wake
		w.mu.Unlock()
		t := time.NewTimer(wait)
		select {
		case <-ch:
		case <-t.C:
		case <-ctx.Done():
			t.Stop()
			w.mu.Lock()
			st.endWait(w.now())
			w.mu.Unlock()
			return 0, ctx.Err()
		}
		t.Stop()
	}
}

// Sent records a tile of n bytes that went out; an end-of-frame tile closes the frame and occupies a slot.
func (w *ScreenWindow) Sent(stream byte, seq uint32, n int, endOfFrame bool) {
	w.mu.Lock()
	defer w.mu.Unlock()
	now := w.now()
	st := w.streamLocked(stream)
	st.endWrite(now)
	st.WrittenBytes += uint64(n)
	st.frameBytes += n
	if endOfFrame {
		w.open = false
		w.inflight = append(w.inflight, flight{seq: seq, at: now, stream: stream, bytes: st.frameBytes})
		st.frameBytes = 0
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
		st.AckedBytes += uint64(f.bytes)
	}
	w.inflight = keep
	w.broadcastLocked()
}

// Reset forgets every unacked frame (session start/stop, keyframe request). They count neither as acked nor as cleared.
func (w *ScreenWindow) Reset() {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.inflight = w.inflight[:0]
	w.open = false
	for _, st := range w.streams {
		st.frameBytes = 0
	}
	w.broadcastLocked()
}

// Close ends the window of a connection that is gone: Acquire returns ErrNotConnected, running waits and writes end.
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

// Stats returns the numbers of stream; zero for a stream the window has not seen.
func (w *ScreenWindow) Stats(stream byte) ScreenStats {
	w.mu.Lock()
	defer w.mu.Unlock()
	st := w.streams[stream]
	if st == nil {
		return ScreenStats{}
	}
	out, now := st.ScreenStats, w.now()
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
