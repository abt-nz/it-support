// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package winusers_test

import (
	"context"
	"encoding/json"
	"errors"
	"sort"
	"sync"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// Reporter, from the spec: Connected forces one send; Kick re-enumerates now, +3 s and +15 s and sends only a
// change; a failed Send does not update the last snapshot; the frame is {"t":"win_users","users":[...]}.

type rec struct {
	mu      sync.Mutex
	users   []winusers.User
	sent    [][]byte
	failN   int // the next failN sends fail
	notify  chan struct{}
	pending []sched
}

type sched struct {
	d time.Duration
	f func()
}

func newRec(users ...winusers.User) *rec { return &rec{users: users, notify: make(chan struct{}, 64)} }

func (r *rec) list() []winusers.User {
	r.mu.Lock()
	defer r.mu.Unlock()
	return append([]winusers.User(nil), r.users...)
}

func (r *rec) set(users ...winusers.User) {
	r.mu.Lock()
	r.users = users
	r.mu.Unlock()
}

func (r *rec) send(v any) error {
	b, err := json.Marshal(v)
	if err != nil {
		return err
	}
	r.mu.Lock()
	if r.failN > 0 {
		r.failN--
		r.mu.Unlock()
		return errors.New("link down")
	}
	r.sent = append(r.sent, b)
	r.mu.Unlock()
	r.notify <- struct{}{}
	return nil
}

func (r *rec) after(d time.Duration, f func()) {
	r.mu.Lock()
	r.pending = append(r.pending, sched{d, f})
	r.mu.Unlock()
}

func (r *rec) takePending() []sched {
	r.mu.Lock()
	defer r.mu.Unlock()
	p := r.pending
	r.pending = nil
	return p
}

func (r *rec) count() int {
	r.mu.Lock()
	defer r.mu.Unlock()
	return len(r.sent)
}

func (r *rec) waitSent(t *testing.T, n int) {
	t.Helper()
	end := time.Now().Add(3 * time.Second)
	for time.Now().Before(end) {
		if r.count() >= n {
			return
		}
		time.Sleep(2 * time.Millisecond)
	}
	t.Fatalf("timed out: %d frame(s) sent, want %d", r.count(), n)
}

func (r *rec) reporter() *winusers.Reporter {
	return &winusers.Reporter{List: r.list, Send: r.send, After: r.after, Logf: func(string, ...any) {}}
}

// quiet fails when another frame arrives within d.
func (r *rec) quiet(t *testing.T, d time.Duration, n int, what string) {
	t.Helper()
	time.Sleep(d)
	if got := r.count(); got != n {
		t.Fatalf("%s: %d frame(s) sent, want %d", what, got, n)
	}
}

func frame(t *testing.T, b []byte) (string, []winusers.User) {
	t.Helper()
	var f struct {
		T     string           `json:"t"`
		Users *[]winusers.User `json:"users"`
	}
	if err := json.Unmarshal(b, &f); err != nil {
		t.Fatalf("frame %s: %v", b, err)
	}
	if f.Users == nil {
		t.Fatalf("frame %s has no users key", b)
	}
	return f.T, *f.Users
}

func runAll(ps []sched) {
	for _, p := range ps {
		p.f()
	}
}

func TestReporterConnectedForcesASendEvenWhenUnchanged(t *testing.T) {
	r := newRec(listL()...)
	rp := r.reporter()
	rp.Connected()
	r.waitSent(t, 1)
	rp.Connected() // nothing changed, but a new tunnel knows nothing
	r.waitSent(t, 2)
	rp.Connected()
	r.waitSent(t, 3)
	for i, b := range r.sent {
		tt, users := frame(t, b)
		if tt != "win_users" {
			t.Fatalf("frame %d t = %q", i, tt)
		}
		if !winusers.Equal(users, winusers.Canonical(listL())) {
			t.Fatalf("frame %d users = %+v", i, users)
		}
	}
}

func TestReporterConnectedDoesNotBlock(t *testing.T) {
	block := make(chan struct{})
	rp := &winusers.Reporter{
		List: func() []winusers.User { return nil },
		Send: func(any) error { <-block; return nil },
	}
	done := make(chan struct{})
	go func() { rp.Connected(); close(done) }()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("Connected blocks on Send (it runs on the link's read goroutine)")
	}
	close(block)
}

func TestReporterConnectedWithNobodyLoggedOnSendsAnEmptyArray(t *testing.T) {
	r := newRec()
	r.reporter().Connected()
	r.waitSent(t, 1)
	if got := string(r.sent[0]); got != `{"t":"win_users","users":[]}` && got != `{"users":[],"t":"win_users"}` {
		t.Fatalf("frame %s: nobody logged on must be users:[] (not null)", got)
	}
}

func TestReporterKickUnchangedSendsNothing(t *testing.T) {
	r := newRec(listL()...)
	rp := r.reporter()
	rp.Connected()
	r.waitSent(t, 1)
	rp.Kick()
	ps := r.takePending()
	runAll(ps)
	r.quiet(t, 50*time.Millisecond, 1, "an unchanged list after Kick")
}

