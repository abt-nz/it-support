// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package winusers

import (
	"context"
	"sync"
	"time"
)

// Re-enumeration schedule after an OS session event: the user token is not ready at WTS_SESSION_LOGON, so the
// list is read again a little later. PollEvery is the safety net for events the service never saw.
const (
	kickDelay1 = 3 * time.Second
	kickDelay2 = 15 * time.Second
	PollEvery  = 60 * time.Second
)

// Reporter keeps the relay's copy of the PC's Windows users current: a full snapshot {"t":"win_users"} that
// replaces the previous one, sent when it changes, and once after every welcome (forced).
type Reporter struct {
	List func() []User
	Send func(v any) error
	// After schedules f after d (default time.AfterFunc); tests inject their own clock.
	After func(d time.Duration, f func())
	Logf  func(string, ...any)

	mu   sync.Mutex // serialises reports, so snapshots reach the relay in the order they were read
	last []User
}

func (r *Reporter) after(d time.Duration, f func()) {
	if r.After != nil {
		r.After(d, f)
		return
	}
	time.AfterFunc(d, f)
}

// Connected sends the current snapshot whether or not it changed (a new tunnel knows nothing). It does not block.
func (r *Reporter) Connected() { go r.report(true) }

// Kick re-enumerates now, after 3 s and after 15 s; only a changed list is sent. It does not block.
func (r *Reporter) Kick() {
	f := func() { r.report(false) }
	r.after(0, f)
	r.after(kickDelay1, f)
	r.after(kickDelay2, f)
}

// Run re-enumerates every PollEvery until ctx ends.
func (r *Reporter) Run(ctx context.Context) {
	t := time.NewTicker(PollEvery)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			r.report(false)
		}
	}
}

// report sends the snapshot when forced or changed since the last one that went out. A failed Send leaves
// the last snapshot alone, so the next report retries.
func (r *Reporter) report(force bool) {
	r.mu.Lock()
	defer r.mu.Unlock()
	cur := Canonical(r.List())
	if !force && Equal(cur, r.last) {
		return
	}
	if err := r.Send(map[string]any{"t": "win_users", "users": cur}); err != nil {
		if r.Logf != nil {
			r.Logf("winusers: send: %v", err)
		}
		return
	}
	r.last = cur
}
