// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gorilla/websocket"
)

func TestSameHost(t *testing.T) {
	for _, c := range []struct {
		a, b string
		want bool
	}{
		{"wss://relay.example.com/support/tunnel", "https://relay.example.com/support", true},
		{"wss://Relay.EXAMPLE.com/t", "https://relay.example.com", true},
		{"wss://relay.example.com:8443/t", "https://relay.example.com:443", true},
		{"wss://relay.example.com./t", "https://relay.example.com", true},
		{"wss://user:pw@relay.example.com/t", "https://relay.example.com", true},
		{"wss://10.0.0.1/t", "https://10.0.0.1:9", true},
		{"wss://10.0.0.1/t", "https://10.0.0.2", false},
		{"wss://[::1]/t", "https://[0:0:0:0:0:0:0:1]:8443", true},
		{"wss://[2001:DB8::1]/t", "https://[2001:db8:0:0::1]", true},
		{"wss://[2001:db8::1]/t", "https://[2001:db8::2]", false},
		{"wss://localhost/t", "https://127.0.0.1", false},
		{"wss://relay.example.com.other.test/t", "https://relay.example.com", false},
		{"wss://xrelay.example.com/t", "https://relay.example.com", false},
		{"wss://sub.relay.example.com/t", "https://relay.example.com", false},
		{"wss://example.com/t", "https://relay.example.com", false},
		{"wss://relay.example.com@other.test/t", "https://relay.example.com", false},
		{"wss://other.test/relay.example.com", "https://relay.example.com", false},
		{"wss://xn--bcher-kva.example/t", "https://bücher.example", false},
		{"", "https://relay.example.com", false},
		{"wss://relay.example.com", "", false},
		{"", "", false},
		{"wss://[::1/t", "https://[::1", false},
		{"://", "://", false},
	} {
		if got := sameHost(c.a, c.b); got != c.want {
			t.Errorf("sameHost(%q, %q) = %v, want %v", c.a, c.b, got, c.want)
		}
	}
}

// tlsRelay is fakeRelay behind TLS. It counts requests and can answer with another tunnel address. Its client
// side records every address dialled and lets only loopback ones through.
type tlsRelay struct {
	*fakeRelay
	enrollHits, tunnelHits atomic.Int32
	down                   atomic.Bool
	answerWS               atomic.Value // string: ws_url of the enroll answer

	mu     sync.Mutex
	dialed []string
}

func newTLSRelay(t *testing.T) *tlsRelay {
	r := &tlsRelay{fakeRelay: newFakeRelay(t)}
	r.srv.Close()
	mux := http.NewServeMux()
	mux.HandleFunc("/support/enroll", func(w http.ResponseWriter, req *http.Request) {
		r.enrollHits.Add(1)
		if r.down.Load() {
			w.WriteHeader(503)
			return
		}
		rec := httptest.NewRecorder()
		r.enroll(rec, req)
		body := rec.Body.Bytes()
		if ws, _ := r.answerWS.Load().(string); ws != "" && rec.Code == 200 {
			var m map[string]any
			_ = json.Unmarshal(body, &m)
			m["ws_url"] = ws
			body, _ = json.Marshal(m)
		}
		w.WriteHeader(rec.Code)
		_, _ = w.Write(body)
	})
	mux.HandleFunc("/support/tunnel", func(w http.ResponseWriter, req *http.Request) {
		r.tunnelHits.Add(1)
		r.tunnel(w, req)
	})
	r.srv = httptest.NewTLSServer(mux)
	t.Cleanup(r.srv.Close)
	return r
}

func (r *tlsRelay) dial(ctx context.Context, network, addr string) (net.Conn, error) {
	r.mu.Lock()
	r.dialed = append(r.dialed, addr)
	r.mu.Unlock()
	host, _, err := net.SplitHostPort(addr)
	if ip := net.ParseIP(host); err != nil || ip == nil || !ip.IsLoopback() {
		return nil, fmt.Errorf("test: no network to %s", addr)
	}
	return (&net.Dialer{}).DialContext(ctx, network, addr)
}