func TestReporterKickSchedulesNow3sAnd15s(t *testing.T) {
	r := newRec(listL()...)
	rp := r.reporter()
	rp.Kick()
	ps := r.takePending()
	if len(ps) != 3 {
		t.Fatalf("Kick scheduled %d re-enumerations, want 3 (0, 3 s, 15 s)", len(ps))
	}
	var ds []time.Duration
	for _, p := range ps {
		ds = append(ds, p.d)
	}
	sort.Slice(ds, func(i, j int) bool { return ds[i] < ds[j] })
	if ds[0] != 0 || ds[1] != 3*time.Second || ds[2] != 15*time.Second {
		t.Fatalf("delays %v, want [0s 3s 15s]", ds)
	}
}

func TestReporterKickWithAChangeSendsOneFrameOnly(t *testing.T) {
	r := newRec(listL()...)
	rp := r.reporter()
	rp.Connected()
	r.waitSent(t, 1)

	changed := listL()
	changed[0].State = winusers.StateDisconnected // alexp disconnected
	r.set(changed...)
	rp.Kick()
	runAll(r.takePending()) // the three re-enumerations all see the same new list
	r.waitSent(t, 2)
	r.quiet(t, 50*time.Millisecond, 2, "the change must go out once")
	_, users := frame(t, r.sent[1])
	if !winusers.Equal(users, winusers.Canonical(changed)) {
		t.Fatalf("snapshot %+v", users)
	}

	// the user logs on at +3 s only (token not ready at the first enumeration): the later run sends it
	more := append(append([]winusers.User(nil), changed...), u(60, "2000", `EXAMPLE\late`, winusers.StateActive, false))
	r.set(changed...)
	rp.Kick()
	ps := r.takePending()
	ps[0].f()
	r.quiet(t, 30*time.Millisecond, 2, "no change yet at the first re-enumeration")
	r.set(more...)
	ps[1].f()
	r.waitSent(t, 3)
	ps[2].f()
	r.quiet(t, 30*time.Millisecond, 3, "the +15 s run sees nothing new")
	_, users = frame(t, r.sent[2])
	if len(users) != len(more) {
		t.Fatalf("snapshot has %d users, want %d", len(users), len(more))
	}
}

func TestReporterSnapshotIsFullAndCanonical(t *testing.T) {
	// the list is returned unsorted: the frame is sorted by win_session
	r := newRec(u(30, "3", `D\c`, "active", false), u(2, "1", `D\a`, "active", true), u(18, "2", `D\b`, "disconnected", false))
	r.reporter().Connected()
	r.waitSent(t, 1)
	_, users := frame(t, r.sent[0])
	if len(users) != 3 || users[0].WinSession != 2 || users[1].WinSession != 18 || users[2].WinSession != 30 {
		t.Fatalf("snapshot %+v", users)
	}
}

func TestReporterFailedSendDoesNotUpdateLast(t *testing.T) {
	r := newRec(listL()...)
	r.failN = 1
	rp := r.reporter()
	rp.Connected()
	time.Sleep(50 * time.Millisecond)
	if r.count() != 0 {
		t.Fatal("the failing send was recorded")
	}
	// nothing changed since, but the relay never got the snapshot: the next report retries it
	rp.Kick()
	runAll(r.takePending())
	r.waitSent(t, 1)
	r.quiet(t, 40*time.Millisecond, 1, "after the retry went through")
	rp.Kick()
	runAll(r.takePending())
	r.quiet(t, 40*time.Millisecond, 1, "unchanged after the successful retry")
}

func TestReporterFailedSendOfAChangeIsRetried(t *testing.T) {
	r := newRec(listL()...)
	rp := r.reporter()
	rp.Connected()
	r.waitSent(t, 1)
	changed := listL()[:5]
	r.set(changed...)
	r.mu.Lock()
	r.failN = 1
	r.mu.Unlock()
	rp.Kick()
	ps := r.takePending()
	ps[0].f() // fails
	if r.count() != 1 {
		t.Fatal("a failed send counted")
	}
	ps[1].f() // retry succeeds
	r.waitSent(t, 2)
	ps[2].f()
	r.quiet(t, 30*time.Millisecond, 2, "no repeat once delivered")
}

func TestReporterDefaultAfterRunsTheKickNow(t *testing.T) {
	r := newRec()
	rp := &winusers.Reporter{List: r.list, Send: r.send} // After = time.AfterFunc, Logf nil
	rp.Connected()
	r.waitSent(t, 1)
	r.set(listL()...)
	rp.Kick()
	r.waitSent(t, 2) // the 0-delay re-enumeration, without waiting for 3 s
}

func TestReporterRunStopsWithTheContext(t *testing.T) {
	r := newRec()
	rp := r.reporter()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { rp.Run(ctx); close(done) }()
	select {
	case <-done:
		t.Fatal("Run returned before the context ended")
	case <-time.After(30 * time.Millisecond):
	}
	cancel()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("Run did not stop")
	}
}

func TestReporterPollEveryIsSixtySeconds(t *testing.T) {
	if winusers.PollEvery != 60*time.Second {
		t.Fatalf("PollEvery = %v, the spec says 60 s", winusers.PollEvery)
	}
}
