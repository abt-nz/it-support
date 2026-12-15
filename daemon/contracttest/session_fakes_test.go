// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package contracttest

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"sync"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/ipc"
	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/session"
)

// Black-box doubles for the session manager: a relay uplink, a helper launcher and a scriptable helper that
// speaks §E (hello, consent_result, abort, tiles) plus the README's indicator_state addition.

type jm = map[string]any

func toMap(t testing.TB, v any) jm {
	t.Helper()
	b, err := json.Marshal(v)
	if err != nil {
		t.Fatalf("uplink message is not JSON: %v", err)
	}
	var m jm
	if err := json.Unmarshal(b, &m); err != nil {
		t.Fatalf("uplink message is not an object: %s", b)
	}
	return m
}

type fakeUplink struct {
	t  testing.TB
	mu sync.Mutex
	// all JSON messages sent to the relay, in order
	msgs []jm
	bin  [][]byte
}

func (u *fakeUplink) Send(v any) error {
	m := toMap(u.t, v)
	u.mu.Lock()
	u.msgs = append(u.msgs, m)
	u.mu.Unlock()
	return nil
}
func (u *fakeUplink) SendBinary(f []byte) error {
	u.mu.Lock()
	u.bin = append(u.bin, append([]byte(nil), f...))
	u.mu.Unlock()
	return nil
}
func (u *fakeUplink) ResetScreenWindow() {}

func (u *fakeUplink) snapshot() []jm {
	u.mu.Lock()
	defer u.mu.Unlock()
	return append([]jm(nil), u.msgs...)
}
func (u *fakeUplink) binaries() [][]byte {
	u.mu.Lock()
	defer u.mu.Unlock()
	return append([][]byte(nil), u.bin...)
}
func (u *fakeUplink) find(t, id string) jm {
	for _, m := range u.snapshot() {
		if m["t"] == t && (id == "" || m["id"] == id) {
			return m
		}
	}
	return nil
}
func (u *fakeUplink) count(t string) int {
	n := 0
	for _, m := range u.snapshot() {
		if m["t"] == t {
			n++
		}
	}
	return n
}

// helperScript decides how a fake helper answers the service.
type helperScript struct {
	consent   string // granted | denied | timeout | silent | <any other literal result string>
	indicator string // shown | hidden | silent
	noHello   bool
}

var happy = helperScript{consent: "granted", indicator: "shown"}

type fakeHelper struct {
	pid, osSession int
	script         helperScript
	in             chan ipc.Frame
	done           chan struct{}
	once           sync.Once

	mu   sync.Mutex
	sent []jm
}

func newFakeHelper(pid int, sessionID string, sc helperScript) *fakeHelper {
	h := &fakeHelper{pid: pid, osSession: 1, script: sc, in: make(chan ipc.Frame, 512), done: make(chan struct{})}
	if !sc.noHello {
		h.push(jm{"t": "hello", "pid": pid, "session_id": sessionID, "desktop": "default",
			"monitors": []jm{{"i": 0, "x": 0, "y": 0, "w": 1920, "h": 1080, "primary": true}}})
	}
	return h
}

func (h *fakeHelper) PID() int          { return h.pid }
func (h *fakeHelper) OSSession() uint32 { return uint32(h.osSession) }

func (h *fakeHelper) push(m jm) {
	b, _ := json.Marshal(m)
	h.pushFrame(ipc.Frame{Kind: ipc.KindJSON, Payload: b})
}
func (h *fakeHelper) pushFrame(f ipc.Frame) {
	select {
	case h.in <- f:
	case <-h.done:
	}
}

func (h *fakeHelper) Send(v any) error {
	select {
	case <-h.done:
		return io.ErrClosedPipe
	default:
	}
	b, _ := json.Marshal(v)
	var m jm
	_ = json.Unmarshal(b, &m)
	h.mu.Lock()
	h.sent = append(h.sent, m)
	h.mu.Unlock()
	switch m["t"] {
	case "consent_request":
		switch h.script.consent {
		case "silent":
		case "granted", "denied", "timeout":
			h.push(jm{"t": "consent_result", "result": h.script.consent})
		default:
			h.push(jm{"t": "consent_result", "result": h.script.consent})
		}
	case "indicator_show":
		switch h.script.indicator {
		case "shown":
			h.push(jm{"t": "indicator_state", "shown": true})
		case "hidden":
			h.push(jm{"t": "indicator_state", "shown": false, "error": "cannot create window"})
		}
	}
	return nil
}

func (h *fakeHelper) Recv() (ipc.Frame, error) {
	select {
	case f := <-h.in:
		return f, nil
	case <-h.done:
		// drain what was queued before the close, then EOF
		select {
		case f := <-h.in:
			return f, nil
		default:
		}
		return ipc.Frame{}, io.EOF
	}
}

