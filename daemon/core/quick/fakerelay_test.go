// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package quick

import (
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/helper"
	"github.com/gorilla/websocket"
)

// fakeRelay is a Go stand-in for the relay's quick /enroll and /tunnel: enough to drive a whole quick run
// (enroll with a one-time ticket, PoP handshake, welcome, then the test plays the relay's side of a
// session). Every HTTP request path is recorded so a test can prove what the exe did NOT contact.
type fakeRelay struct {
	t       *testing.T
	srv     *httptest.Server
	ticket  string
	project string

	mu           sync.Mutex
	paths        []string
	enrolls      []map[string]any
	used         bool
	pubkey       string
	pcID         string
	omitQuick    bool   // answer 200 without quick:true
	enrollStatus int    // force a status (0 = normal)
	enrollError  string // body error for the forced status
	welcomeHint  bool   // put an update hint into welcome
	revokeNow    bool   // reject{revoked} at the handshake
	conns        chan *rconn
}

type rconn struct {
	c     *websocket.Conn
	hello map[string]any
	wmu   sync.Mutex
	in    chan map[string]any
}

func newFakeRelay(t *testing.T) *fakeRelay {
	r := &fakeRelay{t: t, ticket: "qk_test_ticket_0123456789", project: "1901", conns: make(chan *rconn, 4),
		pcID: "pc_" + strings.Repeat("a", 26)}
	mux := http.NewServeMux()
	mux.HandleFunc("/", func(w http.ResponseWriter, req *http.Request) { // anything else (e.g. /dist/...) is recorded
		r.record(req.URL.Path)
		http.NotFound(w, req)
	})
	mux.HandleFunc("/support/enroll", r.enroll)
	mux.HandleFunc("/support/tunnel", r.tunnel)
	r.srv = httptest.NewServer(mux)
	t.Cleanup(r.srv.Close)
	return r
}

func (r *fakeRelay) base() string { return r.srv.URL + "/support" }

func (r *fakeRelay) trailer(operator string) *Trailer {
	return &Trailer{EnrollURL: r.base(), Ticket: r.ticket, ProjectNum: r.project, Operator: operator}
}

func (r *fakeRelay) record(p string) {
	r.mu.Lock()
	r.paths = append(r.paths, p)
	r.mu.Unlock()
}

func (r *fakeRelay) seenPaths() []string {
	r.mu.Lock()
	defer r.mu.Unlock()
	return append([]string(nil), r.paths...)
}

func (r *fakeRelay) enrollBodies() []map[string]any {
	r.mu.Lock()
	defer r.mu.Unlock()
	return append([]map[string]any(nil), r.enrolls...)
}

