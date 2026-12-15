// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package quick

import (
	"fmt"
	"sync"
	"time"
)

// RingLog keeps the last N log lines in memory. Quick mode writes no daemon.log and prints nothing: the
// ring is only for diagnostics (tests, a debugger).
type RingLog struct {
	mu    sync.Mutex
	lines []string
	next  int
	full  bool
}

// NewRingLog returns a ring of n lines (n >= 1).
func NewRingLog(n int) *RingLog {
	if n < 1 {
		n = 1
	}
	return &RingLog{lines: make([]string, n)}
}

// Logf appends one line.
func (r *RingLog) Logf(format string, args ...any) {
	line := time.Now().UTC().Format(time.RFC3339) + " " + fmt.Sprintf(format, args...)
	r.mu.Lock()
	defer r.mu.Unlock()
	r.lines[r.next] = line
	r.next++
	if r.next == len(r.lines) {
		r.next, r.full = 0, true
	}
}

// Lines returns the kept lines, oldest first.
func (r *RingLog) Lines() []string {
	r.mu.Lock()
	defer r.mu.Unlock()
	if !r.full {
		return append([]string(nil), r.lines[:r.next]...)
	}
	return append(append([]string(nil), r.lines[r.next:]...), r.lines[:r.next]...)
}
