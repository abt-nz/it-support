// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"context"
	"errors"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// While Run runs, the service looks at the MSI source every installKeyPoll, enrolled or not, connected or
// not: an MSI repair writes the value again without restarting the service.

// fastPoll shortens installKeyPoll. Call it before Run is started, so that it is restored after Run ended.
func fastPoll(t *testing.T) {
	t.Helper()
	old := installKeyPoll
	installKeyPoll = 5 * time.Millisecond
	t.Cleanup(func() { installKeyPoll = old })
}

func eventually(t *testing.T, what string, ok func() bool) {
	t.Helper()
	for deadline := time.Now().Add(10 * time.Second); !ok(); time.Sleep(time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatalf("timeout: %s", what)
		}
	}
}

// countReads counts the looks at the MSI source.
func countReads(cfg *Config) *atomic.Int32 {
	n := &atomic.Int32{}
	read := cfg.InstallKey
	cfg.InstallKey = func() string { n.Add(1); return read() }
	return n
}

// morePolls waits until the source was read n more times.
func morePolls(t *testing.T, reads *atomic.Int32, n int32) {
	t.Helper()
	from := reads.Load()
	eventually(t, "the source is not polled", func() bool { return reads.Load() >= from+n })
}

func stillUp(t *testing.T, l *Link, h *recorder, done chan error) {
	t.Helper()
	select {
	case err := <-h.disc:
		t.Fatalf("the link dropped: %v", err)
	case err := <-done:
		t.Fatalf("Run ended: %v", err)
	default:
	}
	if !l.Connected() {
		t.Fatal("not connected")
	}
}

func TestPollRemovesAKeyWrittenAgainOnAConnectedPC(t *testing.T) {
	fastPoll(t)
	r := newFakeRelay(t)
	first := r.installKey
	dir := t.TempDir()
	src := newMSISource(t, first, sealedIn(dir))
	logs := &logLines{}
	cfg := keyConfig(t, r, dir, src)
	cfg.Logf = logs.logf
	l := mustNew(t, cfg)
	h := newRecorder()
	_, done := startRun(t, l, h.handler())
	r.nextConn(t)
	waitConnected(t, h)
	for _, value := range []string{first, "sample-install-key-2"} { // a repair, then a rotated key
		src.value.Store(value)
		eventually(t, "the value written again is not removed", func() bool { return src.read() == "" })
		if got := sealedIn(dir)(); got != value {
			t.Fatalf("sealed %q, want %q", got, value)
		}
	}
	stillUp(t, l, h, done)
	if n := len(r.sentKeys()); n != 1 {
		t.Fatalf("an enrolled PC enrolled again: %d enrollments", n)
	}
	logs.mustNotContain(t, first, "sample-install-key-2")
}

func TestPollRemovesAKeyWrittenAgainBetweenTwoTries(t *testing.T) {
	fastPoll(t)
	r := newFakeRelay(t)
	r.enrollError = "bad_key" // the next try is 30 minutes away
	dir := t.TempDir()
	src := newMSISource(t, r.installKey, sealedIn(dir))
	l := mustNew(t, keyConfig(t, r, dir, src))
	startRun(t, l, newRecorder().handler())
	eventually(t, "no enrollment try", func() bool { return len(r.sentKeys()) == 1 })
	for i := 0; i < 2; i++ {
		src.value.Store(r.installKey)
		eventually(t, "the value written again is not removed", func() bool { return src.read() == "" })
	}
	if n := len(r.sentKeys()); n != 1 {
		t.Fatalf("the retry timing changed: %d tries", n)
	}
}

// offline fails every request while down, so the link retries with its ordinary backoff.
type offline struct {
	down  atomic.Bool
	tries atomic.Int32
}

func (o *offline) RoundTrip(req *http.Request) (*http.Response, error) {
	o.tries.Add(1)
	if o.down.Load() {
		if req.Body != nil {
			_ = req.Body.Close()
		}
		return nil, errors.New("offline")
	}
	return http.DefaultTransport.RoundTrip(req)
}

