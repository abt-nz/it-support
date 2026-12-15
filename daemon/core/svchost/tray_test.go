// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package svchost

import (
	"context"
	"encoding/json"
	"errors"
	"net"
	"os"
	"sync"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/ipc"
	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/requests"
	"github.com/abt-nz/it-support/daemon/core/session"
)

// fakeTrayProc plays the tray host process: it dials the pipe the service gave it (the peer PID the service
// checks is this test process's own) and behaves as the scenario says.
type fakeTrayProc struct {
	wts      uint32
	pipe     string
	done     chan struct{}
	killOnce sync.Once
	mu       sync.Mutex
	conn     net.Conn
	frames   chan map[string]any
}

func (p *fakeTrayProc) PID() int              { return os.Getpid() }
func (p *fakeTrayProc) Done() <-chan struct{} { return p.done }
func (p *fakeTrayProc) Kill() {
	p.killOnce.Do(func() {
		close(p.done)
		p.mu.Lock()
		if p.conn != nil {
			_ = p.conn.Close()
		}
		p.mu.Unlock()
	})
}

func (p *fakeTrayProc) dialAndHello(helloPID int, wts uint32) error {
	var c net.Conn
	var err error
	for i := 0; i < 50; i++ {
		if c, err = net.Dial("unix", p.pipe); err == nil {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	if err != nil {
		return err
	}
	p.mu.Lock()
	p.conn = c
	p.mu.Unlock()
	go func() {
		for {
			fr, err := ipc.ReadFrame(c)
			if err != nil {
				return
			}
			var m map[string]any
			if json.Unmarshal(fr.Payload, &m) == nil {
				p.frames <- m
			}
		}
	}()
	return ipc.WriteJSON(c, requests.TrayHello{T: "tray_hello", PID: helloPID, WTSSession: wts})
}

type fakePlatform struct {
	mu       sync.Mutex
	sessions []uint32
	active   uint32
	spawns   []*fakeTrayProc
	silent   bool // never says hello
	wrongPID bool
	idErr    error
}

func (f *fakePlatform) Sessions() []uint32 { return f.sessions }
func (f *fakePlatform) LoggedOn(wts uint32) bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	for _, s := range f.sessions {
		if s == wts {
			return true
		}
	}
	return false
}
func (f *fakePlatform) ActiveSession() (uint32, bool) { return f.active, f.active != 0 }
func (f *fakePlatform) Identity(wts uint32) (requests.Identity, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.idErr != nil {
		return requests.Identity{}, f.idErr
	}
	return requests.Identity{SID: "S-1-5-21-1-2-3-" + string(rune('0'+wts)) + "00", Login: `PC\user`, WTS: wts}, nil
}
func (f *fakePlatform) Spawn(wts uint32, pipe string) (trayProc, error) {
	p := &fakeTrayProc{wts: wts, pipe: pipe, done: make(chan struct{}), frames: make(chan map[string]any, 64)}
	f.mu.Lock()
	f.spawns = append(f.spawns, p)
	silent, wrong := f.silent, f.wrongPID
	f.mu.Unlock()
	if !silent {
		go func() {
			pid := os.Getpid()
			if wrong {
				pid++
			}
			_ = p.dialAndHello(pid, wts)
		}()
	}
	return p, nil
}
func (f *fakePlatform) spawned() []*fakeTrayProc {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]*fakeTrayProc(nil), f.spawns...)
}

type nopUp struct{}

func (nopUp) Send(any) error                     { return nil }
func (nopUp) Reply(string, map[string]any) error { return nil }
func (nopUp) ReplyError(string, string) error    { return nil }

func newMgr(t *testing.T, pf *fakePlatform) (*trayMgr, *requests.Router, context.CancelFunc) {
	rt := requests.New(requests.Config{Up: nopUp{}, PCName: "PC"})
	m := newTrayMgr(pf, rt, t.Logf)
	m.tm = trayTimes{hello: 400 * time.Millisecond, minBackoff: 30 * time.Millisecond, maxBackoff: 120 * time.Millisecond,
		healthy: time.Hour, maxPerHour: 4}
	ctx, cancel := context.WithCancel(context.Background())
	m.Start(ctx)
	t.Cleanup(func() { cancel(); m.Stop() })
	return m, rt, cancel
}