// wantOnlyRelayDialed: nothing but the relay's own address was ever dialled.
func (r *tlsRelay) wantOnlyRelayDialed(t *testing.T) {
	t.Helper()
	r.mu.Lock()
	defer r.mu.Unlock()
	own := strings.TrimPrefix(r.srv.URL, "https://")
	if slices.ContainsFunc(r.dialed, func(a string) bool { return a != own }) {
		t.Errorf("dialled %v, want only %s", r.dialed, own)
	}
}

func (r *tlsRelay) ownWS() string {
	return "wss://" + strings.TrimPrefix(r.srv.URL, "https://") + "/support/tunnel"
}

// config is an installed service's configuration against r.
func (r *tlsRelay) config(t *testing.T, dir string, key *atomic.Value) Config {
	cfg := testConfig(t, r.fakeRelay, dir, key)
	tc := r.srv.Client().Transport.(*http.Transport).TLSClientConfig
	cfg.HTTPClient = &http.Client{Timeout: 10 * time.Second,
		Transport: &http.Transport{TLSClientConfig: tc.Clone(), DialContext: r.dial, DisableKeepAlives: true}}
	cfg.Dialer = &websocket.Dialer{TLSClientConfig: &tls.Config{RootCAs: tc.RootCAs}, NetDialContext: r.dial, HandshakeTimeout: 10 * time.Second}
	cfg.Installed = true
	return cfg
}

func installKeyValue(s string) *atomic.Value {
	v := &atomic.Value{}
	v.Store(s)
	return v
}

func newLink(t *testing.T, cfg Config) *Link {
	t.Helper()
	l, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	return l
}

// diskState reads link.json; a missing file is the empty state.
func diskState(t *testing.T, dir string) enrollState {
	t.Helper()
	var st enrollState
	b, err := os.ReadFile(filepath.Join(dir, stateFile))
	if errors.Is(err, os.ErrNotExist) {
		return st
	}
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(b, &st); err != nil {
		t.Fatal(err)
	}
	return st
}

func putDiskState(t *testing.T, dir string, st enrollState) {
	t.Helper()
	b, err := json.Marshal(st)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, stateFile), b, 0o600); err != nil {
		t.Fatal(err)
	}
}

// stopRun stops a Run of startRun and waits for its end.
func stopRun(cancel context.CancelFunc, done chan error) {
	cancel()
	done <- <-done // startRun's cleanup reads it again
}

// enrolledDir is a state directory enrolled at r, with its stored state changed by edit.
func enrolledDir(t *testing.T, r *tlsRelay, edit func(*enrollState)) (string, enrollState) {
	t.Helper()
	dir := t.TempDir()
	dialOK(t, r.fakeRelay, newLink(t, r.config(t, dir, installKeyValue(r.installKey))))
	st := diskState(t, dir)
	if !st.enrolled() || st.WSURL != r.ownWS() {
		t.Fatalf("setup: state %+v", st)
	}
	edit(&st)
	putDiskState(t, dir, st)
	return dir, st
}

const otherWS = "wss://other.invalid/support/tunnel"

func TestInstalledConnectsOverTLS(t *testing.T) {
	r := newTLSRelay(t)
	dir, _ := enrolledDir(t, r, func(*enrollState) {})
	dialOK(t, r.fakeRelay, newLink(t, r.config(t, dir, installKeyValue(""))))
	if n := r.enrollHits.Load(); n != 1 {
		t.Errorf("enrollments %d, a good stored address is used as it is", n)
	}
}

