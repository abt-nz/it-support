// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package svchost

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/ipc"
	"github.com/abt-nz/it-support/daemon/core/requests"
	"github.com/abt-nz/it-support/daemon/core/session"
	"github.com/gorilla/websocket"
)

// The whole way: relay -> agent -> helper and tray host, with the tray platform and the launcher injected.

// ---- a relay that can also send ----

type aRelay struct {
	t      *testing.T
	srv    *httptest.Server
	up     chan struct{}
	frames chan map[string]any
	mu     sync.Mutex
	c      *websocket.Conn
}

func newARelay(t *testing.T) *aRelay {
	r := &aRelay{t: t, up: make(chan struct{}, 4), frames: make(chan map[string]any, 256)}
	mux := http.NewServeMux()
	mux.HandleFunc("/support/enroll", func(w http.ResponseWriter, req *http.Request) {
		ws := "ws" + strings.TrimPrefix(r.srv.URL, "http") + "/support/tunnel"
		_ = json.NewEncoder(w).Encode(map[string]any{"pc_id": "pc_" + strings.Repeat("b", 26), "project_num": "1901",
			"ws_url": ws, "heartbeat_s": 20, "quick": false})
	})
	mux.HandleFunc("/support/tunnel", func(w http.ResponseWriter, req *http.Request) {
		c, err := (&websocket.Upgrader{}).Upgrade(w, req, nil)
		if err != nil {
			return
		}
		defer c.Close()
		var m map[string]any
		if c.ReadJSON(&m) != nil {
			return
		}
		_ = c.WriteJSON(map[string]any{"t": "challenge", "nonce": base64.StdEncoding.EncodeToString(make([]byte, 32))})
		if c.ReadJSON(&m) != nil {
			return
		}
		r.mu.Lock()
		r.c = c
		_ = c.WriteJSON(map[string]any{"t": "welcome", "server_time": float64(time.Now().Unix()), "heartbeat_s": 20, "update": nil})
		r.mu.Unlock()
		r.up <- struct{}{}
		for {
			var f map[string]any
			if err := c.ReadJSON(&f); err != nil {
				return
			}
			if f["t"] == "res" {
				r.frames <- f
			}
		}
	})
	r.srv = httptest.NewServer(mux)
	t.Cleanup(r.srv.Close)
	return r
}

func (r *aRelay) send(v any) {
	r.t.Helper()
	r.mu.Lock()
	defer r.mu.Unlock()
	if err := r.c.WriteJSON(v); err != nil {
		r.t.Fatal(err)
	}
}

func (r *aRelay) start(id, sid, mode string, win int) {
	r.t.Helper()
	sids := map[int]string{9: "S-1-5-21-1-1-1-1001", 18: "S-1-5-21-1-1-1-1002"}
	r.send(map[string]any{"t": "session_start", "id": id, "session_id": sid, "kind": "manual", "mode": mode,
		"participant_id": "p1", "operator": map[string]any{"name": "Op " + sid}, "purpose": "printer",
		"consent_timeout_s": 30, "target": map[string]any{"sid": sids[win], "win_session": win}})
}

// ok waits for the ok reply of request id.
func (r *aRelay) ok(id string, wait time.Duration) {
	r.t.Helper()
	end := time.After(wait)
	for {
		select {
		case f := <-r.frames:
			if f["id"] != id {
				continue
			}
			if f["ok"] != true {
				r.t.Fatalf("res = %v", f)
			}
			return
		case <-end:
			r.t.Fatalf("no res %s within %v", id, wait)
		}
	}
}

// ---- a launcher whose helper answers hello, the consent and the indicator ----

type aHelper struct {
	in      chan ipc.Frame
	closed  chan struct{}
	once    sync.Once
	win     uint32
	prompts chan struct{}
}

func (h *aHelper) push(v any) {
	b, _ := json.Marshal(v)
	select {
	case h.in <- ipc.Frame{Kind: ipc.KindJSON, Payload: b}:
	case <-h.closed:
	}
}
func (h *aHelper) PID() int          { return 4000 + int(h.win) }
func (h *aHelper) OSSession() uint32 { return h.win }
func (h *aHelper) Send(v any) error {
	b, _ := json.Marshal(v)
	var m map[string]any
	_ = json.Unmarshal(b, &m)
	switch m["t"] {
	case "consent_request":
		h.prompts <- struct{}{}
	case "indicator_show":
		go h.push(map[string]any{"t": "indicator_state", "shown": true})
	}
	return nil
}
func (h *aHelper) Recv() (ipc.Frame, error) {
	select {
	case f := <-h.in:
		return f, nil
	case <-h.closed:
		return ipc.Frame{}, io.EOF
	}
}
func (h *aHelper) Close() error { h.once.Do(func() { close(h.closed) }); return nil }

