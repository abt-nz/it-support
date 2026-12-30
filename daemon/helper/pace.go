// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"sync"
	"time"
)

// A paced stream (`stream_start {paced:true}`) captures the next frame only when the one before has left the PC
// (`frame_left`), so that what it sends is current. Cursor, input, screenshots, clipboard and probes are not held.

// paceBackstop ends a wait whose `frame_left` never comes. A very slow line can need tens of seconds for one full
// picture, and a capture during them would only fill the service's queue.
const paceBackstop = 60 * time.Second

// framePace holds the capture back until the frame before has left the PC. One per stream: a new one starts free.
type framePace struct {
	mu      sync.Mutex
	paced   bool
	waiting bool
	seq     uint32 // of the end-of-frame tile that is waited for
	since   time.Time
	free    chan struct{} // cap 1
	// the newest `frame_left` since the last sent: the service may answer before the writer of the frame is back here
	gone    uint32
	hasGone bool
}

// set turns the pacing on or off; a wait that runs stays.
func (p *framePace) set(paced bool) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.paced = paced
}

// sent notes that a frame whose end-of-frame tile carried seq went out at now.
func (p *framePace) sent(seq uint32, now time.Time) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.seq, p.since, p.waiting = seq, now, true
	if p.hasGone && int32(p.gone-seq) >= 0 {
		p.freeLocked()
	}
	p.hasGone = false
}

// left is `frame_left {seq}`: that frame has left, and those before it.
func (p *framePace) left(seq uint32) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.gone, p.hasGone = seq, true
	if p.waiting && int32(seq-p.seq) >= 0 {
		p.freeLocked()
	}
}

func (p *framePace) freeLocked() {
	p.waiting = false
	select {
	case p.free <- struct{}{}:
	default:
	}
}

// blocked reports whether no frame may be captured at now.
func (p *framePace) blocked(now time.Time) bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.paced && p.waiting && now.Sub(p.since) <= paceBackstop
}
