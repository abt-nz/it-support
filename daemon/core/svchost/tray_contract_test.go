// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package svchost

// Independent tests of the tray manager and the launcher choice, written from PROTOCOL.md "Service <-> tray
// host pipe". Own fakes (prefix ct); the OS side is a fake trayPlatform.

import (
	"context"
	"encoding/json"
	"fmt"
	"net"
	"os"
	"regexp"
	"sync"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/ipc"
	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/requests"
	"github.com/abt-nz/it-support/daemon/core/session"
)

type ctProc struct {
	wts     uint32
	pipe    string
	spawned time.Time
	done    chan struct{}
	once    sync.Once
	mu      sync.Mutex
	conn    net.Conn
	frames  chan map[string]any
	killed  time.Time
}

func (p *ctProc) PID() int              { return os.Getpid() } // the pipe's peer is this very process
func (p *ctProc) Done() <-chan struct{} { return p.done }
func (p *ctProc) Kill() {
	p.once.Do(func() {
		p.mu.Lock()
		p.killed = time.Now()
		if p.conn != nil {
			_ = p.conn.Close()
		}
		p.mu.Unlock()
		close(p.done)
	})
}
func (p *ctProc) isKilled() bool {
	select {
	case <-p.done:
		return true
	default:
		return false
	}
}

// hello dials the tray pipe, says tray_hello and relays every frame of the service into p.frames.
func (p *ctProc) hello() {
	var c net.Conn
	var err error
	for i := 0; i < 100; i++ {
		if c, err = net.Dial("unix", p.pipe); err == nil {
			break
		}
		time.Sleep(5 * time.Millisecond)
	}
	if err != nil {
		return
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
				select {
				case p.frames <- m:
				default:
				}
			}
		}
	}()
	_ = ipc.WriteJSON(c, map[string]any{"t": "tray_hello", "pid": os.Getpid(), "wts_session": p.wts})
}

func (p *ctProc) expect(t *testing.T, typ string) map[string]any {
	t.Helper()
	deadline := time.After(3 * time.Second)
	for {
		select {
		case m := <-p.frames:
			if m["t"] == typ {
				return m
			}
		case <-deadline:
			t.Fatalf("no %s frame", typ)
		}
	}
}

type ctPlatform struct {
	mu       sync.Mutex
	loggedOn map[uint32]bool
	active   uint32
	hasAct   bool
	silent   bool
	spawns   []*ctProc
}

func newCtPlatform(active uint32, sessions ...uint32) *ctPlatform {
	p := &ctPlatform{loggedOn: map[uint32]bool{}, active: active, hasAct: active != 0}
	for _, s := range sessions {
		p.loggedOn[s] = true
	}
	return p
}

func (f *ctPlatform) Sessions() []uint32 {
	f.mu.Lock()
	defer f.mu.Unlock()
	var out []uint32
	for s, on := range f.loggedOn {
		if on {
			out = append(out, s)
		}
	}
	return out
}
func (f *ctPlatform) LoggedOn(wts uint32) bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.loggedOn[wts]
}
func (f *ctPlatform) ActiveSession() (uint32, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.active, f.hasAct
}
func (f *ctPlatform) Identity(wts uint32) (requests.Identity, error) {
	return requests.Identity{SID: "S-1-5-21-5-6-7-" + string(rune('0'+wts)) + "000", Login: `HOST\user` + string(rune('0'+wts)), WTS: wts}, nil
}
func (f *ctPlatform) Spawn(wts uint32, pipe string) (trayProc, error) {
	p := &ctProc{wts: wts, pipe: pipe, spawned: time.Now(), done: make(chan struct{}), frames: make(chan map[string]any, 128)}
	f.mu.Lock()
	f.spawns = append(f.spawns, p)
	silent := f.silent
	f.mu.Unlock()
	if !silent {
		go p.hello()
	}
	return p, nil
}
func (f *ctPlatform) all() []*ctProc {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]*ctProc(nil), f.spawns...)
}
func (f *ctPlatform) forSession(wts uint32) []*ctProc {
	var out []*ctProc
	for _, p := range f.all() {
		if p.wts == wts {
			out = append(out, p)
		}
	}
	return out
}

