// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
)

// The life of the install key: the value of the MSI source is removed as soon as its sealed copy reads
// back, enrolled or not, and the sealed copy serves every later enrollment.

// msiSource stands for the registry value: InstallKey reads it, OnInstallKeySealed removes it.
type msiSource struct {
	t      *testing.T
	value  atomic.Value
	calls  atomic.Int32
	stuck  atomic.Bool // the removal fails: the value stays
	sealed func() string
}

func newMSISource(t *testing.T, value string, sealed func() string) *msiSource {
	s := &msiSource{t: t, sealed: sealed}
	s.value.Store(value)
	return s
}

func (s *msiSource) read() string { v, _ := s.value.Load().(string); return v }

// clear fails the test when it would remove a value that has no identical sealed copy.
func (s *msiSource) clear() {
	s.calls.Add(1)
	if v, got := s.read(), s.sealed(); v == "" || v != got {
		s.t.Errorf("OnInstallKeySealed: source %q, sealed copy %q", v, got)
	}
	if !s.stuck.Load() {
		s.value.Store("")
	}
}

type logLines struct {
	mu    sync.Mutex
	lines []string
}

func (l *logLines) logf(format string, args ...any) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.lines = append(l.lines, fmt.Sprintf(format, args...))
}

func (l *logLines) all() []string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return append([]string(nil), l.lines...)
}

func (l *logLines) mustNotContain(t *testing.T, secrets ...string) {
	t.Helper()
	for _, line := range l.all() {
		for _, s := range secrets {
			if strings.Contains(line, s) {
				t.Errorf("an install key is in the log: %q", line)
			}
		}
	}
}

// sealedIn reads the sealed copy of a state dir, apart from the Link under test.
func sealedIn(dir string) func() string {
	return func() string { return (&store{dir: dir}).installKey() }
}

func keyConfig(t *testing.T, r *fakeRelay, dir string, src *msiSource) Config {
	cfg := testConfig(t, r, dir, &src.value)
	cfg.OnInstallKeySealed = src.clear
	return cfg
}

func mustNew(t *testing.T, cfg Config) *Link {
	t.Helper()
	l, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	return l
}

func dialOK(t *testing.T, r *fakeRelay, l *Link) {
	t.Helper()
	if _, err := l.Dial(context.Background()); err != nil {
		t.Fatal(err)
	}
	r.nextConn(t)
	l.takeDialed().close()
}

func (r *fakeRelay) sentKeys() []string {
	r.mu.Lock()
	defer r.mu.Unlock()
	var keys []string
	for _, e := range r.enrolls {
		keys = append(keys, e.InstallKey)
	}
	return keys
}

func lastSentKey(t *testing.T, r *fakeRelay) string {
	t.Helper()
	keys := r.sentKeys()
	if len(keys) == 0 {
		t.Fatal("no enrollment was tried")
	}
	return keys[len(keys)-1]
}

func TestInstallKeyRemovedWhileTheRelayRefuses(t *testing.T) {
	for _, c := range []struct {
		name string
		want error
		set  func(r *fakeRelay, l *Link)
		lift func(r *fakeRelay, l *Link)
	}{
		{"bad_key", ErrBadKey,
			func(r *fakeRelay, _ *Link) { r.enrollError = "bad_key" },
			func(r *fakeRelay, _ *Link) { r.enrollError = "" }},
		{"revoked", ErrRevoked,
			func(r *fakeRelay, _ *Link) { r.enrollError = "revoked" },
			func(r *fakeRelay, _ *Link) { r.enrollError = "" }},
		{"pc_exists", ErrPCExists,
			func(r *fakeRelay, l *Link) {
				r.strictPubkey = true
				pc := "pc_" + strings.Repeat("z", 26)
				r.byMachine[l.state.MachineID], r.pcs[pc] = pc, "another-device-key"
			},
			func(r *fakeRelay, l *Link) { delete(r.byMachine, l.state.MachineID) }},
	} {
		t.Run(c.name, func(t *testing.T) {
			r := newFakeRelay(t)
			dir := t.TempDir()
			src := newMSISource(t, r.installKey, sealedIn(dir))
			cfg := keyConfig(t, r, dir, src)
			l := mustNew(t, cfg)
			if src.calls.Load() != 1 || src.read() != "" {
				t.Fatalf("not removed once sealed: calls=%d", src.calls.Load())
			}
			if len(r.sentKeys()) != 0 {
				t.Fatal("New enrolled")
			}
			r.mu.Lock()
			c.set(r, l)
			r.mu.Unlock()
			for i := 0; i < 3; i++ {
				if _, err := l.Dial(context.Background()); !errors.Is(err, c.want) {
					t.Fatalf("want %v, got %v", c.want, err)
				}
				if got := lastSentKey(t, r); got != r.installKey {
					t.Fatalf("sent %q, want the sealed key", got)
				}
			}
			// A restart before enrollment, with the source already empty.
			l = mustNew(t, cfg)
			r.mu.Lock()
			c.lift(r, l)
			r.mu.Unlock()
			dialOK(t, r, l)
			if got := lastSentKey(t, r); got != r.installKey {
				t.Fatalf("after the restart sent %q", got)
			}
			if n := src.calls.Load(); n != 1 {
				t.Fatalf("an empty source needs no call: %d calls", n)
			}
			if sealedIn(dir)() != r.installKey {
				t.Fatal("the sealed copy is gone")
			}
		})
	}
}