func TestPollSealsANewKeyForTheNextTry(t *testing.T) {
	fastPoll(t)
	r := newFakeRelay(t)
	old := r.installKey
	const rotated = "sample-install-key-2"
	r.installKey = rotated
	dir := t.TempDir()
	src := newMSISource(t, old, sealedIn(dir))
	cfg := keyConfig(t, r, dir, src)
	net := &offline{}
	net.down.Store(true)
	cfg.HTTPClient = &http.Client{Transport: net}
	cfg.MinBackoff, cfg.MaxBackoff = 2*time.Second, 2*time.Second
	l := mustNew(t, cfg)
	h := newRecorder()
	startRun(t, l, h.handler())
	eventually(t, "no enrollment try", func() bool { return net.tries.Load() == 1 })
	src.value.Store(rotated)
	eventually(t, "the new key is not removed", func() bool { return src.read() == "" })
	if got := sealedIn(dir)(); got != rotated {
		t.Fatalf("sealed %q, want the new key", got)
	}
	time.Sleep(200 * time.Millisecond)
	if n := net.tries.Load(); n != 1 {
		t.Fatalf("sealed by a try, or the retry timing changed: %d tries", n)
	}
	net.down.Store(false)
	r.nextConn(t)
	waitConnected(t, h)
	if keys := r.sentKeys(); len(keys) != 1 || keys[0] != rotated {
		t.Fatalf("sent %q, want the new key once", keys)
	}
}

func TestPollRunsOnlyWhileRunRuns(t *testing.T) {
	fastPoll(t)
	r := newFakeRelay(t)
	dir := t.TempDir()
	src := newMSISource(t, r.installKey, sealedIn(dir))
	cfg := keyConfig(t, r, dir, src)
	reads := countReads(&cfg)
	l := mustNew(t, cfg)

	idle := func(when string) {
		t.Helper()
		n := reads.Load()
		src.value.Store(r.installKey)
		time.Sleep(100 * time.Millisecond)
		if reads.Load() != n || src.read() != r.installKey {
			t.Fatalf("%s: the source is polled (%d reads)", when, reads.Load()-n)
		}
	}
	idle("before Run")
	for _, when := range []string{"after Run", "after a second Run"} {
		h := newRecorder()
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		done := make(chan error, 1)
		go func() { done <- l.Run(ctx, h.handler()) }()
		r.nextConn(t)
		waitConnected(t, h)
		eventually(t, "Run does not poll the source", func() bool { return src.read() == "" })
		cancel()
		select {
		case <-done:
		case <-time.After(5 * time.Second):
			t.Fatal("Run did not stop")
		}
		idle(when)
	}
}

func TestPollOfASourceThatStaysDoesNotGrowTheLog(t *testing.T) {
	for name, enrollError := range map[string]string{"enrolled": "", "not enrolled": "bad_key"} {
		t.Run(name, func(t *testing.T) {
			fastPoll(t)
			r := newFakeRelay(t)
			r.enrollError = enrollError
			dir := t.TempDir()
			src := newMSISource(t, r.installKey, sealedIn(dir))
			src.stuck.Store(true)
			logs := &logLines{}
			cfg := keyConfig(t, r, dir, src)
			cfg.Logf = logs.logf
			reads := countReads(&cfg)
			l := mustNew(t, cfg)
			h := newRecorder()
			startRun(t, l, h.handler())
			if enrollError == "" {
				r.nextConn(t)
				waitConnected(t, h)
			} else {
				// The line of the failed try; the next try is 30 minutes away.
				eventually(t, "no tunnel down line", func() bool {
					return strings.Contains(strings.Join(logs.all(), "\n"), "tunnel down")
				})
			}
			morePolls(t, reads, 5) // the lines of the start are written
			lines := len(logs.all())
			morePolls(t, reads, 40)
			if got := logs.all(); len(got) != lines {
				t.Errorf("the log grows with the polls: %q", got[lines:])
			}
			logs.mustNotContain(t, r.installKey)
		})
	}
}