type ctUp struct{}

func (ctUp) Send(any) error                     { return nil }
func (ctUp) Reply(string, map[string]any) error { return nil }
func (ctUp) ReplyError(string, string) error    { return nil }

func ctMgr(t *testing.T, pf trayPlatform, tm trayTimes, start bool) (*trayMgr, *requests.Router) {
	t.Helper()
	rt := requests.New(requests.Config{Up: ctUp{}, PCName: "HOST"})
	m := newTrayMgr(pf, rt, t.Logf)
	m.tm = tm
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(func() { cancel(); m.Stop() })
	if start {
		m.Start(ctx)
	} else {
		m.mu.Lock()
		m.ctx = ctx
		m.mu.Unlock()
	}
	return m, rt
}

var ctFast = trayTimes{hello: 400 * time.Millisecond, minBackoff: 20 * time.Millisecond, maxBackoff: 80 * time.Millisecond,
	healthy: time.Hour, maxPerHour: 10}

func ctEventually(t *testing.T, what string, cond func() bool) {
	t.Helper()
	end := time.Now().Add(4 * time.Second)
	for time.Now().Before(end) {
		if cond() {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("timed out: %s", what)
}

func ctNever(t *testing.T, d time.Duration, what string, cond func() bool) {
	t.Helper()
	end := time.Now().Add(d)
	for time.Now().Before(end) {
		if cond() {
			t.Fatalf("unexpected: %s", what)
		}
		time.Sleep(5 * time.Millisecond)
	}
}

// ---- spawn rules ----

func trayPipeRe(wts uint32) *regexp.Regexp {
	return regexp.MustCompile(fmt.Sprintf(`tray-%d-[0-9a-f]{32}(\.sock)?$`, wts))
}

func TestCT_TrayOnePerUserSessionOnPipeNamedAfterSession(t *testing.T) {
	pf := newCtPlatform(1, 1, 3) // a console user and an RDP user
	m, rt := ctMgr(t, pf, ctFast, true)
	ctEventually(t, "both trays up", func() bool { return m.hostFor(1) != nil && m.hostFor(3) != nil })
	if n := len(pf.all()); n != 2 {
		t.Fatalf("spawns %d", n)
	}
	for _, p := range pf.all() {
		if !trayPipeRe(p.wts).MatchString(p.pipe) {
			t.Errorf("pipe %q is not tray-<session %d>-<32 hex>", p.pipe, p.wts)
		}
	}
	idA, _ := pf.Identity(1)
	idB, _ := pf.Identity(3)
	if rt.Hosts(idA.SID) != 1 || rt.Hosts(idB.SID) != 1 {
		t.Fatal("each tray host must be registered under its own user's SID")
	}
	// a repeated connect/unlock event for a session that already has a tray starts nothing
	m.Event(session.EvConnect, 1)
	m.Event(session.EvUnlock, 3)
	m.Event(session.EvLogon, 1)
	ctNever(t, 150*time.Millisecond, "second tray in a session", func() bool { return len(pf.all()) > 2 })
	// the tray's first frame is the config for its user
	c := pf.forSession(1)[0].expect(t, "tray_config")
	if c["login"] != idA.Login || c["pc_name"] != "HOST" {
		t.Fatalf("tray_config %v", c)
	}
}

func TestCT_NoTrayWithoutAUserOrAtTheLogonScreen(t *testing.T) {
	pf := newCtPlatform(0) // nobody is logged on
	m, _ := ctMgr(t, pf, ctFast, true)
	// logon screen events: connect/unlock with no user token, and session 0 / invalid ids
	m.Event(session.EvConnect, 1)
	m.Event(session.EvUnlock, 1)
	m.Event(session.EvConnect, 0)
	m.Event(session.EvLogon, 0)
	m.Event(session.EvLogon, 0xFFFFFFFF)
	ctNever(t, 200*time.Millisecond, "tray with no user", func() bool { return len(pf.all()) > 0 })
	// a user logs on: now the same connect event starts one
	pf.mu.Lock()
	pf.loggedOn[1] = true
	pf.mu.Unlock()
	m.Event(session.EvConnect, 1)
	ctEventually(t, "tray after logon", func() bool { return m.hostFor(1) != nil })
}

func TestCT_NoTrayManagerInQuickMode(t *testing.T) {
	pf := newCtPlatform(1, 1)
	a, _ := quickAgent(t, "http://127.0.0.1:1/support", "tk", func(o *Options) { o.tray = pf })
	if a.tray != nil || a.Requests != nil {
		t.Fatal("quick mode must have neither a tray manager nor the request channel")
	}
	a.SessionEvent(session.EvLogon, 1) // never spawns anything
	ctNever(t, 100*time.Millisecond, "tray spawned in quick mode", func() bool { return len(pf.all()) > 0 })
	// control: the installed service takes the injected platform
	inst, err := NewAgent(Options{Version: "261101-test", StateDir: t.TempDir(), EnrollURL: "http://127.0.0.1:1/support",
		AllowInsecure: true, Logf: t.Logf, InstallKey: func() string { return "k" }, NoUpdate: true, tray: pf})
	if err != nil {
		t.Fatal(err)
	}
	if inst.tray == nil || inst.Requests == nil {
		t.Fatal("the installed service lacks the tray manager or the request router")
	}
}

// ---- logoff / respawn ----

func TestCT_LogoffTerminatesTheTrayAndLogonStartsAnother(t *testing.T) {
	pf := newCtPlatform(1, 1)
	m, rt := ctMgr(t, pf, ctFast, true)
	ctEventually(t, "tray up", func() bool { return m.hostFor(1) != nil })
	p := pf.forSession(1)[0]
	id, _ := pf.Identity(1)
	pf.mu.Lock()
	pf.loggedOn[1] = false
	pf.mu.Unlock()
	m.Event(session.EvLogoff, 1)
	ctEventually(t, "tray killed", p.isKilled)
	ctEventually(t, "host gone", func() bool { return m.hostFor(1) == nil && rt.Hosts(id.SID) == 0 })
	ctNever(t, 4*ctFast.maxBackoff, "respawn after logoff", func() bool { return len(pf.forSession(1)) > 1 })
	pf.mu.Lock()
	pf.loggedOn[1] = true
	pf.mu.Unlock()
	ctEventually(t, "tray after the next logon", func() bool {
		m.Event(session.EvLogon, 1)
		return len(pf.forSession(1)) >= 2 && m.hostFor(1) != nil
	})
}

func TestCT_StopTerminatesEveryTray(t *testing.T) {
	pf := newCtPlatform(1, 1, 2)
	m, _ := ctMgr(t, pf, ctFast, true)
	ctEventually(t, "trays up", func() bool { return m.hostFor(1) != nil && m.hostFor(2) != nil })
	m.Stop()
	for _, p := range pf.all() {
		if !p.isKilled() {
			t.Fatalf("tray of session %d survived Stop", p.wts)
		}
	}
}

func TestCT_UnexpectedExitIsRespawnedWithGrowingBackoff(t *testing.T) {
	pf := newCtPlatform(1, 1)
	tm := ctFast
	tm.minBackoff, tm.maxBackoff = 40*time.Millisecond, 160*time.Millisecond
	m, _ := ctMgr(t, pf, tm, true)
	var gaps []time.Duration
	for i := 0; i < 5; i++ {
		ctEventually(t, "tray up", func() bool {
			return len(pf.forSession(1)) > i && m.hostFor(1) != nil && pf.forSession(1)[i].frames != nil && pf.forSession(1)[i].connected()
		})
		p := pf.forSession(1)[i]
		p.Kill()
		killed := time.Now()
		ctEventually(t, "respawn", func() bool { return len(pf.forSession(1)) > i+1 })
		gaps = append(gaps, pf.forSession(1)[i+1].spawned.Sub(killed))
	}
	// 2, 4, 8 .. capped, scaled down: 40, 80, 160, 160, 160 ms (lower bounds, with a little scheduling slack)
	want := []time.Duration{40, 80, 160, 160, 160}
	for i, g := range gaps {
		if g < want[i]*time.Millisecond-15*time.Millisecond {
			t.Errorf("respawn %d after %v, want at least %v", i+1, g, want[i]*time.Millisecond)
		}
		if g > want[i]*time.Millisecond+600*time.Millisecond {
			t.Errorf("respawn %d after %v: far over the cap %v", i+1, g, want[i]*time.Millisecond)
		}
	}
}

func (p *ctProc) connected() bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.conn != nil
}

func TestCT_RespawnCapTenPerHourThenLogonRestarts(t *testing.T) {
	pf := newCtPlatform(1, 1)
	tm := ctFast
	tm.minBackoff, tm.maxBackoff = time.Millisecond, 2*time.Millisecond
	tm.maxPerHour = 10 // the contract's value
	m, _ := ctMgr(t, pf, tm, true)
	for i := 0; i < 10; i++ {
		ctEventually(t, "spawn", func() bool { return len(pf.forSession(1)) > i })
		p := pf.forSession(1)[i]
		ctEventually(t, "up", p.connected)
		p.Kill()
	}
	// the 10th start was the last one: no 11th in this hour
	ctNever(t, 300*time.Millisecond, "an 11th tray within the hour", func() bool { return len(pf.forSession(1)) > 10 })
	if n := len(pf.forSession(1)); n != 10 {
		t.Fatalf("%d spawns, want exactly 10", n)
	}
	// the next logon/connect event starts it again
	ctEventually(t, "restart by event", func() bool {
		m.Event(session.EvLogon, 1)
		return len(pf.forSession(1)) > 10
	})
}

func TestCT_NoHelloIsKilledAfterTheHelloWindow(t *testing.T) {
	pf := newCtPlatform(1, 1)
	pf.silent = true
	tm := ctFast
	tm.hello = 250 * time.Millisecond
	ctMgr(t, pf, tm, true)
	ctEventually(t, "first spawn", func() bool { return len(pf.all()) >= 1 })
	p := pf.all()[0]
	ctEventually(t, "killed for no tray_hello", p.isKilled)
	p.mu.Lock()
	age := p.killed.Sub(p.spawned)
	p.mu.Unlock()
	if age < 200*time.Millisecond {
		t.Fatalf("killed after %v, before the hello window of 250 ms", age)
	}
	ctEventually(t, "respawned", func() bool { return len(pf.all()) >= 2 })
}

func TestCT_HelloOfWrongSessionIsRefused(t *testing.T) {
	pf := newCtPlatform(1, 1)
	pf.silent = true
	m, rt := ctMgr(t, pf, ctFast, true)
	ctEventually(t, "spawn", func() bool { return len(pf.all()) >= 1 })
	p := pf.all()[0]
	go func() { // a tray_hello that names another Windows session
		var c net.Conn
		var err error
		for i := 0; i < 100; i++ {
			if c, err = net.Dial("unix", p.pipe); err == nil {
				break
			}
			time.Sleep(5 * time.Millisecond)
		}
		if err == nil {
			_ = ipc.WriteJSON(c, map[string]any{"t": "tray_hello", "pid": os.Getpid(), "wts_session": 9})
		}
	}()
	ctNever(t, 200*time.Millisecond, "a mismatching tray_hello was registered", func() bool {
		id, _ := pf.Identity(1)
		return m.hostFor(1) != nil || rt.Hosts(id.SID) > 0
	})
}

func TestCT_HostsInQuickHelloAreUntouched(t *testing.T) {
	// the quick hello keeps its own (default) feature list and never advertises the request channel
	if f := quickHelloInfo().Features; f != nil {
		for _, x := range f {
			if x == link.FeatureSupportRequests {
				t.Fatal("quick hello lists support_requests")
			}
		}
	}
	for _, x := range link.DefaultFeatures {
		if x == link.FeatureSupportRequests {
			t.Fatal("DefaultFeatures lists support_requests")
		}
	}
}
