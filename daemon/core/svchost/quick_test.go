// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package svchost

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sync/atomic"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
)

func quickAgent(t *testing.T, enrollURL, ticket string, extra func(*Options)) (*Agent, string) {
	t.Helper()
	stateDir := filepath.Join(t.TempDir(), "must-not-be-created")
	store, err := link.NewMemoryStore()
	if err != nil {
		t.Fatal(err)
	}
	o := Options{Version: "261101-test", StateDir: stateDir, EnrollURL: enrollURL, AllowInsecure: true, Logf: t.Logf,
		Quick: true, QuickTicket: ticket, Store: store, NoUpdate: true}
	if extra != nil {
		extra(&o)
	}
	a, err := NewAgent(o)
	if err != nil {
		t.Fatal(err)
	}
	return a, stateDir
}

func TestQuickAgentHasNoUpdaterAndTouchesNoStateDir(t *testing.T) {
	a, stateDir := quickAgent(t, "http://127.0.0.1:1/support", "tk", nil)
	if a.Updater != nil {
		t.Fatal("a NoUpdate agent has an updater")
	}
	if err := a.Boot(); err != nil {
		t.Fatalf("Boot with no updater: %v", err)
	}
	if _, err := os.Stat(stateDir); err == nil {
		t.Fatal("the state dir was created in quick mode")
	}
}

func TestServiceAgentStillHasUpdater(t *testing.T) {
	// control: the unchanged service path builds the updater
	a, err := NewAgent(Options{Version: "261101-test", StateDir: t.TempDir(), EnrollURL: "http://127.0.0.1:1/support",
		AllowInsecure: true, Logf: t.Logf, InstallKey: func() string { return "k" }})
	if err != nil {
		t.Fatal(err)
	}
	if a.Updater == nil {
		t.Fatal("the service agent lost its updater")
	}
}

func TestQuickHelloReportsElevated(t *testing.T) {
	h := quickHelloInfo()
	if h.Elevated == nil {
		t.Fatal("quick hello has no elevated flag")
	}
	if *h.Elevated != (os.Geteuid() == 0) {
		t.Fatalf("elevated = %v, euid %d", *h.Elevated, os.Geteuid())
	}
	if helloInfo().Elevated != nil {
		t.Fatal("the service hello must not carry elevated")
	}
}

// Agent.Run of a quick agent returns the link's terminal error (it does not retry for 30 minutes).
func TestQuickAgentRunReturnsBadTicket(t *testing.T) {
	var hits atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		w.WriteHeader(403)
		_, _ = w.Write([]byte(`{"error":"bad_ticket"}`))
	}))
	defer srv.Close()
	a, _ := quickAgent(t, srv.URL+"/support", "qk_spent", nil)
	done := make(chan error, 1)
	go func() { done <- a.Run(context.Background()) }()
	select {
	case err := <-done:
		if !errors.Is(err, link.ErrBadTicket) {
			t.Fatalf("Run = %v, want ErrBadTicket", err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("Run kept retrying a refused ticket")
	}
	if n := hits.Load(); n != 1 {
		t.Fatalf("%d enroll attempts, want 1", n)
	}
}

func TestQuickSessionEndedCallback(t *testing.T) {
	ended := make(chan string, 2)
	a, _ := quickAgent(t, "http://127.0.0.1:1/support", "tk", func(o *Options) {
		o.OnSessionEnded = func(by string) { ended <- by }
	})
	// no session is running: Shutdown must not fire the callback
	a.Session.Shutdown("client_abort")
	select {
	case by := <-ended:
		t.Fatalf("callback fired without a session: %q", by)
	case <-time.After(100 * time.Millisecond):
	}
}

func TestQuickHelloNeverListsSupportRequests(t *testing.T) {
	h := quickHelloInfo()
	if h.Features != nil {
		t.Fatalf("the quick hello sets its own feature list: %v", h.Features)
	}
	// nil Features means link.DefaultFeatures, which must not list the feature
	for _, f := range link.DefaultFeatures {
		if f == link.FeatureSupportRequests {
			t.Fatal("quick hello would list support_requests")
		}
	}
	a, _ := quickAgent(t, "http://127.0.0.1:1/support", "tk", nil)
	if a.Requests != nil {
		t.Fatal("quick mode serves the request channel")
	}
}