func (h *fakeHelper) Close() error {
	h.once.Do(func() { close(h.done) })
	return nil
}
func (h *fakeHelper) closed() bool {
	select {
	case <-h.done:
		return true
	default:
		return false
	}
}

// die simulates the helper process vanishing (crash, killed).
func (h *fakeHelper) die() { _ = h.Close() }

func (h *fakeHelper) received() []jm {
	h.mu.Lock()
	defer h.mu.Unlock()
	return append([]jm(nil), h.sent...)
}
func (h *fakeHelper) got(t string) []jm {
	var out []jm
	for _, m := range h.received() {
		if m["t"] == t {
			out = append(out, m)
		}
	}
	return out
}
func (h *fakeHelper) index(t string) int {
	for i, m := range h.received() {
		if m["t"] == t {
			return i
		}
	}
	return -1
}

type fakeLauncher struct {
	mu       sync.Mutex
	user     bool
	scripts  []helperScript // consumed per Launch; the last one repeats
	launched []*fakeHelper
	nLaunch  int
	failWith error
	failFrom int // fail every launch with index >= failFrom (1-based) when failWith != nil; 0 = all
}

func (l *fakeLauncher) UserPresent() bool { return l.user }

func (l *fakeLauncher) Launch(ctx context.Context, sessionID string) (session.Helper, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.nLaunch++
	if l.failWith != nil && (l.failFrom == 0 || l.nLaunch >= l.failFrom) {
		return nil, l.failWith
	}
	i := l.nLaunch - 1
	if i >= len(l.scripts) {
		i = len(l.scripts) - 1
	}
	h := newFakeHelper(1000+l.nLaunch, sessionID, l.scripts[i])
	l.launched = append(l.launched, h)
	return h, nil
}

func (l *fakeLauncher) helper(i int) *fakeHelper {
	l.mu.Lock()
	defer l.mu.Unlock()
	if i < len(l.launched) {
		return l.launched[i]
	}
	return nil
}
func (l *fakeLauncher) launches() int {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.nLaunch
}

type rig struct {
	t  *testing.T
	up *fakeUplink
	l  *fakeLauncher
	m  *session.Manager
}

func fastTimeouts() session.Timeouts {
	to := session.DefaultTimeouts
	to.Hello = 500 * time.Millisecond
	to.Indicator = 300 * time.Millisecond
	to.Respawn = 400 * time.Millisecond
	to.ConsentGrace = 200 * time.Millisecond
	to.Clip = 300 * time.Millisecond
	to.Screenshot = 500 * time.Millisecond
	return to
}

func newRig(t *testing.T, scripts ...helperScript) *rig {
	if len(scripts) == 0 {
		scripts = []helperScript{happy}
	}
	r := &rig{t: t, up: &fakeUplink{t: t}, l: &fakeLauncher{user: true, scripts: scripts}}
	r.m = session.New(r.up, r.l, fastTimeouts(), t.Logf)
	t.Cleanup(r.m.Close)
	return r
}

func (r *rig) raw(m jm) link.Message {
	b, _ := json.Marshal(m)
	id, _ := m["id"].(string)
	sid, _ := m["session_id"].(string)
	typ, _ := m["t"].(string)
	return link.Message{T: typ, ID: id, SessionID: sid, Raw: b}
}

func (r *rig) deliver(m jm) { r.m.OnMessage(r.raw(m)) }

// start sends a session_start and returns the request id.
func (r *rig) start(id, sid string, extra jm) {
	m := jm{"t": "session_start", "id": id, "session_id": sid, "mode": "ask", "kind": "manual",
		"operator": jm{"name": "Ivan Operator"}, "purpose": "fix printer", "consent_timeout_s": 1}
	for k, v := range extra {
		if v == nil {
			delete(m, k)
		} else {
			m[k] = v
		}
	}
	r.deliver(m)
}

func (r *rig) waitRes(id string) jm {
	r.t.Helper()
	var got jm
	waitFor(r.t, 5*time.Second, "res for "+id, func() bool { got = r.up.find("res", id); return got != nil })
	return got
}

func waitFor(t testing.TB, d time.Duration, what string, f func() bool) {
	t.Helper()
	end := time.Now().Add(d)
	for time.Now().Before(end) {
		if f() {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for %s", what)
}

func never(t testing.TB, d time.Duration, what string, f func() bool) {
	t.Helper()
	end := time.Now().Add(d)
	for time.Now().Before(end) {
		if f() {
			t.Fatalf("must never happen: %s", what)
		}
		time.Sleep(5 * time.Millisecond)
	}
}

var _ = errors.New