func (r *fakeRelay) enroll(w http.ResponseWriter, req *http.Request) {
	r.record(req.URL.Path)
	var body map[string]any
	if req.Method != http.MethodPost || json.NewDecoder(req.Body).Decode(&body) != nil {
		http.Error(w, `{"error":"bad_request"}`, 400)
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	r.enrolls = append(r.enrolls, body)
	if r.enrollStatus != 0 {
		w.WriteHeader(r.enrollStatus)
		_, _ = w.Write([]byte(`{"error":"` + r.enrollError + `"}`))
		return
	}
	if tk, _ := body["quick_ticket"].(string); tk == "" || tk != r.ticket || r.used {
		w.WriteHeader(403)
		_, _ = w.Write([]byte(`{"error":"bad_ticket"}`))
		return
	}
	r.used = true
	r.pubkey, _ = body["daemon_pubkey"].(string)
	ws := "ws" + strings.TrimPrefix(r.srv.URL, "http") + "/support/tunnel"
	out := map[string]any{"pc_id": r.pcID, "project_num": r.project, "ws_url": ws, "heartbeat_s": 20}
	if !r.omitQuick {
		out["quick"] = true
	}
	_ = json.NewEncoder(w).Encode(out)
}

var wsUp = websocket.Upgrader{}

func (r *fakeRelay) tunnel(w http.ResponseWriter, req *http.Request) {
	r.record(req.URL.Path)
	c, err := wsUp.Upgrade(w, req, nil)
	if err != nil {
		return
	}
	reject := func(reason string, code int) {
		_ = c.WriteJSON(map[string]any{"t": "reject", "reason": reason})
		_ = c.WriteMessage(websocket.CloseMessage, websocket.FormatCloseMessage(code, reason))
		_ = c.Close()
	}
	var hello map[string]any
	if c.ReadJSON(&hello) != nil || hello["t"] != "hello" {
		reject("bad_hello", 4401)
		return
	}
	nonce := make([]byte, 32)
	_, _ = rand.Read(nonce)
	_ = c.WriteJSON(map[string]any{"t": "challenge", "nonce": base64.StdEncoding.EncodeToString(nonce)})
	var proof map[string]any
	if c.ReadJSON(&proof) != nil || proof["t"] != "proof" {
		reject("auth", 4401)
		return
	}
	r.mu.Lock()
	pub, hint, revoked := r.pubkey, r.welcomeHint, r.revokeNow
	r.mu.Unlock()
	sig, _ := base64.StdEncoding.DecodeString(proof["sig"].(string))
	pk, _ := base64.StdEncoding.DecodeString(pub)
	if len(pk) != ed25519.PublicKeySize || !ed25519.Verify(ed25519.PublicKey(pk), link.PoPMessage(nonce, r.pcID, r.project), sig) {
		reject("auth", 4401)
		return
	}
	if revoked {
		reject("revoked", 4403)
		return
	}
	welcome := map[string]any{"t": "welcome", "server_time": float64(time.Now().Unix()), "heartbeat_s": 20, "update": nil}
	if hint {
		welcome["update"] = map[string]any{"version": "261101-29990101-zzz", "sha256": strings.Repeat("ab", 32)}
	}
	_ = c.WriteJSON(welcome)
	rc := &rconn{c: c, hello: hello, in: make(chan map[string]any, 256)}
	go func() { // reader: JSON text frames only; binary tiles are dropped
		defer close(rc.in)
		for {
			kind, data, err := c.ReadMessage()
			if err != nil {
				return
			}
			if kind != websocket.TextMessage {
				continue
			}
			var m map[string]any
			if json.Unmarshal(data, &m) == nil {
				rc.in <- m
			}
		}
	}()
	r.conns <- rc
	<-req.Context().Done() // keep the handler (and so the hijacked conn bookkeeping) alive until the test ends
}

func (r *fakeRelay) nextConn() *rconn {
	r.t.Helper()
	select {
	case rc := <-r.conns:
		return rc
	case <-time.After(10 * time.Second):
		r.t.Fatal("no tunnel connection")
		return nil
	}
}

func (r *fakeRelay) noConn(d time.Duration) bool {
	select {
	case <-r.conns:
		return false
	case <-time.After(d):
		return true
	}
}

func (rc *rconn) send(v any) {
	rc.wmu.Lock()
	defer rc.wmu.Unlock()
	_ = rc.c.WriteJSON(v)
}

// wait reads frames until pred matches (earlier ones are dropped) or d passes.
func (rc *rconn) wait(t *testing.T, d time.Duration, what string, pred func(map[string]any) bool) map[string]any {
	t.Helper()
	end := time.After(d)
	for {
		select {
		case m, ok := <-rc.in:
			if !ok {
				t.Fatalf("tunnel closed while waiting for %s", what)
			}
			if pred(m) {
				return m
			}
		case <-end:
			t.Fatalf("timed out waiting for %s", what)
		}
	}
}

func (rc *rconn) waitRes(t *testing.T, id string) map[string]any {
	t.Helper()
	return rc.wait(t, 15*time.Second, "res "+id, func(m map[string]any) bool { return m["t"] == "res" && m["id"] == id })
}

// closedWithin reports whether the daemon closed the tunnel within d.
func (rc *rconn) closedWithin(d time.Duration) bool {
	end := time.After(d)
	for {
		select {
		case _, ok := <-rc.in:
			if !ok {
				return true
			}
		case <-end:
			return false
		}
	}
}

func (rc *rconn) startSession(t *testing.T, id, sid, mode string) map[string]any {
	t.Helper()
	rc.send(map[string]any{"t": "session_start", "id": id, "session_id": sid, "mode": mode, "kind": "manual",
		"operator": map[string]any{"name": "Anna Operator"}, "purpose": "printer", "consent_timeout_s": 5})
	return rc.waitRes(t, id)
}

// revoke plays the relay's end-of-session tail: reject{revoked} and close 4403.
func (rc *rconn) revoke() {
	rc.send(map[string]any{"t": "reject", "reason": "revoked"})
	rc.wmu.Lock()
	_ = rc.c.WriteMessage(websocket.CloseMessage, websocket.FormatCloseMessage(4403, "revoked"))
	rc.wmu.Unlock()
}

// ---- window and options ----

// testWindow is a QuickWindow the test can read and close.
type testWindow struct {
	mu     sync.Mutex
	texts  []string
	closed chan struct{}
	once   sync.Once
	abort  chan struct{}
	lost   chan error
}

func newTestWindow(first string) *testWindow {
	return &testWindow{texts: []string{first}, closed: make(chan struct{}), abort: make(chan struct{}, 1), lost: make(chan error, 1)}
}
func (w *testWindow) SetText(s string)        { w.mu.Lock(); w.texts = append(w.texts, s); w.mu.Unlock() }
func (w *testWindow) Closed() <-chan struct{} { return w.closed }
func (w *testWindow) Close()                  { w.once.Do(func() { close(w.closed) }) }

// IndicatorSurface: the helper shows the session indicator in this one window.
func (w *testWindow) ShowIndicator(ops []helper.IndicatorOperator) error {
	w.SetText(helper.IndicatorBody(ops))
	return nil
}
func (w *testWindow) HideIndicator()              {}
func (w *testWindow) AbortChan() <-chan struct{}  { return w.abort }
func (w *testWindow) IndicatorLost() <-chan error { return w.lost }
func (w *testWindow) history() []string {
	w.mu.Lock()
	defer w.mu.Unlock()
	return append([]string(nil), w.texts...)
}
func (w *testWindow) last() string {
	h := w.history()
	return h[len(h)-1]
}
func (w *testWindow) sawText(s string) bool {
	for _, h := range w.history() {
		if h == s {
			return true
		}
	}
	return false
}

var _ helper.QuickWindow = (*testWindow)(nil)

// runHandle is one RunContext in the background.
type runHandle struct {
	winc   chan *testWindow
	winv   *testWindow
	cancel func()
	done   chan int
	log    *RingLog
}

// win returns the window RunContext created (waits for it).
func (h *runHandle) win(t *testing.T) *testWindow {
	t.Helper()
	if h.winv == nil {
		select {
		case h.winv = <-h.winc:
		case <-time.After(5 * time.Second):
			t.Fatal("RunContext never opened its window")
		}
	}
	return h.winv
}

type startOpts struct {
	Options
	trailer *Trailer
}

func (r *fakeRelay) startRun(t *testing.T, mut func(*Options)) *runHandle {
	t.Helper()
	return r.startRunTrailer(t, r.trailer("Anna Operator"), mut)
}

func (r *fakeRelay) startRunTrailer(t *testing.T, tr *Trailer, mut func(*Options)) *runHandle {
	t.Helper()
	h := &runHandle{done: make(chan int, 1), winc: make(chan *testWindow, 1), log: NewRingLog(256)}
	o := Options{
		AllowInsecure: true, // the httptest relay is plain http on loopback
		Log:           h.log,
		Linger:        300 * time.Millisecond,
		EndGrace:      400 * time.Millisecond,
		EndLinger:     300 * time.Millisecond,
		NewWindow: func(text string) (helper.QuickWindow, error) {
			w := newTestWindow(text)
			h.winc <- w
			return w, nil
		},
	}
	if mut != nil {
		mut(&o)
	}
	ctx, cancel := ctxCancel()
	h.cancel = cancel
	go func() { h.done <- RunContext(ctx, tr, o) }()
	t.Cleanup(func() {
		cancel()
		select {
		case <-h.done:
		case <-time.After(15 * time.Second):
			t.Error("RunContext did not return")
		}
	})
	return h
}

// result waits for RunContext's exit code.
func (h *runHandle) result(t *testing.T, d time.Duration) int {
	t.Helper()
	select {
	case code := <-h.done:
		h.done <- code // keep it for the cleanup
		return code
	case <-time.After(d):
		t.Fatalf("RunContext did not exit within %s; log:\n%s", d, strings.Join(h.log.Lines(), "\n"))
		return -1
	}
}

func ctxCancel() (ctx context.Context, cancel func()) {
	c, f := context.WithCancel(context.Background())
	return c, f
}
