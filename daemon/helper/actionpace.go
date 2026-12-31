// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"sync"
	"time"
)

// actionRedrawEvery is the least time between two redraws of the indicator's action rows.
const actionRedrawEvery = 250 * time.Millisecond

// latest hands the newest value put into it to run, at most once per every. Values in between are dropped, and at
// most one call waits, however long the thread of run is held (the user drags the window). after(d, f) calls f on
// that thread, d from now; put never waits for it.
type latest[T any] struct {
	mu              sync.Mutex
	val             T
	have, scheduled bool
	last            time.Time // of the last run
	every           time.Duration
	now             func() time.Time
	after           func(time.Duration, func())
	run             func(T)
}

func (l *latest[T]) put(v T) {
	l.mu.Lock()
	l.val, l.have = v, true
	if l.scheduled {
		l.mu.Unlock()
		return
	}
	l.scheduled = true
	wait := max(0, l.last.Add(l.every).Sub(l.now()))
	l.mu.Unlock()
	l.after(wait, l.fire)
}

func (l *latest[T]) fire() {
	l.mu.Lock()
	v, have := l.val, l.have
	var none T
	l.val, l.have, l.scheduled, l.last = none, false, false, l.now()
	l.mu.Unlock()
	if have {
		l.run(v)
	}
}