func TestInstalledRefusesPlainAddresses(t *testing.T) {
	t.Run("enroll URL, loopback", func(t *testing.T) {
		r := newFakeRelay(t)
		cfg := testConfig(t, r, t.TempDir(), installKeyValue(r.installKey))
		cfg.Installed = true
		if l, err := New(cfg); err == nil {
			if _, err := l.Dial(context.Background()); err == nil {
				t.Error("connected over plain http")
			}
		}
		r.mu.Lock()
		defer r.mu.Unlock()
		if len(r.enrolls) != 0 {
			t.Errorf("%d enroll requests over plain http", len(r.enrolls))
		}
	})
	t.Run("enroll URL, other host", func(t *testing.T) {
		r := newTLSRelay(t)
		cfg := r.config(t, t.TempDir(), installKeyValue(r.installKey))
		cfg.EnrollURL = "http://relay.invalid/support"
		if l, err := New(cfg); err == nil {
			if _, err := l.Dial(context.Background()); err == nil {
				t.Error("connected")
			}
		}
		r.mu.Lock()
		defer r.mu.Unlock()
		if len(r.dialed) != 0 {
			t.Errorf("dialled %v", r.dialed)
		}
	})
	t.Run("tunnel address in the answer", func(t *testing.T) {
		r := newTLSRelay(t)
		r.answerWS.Store("ws://" + strings.TrimPrefix(r.ownWS(), "wss://"))
		dir := t.TempDir()
		l := newLink(t, r.config(t, dir, installKeyValue(r.installKey)))
		_, err := l.Dial(context.Background())
		if !errors.Is(err, ErrRelayAddress) {
			t.Fatalf("err %v, want ErrRelayAddress", err)
		}
		if st := diskState(t, dir); st.WSURL != "" || st.PCID != "" {
			t.Errorf("stored %+v", st)
		}
		if n := r.tunnelHits.Load(); n != 0 {
			t.Errorf("tunnel requests %d", n)
		}
	})
	t.Run("stored tunnel address", func(t *testing.T) {
		r := newTLSRelay(t)
		dir, _ := enrolledDir(t, r, func(st *enrollState) { st.WSURL = "ws://" + strings.TrimPrefix(st.WSURL, "wss://") })
		dialOK(t, r.fakeRelay, newLink(t, r.config(t, dir, installKeyValue(""))))
		if n := r.enrollHits.Load(); n != 2 {
			t.Errorf("enrollments %d, want a second one", n)
		}
		if st := diskState(t, dir); st.WSURL != r.ownWS() {
			t.Errorf("stored ws_url %q", st.WSURL)
		}
	})
}

func TestInstalledAllowInsecure(t *testing.T) {
	r := newFakeRelay(t)
	cfg := testConfig(t, r, t.TempDir(), installKeyValue(r.installKey))
	cfg.Installed, cfg.AllowInsecure = true, true
	dialOK(t, r, newLink(t, cfg))

	// The host rule stays.
	tr := newTLSRelay(t)
	tr.answerWS.Store(otherWS)
	dir := t.TempDir()
	cfg = tr.config(t, dir, installKeyValue(tr.installKey))
	cfg.AllowInsecure = true
	if _, err := newLink(t, cfg).Dial(context.Background()); !errors.Is(err, ErrRelayAddress) {
		t.Fatalf("err %v, want ErrRelayAddress", err)
	}
	tr.wantOnlyRelayDialed(t)
}

func TestManualRunUnchanged(t *testing.T) {
	t.Run("loopback http, another host", func(t *testing.T) {
		r := newFakeRelay(t)
		cfg := testConfig(t, r, t.TempDir(), installKeyValue(r.installKey))
		cfg.EnrollURL = strings.Replace(cfg.EnrollURL, "127.0.0.1", "localhost", 1) // the answer says 127.0.0.1
		dialOK(t, r, newLink(t, cfg))
	})
	t.Run("plain ws to another machine", func(t *testing.T) {
		r := newTLSRelay(t)
		r.answerWS.Store("ws://other.invalid/support/tunnel")
		dir := t.TempDir()
		cfg := r.config(t, dir, installKeyValue(r.installKey))
		cfg.Installed = false
		if _, err := newLink(t, cfg).Dial(context.Background()); err == nil {
			t.Fatal("connected")
		}
		r.wantOnlyRelayDialed(t)
		if st := diskState(t, dir); st.WSURL != "" {
			t.Errorf("stored %+v", st)
		}
	})
	t.Run("wss on another host", func(t *testing.T) {
		r := newTLSRelay(t)
		r.answerWS.Store(otherWS)
		dir := t.TempDir()
		cfg := r.config(t, dir, installKeyValue(r.installKey))
		cfg.Installed = false
		_, err := newLink(t, cfg).Dial(context.Background())
		if errors.Is(err, ErrRelayAddress) {
			t.Fatal(err)
		}
		if st := diskState(t, dir); st.WSURL != otherWS {
			t.Errorf("stored ws_url %q, want the answer's", st.WSURL)
		}
	})
}

