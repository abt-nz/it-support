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

type flight struct {
	seq uint32
	at  time.Time
}

type window struct {
	mu       sync.Mutex
	inflight []flight
	open     bool // tiles of a frame were sent, its end-of-frame tile not yet
	seq      uint32
	closed   bool
	wake     chan struct{}
	now      func() time.Time
	stall    time.Duration
}

func newWindow() *window {
	return &window{wake: make(chan struct{}), now: time.Now, stall: StallTimeout}
}

func (w *window) broadcastLocked() {
	close(w.wake)
	w.wake = make(chan struct{})
}

// acquire returns the seq for the next tile, waiting for a free slot when the tile starts a new frame.
func (w *window) acquire(ctx context.Context) (uint32, error) {
	for {
		w.mu.Lock()
		if w.closed {
			w.mu.Unlock()
			return 0, ErrNotConnected
		}
		if !w.open && len(w.inflight) >= MaxUnackedFrames {
			if age := w.now().Sub(w.inflight[0].at); age >= w.stall {
				w.inflight = w.inflight[:0]
			}
		}
		if w.open || len(w.inflight) < MaxUnackedFrames {
			w.seq++
			s := w.seq
			w.open = true
			w.mu.Unlock()
			return s, nil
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
			return 0, ctx.Err()
		}
		t.Stop()
	}
}

// sent records a tile that went out; an end-of-frame tile closes the frame and occupies a slot.
func (w *window) sent(seq uint32, endOfFrame bool) {
	w.mu.Lock()
	defer w.mu.Unlock()
	if endOfFrame {
		w.open = false
		w.inflight = append(w.inflight, flight{seq: seq, at: w.now()})
	}
}

// ack frees every frame whose end-of-frame seq is at or before seq (serial arithmetic, wrap-safe).
func (w *window) ack(seq uint32) {
	w.mu.Lock()
	defer w.mu.Unlock()
	keep := w.inflight[:0]
	for _, f := range w.inflight {
		if int32(f.seq-seq) > 0 {
			keep = append(keep, f)
		}
	}
	w.inflight = keep
	w.broadcastLocked()
}

// reset forgets every unacked frame (session start/stop, keyframe request).
func (w *window) reset() {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.inflight = w.inflight[:0]
	w.open = false
	w.broadcastLocked()
}

func (w *window) close() {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.closed = true
	w.broadcastLocked()
}

func (w *window) unacked() int {
	w.mu.Lock()
	defer w.mu.Unlock()
	return len(w.inflight)
}
