// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import "testing"

func TestARetiredWindowIsNeverLiveAgain(t *testing.T) {
	s := retiredSet[int]{}
	if !s.live(1) || !s.live(2) {
		t.Fatal("a window that was never added is live")
	}
	s.add(1)
	if s.live(1) {
		t.Fatal("live after add")
	}
	if !s.live(2) {
		t.Fatal("add changed another window")
	}
	s.add(1) // retiring again is harmless
	s.add(2)
	if s.live(1) || s.live(2) {
		t.Fatal("a retired window is live again")
	}
	if !s.live(3) {
		t.Fatal("a new window is not live")
	}
	if len(s) != 2 {
		t.Fatalf("len %d, want one entry per retired window", len(s))
	}
}

func TestOnlyALiveWindowWithAnOpenDoneCounts(t *testing.T) {
	s := retiredSet[string]{}
	open := make(chan struct{})
	closed := make(chan struct{})
	close(closed)

	if !s.counts("w", open) {
		t.Fatal("live, done open: must count")
	}
	if !s.counts("w", nil) {
		t.Fatal("live, no done: must count")
	}
	// the owner gave the window up, the UI thread has not retired it yet
	if s.counts("w", closed) {
		t.Fatal("done closed: must not count")
	}
	if !s.live("w") {
		t.Fatal("counts must not retire the window")
	}

	s.add("w")
	for name, done := range map[string]<-chan struct{}{"open": open, "nil": nil, "closed": closed} {
		if s.counts("w", done) {
			t.Errorf("retired, done %s: must not count", name)
		}
	}
	// the next window is answered, the retired one stays dead beside it
	if !s.counts("next", open) || s.counts("w", open) {
		t.Fatal("a retired window changed what another one counts")
	}
}

// A done channel that was closed stays closed for every later question.
func TestCountsFollowsTheCloseOfDone(t *testing.T) {
	s := retiredSet[int]{}
	done := make(chan struct{})
	if !s.counts(1, done) {
		t.Fatal("before close")
	}
	close(done)
	for i := 0; i < 3; i++ {
		if s.counts(1, done) {
			t.Fatal("after close")
		}
	}
}

func TestTheSetIsFullFrom200RetiredWindows(t *testing.T) {
	s := retiredSet[int]{}
	for w := 0; w < 199; w++ {
		s.add(w)
	}
	if s.full() {
		t.Fatal("full at 199")
	}
	s.add(0) // one window added again is counted once
	if s.full() {
		t.Fatal("a repeated add was counted")
	}
	s.add(199)
	if !s.full() {
		t.Fatal("not full at 200")
	}
	s.add(200)
	if !s.full() {
		t.Fatal("not full above 200")
	}
}