func TestStoredAddressOnAnotherHostEnrollsAgain(t *testing.T) {
	for _, registry := range []bool{true, false} {
		t.Run(fmt.Sprintf("registry=%v", registry), func(t *testing.T) {
			r := newTLSRelay(t)
			dir, old := enrolledDir(t, r, func(st *enrollState) { st.WSURL = otherWS })
			cfg := r.config(t, dir, installKeyValue(""))
			if !registry {
				cfg.EnrollURL = "" // the stored enroll_url is the reference
			}
			dialOK(t, r.fakeRelay, newLink(t, cfg))
			r.wantOnlyRelayDialed(t)
			st := diskState(t, dir)
			if st.PCID != old.PCID || st.MachineID != old.MachineID || st.WSURL != r.ownWS() {
				t.Errorf("state %+v, was %+v", st, old)
			}
			if n := r.enrollHits.Load(); n != 2 {
				t.Errorf("enrollments %d, want 2", n)
			}
		})
	}
}

func TestStoredAddressIsKeptOnDiskUntilEnrolled(t *testing.T) {
	r := newTLSRelay(t)
	dir, old := enrolledDir(t, r, func(st *enrollState) { st.WSURL = otherWS })
	r.down.Store(true)
	l := newLink(t, r.config(t, dir, installKeyValue("")))
	if st := diskState(t, dir); st.WSURL != old.WSURL || st.PCID != old.PCID {
		t.Fatalf("New rewrote the state: %+v", st)
	}
	if _, err := l.Dial(context.Background()); err == nil {
		t.Fatal("connected")
	}
	if st := diskState(t, dir); st.WSURL != old.WSURL || st.PCID != old.PCID {
		t.Fatalf("a failed enrollment rewrote the state: %+v", st)
	}
	r.wantOnlyRelayDialed(t)
	r.down.Store(false)
	dialOK(t, r.fakeRelay, l)
	if st := diskState(t, dir); st.WSURL != r.ownWS() || st.PCID != old.PCID {
		t.Errorf("state %+v", st)
	}
}

func TestInstalledChecksTheAddressAgainAtDial(t *testing.T) {
	r := newTLSRelay(t)
	l := newLink(t, r.config(t, t.TempDir(), installKeyValue(r.installKey)))
	dialOK(t, r.fakeRelay, l)
	l.mu.Lock()
	l.state.WSURL = otherWS
	l.mu.Unlock()
	_, _ = l.Dial(context.Background())
	r.wantOnlyRelayDialed(t)
}

func TestEnrollAnswerOnAnotherHostIsNotStored(t *testing.T) {
	// A plain ws:// address of a real host is refused by the scheme rule; the wait is the same as for a wrong host.
	for _, answer := range []string{otherWS, "ws://other.invalid/support/tunnel", "ws://203.0.113.9/support/tunnel"} {
		t.Run(answer, func(t *testing.T) {
			r := newTLSRelay(t)
			r.answerWS.Store(answer)
			dir := t.TempDir()
			l := newLink(t, r.config(t, dir, installKeyValue(r.installKey)))
			cancel, done := startRun(t, l, newRecorder().handler())
			for end := time.Now().Add(10 * time.Second); r.enrollHits.Load() == 0; time.Sleep(5 * time.Millisecond) {
				if time.Now().After(end) {
					t.Fatal("no enroll request")
				}
			}
			time.Sleep(500 * time.Millisecond) // many backoff periods of the test
			stopRun(cancel, done)
			if n := r.enrollHits.Load(); n != 1 {
				t.Errorf("enroll requests %d, want 1", n)
			}
			if st := diskState(t, dir); st.WSURL != "" || st.PCID != "" {
				t.Errorf("stored %+v", st)
			}
			_, err := l.Dial(context.Background())
			if !errors.Is(err, ErrRelayAddress) {
				t.Fatalf("err %v, want ErrRelayAddress", err)
			}
			b := time.Millisecond
			if d := l.retryDelay(err, &b); d < noKeyDelay {
				t.Errorf("retry after %s, want at least %s", d, noKeyDelay)
			}
			r.wantOnlyRelayDialed(t)
		})
	}
}