func waitFor(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("timed out: %s", what)
}

func TestTrayStartSpawnsOnePerLoggedOnSessionAndAttachesRouter(t *testing.T) {
	pf := &fakePlatform{sessions: []uint32{1, 2}, active: 1}
	m, rt, _ := newMgr(t, pf)
	waitFor(t, "two tray hosts", func() bool { return m.hostFor(1) != nil && m.hostFor(2) != nil })
	if len(pf.spawned()) != 2 {
		t.Fatalf("spawns %d", len(pf.spawned()))
	}
	// the RDP user and the console user are different SIDs, each with its own host
	if rt.Hosts("S-1-5-21-1-2-3-100") != 1 || rt.Hosts("S-1-5-21-1-2-3-200") != 1 {
		t.Fatal("router hosts")
	}
	for _, p := range pf.spawned() {
		select {
		case f := <-p.frames:
			if f["t"] != "tray_config" || f["chat"] != "offline" || f["login"] != `PC\user` {
				t.Fatalf("first frame %v", f)
			}
		case <-time.After(2 * time.Second):
			t.Fatal("no tray_config")
		}
	}
	// Start does not spawn into session 0 or twice
	m.ensure(0)
	m.ensure(1)
	if len(pf.spawned()) != 2 {
		t.Fatal("duplicate spawn")
	}
}

func TestTrayWithoutHelloIsKilledAndRespawned(t *testing.T) {
	pf := &fakePlatform{sessions: []uint32{1}, active: 1, silent: true}
	newMgr(t, pf)
	waitFor(t, "second spawn", func() bool { return len(pf.spawned()) >= 2 })
	first := pf.spawned()[0]
	select {
	case <-first.done:
	case <-time.After(time.Second):
		t.Fatal("a tray with no tray_hello was not terminated")
	}
}

func TestTrayHelloOfAnotherPIDIsRefused(t *testing.T) {
	pf := &fakePlatform{sessions: []uint32{1}, active: 1, wrongPID: true}
	m, _, _ := newMgr(t, pf)
	waitFor(t, "respawn", func() bool { return len(pf.spawned()) >= 2 })
	if m.hostFor(1) != nil {
		t.Fatal("a tray host with the wrong hello was accepted")
	}
}

func TestTrayRespawnBudget(t *testing.T) {
	pf := &fakePlatform{sessions: []uint32{1}, active: 1, silent: true}
	m, _, _ := newMgr(t, pf)
	waitFor(t, "budget spent", func() bool {
		m.mu.Lock()
		defer m.mu.Unlock()
		return len(m.slots) == 0
	})
	if n := len(pf.spawned()); n != 4 {
		t.Fatalf("spawns %d, want the budget of 4", n)
	}
	// a new logon starts over
	pf.mu.Lock()
	pf.silent = false
	pf.mu.Unlock()
	m.Event(session.EvLogon, 1)
	waitFor(t, "host after logon", func() bool { return m.hostFor(1) != nil })
}

func TestTrayLogoffKillsAndLogonSpawns(t *testing.T) {
	pf := &fakePlatform{sessions: []uint32{1}, active: 1}
	m, rt, _ := newMgr(t, pf)
	waitFor(t, "host", func() bool { return m.hostFor(1) != nil })
	m.Event(session.EvLogoff, 1)
	p := pf.spawned()[0]
	select {
	case <-p.done:
	case <-time.After(2 * time.Second):
		t.Fatal("logoff did not terminate the tray")
	}
	waitFor(t, "slot gone", func() bool { return m.hostFor(1) == nil && rt.Hosts("S-1-5-21-1-2-3-100") == 0 })
	time.Sleep(150 * time.Millisecond)
	if len(pf.spawned()) != 1 {
		t.Fatal("respawned after logoff")
	}
	m.Event(session.EvLogon, 1)
	waitFor(t, "new host", func() bool { return m.hostFor(1) != nil })
	// unlock/connect with nobody logged on does nothing
	m.Event(session.EvUnlock, 7)
	if len(pf.spawned()) != 2 {
		t.Fatal("spawn into a session with no user")
	}
}