func TestInstallKeyRemovedWhileTheRelayIsUnreachable(t *testing.T) {
	r := newFakeRelay(t)
	dir := t.TempDir()
	src := newMSISource(t, r.installKey, sealedIn(dir))
	cfg := keyConfig(t, r, dir, src)
	// Nothing listens on port 1, while a port just freed can go to the fake relay.
	cfg.EnrollURL = "http://127.0.0.1:1/support"
	l := mustNew(t, cfg)
	if src.calls.Load() != 1 || src.read() != "" {
		t.Fatalf("not removed once sealed: calls=%d", src.calls.Load())
	}
	for restart := 0; restart < 3; restart++ {
		if _, err := l.Dial(context.Background()); err == nil {
			t.Fatal("dialed a relay that is not there")
		}
		l = mustNew(t, cfg)
	}
	cfg.EnrollURL = r.base() // the relay is back
	l = mustNew(t, cfg)
	dialOK(t, r, l)
	if got := lastSentKey(t, r); got != r.installKey || src.calls.Load() != 1 {
		t.Fatalf("sent %q, calls=%d", got, src.calls.Load())
	}
}

// keyFaultStore is a MemoryStore whose sealed install key misbehaves.
type keyFaultStore struct {
	*MemoryStore
	putErr   error
	readBack string // what installKey reads, whatever was put
}

func (s *keyFaultStore) putInstallKey(string) (bool, error) { return false, s.putErr }
func (s *keyFaultStore) installKey() string                 { return s.readBack }

func faultConfig(t *testing.T, r *fakeRelay, st *keyFaultStore, src *msiSource, logs *logLines) Config {
	t.Helper()
	mem, err := NewMemoryStore()
	if err != nil {
		t.Fatal(err)
	}
	st.MemoryStore = mem
	cfg := keyConfig(t, r, t.TempDir(), src)
	cfg.Store = st
	cfg.Logf = logs.logf
	return cfg
}

func TestInstallKeyStaysWhenSealingFails(t *testing.T) {
	r := newFakeRelay(t)
	st := &keyFaultStore{putErr: errors.New("seal failed")}
	src := newMSISource(t, r.installKey, st.installKey)
	logs := &logLines{}
	cfg := faultConfig(t, r, st, src, logs)
	l, err := New(cfg)
	if err == nil {
		if _, err = l.Dial(context.Background()); err == nil {
			t.Fatal("enrolled without a sealed key")
		}
	}
	if strings.Contains(err.Error(), r.installKey) {
		t.Errorf("an install key is in the error: %v", err)
	}
	if src.calls.Load() != 0 || src.read() != r.installKey {
		t.Fatalf("the source must stay: calls=%d", src.calls.Load())
	}
	logs.mustNotContain(t, r.installKey)
}

func TestInstallKeyStaysWhenTheReadBackDiffers(t *testing.T) {
	const stale = "sample-install-key-stale"
	for name, readBack := range map[string]string{"another value": stale, "nothing": ""} {
		t.Run(name, func(t *testing.T) {
			r := newFakeRelay(t)
			fresh := r.installKey
			st := &keyFaultStore{readBack: readBack}
			src := newMSISource(t, fresh, st.installKey)
			logs := &logLines{}
			l := mustNew(t, faultConfig(t, r, st, src, logs))
			if src.calls.Load() != 0 || src.read() != fresh {
				t.Fatalf("the source must stay: calls=%d", src.calls.Load())
			}
			if len(logs.all()) == 0 {
				t.Error("the mismatch is not logged")
			}
			if readBack == "" {
				if _, err := l.Dial(context.Background()); err == nil {
					t.Fatal("enrolled with no sealed key")
				}
			} else {
				// The service still tries to enroll, and a success does not remove a value with no sealed copy.
				if _, err := l.Dial(context.Background()); !errors.Is(err, ErrBadKey) {
					t.Fatalf("want an enrollment try answered bad_key, got %v", err)
				}
				r.mu.Lock()
				r.installKey = readBack
				r.mu.Unlock()
				dialOK(t, r, l)
			}
			if src.calls.Load() != 0 || src.read() != fresh {
				t.Fatalf("the source must stay: calls=%d", src.calls.Load())
			}
			logs.mustNotContain(t, fresh, stale)
		})
	}
}

