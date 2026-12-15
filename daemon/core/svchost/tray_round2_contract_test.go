// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package svchost

// Round-2 contract tests of the tray manager, written from PROTOCOL.md "Service <-> tray host pipe" and §E
// "Tray host". Own fakes (prefix r2s); the OS side is an injected trayPlatform.

import (
	"context"
	"encoding/json"
	"net"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/brand"
	"github.com/abt-nz/it-support/daemon/core/ipc"
	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/requests"
)

type r2sProc struct {
	wts    uint32
	pipe   string
	at     time.Time
	done   chan struct{}
	once   sync.Once
	mu     sync.Mutex
	killed time.Time
	conn   interface{ Close() error }
	frames chan map[string]any
}

func (p *r2sProc) PID() int              { return os.Getpid() } // the pipe's peer is this very process
func (p *r2sProc) Done() <-chan struct{} { return p.done }
func (p *r2sProc) Kill() {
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
func (p *r2sProc) isKilled() bool {
	select {
	case <-p.done:
		return true
	default:
		return false
	}
}
func (p *r2sProc) killedAt() time.Time {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.killed
}

// connect dials the pipe, starts relaying the service's frames into p.frames and returns the writer.
func (p *r2sProc) connect(t testing.TB) *r2sConn {
	var c *r2sConn
	for i := 0; i < 200; i++ {
		if nc, err := net.Dial("unix", p.pipe); err == nil {
			c = &r2sConn{nc}
			break
		}
		time.Sleep(5 * time.Millisecond)
	}
	if c == nil {
		if t != nil {
			t.Fatalf("could not dial %s", p.pipe)
		}
		return nil
	}
	p.mu.Lock()
	p.conn = c
	p.mu.Unlock()
	go func() {
		for {
			fr, err := ipc.ReadFrame(c.nc)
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
	return c
}

type r2sPlatform struct {
	mu       sync.Mutex
	sessions []uint32
	silent   bool
	mode     string // "", "wrongpid", "wrongwts", "big"
	procs    []*r2sProc
	pipes    []string
}

func (f *r2sPlatform) Sessions() []uint32 { return f.sessions }
func (f *r2sPlatform) LoggedOn(wts uint32) bool {
	for _, s := range f.sessions {
		if s == wts {
			return true
		}
	}
	return false
}
func (f *r2sPlatform) Identity(wts uint32) (requests.Identity, error) {
	return requests.Identity{SID: "S-1-5-21-70-80-90-" + strconv.Itoa(int(wts)) + "00", Login: `HOST\u` + strconv.Itoa(int(wts)), WTS: wts}, nil
}
func (f *r2sPlatform) Spawn(wts uint32, pipe string) (trayProc, error) {
	p := &r2sProc{wts: wts, pipe: pipe, at: time.Now(), done: make(chan struct{}), frames: make(chan map[string]any, 256)}
	f.mu.Lock()
	f.procs = append(f.procs, p)
	f.pipes = append(f.pipes, pipe)
	silent, mode := f.silent, f.mode
	f.mu.Unlock()
	if !silent {
		go func() {
			c := p.connect(nil)
			if c == nil {
				return
			}
			pid, w := os.Getpid(), wts
			switch mode {
			case "wrongpid":
				pid++
			case "wrongwts":
				w += 40
			}
			_ = ipc.WriteJSON(c.nc, map[string]any{"t": "tray_hello", "pid": pid, "wts_session": w, "full_name": nil})
			if mode == "big" {
				big := `{"t":"chat_send","cmid":"x","text":"` + strings.Repeat("a", ipc.TrayMaxFrame+1) + `"}`
				time.Sleep(50 * time.Millisecond)
				_ = ipc.WriteJSON(c.nc, r2sRaw(big))
			}
		}()
	}
	return p, nil
}
func (f *r2sPlatform) all() []*r2sProc {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]*r2sProc(nil), f.procs...)
}
func (f *r2sPlatform) pipeNames() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]string(nil), f.pipes...)
}

type r2sRaw string

func (r r2sRaw) MarshalJSON() ([]byte, error) { return []byte(r), nil }

type r2sUp struct {
	mu   sync.Mutex
	sent []map[string]any
}