type aLauncher struct {
	tl
	hmu     sync.Mutex
	helpers map[uint32]*aHelper
	prompts chan struct{}
}

func (l *aLauncher) LaunchIn(_ context.Context, sid string, win uint32) (session.Helper, error) {
	h := &aHelper{in: make(chan ipc.Frame, 16), closed: make(chan struct{}), win: win, prompts: l.prompts}
	l.hmu.Lock()
	l.helpers[win] = h
	l.hmu.Unlock()
	go h.push(map[string]any{"t": "hello", "pid": h.PID(), "session_id": sid, "desktop": "default",
		"monitors": []map[string]any{{"i": 0, "x": 0, "y": 0, "w": 1280, "h": 720, "primary": true}}})
	return h, nil
}

func (l *aLauncher) helper(win uint32) *aHelper {
	l.hmu.Lock()
	defer l.hmu.Unlock()
	return l.helpers[win]
}

// ---- tray platform ----

type aTray struct {
	done    chan struct{}
	once    sync.Once
	mu      sync.Mutex
	conn    net.Conn
	notices chan requests.AccessNotice
}

func (p *aTray) PID() int              { return os.Getpid() }
func (p *aTray) Done() <-chan struct{} { return p.done }
func (p *aTray) Kill() {
	p.once.Do(func() {
		close(p.done)
		p.mu.Lock()
		if p.conn != nil {
			_ = p.conn.Close()
		}
		p.mu.Unlock()
	})
}

const (
	aHealthy = "healthy"
	aAbsent  = "absent"
	aStuck   = "never reads"
	aExited  = "exited"
)

type aPlatform struct {
	behave string
	mu     sync.Mutex
	procs  map[uint32][]*aTray
}

func (f *aPlatform) Sessions() []uint32 {
	if f.behave == aAbsent {
		return nil
	}
	return []uint32{9, 18}
}
func (f *aPlatform) LoggedOn(uint32) bool { return f.behave != aAbsent }
func (f *aPlatform) Identity(wts uint32) (requests.Identity, error) {
	sid := "S-1-5-21-1-1-1-1001"
	if wts == 18 {
		sid = "S-1-5-21-1-1-1-1002"
	}
	return requests.Identity{SID: sid, Login: `EXAMPLE\user`, WTS: wts}, nil
}
func (f *aPlatform) Spawn(wts uint32, pipe string) (trayProc, error) {
	p := &aTray{done: make(chan struct{}), notices: make(chan requests.AccessNotice, 64)}
	f.mu.Lock()
	f.procs[wts] = append(f.procs[wts], p)
	f.mu.Unlock()
	go func() {
		c, err := net.Dial("unix", pipe)
		if err != nil {
			return
		}
		p.mu.Lock()
		p.conn = c
		p.mu.Unlock()
		if ipc.WriteJSON(c, requests.TrayHello{T: "tray_hello", PID: os.Getpid(), WTSSession: wts}) != nil {
			return
		}
		switch f.behave {
		case aStuck:
		case aExited:
			// Read one frame (the host is attached), then die.
			_, _ = ipc.ReadFrame(c)
			p.Kill()
		default:
			for {
				fr, err := ipc.ReadFrame(c)
				if err != nil {
					return
				}
				var n requests.AccessNotice
				if json.Unmarshal(fr.Payload, &n) == nil && n.T == "access_notice" {
					p.notices <- n
				}
			}
		}
	}()
	return p, nil
}

func (f *aPlatform) tray(wts uint32, i int) *aTray {
	f.mu.Lock()
	defer f.mu.Unlock()
	if i >= len(f.procs[wts]) {
		return nil
	}
	return f.procs[wts][i]
}

func (p *aTray) expect(t *testing.T, event string) requests.AccessNotice {
	t.Helper()
	select {
	case n := <-p.notices:
		if n.Event != event {
			t.Fatalf("notice %+v, want %s", n, event)
		}
		return n
	case <-time.After(10 * time.Second):
		t.Fatalf("no %s notice", event)
		return requests.AccessNotice{}
	}
}