func TestNewInstallKeyReplacesTheSealedOneBeforeEnrollment(t *testing.T) {
	for _, restart := range []bool{false, true} {
		t.Run(fmt.Sprintf("restart=%v", restart), func(t *testing.T) {
			r := newFakeRelay(t)
			old := r.installKey
			const rotated = "sample-install-key-2"
			r.installKey = rotated
			dir := t.TempDir()
			src := newMSISource(t, old, sealedIn(dir))
			cfg := keyConfig(t, r, dir, src)
			l := mustNew(t, cfg)
			if _, err := l.Dial(context.Background()); !errors.Is(err, ErrBadKey) {
				t.Fatalf("want ErrBadKey, got %v", err)
			}
			if src.read() != "" {
				t.Fatal("the old key is not removed")
			}
			src.value.Store(rotated) // a later install or repair
			if restart {
				l = mustNew(t, cfg)
			}
			dialOK(t, r, l)
			if got := lastSentKey(t, r); got != rotated {
				t.Fatalf("sent %q, want the new key", got)
			}
			if sealedIn(dir)() != rotated || src.read() != "" || src.calls.Load() != 2 {
				t.Fatalf("sealed %q, source %q, calls=%d", sealedIn(dir)(), src.read(), src.calls.Load())
			}
		})
	}
}

func TestRepairOnAnEnrolledPCIsRemovedAgain(t *testing.T) {
	r := newFakeRelay(t)
	first := r.installKey
	dir := t.TempDir()
	src := newMSISource(t, first, sealedIn(dir))
	cfg := keyConfig(t, r, dir, src)
	dialOK(t, r, mustNew(t, cfg))
	for i, value := range []string{first, "sample-install-key-2"} { // the same key again, then a rotated one
		src.value.Store(value)
		l := mustNew(t, cfg)
		if src.read() != "" || src.calls.Load() != int32(i+2) || sealedIn(dir)() != value {
			t.Fatalf("%q: source %q, calls=%d", value, src.read(), src.calls.Load())
		}
		dialOK(t, r, l)
	}
	if n := len(r.sentKeys()); n != 1 {
		t.Fatalf("an enrolled PC enrolled again: %d enrollments", n)
	}
}

func TestFailedRemovalIsTriedAgainAtTheNextPoll(t *testing.T) {
	r := newFakeRelay(t)
	r.enrollError = "bad_key"
	dir := t.TempDir()
	src := newMSISource(t, r.installKey, sealedIn(dir))
	src.stuck.Store(true)
	l := mustNew(t, keyConfig(t, r, dir, src))
	if src.calls.Load() != 1 {
		t.Fatalf("calls=%d", src.calls.Load())
	}
	src.stuck.Store(false)
	if _, err := l.Dial(context.Background()); !errors.Is(err, ErrBadKey) {
		t.Fatalf("want ErrBadKey, got %v", err)
	}
	if src.calls.Load() != 2 || src.read() != "" {
		t.Fatalf("not tried again: calls=%d", src.calls.Load())
	}
}

// A headless build cannot remove its environment variable: the callback runs at every poll and after the
// enrollment, changes nothing and adds nothing to the log.
func TestSourceThatStaysIsHarmless(t *testing.T) {
	r := newFakeRelay(t)
	r.enrollError = "bad_key"
	dir := t.TempDir()
	src := newMSISource(t, r.installKey, sealedIn(dir))
	src.stuck.Store(true)
	logs := &logLines{}
	cfg := keyConfig(t, r, dir, src)
	cfg.Logf = logs.logf
	l := mustNew(t, cfg)
	poll := func() {
		t.Helper()
		if _, err := l.Dial(context.Background()); !errors.Is(err, ErrBadKey) {
			t.Fatalf("want ErrBadKey, got %v", err)
		}
	}
	poll()
	lines, calls := len(logs.all()), src.calls.Load()
	for i := 0; i < 5; i++ {
		poll()
	}
	if got := len(logs.all()); got != lines {
		t.Errorf("the log grows with the polls: %q", logs.all()[lines:])
	}
	if got := src.calls.Load(); got != calls+5 {
		t.Errorf("calls %d -> %d over 5 polls", calls, got)
	}
	r.mu.Lock()
	r.enrollError = ""
	r.mu.Unlock()
	calls = src.calls.Load()
	dialOK(t, r, l)
	if got := src.calls.Load(); got != calls+2 { // the poll, then the second try after the enrollment
		t.Errorf("calls %d -> %d at the enrollment", calls, got)
	}
	logs.mustNotContain(t, r.installKey)
}

// A repair writes another key while the enrollment is under way: it is not removed unsealed.
func TestKeyWrittenDuringEnrollmentIsNotLost(t *testing.T) {
	r := newFakeRelay(t)
	dir := t.TempDir()
	src := newMSISource(t, r.installKey, sealedIn(dir))
	const late = "sample-install-key-late"
	r.onEnroll = func() { src.value.Store(late) }
	dialOK(t, r, mustNew(t, keyConfig(t, r, dir, src)))
	if src.read() != late && sealedIn(dir)() != late {
		t.Fatalf("the later key is lost: source %q, sealed %q", src.read(), sealedIn(dir)())
	}
}