func (u *r2sUp) Send(v any) error {
	b, _ := json.Marshal(v)
	var m map[string]any
	_ = json.Unmarshal(b, &m)
	u.mu.Lock()
	u.sent = append(u.sent, m)
	u.mu.Unlock()
	return nil
}
func (u *r2sUp) Reply(string, map[string]any) error { return nil }
func (u *r2sUp) ReplyError(string, string) error    { return nil }
func (u *r2sUp) count(t string) int {
	u.mu.Lock()
	defer u.mu.Unlock()
	n := 0
	for _, m := range u.sent {
		if m["t"] == t {
			n++
		}
	}
	return n
}

var r2sFast = trayTimes{hello: 400 * time.Millisecond, minBackoff: 60 * time.Millisecond, maxBackoff: 240 * time.Millisecond,
	healthy: time.Hour, maxPerHour: 20}

func r2sMgr(t *testing.T, pf *r2sPlatform) (*trayMgr, *requests.Router, *r2sUp) {
	t.Helper()
	up := &r2sUp{}
	rt := requests.New(requests.Config{Up: up, PCName: "HOST-R2", SyncEvery: -1})
	m := newTrayMgr(pf, rt, t.Logf)
	m.tm = r2sFast
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(func() { cancel(); m.Stop() })
	m.Start(ctx)
	return m, rt, up
}

