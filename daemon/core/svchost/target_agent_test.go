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
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/session"
	"github.com/abt-nz/it-support/daemon/core/winusers"
	"github.com/gorilla/websocket"
)

// The agent's hello and the win_users reports, from the spec: only the installed service with a
// session.TargetLauncher lists "target_user" and sends hello.win_users / {"t":"win_users"}; the quick EXE and a
// plain launcher never do.

// ---- a relay that accepts anything and records the daemon's frames ----

type tRelay struct {
	t      *testing.T
	srv    *httptest.Server
	hello  chan map[string]any
	frames chan map[string]any
}

func newTRelay(t *testing.T) *tRelay {
	r := &tRelay{t: t, hello: make(chan map[string]any, 4), frames: make(chan map[string]any, 256)}
	mux := http.NewServeMux()
	mux.HandleFunc("/support/enroll", func(w http.ResponseWriter, req *http.Request) {
		var body map[string]any
		_ = json.NewDecoder(req.Body).Decode(&body)
		_, quick := body["quick_ticket"]
		ws := "ws" + strings.TrimPrefix(r.srv.URL, "http") + "/support/tunnel"
		_ = json.NewEncoder(w).Encode(map[string]any{"pc_id": "pc_" + strings.Repeat("b", 26), "project_num": "1901",
			"ws_url": ws, "heartbeat_s": 20, "quick": quick})
	})
	mux.HandleFunc("/support/tunnel", r.tunnel)
	r.srv = httptest.NewServer(mux)
	t.Cleanup(r.srv.Close)
	return r
}

func (r *tRelay) base() string { return r.srv.URL + "/support" }

func (r *tRelay) tunnel(w http.ResponseWriter, req *http.Request) {
	c, err := (&websocket.Upgrader{}).Upgrade(w, req, nil)
	if err != nil {
		return
	}
	defer c.Close()
	var hello map[string]any
	if c.ReadJSON(&hello) != nil || hello["t"] != "hello" {
		return
	}
	nonce := base64.StdEncoding.EncodeToString(make([]byte, 32))
	_ = c.WriteJSON(map[string]any{"t": "challenge", "nonce": nonce})
	var proof map[string]any
	if c.ReadJSON(&proof) != nil {
		return
	}
	r.hello <- hello
	_ = c.WriteJSON(map[string]any{"t": "welcome", "server_time": float64(time.Now().Unix()), "heartbeat_s": 20, "update": nil})
	for {
		var m map[string]any
		if err := c.ReadJSON(&m); err != nil {
			return
		}
		r.frames <- m
	}
}

func (r *tRelay) nextHello() map[string]any {
	r.t.Helper()
	select {
	case h := <-r.hello:
		return h
	case <-time.After(10 * time.Second):
		r.t.Fatal("no hello")
		return nil
	}
}

// frame waits for the next frame of type typ (other frames are skipped).
func (r *tRelay) frame(typ string, wait time.Duration) map[string]any {
	r.t.Helper()
	end := time.After(wait)
	for {
		select {
		case m := <-r.frames:
			if m["t"] == typ {
				return m
			}
		case <-end:
			return nil
		}
	}
}

// ---- launchers ----

type plainL struct{}

func (plainL) UserPresent() bool { return true }
func (plainL) Launch(context.Context, string) (session.Helper, error) {
	return nil, session.ErrNoUser
}

type tl struct {
	plainL
	mu    sync.Mutex
	users []winusers.User
}

func (l *tl) Users() []winusers.User {
	l.mu.Lock()
	defer l.mu.Unlock()
	return append([]winusers.User(nil), l.users...)
}
func (l *tl) set(u ...winusers.User)         { l.mu.Lock(); l.users = u; l.mu.Unlock() }
func (l *tl) DefaultSession() (uint32, bool) { return 0, false }
func (l *tl) LaunchIn(context.Context, string, uint32) (session.Helper, error) {
	return nil, session.ErrNoUser
}

var _ session.TargetLauncher = (*tl)(nil)

