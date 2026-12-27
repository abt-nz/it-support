// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package svchost

import (
	"context"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// refusingRelay is a plain http relay on loopback that counts requests and refuses them.
func refusingRelay(t *testing.T) (string, *atomic.Int32) {
	hits := &atomic.Int32{}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		hits.Add(1)
		w.WriteHeader(403)
	}))
	t.Cleanup(srv.Close)
	return srv.URL, hits
}

func dialOnce(t *testing.T, a *Agent) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if _, err := a.Link.Dial(ctx); err == nil {
		t.Fatal("connected to a relay that refuses")
	}
}

// An Installed link sends nothing over plain http, so a request that arrives shows that Installed is not set.
func TestInstalledIsNeverSetInQuickMode(t *testing.T) {
	base, hits := refusingRelay(t)
	store, err := link.NewMemoryStore()
	if err != nil {
		t.Fatal(err)
	}
	a, err := NewAgent(Options{Version: "261101-test", EnrollURL: base, Installed: true, Quick: true, QuickTicket: "qk_t",
		Store: store, NoUpdate: true, Logf: t.Logf})
	if err != nil {
		t.Fatal(err)
	}
	dialOnce(t, a)
	if n := hits.Load(); n != 1 {
		t.Fatalf("requests %d, want 1", n)
	}
}

func TestInstalledOptionReachesTheLink(t *testing.T) {
	for _, tc := range []struct {
		name      string
		installed bool
		want      int32
	}{{"service", true, 0}, {"manual run", false, 1}} {
		t.Run(tc.name, func(t *testing.T) {
			base, hits := refusingRelay(t)
			a, err := NewAgent(Options{Version: "261101-test", StateDir: t.TempDir(), EnrollURL: base,
				InstallKey: func() string { return "sample-install-key-1" }, Installed: tc.installed, NoUpdate: true, Logf: t.Logf})
			if err != nil {
				t.Fatal(err)
			}
			dialOnce(t, a)
			if n := hits.Load(); n != tc.want {
				t.Fatalf("requests %d, want %d", n, tc.want)
			}
		})
	}
}