func r2sEventually(t *testing.T, what string, cond func() bool) {
	t.Helper()
	end := time.Now().Add(5 * time.Second)
	for time.Now().Before(end) {
		if cond() {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("timed out: %s", what)
}

func r2sNever(t *testing.T, d time.Duration, what string, cond func() bool) {
	t.Helper()
	end := time.Now().Add(d)
	for time.Now().Before(end) {
		if cond() {
			t.Fatalf("unexpected: %s", what)
		}
		time.Sleep(5 * time.Millisecond)
	}
}

var r2sPipeRe = regexp.MustCompile(`tray-(\d+)-([0-9a-f]{32})(?:\.sock)?$`)

func TestRound2TrayPipeNameCarriesARandomSuffixThatDiffersOnEveryRespawn(t *testing.T) {
	pf := &r2sPlatform{sessions: []uint32{1, 2}}
	m, _, _ := r2sMgr(t, pf)
	r2sEventually(t, "both hosts", func() bool { return m.hostFor(1) != nil && m.hostFor(2) != nil })
	// kill the tray of session 1 three times (the user ends it): each respawn gets a fresh pipe
	for i := 0; i < 3; i++ {
		var cur *r2sProc
		for _, p := range pf.all() {
			if p.wts == 1 && !p.isKilled() {
				cur = p
			}
		}
		if cur == nil {
			t.Fatal("no live tray of session 1")
		}
		cur.Kill()
		n := i + 2
		r2sEventually(t, "respawn", func() bool {
			c := 0
			for _, p := range pf.all() {
				if p.wts == 1 {
					c++
				}
			}
			return c >= n
		})
		r2sEventually(t, "host back", func() bool { return m.hostFor(1) != nil })
	}
	seen := map[string]bool{}
	for _, name := range pf.pipeNames() {
		mm := r2sPipeRe.FindStringSubmatch(filepath.ToSlash(name))
		if mm == nil {
			t.Fatalf("pipe %q is not tray-<wts>-<32 hex>", name)
		}
		if seen[mm[2]] {
			t.Fatalf("suffix %s used twice", mm[2])
		}
		seen[mm[2]] = true
	}
	if len(seen) < 5 {
		t.Fatalf("%d pipes", len(seen))
	}
	for _, p := range pf.all() {
		mm := r2sPipeRe.FindStringSubmatch(p.pipe)
		if mm == nil || mm[1] != strconv.Itoa(int(p.wts)) {
			t.Fatalf("session %d spawned on %q", p.wts, p.pipe)
		}
	}
}

func TestRound2TrayHelloWithTheWrongPIDOrSessionKillsTheHost(t *testing.T) {
	for _, mode := range []string{"wrongpid", "wrongwts"} {
		pf := &r2sPlatform{sessions: []uint32{1}, mode: mode}
		m, rt, _ := r2sMgr(t, pf)
		id, _ := pf.Identity(1)
		r2sEventually(t, mode+": first host killed", func() bool {
			ps := pf.all()
			return len(ps) >= 1 && ps[0].isKilled()
		})
		r2sNever(t, 150*time.Millisecond, mode+": the host was registered", func() bool {
			return m.hostFor(1) != nil || rt.Hosts(id.SID) > 0
		})
		// it is respawned (with backoff), still refused
		r2sEventually(t, mode+": respawn", func() bool { return len(pf.all()) >= 2 })
	}
}

func TestRound2TrayNoHelloWithinTheWindowKillsTheHost(t *testing.T) {
	pf := &r2sPlatform{sessions: []uint32{1}, silent: true}
	r2sMgr(t, pf)
	r2sEventually(t, "spawn", func() bool { return len(pf.all()) >= 1 })
	p := pf.all()[0]
	r2sEventually(t, "killed with no hello", p.isKilled)
	if age := p.killedAt().Sub(p.at); age < r2sFast.hello-80*time.Millisecond {
		t.Fatalf("killed after %v, before the %v hello window", age, r2sFast.hello)
	}
	r2sEventually(t, "respawn", func() bool { return len(pf.all()) >= 2 })
}

func TestRound2OversizedTrayFrameKillsTheHostAndRespawnsWithBackoff(t *testing.T) {
	pf := &r2sPlatform{sessions: []uint32{1}, mode: "big"}
	m, rt, up := r2sMgr(t, pf)
	id, _ := pf.Identity(1)
	// every incarnation sends one 64 KiB+ frame right after its hello and is terminated for it
	var gaps []time.Duration
	r2sEventually(t, "three incarnations", func() bool { return len(pf.all()) >= 3 })
	r2sEventually(t, "second killed", func() bool { ps := pf.all(); return len(ps) >= 3 && ps[0].isKilled() && ps[1].isKilled() })
	ps := pf.all()
	for i := 0; i < 2; i++ {
		gaps = append(gaps, ps[i+1].at.Sub(ps[i].killedAt()))
	}
	if gaps[0] < r2sFast.minBackoff-25*time.Millisecond {
		t.Fatalf("first respawn %v after the kill, want backoff >= %v", gaps[0], r2sFast.minBackoff)
	}
	if gaps[1] < gaps[0]+r2sFast.minBackoff/2 {
		t.Fatalf("backoff did not grow: %v then %v", gaps[0], gaps[1])
	}
	// the oversized text never reached the router
	if up.count("request_msg") != 0 {
		t.Fatal("an oversized frame was processed")
	}
	_ = m
	_ = rt
	_ = id
}

func TestRound2OversizedFrameUnregistersTheHost(t *testing.T) {
	pf := &r2sPlatform{sessions: []uint32{1}, silent: true}
	m, rt, _ := r2sMgr(t, pf)
	id, _ := pf.Identity(1)
	r2sEventually(t, "spawn", func() bool { return len(pf.all()) >= 1 })
	p := pf.all()[0]
	c := p.connect(t)
	if err := ipc.WriteJSON(c.nc, map[string]any{"t": "tray_hello", "pid": os.Getpid(), "wts_session": 1, "full_name": nil}); err != nil {
		t.Fatal(err)
	}
	r2sEventually(t, "registered", func() bool { return rt.Hosts(id.SID) == 1 })
	big := `{"t":"chat_open","pad":"` + strings.Repeat("p", 200<<10) + `"}`
	go func() { _ = ipc.WriteJSON(c.nc, r2sRaw(big)) }()
	r2sEventually(t, "host terminated", p.isKilled)
	r2sEventually(t, "unregistered", func() bool { return rt.Hosts(id.SID) == 0 && m.hostFor(1) == nil })
}

func TestRound2NoSessionFrameIsEverSentToTheTrayHost(t *testing.T) {
	pf := &r2sPlatform{sessions: []uint32{1}, silent: true}
	m, rt, up := r2sMgr(t, pf)
	id, _ := pf.Identity(1)
	r2sEventually(t, "spawn", func() bool { return len(pf.all()) >= 1 })
	p := pf.all()[0]
	c := p.connect(t)
	if err := ipc.WriteJSON(c.nc, map[string]any{"t": "tray_hello", "pid": os.Getpid(), "wts_session": 1, "full_name": "Ann"}); err != nil {
		t.Fatal(err)
	}
	r2sEventually(t, "registered", func() bool { return rt.Hosts(id.SID) == 1 })
	// the tray host asks for a session: it is ignored (it has no session role)
	_ = ipc.WriteJSON(c.nc, map[string]any{"t": "session_attach", "pipe": "/tmp/x", "session_id": "s_1"})
	_ = ipc.WriteJSON(c.nc, map[string]any{"t": "consent_request"})
	// drive everything the service can say: tunnel up/down, thread, reply, state, an ack
	rt.OnConnected(link.Welcome{Features: []string{link.FeatureSupportRequests}})
	feed := func(v map[string]any) {
		b, _ := json.Marshal(v)
		id, _ := v["id"].(string)
		rt.HandleRelay(link.Message{T: v["t"].(string), ID: id, Raw: b})
	}
	feed(map[string]any{"t": "request_thread", "user": map[string]any{"sid": id.SID}, "request_id": "rq_aaaaaaaaaaaaaaaaaaaa", "state": "open",
		"messages": []any{map[string]any{"id": 1, "from": "support", "text": "hi", "operator": "Bob", "kind": "manual", "shown": false}}, "last_id": 1})
	feed(map[string]any{"t": "request_reply", "id": "x1", "user": map[string]any{"sid": id.SID, "login": id.Login}, "request_id": "rq_aaaaaaaaaaaaaaaaaaaa",
		"msg": map[string]any{"id": 2, "from": "support", "text": "again", "operator": "Bob", "kind": "ai"}})
	feed(map[string]any{"t": "request_state", "user": map[string]any{"sid": id.SID}, "request_id": "rq_aaaaaaaaaaaaaaaaaaaa", "state": "closed", "reason": "support"})
	rt.OnDisconnected()
	time.Sleep(200 * time.Millisecond)
	allowed := map[string]bool{"tray_config": true, "chat_ack": true, "chat_thread": true, "chat_msg": true, "chat_state": true, "profile_result": true}
	n := 0
	for {
		select {
		case f := <-p.frames:
			n++
			if !allowed[f["t"].(string)] {
				t.Fatalf("the tray host got a %q frame: %v", f["t"], f)
			}
			continue
		default:
		}
		break
	}
	if n < 4 {
		t.Fatalf("only %d frames reached the tray host", n)
	}
	// nothing session-shaped went to the relay from the tray either
	for _, typ := range []string{"session_attach", "consent_request", "session_start"} {
		if up.count(typ) != 0 {
			t.Fatalf("%s reached the relay", typ)
		}
	}
	_ = m
}

func TestRound2SupportSessionLaunchDoesNotGoThroughTheTrayHost(t *testing.T) {
	pf := &r2sPlatform{sessions: []uint32{1}}
	m, _, _ := r2sMgr(t, pf)
	r2sEventually(t, "tray host", func() bool { return m.hostFor(1) != nil })
	spawnsBefore := len(pf.all())
	pipesBefore := len(pf.pipeNames())

	// A recording stand-in for the helper executable: the session launcher runs `<exe> --helper --pipe <path>`.
	dir := t.TempDir()
	argsFile := filepath.Join(dir, "args.txt")
	script := filepath.Join(dir, "fakehelper.sh")
	if err := os.WriteFile(script, []byte("#!/bin/sh\necho \"$@\" > "+argsFile+"\nsleep 1\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv(brand.EnvName("HELPER_CMD"), script)
	l := NewLauncher(t.Logf)
	ctx, cancel := context.WithTimeout(context.Background(), 600*time.Millisecond)
	defer cancel()
	_, err := l.Launch(ctx, "s_r2launch") // the stand-in never dials: the launch fails after the wait, which is fine
	if err == nil {
		t.Fatal("a launch with a helper that never connects succeeded")
	}
	b, rerr := os.ReadFile(argsFile)
	if rerr != nil {
		t.Fatalf("the helper executable was not started: %v", rerr)
	}
	args := strings.Fields(string(b))
	if len(args) < 3 || args[0] != "--helper" || args[1] != "--pipe" {
		t.Fatalf("session launch args %q, want --helper --pipe <path>", args)
	}
	for _, a := range args {
		if a == "--tray" || strings.Contains(a, "tray-") {
			t.Fatalf("a support session was launched with tray arguments: %q", args)
		}
	}
	if len(pf.all()) != spawnsBefore || len(pf.pipeNames()) != pipesBefore {
		t.Fatal("the tray platform was used for a support session launch")
	}
	if m.hostFor(1) == nil {
		t.Fatal("the session launch disturbed the tray host")
	}
}

type r2sConn struct{ nc net.Conn }

func (c *r2sConn) Close() error { return c.nc.Close() }
