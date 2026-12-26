// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"context"
	"errors"
	"math"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// wantWait checks that a wait is base plus jitter: at least base, at most base + 10 % + 1 s.
func wantWait(t *testing.T, what string, d, base time.Duration) {
	t.Helper()
	if d < base || d > base+base/10+time.Second {
		t.Errorf("%s: wait %s, want %s plus jitter", what, d, base)
	}
}

func TestRetryAfterIsAtMostOneHour(t *testing.T) {
	cases := []struct {
		name   string
		header string // empty: the header is not sent
		want   time.Duration
	}{
		{"huge", "8000000000", time.Hour},
		{"overflows a duration", "10000000000", time.Hour},
		{"bigger than int64", "123456789012345678901234567890", time.Hour},
		{"one hour", "3600", time.Hour},
		{"one hour and a second", "3601", time.Hour},
		{"ordinary", "7", 7 * time.Second},
		{"missing", "", time.Minute},
		{"zero", "0", time.Minute},
		{"negative", "-5", time.Minute},
		{"negative bigger than int64", "-123456789012345678901234567890", time.Minute},
		{"fraction", "1.5", time.Minute},
		{"HTTP date", "Wed, 21 Oct 2026 07:28:00 GMT", time.Minute},
	}
	paths := []struct {
		name   string
		enroll func(base string) error
	}{
		{"install key", func(base string) error {
			_, err := postEnroll(context.Background(), http.DefaultClient, base, enrollRequest{InstallKey: "sample-install-key-1"}, true)
			return err
		}},
		{"quick", func(base string) error {
			_, err := postQuickEnroll(context.Background(), http.DefaultClient, base, quickReq(), true)
			return err
		}},
	}
	l := &Link{cfg: Config{MinBackoff: time.Second, MaxBackoff: time.Minute}}
	for _, c := range cases {
		for _, p := range paths {
			t.Run(c.name+"/"+p.name, func(t *testing.T) {
				base, _ := quickRelay(t, func(w http.ResponseWriter, _ *http.Request) {
					if c.header != "" {
						w.Header().Set("Retry-After", c.header)
					}
					w.WriteHeader(http.StatusTooManyRequests)
				})
				err := p.enroll(base)
				var rl *RateLimitedError
				if !errors.As(err, &rl) {
					t.Fatalf("err = %v, want a RateLimitedError", err)
				}
				if rl.RetryAfter != c.want {
					t.Fatalf("RetryAfter = %s, want %s", rl.RetryAfter, c.want)
				}
				b := time.Second
				wantWait(t, "retryDelay", l.retryDelay(err, &b), c.want)
			})
		}
	}
}

func waitLink(t *testing.T, quickTicket string) *Link {
	t.Helper()
	var key atomic.Value
	key.Store("sample-install-key-1")
	cfg := testConfig(t, newFakeRelay(t), t.TempDir(), &key)
	cfg.MinBackoff, cfg.MaxBackoff = 0, 0 // the defaults
	cfg.QuickTicket = quickTicket
	l, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	return l
}

func TestCapacityRejectWaitsAtLeastThirtySeconds(t *testing.T) {
	for _, c := range []struct{ name, ticket string }{{"installed", ""}, {"quick", "qk_t"}} {
		t.Run(c.name, func(t *testing.T) {
			l := waitLink(t, c.ticket)
			b := l.cfg.MinBackoff
			wantWait(t, "first", l.retryDelay(newReject("capacity"), &b), 30*time.Second)
			for range 4 {
				wantWait(t, "further", l.retryDelay(newReject("capacity"), &b), time.Minute)
			}
		})
	}
	t.Run("a longer backoff is not lowered", func(t *testing.T) {
		l := waitLink(t, "")
		b := 45 * time.Second
		wantWait(t, "first", l.retryDelay(newReject("capacity"), &b), 45*time.Second)
		wantWait(t, "second", l.retryDelay(newReject("capacity"), &b), time.Minute)
	})
}

func TestOtherErrorsStartAtTheMinimumBackoff(t *testing.T) {
	for _, c := range []struct {
		name string
		err  error
	}{
		{"busy", newReject("busy")},
		{"unknown reason", newReject("something_else")},
		{"read error", errors.New("link: read: EOF")},
	} {
		t.Run(c.name, func(t *testing.T) {
			l := waitLink(t, "")
			b := l.cfg.MinBackoff
			for _, want := range []time.Duration{time.Second, 2 * time.Second, 4 * time.Second} {
				wantWait(t, c.name, l.retryDelay(c.err, &b), want)
			}
		})
	}
}

func TestLongWaitsKeepTheirLength(t *testing.T) {
	l := waitLink(t, "")
	for _, c := range []struct {
		name string
		err  error
		want time.Duration
	}{
		{"bad key", ErrBadKey, 30 * time.Minute},
		{"revoked", ErrRevoked, 30 * time.Minute},
		{"pc exists", ErrPCExists, time.Hour},
		{"no key", ErrNoInstallKey, 5 * time.Minute},
		{"no enroll URL", ErrNoEnrollURL, 5 * time.Minute},
		{"relay address", ErrRelayAddress, 5 * time.Minute},
		{"replaced", newReject("replaced"), 30 * time.Second},
	} {
		b := l.cfg.MinBackoff
		wantWait(t, c.name, l.retryDelay(c.err, &b), c.want)
	}
}

