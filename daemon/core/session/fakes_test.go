// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"context"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"io"
	"sync"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/ipc"
	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/google/uuid"
)

// ---- fake uplink (the relay tunnel) ----

type fakeUp struct {
	mu     sync.Mutex
	msgs   []map[string]any
	bins   [][]byte
	notify chan struct{}
}

func newFakeUp() *fakeUp { return &fakeUp{notify: make(chan struct{}, 1024)} }

func (u *fakeUp) Send(v any) error {
	b, err := json.Marshal(v)
	if err != nil {
		return err
	}
	var m map[string]any
	_ = json.Unmarshal(b, &m)
	u.mu.Lock()
	u.msgs = append(u.msgs, m)
	u.mu.Unlock()
	u.poke()
	return nil
}

func (u *fakeUp) SendBinary(f []byte) error {
	u.mu.Lock()
	u.bins = append(u.bins, append([]byte(nil), f...))
	u.mu.Unlock()
	u.poke()
	return nil
}

func (u *fakeUp) ResetScreenWindow() {}

func (u *fakeUp) poke() {
	select {
	case u.notify <- struct{}{}:
	default:
	}
}

func (u *fakeUp) find(pred func(map[string]any) bool) map[string]any {
	u.mu.Lock()
	defer u.mu.Unlock()
	for _, m := range u.msgs {
		if pred(m) {
			return m
		}
	}
	return nil
}

func (u *fakeUp) binCount() int {
	u.mu.Lock()
	defer u.mu.Unlock()
	return len(u.bins)
}

func (u *fakeUp) lastBin() []byte {
	u.mu.Lock()
	defer u.mu.Unlock()
	if len(u.bins) == 0 {
		return nil
	}
	return u.bins[len(u.bins)-1]
}

