// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package svchost

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"reflect"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/session"
	"github.com/gorilla/websocket"
)

// The consent requirement in the agent: the hello feature "consent_required" (a hint for the relay), who reads the
// policy, and the poll.

type agentPolicy struct {
	on    atomic.Bool
	reads atomic.Int64
}

func (p *agentPolicy) policy() *session.ConsentPolicy {
	return &session.ConsentPolicy{Source: `HKLM\test\RequireConsent`, Read: func() (bool, string) {
		p.reads.Add(1)
		if p.on.Load() {
			return true, "REG_DWORD 1"
		}
		return false, "not set"
	}}
}

func consentHello(t *testing.T, l session.Launcher, c *session.ConsentPolicy) map[string]any {
	t.Helper()
	r := newTRelay(t)
	o := serviceOpts(t, r, l)
	o.consent = c
	runAgent(t, o)
	return r.nextHello()
}

func consentLaunchers() map[string]session.Launcher {
	return map[string]session.Launcher{
		"plain":   plainL{},
		"target":  &tl{users: tUsers()},
		"console": &cl{tl{users: tUsers()}},
	}
}

func TestHelloListsConsentRequiredWhileOn(t *testing.T) {
	for name, l := range consentLaunchers() {
		t.Run(name, func(t *testing.T) {
			p := &agentPolicy{}
			p.on.Store(true)
			got := features(t, consentHello(t, l, p.policy()))
			want := append(features(t, consentHello(t, l, nil)), "consent_required")
			slices.Sort(got)
			slices.Sort(want)
			if !reflect.DeepEqual(got, want) {
				t.Fatalf("features = %v, want %v", got, want)
			}
		})
	}
}

func TestHelloWithoutTheRequirementIsUnchanged(t *testing.T) {
	for name, l := range consentLaunchers() {
		t.Run(name, func(t *testing.T) {
			p := &agentPolicy{}
			got := consentHello(t, l, p.policy())
			want := consentHello(t, l, nil)
			if !reflect.DeepEqual(got, want) {
				t.Fatalf("hello = %v, want %v", got, want)
			}
			if has(features(t, got), "consent_required") {
				t.Fatalf("hello = %v", got)
			}
		})
	}
}

// dropRelay is a relay that can cut the tunnel, so the daemon dials again.
type dropRelay struct {
	srv   *httptest.Server
	hello chan map[string]any
	mu    sync.Mutex
	conn  *websocket.Conn
}

func newDropRelay(t *testing.T) *dropRelay {
	r := &dropRelay{hello: make(chan map[string]any, 8)}
	mux := http.NewServeMux()
	mux.HandleFunc("/support/enroll", func(w http.ResponseWriter, req *http.Request) {
		ws := "ws" + strings.TrimPrefix(r.srv.URL, "http") + "/support/tunnel"
		_ = json.NewEncoder(w).Encode(map[string]any{"pc_id": "pc_" + strings.Repeat("c", 26), "project_num": "1901",
			"ws_url": ws, "heartbeat_s": 20})
	})
	mux.HandleFunc("/support/tunnel", func(w http.ResponseWriter, req *http.Request) {
		c, err := (&websocket.Upgrader{}).Upgrade(w, req, nil)
		if err != nil {
			return
		}
		defer c.Close()
		var hello, proof map[string]any
		if c.ReadJSON(&hello) != nil || hello["t"] != "hello" {
			return
		}
		_ = c.WriteJSON(map[string]any{"t": "challenge", "nonce": base64.StdEncoding.EncodeToString(make([]byte, 32))})
		if c.ReadJSON(&proof) != nil {
			return
		}
		r.mu.Lock()
		r.conn = c
		r.mu.Unlock()
		_ = c.WriteJSON(map[string]any{"t": "welcome", "server_time": float64(time.Now().Unix()), "heartbeat_s": 20, "update": nil})
		r.hello <- hello
		for {
			if _, _, err := c.ReadMessage(); err != nil {
				return
			}
		}
	})
	r.srv = httptest.NewServer(mux)
	t.Cleanup(r.srv.Close)
	return r
}