// startLogged runs l and returns the waits it announces in its "retrying in" log lines, and the errors
// given to the handler on disconnect. Run is stopped by the test cleanup, long before a wait ends.
func startLogged(t *testing.T, l *Link) (<-chan time.Duration, *recorder) {
	t.Helper()
	waits := make(chan time.Duration, 8)
	l.cfg.Logf = func(f string, a ...any) {
		if !strings.Contains(f, "retrying in") || len(a) == 0 {
			return
		}
		d, ok := a[len(a)-1].(time.Duration)
		if !ok {
			return
		}
		select {
		case waits <- d:
		default:
		}
	}
	h := newRecorder()
	startRun(t, l, h.handler())
	return waits, h
}

func nextWait(t *testing.T, waits <-chan time.Duration) time.Duration {
	t.Helper()
	select {
	case d := <-waits:
		return d
	case <-time.After(10 * time.Second):
		t.Fatal("no retry announced")
		return 0
	}
}

func wantCapacityReject(t *testing.T, err error) {
	t.Helper()
	var rj *RejectError
	if !errors.As(err, &rj) || rj.Reason != "capacity" {
		t.Fatalf("err = %v, want a capacity RejectError", err)
	}
}

// capacityRelay enrolls a PC and answers every hello with a capacity refusal.
func capacityRelay(t *testing.T) string {
	t.Helper()
	var srv *httptest.Server
	mux := http.NewServeMux()
	mux.HandleFunc("/support/enroll", func(w http.ResponseWriter, _ *http.Request) {
		ws := "ws" + strings.TrimPrefix(srv.URL, "http") + "/support/tunnel"
		_, _ = w.Write([]byte(`{"pc_id":"pc_` + strings.Repeat("b", 26) + `","project_num":1901,"ws_url":"` + ws + `","heartbeat_s":20,"quick":true}`))
	})
	mux.HandleFunc("/support/tunnel", func(w http.ResponseWriter, req *http.Request) {
		c, err := upgrader.Upgrade(w, req, nil)
		if err != nil {
			return
		}
		defer c.Close()
		var hello map[string]any
		if c.ReadJSON(&hello) != nil {
			return
		}
		_ = c.WriteJSON(map[string]any{"t": "reject", "reason": "capacity"})
	})
	srv = httptest.NewServer(mux)
	t.Cleanup(srv.Close)
	return srv.URL + "/support"
}

func TestCapacityRejectInTheHandshake(t *testing.T) {
	for _, c := range []struct{ name, ticket string }{{"installed", ""}, {"quick", "qk_t"}} {
		t.Run(c.name, func(t *testing.T) {
			var key atomic.Value
			key.Store("sample-install-key-1")
			cfg := testConfig(t, newFakeRelay(t), t.TempDir(), &key)
			cfg.EnrollURL = capacityRelay(t)
			cfg.MinBackoff, cfg.MaxBackoff = 0, 0
			cfg.QuickTicket = c.ticket
			l, err := New(cfg)
			if err != nil {
				t.Fatal(err)
			}
			_, err = l.Dial(context.Background())
			wantCapacityReject(t, err)
			b := l.cfg.MinBackoff
			wantWait(t, "retryDelay", l.retryDelay(err, &b), 30*time.Second)

			waits, _ := startLogged(t, l)
			wantWait(t, "Run", nextWait(t, waits), 30*time.Second)
		})
	}
}

func TestCapacityRejectAfterTheWelcome(t *testing.T) {
	r := newFakeRelay(t)
	var key atomic.Value
	key.Store(r.installKey)
	cfg := testConfig(t, r, t.TempDir(), &key)
	cfg.MinBackoff, cfg.MaxBackoff = 0, 0
	l, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	waits, h := startLogged(t, l)
	rc := r.nextConn(t)
	t.Cleanup(func() { _ = rc.c.Close() })
	waitConnected(t, h)
	rc.send(t, map[string]any{"t": "reject", "reason": "capacity"})
	wantWait(t, "Run", nextWait(t, waits), 30*time.Second)
	select {
	case err := <-h.disc:
		wantCapacityReject(t, err)
		b := l.cfg.MinBackoff
		wantWait(t, "retryDelay", l.retryDelay(err, &b), 30*time.Second)
	case <-time.After(10 * time.Second):
		t.Fatal("no disconnect")
	}
}

func TestJitterBounds(t *testing.T) {
	for _, d := range []time.Duration{0, -1, -time.Second, -time.Hour, math.MinInt64} {
		if j := jitter(d); j != 0 {
			t.Errorf("jitter(%d) = %s, want 0", int64(d), j)
		}
	}
	for _, d := range []time.Duration{1, time.Millisecond, time.Second, 30 * time.Second, time.Hour} {
		for range 200 {
			if j := jitter(d); j < 0 || j >= d/10+time.Second {
				t.Fatalf("jitter(%s) = %s, out of range", d, j)
			}
		}
	}
}

func TestReadTimeoutIsBounded(t *testing.T) {
	// Three times this many seconds, counted in nanoseconds, wraps around int64 to about 2 s.
	wraps := int64(6148914692)
	for _, c := range []struct {
		heartbeat int
		want      time.Duration
	}{
		{math.MinInt, time.Minute},
		{-1, time.Minute},
		{0, time.Minute},
		{5, time.Minute},
		{20, time.Minute},
		{100, 5 * time.Minute},
		{200, 10 * time.Minute},
		{201, 10 * time.Minute},
		{3600, 10 * time.Minute},
		{int(wraps), 10 * time.Minute},
		{math.MaxInt, 10 * time.Minute},
	} {
		if got := readTimeoutFor(Welcome{HeartbeatS: c.heartbeat}); got != c.want {
			t.Errorf("readTimeoutFor(heartbeat_s=%d) = %s, want %s", c.heartbeat, got, c.want)
		}
	}
}