// waitFor polls pred until it holds or the deadline passes.
func waitFor(t *testing.T, d time.Duration, what string, pred func() bool) {
	t.Helper()
	end := time.Now().Add(d)
	for time.Now().Before(end) {
		if pred() {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for %s", what)
}

func (u *fakeUp) waitRes(t *testing.T, id string) map[string]any {
	t.Helper()
	var res map[string]any
	waitFor(t, 5*time.Second, "res "+id, func() bool {
		res = u.find(func(m map[string]any) bool { return m["t"] == "res" && m["id"] == id })
		return res != nil
	})
	return res
}

func (u *fakeUp) count(t string) int {
	u.mu.Lock()
	defer u.mu.Unlock()
	n := 0
	for _, m := range u.msgs {
		if m["t"] == t {
			n++
		}
	}
	return n
}

// ---- fake helper ----

// script decides how a fake helper answers.
type script struct {
	consent        string // consent_result value; "" with noConsent = never answer
	noConsent      bool
	indicator      string // "yes" -> indicator_state shown:true, "no" -> shown:false, "no_close" -> shown:false and gone, "abort", "" -> silence
	wrongSessionID bool
	clipText       string // clip_get answer ("" -> "from-pc")
	clipErr        string // when set, clip_get is answered with clip{error: clipErr}
	clipSetErr     string // the error of every clip_set_result; "" = taken
	noClip         bool   // clip_get and clip_set are not answered: the test pushes
	// stall probes (stall_test.go): probe_windows is answered with probeWindows (nil = never), probe_shot with the PNG chunks
	probeWindows map[string]any
	shotPNG      []byte
	// logon screen (logon_screen_test.go): the desktop the hello names ("" = "default") and whether the helper
	// follows the input desktop itself (session.DesktopReporter).
	helloDesktop   string
	reportsDesktop bool
	// indicator_place (place_test.go): answered with these fields (result, reason); nil = never
	place map[string]any
	// paste (paste_test.go): answered with paste_result and these fields; nil = never
	paste map[string]any
	// helper loss (helper_lost_gap_test.go): when set, indicator_show is answered by it, on the sender's
	// goroutine, instead of `indicator`
	onShow func(*fakeHelper)
	// not nil: the write of still_there hangs until it or the helper is closed
	notTaken chan struct{}
}

type fakeHelper struct {
	pid    int
	sc     script
	in     chan ipc.Frame
	mu     sync.Mutex
	sent   []map[string]any
	closed chan struct{}
	once   sync.Once
}

func (h *fakeHelper) PID() int          { return h.pid }
func (h *fakeHelper) OSSession() uint32 { return 1 }

func (h *fakeHelper) ReportsDesktop() bool { return h.sc.reportsDesktop }

func (h *fakeHelper) push(v any) {
	b, _ := json.Marshal(v)
	select {
	case h.in <- ipc.Frame{Kind: ipc.KindJSON, Payload: b}:
	case <-h.closed:
	}
}

func (h *fakeHelper) pushBin(f []byte) {
	select {
	case h.in <- ipc.Frame{Kind: f[0], Payload: f}:
	case <-h.closed:
	}
}

func (h *fakeHelper) Send(v any) error {
	select {
	case <-h.closed:
		return io.ErrClosedPipe
	default:
	}
	b, _ := json.Marshal(v)
	var m map[string]any
	_ = json.Unmarshal(b, &m)
	h.mu.Lock()
	h.sent = append(h.sent, m)
	h.mu.Unlock()
	switch m["t"] {
	case "consent_request":
		if !h.sc.noConsent {
			go h.push(map[string]any{"t": "consent_result", "result": h.sc.consent})
		}
	case "indicator_show":
		if h.sc.onShow != nil {
			h.sc.onShow(h)
			return nil
		}
		switch h.sc.indicator {
		case "yes":
			go h.push(map[string]any{"t": "indicator_state", "shown": true})
		case "no":
			go h.push(map[string]any{"t": "indicator_state", "shown": false, "error": "no window"})
		case "no_close": // the helper's run ends right behind the report
			go func() {
				h.push(map[string]any{"t": "indicator_state", "shown": false, "error": "no window"})
				for len(h.in) > 0 && !h.isClosed() {
					time.Sleep(time.Millisecond)
				}
				_ = h.Close()
			}()
		case "abort":
			go h.push(map[string]any{"t": "abort"})
		}
	case "still_there":
		if h.sc.notTaken != nil { // a helper that takes nothing: the write does not return
			select {
			case <-h.sc.notTaken:
			case <-h.closed:
			}
			return io.ErrClosedPipe
		}
	case "probe_windows":
		if h.sc.probeWindows != nil {
			ans := map[string]any{"t": "probe_windows_result", "req": m["req"]}
			for k, v := range h.sc.probeWindows {
				ans[k] = v
			}
			go h.push(ans)
		}
	case "indicator_place":
		if h.sc.place != nil {
			ans := map[string]any{"t": "indicator_place_result", "req": m["req"]}
			for k, v := range h.sc.place {
				ans[k] = v
			}
			go h.push(ans)
		}
	case "paste":
		if h.sc.paste != nil {
			ans := map[string]any{"t": "paste_result", "req": m["req"]}
			for k, v := range h.sc.paste {
				ans[k] = v
			}
			go h.push(ans)
		}
	case "probe_shot":
		if h.sc.shotPNG != nil {
			tid, _ := uuid.Parse(m["transfer_id"].(string))
			go func() {
				data := h.sc.shotPNG
				for off := 0; off < len(data); off += 1000 {
					end := min(off+1000, len(data))
					f, _ := link.EncodeChunk([16]byte(tid), uint64(off), data[off:end], end >= len(data))
					h.pushBin(f)
				}
			}()
		}
	case "clip_get":
		if h.sc.noClip {
			return nil
		}
		if h.sc.clipErr != "" {
			go h.push(map[string]any{"t": "clip", "req": m["req"], "error": h.sc.clipErr})
			return nil
		}
		text := h.sc.clipText
		if text == "" {
			text = "from-pc"
		}
		go h.push(map[string]any{"t": "clip", "req": m["req"], "text": text})
	case "clip_set":
		if !h.sc.noClip {
			go h.push(map[string]any{"t": "clip_set_result", "req": m["req"], "error": h.sc.clipSetErr})
		}
	}
	return nil
}

func (h *fakeHelper) Recv() (ipc.Frame, error) {
	select {
	case f := <-h.in:
		return f, nil
	case <-h.closed:
		return ipc.Frame{}, io.EOF
	}
}

func (h *fakeHelper) Close() error {
	h.once.Do(func() { close(h.closed) })
	return nil
}

func (h *fakeHelper) isClosed() bool {
	select {
	case <-h.closed:
		return true
	default:
		return false
	}
}

func (h *fakeHelper) sentTypes() []string {
	h.mu.Lock()
	defer h.mu.Unlock()
	out := make([]string, 0, len(h.sent))
	for _, m := range h.sent {
		out = append(out, m["t"].(string))
	}
	return out
}

func (h *fakeHelper) hasSent(t string) bool {
	for _, x := range h.sentTypes() {
		if x == t {
			return true
		}
	}
	return false
}

// ---- fake launcher ----

type fakeLauncher struct {
	mu       sync.Mutex
	scripts  []script // one per launch; the last one repeats
	helpers  []*fakeHelper
	noUser   bool
	failNext bool
}

func (l *fakeLauncher) UserPresent() bool { return !l.noUser }

func (l *fakeLauncher) Launch(ctx context.Context, sessionID string) (Helper, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.failNext {
		return nil, io.ErrUnexpectedEOF
	}
	sc := l.scripts[len(l.scripts)-1]
	if n := len(l.helpers); n < len(l.scripts) {
		sc = l.scripts[n]
	}
	h := &fakeHelper{pid: 1000 + len(l.helpers), sc: sc, in: make(chan ipc.Frame, 64), closed: make(chan struct{})}
	l.helpers = append(l.helpers, h)
	sid := sessionID
	if sc.wrongSessionID {
		sid = "other"
	}
	desktop := sc.helloDesktop
	if desktop == "" {
		desktop = "default"
	}
	go h.push(map[string]any{"t": "hello", "pid": h.pid, "session_id": sid, "desktop": desktop,
		"monitors": []map[string]any{{"i": 0, "x": 0, "y": 0, "w": 1280, "h": 720, "primary": true}}})
	return h, nil
}

func (l *fakeLauncher) helper(i int) *fakeHelper {
	l.mu.Lock()
	defer l.mu.Unlock()
	if i >= len(l.helpers) {
		return nil
	}
	return l.helpers[i]
}

func (l *fakeLauncher) launches() int {
	l.mu.Lock()
	defer l.mu.Unlock()
	return len(l.helpers)
}

// ---- helpers ----

var testTimeouts = Timeouts{
	Hello:        time.Second,
	Indicator:    300 * time.Millisecond,
	Respawn:      400 * time.Millisecond,
	ConsentGrace: 200 * time.Millisecond,
	Clip:         time.Second,
	Screenshot:   time.Second,
	EOFIdle:      30 * time.Millisecond,
	KeyWait:      200 * time.Millisecond,
}

func newTest(t *testing.T, sc ...script) (*Manager, *fakeUp, *fakeLauncher) {
	t.Helper()
	up := newFakeUp()
	l := &fakeLauncher{scripts: sc}
	m := New(up, l, testTimeouts, t.Logf)
	t.Cleanup(m.Close)
	return m, up, l
}

func msg(t *testing.T, fields map[string]any) link.Message {
	t.Helper()
	b, err := json.Marshal(fields)
	if err != nil {
		t.Fatal(err)
	}
	id, _ := fields["id"].(string)
	sid, _ := fields["session_id"].(string)
	tt, _ := fields["t"].(string)
	return link.Message{T: tt, ID: id, SessionID: sid, Raw: b}
}

func startMsg(t *testing.T, id, sid, mode string) link.Message {
	f := map[string]any{"t": "session_start", "id": id, "session_id": sid, "kind": "manual",
		"operator": map[string]any{"name": "Ivan Petrov"}, "purpose": "printer", "consent_timeout_s": 1}
	if mode != "-" {
		f["mode"] = mode
	}
	return msg(t, f)
}

func tile(seq uint32, flags byte) []byte {
	f := make([]byte, link.TileHeaderLen+4)
	f[0] = link.FrameScreenTile
	f[1] = flags
	binary.BigEndian.PutUint32(f[4:8], seq)
	return f
}

// activate runs a granted ask session to active and returns its helper.
func activate(t *testing.T, m *Manager, up *fakeUp, l *fakeLauncher, sid string) *fakeHelper {
	t.Helper()
	m.OnMessage(startMsg(t, "r1", sid, "ask"))
	res := up.waitRes(t, "r1")
	if res["ok"] != true || res["consent"] != "granted" {
		t.Fatalf("start res = %v", res)
	}
	return l.helper(0)
}

func sha256Hex(b []byte) string {
	h := sha256.Sum256(b)
	return hex.EncodeToString(h[:])
}

// curSess is the manager's only session (nil when there is none or several). The caller holds m.mu.
func curSess(m *Manager) *sess { return m.onlyLocked() }

// sessActive reports whether the manager's only session is active with its indicator confirmed. The caller holds m.mu.
func sessActive(m *Manager) bool {
	s := m.onlyLocked()
	return s != nil && s.state == stActive && s.indicatorOK
}