func tUsers() []winusers.User {
	return []winusers.User{
		{WinSession: 18, SID: "S-1-5-21-1-1-1-1002", Login: `EXAMPLE\alice`, State: "active"},
		{WinSession: 9, SID: "S-1-5-21-1-1-1-1001", Login: `EXAMPLE\aaron`, State: "active", Console: true},
	}
}

func runAgent(t *testing.T, o Options) *Agent {
	t.Helper()
	a, err := NewAgent(o)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { _ = a.Run(ctx); close(done) }()
	t.Cleanup(func() {
		cancel()
		select {
		case <-done:
		case <-time.After(10 * time.Second):
			t.Error("agent Run did not stop")
		}
	})
	return a
}

func serviceOpts(t *testing.T, r *tRelay, l session.Launcher) Options {
	return Options{Version: "261101-test", StateDir: t.TempDir(), EnrollURL: r.base(), AllowInsecure: true, Logf: t.Logf,
		InstallKey: func() string { return "k" }, NoUpdate: true, Launcher: l}
}

func features(t *testing.T, hello map[string]any) []string {
	t.Helper()
	raw, ok := hello["features"].([]any)
	if !ok {
		t.Fatalf("no features in the hello: %v", hello)
	}
	var out []string
	for _, f := range raw {
		out = append(out, f.(string))
	}
	return out
}

func has(l []string, s string) bool {
	for _, x := range l {
		if x == s {
			return true
		}
	}
	return false
}

func TestAgentWithATargetLauncherListsTheFeatureAndTheUsers(t *testing.T) {
	r := newTRelay(t)
	l := &tl{users: tUsers()}
	runAgent(t, serviceOpts(t, r, l))
	hello := r.nextHello()
	f := features(t, hello)
	if !has(f, "target_user") {
		t.Fatalf("features %v lack target_user", f)
	}
	if !has(f, "support_requests") {
		t.Fatalf("features %v lost support_requests", f)
	}
	for _, d := range link.DefaultFeatures {
		if !has(f, d) {
			t.Fatalf("features %v lost %s", f, d)
		}
	}
	arr, ok := hello["win_users"].([]any)
	if !ok || len(arr) != 2 {
		t.Fatalf("hello.win_users = %#v", hello["win_users"])
	}
	// canonical: sorted by win_session
	e0, _ := arr[0].(map[string]any)
	e1, _ := arr[1].(map[string]any)
	if e0["win_session"] != float64(9) || e1["win_session"] != float64(18) || e1["sid"] != "S-1-5-21-1-1-1-1002" ||
		e1["login"] != `EXAMPLE\alice` || e1["state"] != "active" || e0["console"] != true || e1["console"] != false {
		t.Fatalf("win_users = %v", arr)
	}
}

func TestAgentHelloWithNobodyLoggedOnSendsAnEmptyList(t *testing.T) {
	r := newTRelay(t)
	runAgent(t, serviceOpts(t, r, &tl{}))
	hello := r.nextHello()
	v, ok := hello["win_users"]
	if !ok {
		t.Fatal("hello.win_users is absent: nobody logged on must be []")
	}
	if arr, isArr := v.([]any); !isArr || len(arr) != 0 {
		t.Fatalf("win_users = %#v, want []", v)
	}
}

func TestAgentSendsAWinUsersSnapshotAfterTheWelcome(t *testing.T) {
	r := newTRelay(t)
	l := &tl{users: tUsers()}
	runAgent(t, serviceOpts(t, r, l))
	r.nextHello()
	f := r.frame("win_users", 5*time.Second)
	if f == nil {
		t.Fatal("no win_users frame after the welcome (forced send)")
	}
	users, _ := f["users"].([]any)
	if len(users) != 2 {
		t.Fatalf("frame %v", f)
	}
}

