// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"context"
	"errors"
	"sync"
	"syscall"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// failureKey is what one input_failed message stands for.
type failureKey struct {
	kind   string
	viewer bool
}

// failureSum is what was not entered since the last round: the counts summed, the newest error number.
type failureSum struct {
	count int
	errno uint32
}

// inputFailures collects the remote input that Windows did not take and tells the service, on a clock of rounds that
// is apart from the one of input_refused.
type inputFailures struct {
	rounds
	mu   sync.Mutex
	seen map[failureKey]failureSum
	send func(InputFailedMsg)
}

// newInputFailures collects for send; nothing is sent before run.
func newInputFailures(send func(InputFailedMsg)) *inputFailures {
	return &inputFailures{rounds: newRounds(), seen: map[failureKey]failureSum{}, send: send}
}

// note records one batch that was not entered in full. A count of 0 is a report too (only a move or a release). On a
// nil f it does nothing.
func (f *inputFailures) note(kind string, viewer bool, count int, errno uint32) {
	if f == nil {
		return
	}
	k := failureKey{kind, viewer}
	f.mu.Lock()
	f.seen[k] = failureSum{f.seen[k].count + count, errno}
	f.mu.Unlock()
	f.poke()
}

// take is one round: one message for every kind and sender that was seen, and the collecting starts again.
func (f *inputFailures) take() (out []InputFailedMsg) {
	f.mu.Lock()
	defer f.mu.Unlock()
	for _, kind := range link.InputFailedKinds {
		for _, by := range link.InputRefusedBy {
			if sum, ok := f.seen[failureKey{kind, by == link.RefusedByViewer}]; ok {
				out = append(out, InputFailedMsg{T: "input_failed", Kind: kind, By: by, Count: min(sum.count, link.RefusedCountMax), Errno: sum.errno})
			}
		}
	}
	clear(f.seen)
	return out
}

// run sends the rounds until ctx is done.
func (f *inputFailures) run(ctx context.Context) {
	f.loop(ctx, func() bool {
		msgs := f.take()
		for _, m := range msgs {
			f.send(m)
		}
		return len(msgs) > 0
	})
}

// failedKind is the kind of input_failed for an event: a press and a release of a mouse button are both "button".
func failedKind(ev ResolvedInputEvent) string {
	if ev.Kind == "down" || ev.Kind == "up" {
		return link.InputFailedButton
	}
	return ev.Kind
}

// callErrno is the Windows error number in the third result of LazyProc.Call (0 = the call set none). Go clears the
// last error before each call, so it is of that very call.
func callErrno(err error) uint32 {
	var e syscall.Errno
	if errors.As(err, &e) {
		return uint32(e)
	}
	return 0
}