func TestTrayExitIsRespawnedWithBackoff(t *testing.T) {
	pf := &fakePlatform{sessions: []uint32{1}, active: 1}
	m, _, _ := newMgr(t, pf)
	waitFor(t, "host", func() bool { return m.hostFor(1) != nil })
	pf.spawned()[0].Kill()
	waitFor(t, "respawn", func() bool { return len(pf.spawned()) == 2 && m.hostFor(1) != nil })
}

func TestStopTerminatesTheTrays(t *testing.T) {
	pf := &fakePlatform{sessions: []uint32{1, 2}, active: 1}
	m, _, cancel := newMgr(t, pf)
	waitFor(t, "hosts", func() bool { return m.hostFor(1) != nil && m.hostFor(2) != nil })
	cancel()
	m.Stop()
	for _, p := range pf.spawned() {
		select {
		case <-p.done:
		default:
			t.Fatal("tray left running at service stop")
		}
	}
}

func TestAgentHelloListsSupportRequestsOnlyWhenInstalled(t *testing.T) {
	a, err := NewAgent(Options{Version: "261101-test", StateDir: t.TempDir(), EnrollURL: "http://127.0.0.1:1/support",
		AllowInsecure: true, Logf: t.Logf, InstallKey: func() string { return "k" }, NoUpdate: true})
	if err != nil {
		t.Fatal(err)
	}
	if a.Requests == nil {
		t.Fatal("the installed service has no request router")
	}
	qa, _ := quickAgent(t, "http://127.0.0.1:1/support", "tk", nil)
	if qa.Requests != nil || qa.tray != nil {
		t.Fatal("quick mode has a request router or a tray manager")
	}
	for _, f := range link.DefaultFeatures {
		if f == link.FeatureSupportRequests {
			t.Fatal("DefaultFeatures lists support_requests")
		}
	}
}

func TestTrayUserExitIsNotRespawnedUntilTheNextLogon(t *testing.T) {
	pf := &fakePlatform{sessions: []uint32{1}, active: 1}
	m, _, _ := newMgr(t, pf)
	waitFor(t, "host", func() bool { return m.hostFor(1) != nil })
	p := pf.spawned()[0]
	p.mu.Lock()
	c := p.conn
	p.mu.Unlock()
	if err := ipc.WriteJSON(c, requests.TrayExit{T: "tray_exit"}); err != nil {
		t.Fatal(err)
	}
	select {
	case <-p.done: // the service ends the slot and kills what is left of the process
	case <-time.After(2 * time.Second):
		t.Fatal("the slot did not end on tray_exit")
	}
	time.Sleep(150 * time.Millisecond)
	m.Event(session.EvConnect, 1)
	m.Event(session.EvUnlock, 1)
	time.Sleep(150 * time.Millisecond)
	if n := len(pf.spawned()); n != 1 {
		t.Fatalf("spawns %d after Exit, want 1", n)
	}
	m.Event(session.EvLogon, 1)
	waitFor(t, "a tray after the next logon", func() bool { return len(pf.spawned()) == 2 && m.hostFor(1) != nil })
}

func TestTrayIsNotRespawnedIntoALoggedOffSession(t *testing.T) {
	pf := &fakePlatform{sessions: []uint32{1}, active: 1}
	m, _, _ := newMgr(t, pf)
	waitFor(t, "host", func() bool { return m.hostFor(1) != nil })
	pf.mu.Lock()
	pf.sessions = nil // logged off; the logoff event has not arrived yet
	pf.mu.Unlock()
	pf.spawned()[0].Kill()
	time.Sleep(300 * time.Millisecond)
	if n := len(pf.spawned()); n != 1 {
		t.Fatalf("spawns %d into a logged-off session, want 1", n)
	}
}

func TestTrayKeepsRetryingWhileTheLogonTokenIsNotReady(t *testing.T) {
	pf := &fakePlatform{active: 1, idErr: errors.New("token not ready")} // not "logged on" yet either
	m, _, _ := newMgr(t, pf)
	m.Event(session.EvLogon, 1)
	time.Sleep(100 * time.Millisecond)
	pf.mu.Lock()
	pf.idErr, pf.sessions = nil, []uint32{1}
	pf.mu.Unlock()
	waitFor(t, "a tray once the token is there", func() bool { return m.hostFor(1) != nil })
}