func TestAgentSessionEventsKickTheReporter(t *testing.T) {
	r := newTRelay(t)
	l := &tl{users: tUsers()}
	a := runAgent(t, serviceOpts(t, r, l))
	r.nextHello()
	if r.frame("win_users", 5*time.Second) == nil {
		t.Fatal("no first snapshot")
	}
	for _, c := range []struct {
		name string
		ev   session.OSEvent
	}{{"logon", session.EvLogon}, {"connect", session.EvConnect}, {"disconnect", session.EvDisconnect}, {"logoff", session.EvLogoff}} {
		t.Run(c.name, func(t *testing.T) {
			// a new user shows up in the next enumeration, then the OS event arrives
			users := append(tUsers(), winusers.User{WinSession: 40 + uint32(c.ev), SID: "S-1-5-21-1-1-1-40" + string(rune('0'+int(c.ev))),
				Login: `EXAMPLE\u` + c.name, State: "active"})
			l.set(users...)
			a.SessionEvent(c.ev, 40+uint32(c.ev))
			f := r.frame("win_users", 5*time.Second)
			if f == nil {
				t.Fatalf("no win_users frame after %s", c.name)
			}
			if got, _ := f["users"].([]any); len(got) != len(users) {
				t.Fatalf("frame has %d users, want %d", len(got), len(users))
			}
		})
	}
}

// Lock and unlock re-read the list since WinUser.locked is in it (feature logon_screen; PROTOCOL.md "Target user").
func TestAgentLockUnlockKickTheReporter(t *testing.T) {
	r := newTRelay(t)
	l := &tl{users: tUsers()}
	a := runAgent(t, serviceOpts(t, r, l))
	r.nextHello()
	if r.frame("win_users", 5*time.Second) == nil {
		t.Fatal("no first snapshot")
	}
	for _, c := range []struct {
		name   string
		ev     session.OSEvent
		locked bool
	}{{"lock", session.EvLock, true}, {"unlock", session.EvUnlock, false}} {
		t.Run(c.name, func(t *testing.T) {
			users := tUsers()
			users[0].Locked = c.locked
			l.set(users...)
			a.SessionEvent(c.ev, users[0].WinSession)
			f := r.frame("win_users", 5*time.Second)
			if f == nil {
				t.Fatalf("no win_users frame after %s", c.name)
			}
			got, _ := f["users"].([]any)
			var lockedSeen bool
			for _, e := range got {
				if m, _ := e.(map[string]any); m["locked"] == true {
					lockedSeen = true
				}
			}
			if lockedSeen != c.locked {
				t.Fatalf("%s: frame %v, locked seen = %v", c.name, f, lockedSeen)
			}
		})
	}
}

func TestAgentWithAPlainLauncherNeverListsTargetUser(t *testing.T) {
	r := newTRelay(t)
	a := runAgent(t, serviceOpts(t, r, plainL{}))
	hello := r.nextHello()
	f := features(t, hello)
	if has(f, "target_user") {
		t.Fatalf("a plain launcher lists target_user: %v", f)
	}
	if !has(f, "support_requests") {
		t.Fatalf("features %v lost support_requests", f)
	}
	if _, ok := hello["win_users"]; ok {
		t.Fatalf("a plain launcher sends win_users: %v", hello["win_users"])
	}
	if f := r.frame("win_users", 300*time.Millisecond); f != nil {
		t.Fatalf("a plain launcher sends a win_users frame: %v", f)
	}
	a.SessionEvent(session.EvLogon, 3) // must not panic without a reporter
}

func TestQuickAgentNeverListsTargetUserEvenWithATargetLauncher(t *testing.T) {
	r := newTRelay(t)
	store, err := link.NewMemoryStore()
	if err != nil {
		t.Fatal(err)
	}
	l := &tl{users: tUsers()}
	runAgent(t, Options{Version: "261101-test", EnrollURL: r.base(), AllowInsecure: true, Logf: t.Logf,
		Quick: true, QuickTicket: "tk", Store: store, NoUpdate: true, Launcher: l})
	hello := r.nextHello()
	f := features(t, hello)
	if has(f, "target_user") {
		t.Fatalf("the quick hello lists target_user: %v", f)
	}
	if _, ok := hello["win_users"]; ok {
		t.Fatalf("the quick hello carries win_users: %v", hello["win_users"])
	}
	if fr := r.frame("win_users", 300*time.Millisecond); fr != nil {
		t.Fatalf("a quick agent sends win_users: %v", fr)
	}
}
