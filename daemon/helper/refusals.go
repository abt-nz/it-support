// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"context"
	"sync"
	"sync/atomic"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// refusalsEvery is the shortest time between two rounds of input_refused.
const refusalsEvery = 5 * time.Second

// refusals counts the remote input that was dropped and tells the service: the first report at once, then at most
// one round per refusalsEvery. What is not sent when the run ends is lost.
type refusals struct {
	mu     sync.Mutex
	counts [2][2]int     // by window and by whose input, in the order of link's lists
	wake   chan struct{} // holds one value while something may be counted
	every  time.Duration // 0 = refusalsEvery
	send   func(InputRefusedMsg)
}

// hookRefusals is where the window thread's hooks count: the refusals of the running session, nil without one.
var hookRefusals atomic.Pointer[refusals]

// newRefusals counts for send; nothing is sent before run.
func newRefusals(send func(InputRefusedMsg)) *refusals {
	return &refusals{wake: make(chan struct{}, 1), send: send}
}

// note counts n dropped presses on window (link.RefusedWindowPrompt or link.RefusedWindowIndicator). It never
// waits for the sending: the hooks call it. On a nil r it does nothing.
func (r *refusals) note(window string, viewer bool, n int) {
	if r == nil || n <= 0 {
		return
	}
	w, b := 0, 1
	if window == link.RefusedWindowIndicator {
		w = 1
	}
	if viewer {
		b = 0
	}
	r.mu.Lock()
	r.counts[w][b] += n
	r.mu.Unlock()
	select {
	case r.wake <- struct{}{}:
	default:
	}
}

// take is one round: one message for every pair that has a count, and the counts start again.
func (r *refusals) take() (out []InputRefusedMsg) {
	r.mu.Lock()
	defer r.mu.Unlock()
	for w, window := range link.InputRefusedWindows {
		for b, by := range link.InputRefusedBy {
			if n := r.counts[w][b]; n > 0 {
				out = append(out, InputRefusedMsg{T: "input_refused", Window: window, By: by, Count: min(n, link.RefusedCountMax)})
			}
		}
	}
	r.counts = [2][2]int{}
	return out
}

// run sends the rounds until ctx is done.
func (r *refusals) run(ctx context.Context) {
	every := r.every
	if every == 0 {
		every = refusalsEvery
	}
	for {
		select {
		case <-ctx.Done():
			return
		case <-r.wake:
		}
		msgs := r.take()
		if len(msgs) == 0 {
			continue // counted by the round before
		}
		for _, m := range msgs {
			r.send(m)
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(every):
		}
	}
}