func (r *dropRelay) drop() {
	r.mu.Lock()
	defer r.mu.Unlock()
	_ = r.conn.UnderlyingConn().Close()
}

func (r *dropRelay) nextHello(t *testing.T) map[string]any {
	t.Helper()
	select {
	case h := <-r.hello:
		return h
	case <-time.After(20 * time.Second):
		t.Fatal("no hello")
		return nil
	}
}

func TestHelloFeatureIsDecidedAtEveryConnect(t *testing.T) {
	r := newDropRelay(t)
	p := &agentPolicy{}
	runAgent(t, Options{Version: "261101-test", StateDir: t.TempDir(), EnrollURL: r.srv.URL + "/support", AllowInsecure: true,
		Logf: t.Logf, InstallKey: func() string { return "k" }, NoUpdate: true, Launcher: plainL{}, consent: p.policy()})
	if f := features(t, r.nextHello(t)); has(f, "consent_required") {
		t.Fatalf("features = %v", f)
	}
	p.on.Store(true)
	r.drop()
	if f := features(t, r.nextHello(t)); !has(f, "consent_required") {
		t.Fatalf("features after the switch = %v", f)
	}
	// off again: the requirement, and with it the hint, stays until the service restarts
	p.on.Store(false)
	r.drop()
	if f := features(t, r.nextHello(t)); !has(f, "consent_required") {
		t.Fatalf("features after the value was removed = %v", f)
	}
}

func TestQuickAgentNeverReadsTheConsentPolicy(t *testing.T) {
	r := newTRelay(t)
	store, err := link.NewMemoryStore()
	if err != nil {
		t.Fatal(err)
	}
	p := &agentPolicy{}
	p.on.Store(true)
	a := runAgent(t, Options{Version: "261101-test", EnrollURL: r.base(), AllowInsecure: true, Logf: t.Logf,
		Quick: true, QuickTicket: "tk", Store: store, NoUpdate: true, Launcher: plainL{},
		consent: p.policy(), consentPoll: time.Millisecond})
	if f := features(t, r.nextHello()); has(f, "consent_required") {
		t.Fatalf("the quick hello lists it: %v", f)
	}
	if a.Session.CheckConsentPolicy() {
		t.Fatal("a quick agent requires consent by policy")
	}
	if n := p.reads.Load(); n != 0 {
		t.Fatalf("the quick agent read the policy %d times", n)
	}
}

// The headless build has no policy of its own.
func TestHeadlessBuildHasNoConsentPolicy(t *testing.T) {
	if platformConsentPolicy() != nil {
		t.Fatal("a non-Windows build has a consent policy")
	}
	r := newTRelay(t)
	a := runAgent(t, serviceOpts(t, r, plainL{}))
	if f := features(t, r.nextHello()); has(f, "consent_required") {
		t.Fatalf("features = %v", f)
	}
	if a.Session.CheckConsentPolicy() {
		t.Fatal("required")
	}
}

func TestAgentPollsTheConsentPolicyUntilItStops(t *testing.T) {
	r := newTRelay(t)
	p := &agentPolicy{}
	o := serviceOpts(t, r, plainL{})
	o.consent, o.consentPoll = p.policy(), 5*time.Millisecond
	a, err := NewAgent(o)
	if err != nil {
		t.Fatal(err)
	}
	if p.reads.Load() == 0 {
		t.Fatal("the policy was not read at start")
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() { _ = a.Run(ctx); close(done) }()
	r.nextHello() // connected: from here on only the poll reads
	n := p.reads.Load()
	waitFor(t, "polls", func() bool { return p.reads.Load() >= n+5 })
	cancel()
	select {
	case <-done:
	case <-time.After(10 * time.Second):
		t.Fatal("agent Run did not stop")
	}
	n = p.reads.Load()
	time.Sleep(50 * time.Millisecond) // a window in which a leaked poll would show
	if got := p.reads.Load(); got != n {
		t.Fatalf("the policy is still read after Run returned (%d -> %d)", n, got)
	}
}