func TestNoEnrollURLIsNotDialled(t *testing.T) {
	r := newTLSRelay(t)
	dir, _ := enrolledDir(t, r, func(st *enrollState) { st.EnrollURL = "" })
	tunnels := r.tunnelHits.Load()
	cfg := r.config(t, dir, installKeyValue(""))
	cfg.EnrollURL = ""
	l := newLink(t, cfg)
	_, err := l.Dial(context.Background())
	if !errors.Is(err, ErrNoEnrollURL) {
		t.Fatalf("err %v, want ErrNoEnrollURL", err)
	}
	if n := r.tunnelHits.Load(); n != tunnels {
		t.Errorf("the stored address was dialled")
	}
	b := time.Millisecond
	if d := l.retryDelay(err, &b); d < noKeyDelay {
		t.Errorf("retry after %s, want at least %s", d, noKeyDelay)
	}
}

func TestNoInstallKeyIsExplainedOnce(t *testing.T) {
	r := newTLSRelay(t)
	cfg := r.config(t, t.TempDir(), installKeyValue(""))
	var mu sync.Mutex
	var lines []string
	cfg.Logf = func(format string, args ...any) {
		mu.Lock()
		defer mu.Unlock()
		lines = append(lines, fmt.Sprintf(format, args...))
	}
	count := func() (n int) {
		mu.Lock()
		defer mu.Unlock()
		for _, s := range lines {
			if strings.Contains(s, "PC OFFLINE (no install key)") {
				n++
			}
		}
		return n
	}
	l := newLink(t, cfg)
	cancel, done := startRun(t, l, newRecorder().handler())
	for end := time.Now().Add(10 * time.Second); count() == 0; time.Sleep(5 * time.Millisecond) {
		if time.Now().After(end) {
			t.Fatal("not explained")
		}
	}
	stopRun(cancel, done)
	l.logNoInstallKey() // a later attempt
	if n := count(); n != 1 {
		t.Errorf("explained %d times", n)
	}
}

// An installed agent without a key waits; a key that a repair writes is sealed and removed from its source by the
// poll, and the next attempt enrolls with it at the MSI's address.
func TestInstalledTakesAnInstallKeyWrittenLater(t *testing.T) {
	fastPoll(t)
	r := newTLSRelay(t)
	key := installKeyValue("")
	cfg := r.config(t, t.TempDir(), key)
	cfg.OnInstallKeySealed = func() { key.Store("") }
	var explained atomic.Bool
	cfg.Logf = func(format string, args ...any) {
		if strings.Contains(fmt.Sprintf(format, args...), "PC OFFLINE (no install key)") {
			explained.Store(true)
		}
	}
	l := newLink(t, cfg)
	cancel, done := startRun(t, l, newRecorder().handler())
	eventually(t, "the missing key is not explained", explained.Load)
	key.Store(r.installKey)
	eventually(t, "the source still holds the key", func() bool { s, _ := key.Load().(string); return s == "" })
	stopRun(cancel, done)
	if n := r.enrollHits.Load(); n != 0 {
		t.Fatalf("enrollments before the next attempt: %d", n)
	}
	dialOK(t, r.fakeRelay, l)
	if got := lastSentKey(t, r.fakeRelay); got != r.installKey || r.enrollHits.Load() != 1 {
		t.Errorf("key %q, enrollments %d", got, r.enrollHits.Load())
	}
	r.wantOnlyRelayDialed(t)
}