func accessAgent(t *testing.T, behave string) (*Agent, *aRelay, *aLauncher, *aPlatform) {
	t.Helper()
	r := newARelay(t)
	l := &aLauncher{tl: tl{users: tUsers()}, helpers: map[uint32]*aHelper{}, prompts: make(chan struct{}, 8)}
	pf := &aPlatform{behave: behave, procs: map[uint32][]*aTray{}}
	a, err := NewAgent(Options{Version: "261101-test", StateDir: t.TempDir(), EnrollURL: r.srv.URL + "/support",
		AllowInsecure: true, Logf: t.Logf, InstallKey: func() string { return "k" }, NoUpdate: true, Launcher: l, tray: pf})
	if err != nil {
		t.Fatal(err)
	}
	a.tray.tm = ctFast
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
	select {
	case <-r.up:
	case <-time.After(10 * time.Second):
		t.Fatal("no tunnel")
	}
	return a, r, l, pf
}

// fillTray blocks the writer of a tray host that does not read and fills its queue.
func fillTray(t *testing.T, h *trayHost) {
	t.Helper()
	big := map[string]string{"t": "filler", "x": strings.Repeat("x", 32<<10)}
	full := 0
	for end := time.Now().Add(3 * time.Second); full < 3; {
		for len(h.out) < cap(h.out) {
			select {
			case h.out <- big:
				full = 0
			default:
			}
		}
		time.Sleep(20 * time.Millisecond) // the writer may still take one
		if len(h.out) == cap(h.out) {
			full++
		}
		if time.Now().After(end) {
			t.Fatal("the tray queue does not stay full")
		}
	}
}

func TestAccessStartAndPromptDoNotWaitForTheTray(t *testing.T) {
	for _, behave := range []string{aHealthy, aAbsent, aStuck, aExited} {
		t.Run(behave, func(t *testing.T) {
			a, r, l, pf := accessAgent(t, behave)
			var host *trayHost
			switch behave {
			case aHealthy, aStuck:
				waitFor(t, "tray of session 9", func() bool { host = a.tray.hostFor(9); return host != nil })
				if behave == aStuck {
					fillTray(t, host)
				}
			case aExited:
				waitFor(t, "a tray that exited", func() bool {
					p := pf.tray(9, 0)
					if p == nil {
						return false
					}
					select {
					case <-p.done:
						return true
					default:
						return false
					}
				})
			}
			// a delay and a bound far apart from the scheduling noise of a loaded runner; the bound stays below the delay
			const delay, bound = 5 * time.Second, 4 * time.Second
			a.tray.access.mu.Lock()
			a.tray.access.delay = delay
			a.tray.access.mu.Unlock()
			r.start("r1", "s_a", "ask", 9)
			select {
			case <-l.prompts:
			case <-time.After(bound):
				t.Fatal("the prompt waited")
			}
			if behave == aHealthy {
				if n := pf.tray(9, 0).expect(t, requests.AccessRequest); n.Operator != "Op s_a" || n.LeftS < 20 {
					t.Fatalf("notice = %+v", n)
				}
			}
			l.helper(9).push(map[string]any{"t": "consent_result", "result": "granted"})
			r.ok("r1", bound)
			switch behave {
			case aHealthy:
				pf.tray(9, 0).expect(t, requests.AccessConnected)
			case aStuck:
				waitFor(t, "the stuck tray host is given up", host.closed)
			}
		})
	}
}

func TestAccessReachesTheTrayThroughTheAgent(t *testing.T) {
	a, r, _, pf := accessAgent(t, aHealthy)
	waitFor(t, "two tray hosts", func() bool { return a.tray.hostFor(9) != nil && a.tray.hostFor(18) != nil })
	r.start("r1", "s_a", "no_prompt", 9)
	r.ok("r1", 5*time.Second)
	r.start("r2", "s_b", "no_prompt", 18)
	r.ok("r2", 5*time.Second)
	t9, t18 := pf.tray(9, 0), pf.tray(18, 0)
	if n := t9.expect(t, requests.AccessConnected); n.Operator != "Op s_a" {
		t.Fatalf("session 9: %+v", n)
	}
	if n := t18.expect(t, requests.AccessConnected); n.Operator != "Op s_b" {
		t.Fatalf("session 18: %+v", n)
	}
	t9.Kill()
	waitFor(t, "a new tray in session 9", func() bool { return pf.tray(9, 1) != nil })
	t9 = pf.tray(9, 1)
	if n := t9.expect(t, requests.AccessConnected); n.Operator != "Op s_a" {
		t.Fatalf("replay: %+v", n)
	}
	r.send(map[string]any{"t": "session_stop", "session_id": "s_a", "reason": "operator_close"})
	t9.expect(t, requests.AccessEnded)
	select {
	case n := <-t18.notices:
		t.Fatalf("session 18 heard of session 9: %+v", n)
	case <-time.After(200 * time.Millisecond):
	}
}