// flakyStore is a MemoryStore whose sealing can start to fail while the link runs.
type flakyStore struct {
	*MemoryStore
	sealFails atomic.Bool // putInstallKey returns an error
	differs   atomic.Bool // putInstallKey reports a write that does not read back
}

const staleKey = "sample-install-key-stale"

func (s *flakyStore) putInstallKey(key string) (bool, error) {
	if s.sealFails.Load() {
		return false, errors.New("seal failed")
	}
	if s.differs.Load() {
		return true, nil
	}
	return s.MemoryStore.putInstallKey(key)
}

func (s *flakyStore) installKey() string {
	if s.differs.Load() {
		return staleKey
	}
	return s.MemoryStore.installKey()
}

func TestPollFailureKeepsTheLinkAndTheSource(t *testing.T) {
	for name, fault := range map[string]func(s *flakyStore) *atomic.Bool{
		"seal error":        func(s *flakyStore) *atomic.Bool { return &s.sealFails },
		"read back differs": func(s *flakyStore) *atomic.Bool { return &s.differs },
	} {
		t.Run(name, func(t *testing.T) {
			fastPoll(t)
			r := newFakeRelay(t)
			const rotated = "sample-install-key-2"
			mem, err := NewMemoryStore()
			if err != nil {
				t.Fatal(err)
			}
			st := &flakyStore{MemoryStore: mem}
			src := newMSISource(t, r.installKey, st.installKey)
			logs := &logLines{}
			cfg := keyConfig(t, r, t.TempDir(), src)
			cfg.Store = st
			cfg.Logf = logs.logf
			reads := countReads(&cfg)
			l := mustNew(t, cfg)
			h := newRecorder()
			_, done := startRun(t, l, h.handler())
			r.nextConn(t)
			waitConnected(t, h)

			lines, calls := len(logs.all()), src.calls.Load()
			fault(st).Store(true)
			src.value.Store(rotated)
			morePolls(t, reads, 40)
			if src.read() != rotated || src.calls.Load() != calls {
				t.Fatalf("the source must stay: %q, %d calls", src.read(), src.calls.Load()-calls)
			}
			// Once per change: a seal or a mismatch line, not one per poll.
			if added := logs.all()[lines:]; len(added) == 0 || len(added) > 2 {
				t.Errorf("want the failure logged once, got %d lines: %.300q", len(added), added)
			}
			stillUp(t, l, h, done)

			fault(st).Store(false)
			eventually(t, "not sealed once the fault is gone", func() bool { return src.read() == "" })
			if got := st.installKey(); got != rotated {
				t.Fatalf("sealed %q, want the new key", got)
			}
			stillUp(t, l, h, done)
			logs.mustNotContain(t, r.installKey, rotated, staleKey)
		})
	}
}

// The loop and an enrollment try import at the same time: one at a time.
func TestImportInstallKeyIsSerialised(t *testing.T) {
	r := newFakeRelay(t)
	dir := t.TempDir()
	src := newMSISource(t, r.installKey, sealedIn(dir))
	src.stuck.Store(true)
	cfg := keyConfig(t, r, dir, src)
	var inside, overlaps atomic.Int32
	cfg.OnInstallKeySealed = func() {
		if inside.Add(1) != 1 {
			overlaps.Add(1)
		}
		time.Sleep(time.Millisecond)
		inside.Add(-1)
	}
	l := mustNew(t, cfg)
	var wg sync.WaitGroup
	for g := 0; g < 8; g++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := 0; i < 10; i++ {
				src.value.Store([]string{"sample-install-key-a", "sample-install-key-b"}[(g+i)%2])
				if err := l.importInstallKey(); err != nil {
					t.Errorf("import: %v", err)
					return
				}
				_ = l.PCID() // l.mu is free
			}
		}()
	}
	wg.Wait()
	if n := overlaps.Load(); n != 0 {
		t.Errorf("%d imports overlapped", n)
	}
}
