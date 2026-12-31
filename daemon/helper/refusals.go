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

// refusalsEvery is the shortest time between two rounds of input_refused, and of input_failed.
const refusalsEvery = 5 * time.Second

// rounds is the clock of a report: the first round goes out at once, then at most one per refusalsEvery. What is not
// sent when the run ends is lost. Each user has a clock of its own.
type rounds struct {
	wake  chan struct{} // holds one value while something may be counted
	every time.Duration // 0 = refusalsEvery
}

func newRounds() rounds { return rounds{wake: make(chan struct{}, 1)} }

// poke says that something was counted. It never waits.
func (r *rounds) poke() {
	select {
	case r.wake <- struct{}{}:
	default:
	}
}

// loop sends the rounds with send until ctx is done. send says whether anything went out: only then is there a wait.
func (r *rounds) loop(ctx context.Context, send func() bool) {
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
		if !send() {
			continue // counted by the round before
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(every):
		}
	}
}

// refusals counts the remote input that was dropped and tells the service, on the clock of rounds.
type refusals struct {
	rounds
	mu     sync.Mutex
	counts [2][2]int // by window and by whose input, in the order of link's lists
	send   func(InputRefusedMsg)
}

// hookRefusals is where the window thread's hooks count: the refusals of the running session, nil without one.
var hookRefusals atomic.Pointer[refusals]

// newRefusals counts for send; nothing is sent before run.
func newRefusals(send func(InputRefusedMsg)) *refusals {
	return &refusals{rounds: newRounds(), send: send}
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
	r.poke()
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
	r.loop(ctx, func() bool {
		msgs := r.take()
		for _, m := range msgs {
			r.send(m)
		}
		return len(msgs) > 0
	})
}
