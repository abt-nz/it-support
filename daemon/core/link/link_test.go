// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gorilla/websocket"
)

// fakeRelay is a minimal Go stand-in for the relay's /enroll and /tunnel (tunnel.py), enough to drive the
// daemon side of §A–§C.
type fakeRelay struct {
	t          *testing.T
	srv        *httptest.Server
	installKey string
	project    string

	mu           sync.Mutex
	pcs          map[string]string // pc_id -> pubkey b64
	byMachine    map[string]string // machine_id -> pc_id
	enrolls      []enrollRequest
	revoked      map[string]bool
	enrollError  string // forced /enroll error ("revoked", "bad_key")
	welcomeEarly bool   // send welcome before the challenge (MITM-like)
	strictPubkey bool   // like state.py: an active machine_id re-enrolls only with the same key (else 409)
	conns        chan *relayConn
	nextPC       int
	onEnroll     func() // runs while an /enroll request is being answered
	// welcomeFeatures is welcome.features (nil = the key is absent, like an old relay).
	welcomeFeatures []string
}

type relayConn struct {
	c     *websocket.Conn
	pcID  string
	hello map[string]any
	wmu   sync.Mutex
}

func (rc *relayConn) send(t *testing.T, v any) {
	rc.wmu.Lock()
	defer rc.wmu.Unlock()
	if err := rc.c.WriteJSON(v); err != nil {
		t.Logf("relay send: %v", err)
	}
}

func newFakeRelay(t *testing.T) *fakeRelay {
	r := &fakeRelay{t: t, installKey: "sample-install-key-1", project: "1901",
		pcs: map[string]string{}, byMachine: map[string]string{}, revoked: map[string]bool{}, conns: make(chan *relayConn, 8)}
	mux := http.NewServeMux()
	mux.HandleFunc("/support/enroll", r.enroll)
	mux.HandleFunc("/support/tunnel", r.tunnel)
	r.srv = httptest.NewServer(mux)
	t.Cleanup(r.srv.Close)
	return r
}

func (r *fakeRelay) base() string { return r.srv.URL + "/support" }

func (r *fakeRelay) enroll(w http.ResponseWriter, req *http.Request) {
	var body enrollRequest
	if req.Method != http.MethodPost || json.NewDecoder(req.Body).Decode(&body) != nil {
		http.Error(w, `{"error":"bad_request"}`, 400)
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	r.enrolls = append(r.enrolls, body)
	if r.onEnroll != nil {
		r.onEnroll()
	}
	if body.InstallKey != r.installKey || r.enrollError == "bad_key" {
		w.WriteHeader(403)
		_, _ = w.Write([]byte(`{"error":"bad_key"}`))
		return
	}
	if r.enrollError == "revoked" {
		w.WriteHeader(403)
		_, _ = w.Write([]byte(`{"error":"revoked"}`))
		return
	}
	pc, ok := r.byMachine[body.MachineID]
	if ok && r.strictPubkey && r.pcs[pc] != body.DaemonPubkey {
		w.WriteHeader(409)
		_, _ = w.Write([]byte(`{"error":"pc_exists"}`))
		return
	}
	if !ok {
		r.nextPC++
		pc = "pc_" + strings.Repeat(string(rune('a'+r.nextPC)), 26)
		r.byMachine[body.MachineID] = pc
	}
	r.pcs[pc] = body.DaemonPubkey
	ws := "ws" + strings.TrimPrefix(r.srv.URL, "http") + "/support/tunnel"
	_ = json.NewEncoder(w).Encode(map[string]any{"pc_id": pc, "project_num": r.project, "ws_url": ws, "heartbeat_s": 20})
}

var upgrader = websocket.Upgrader{}

func (r *fakeRelay) tunnel(w http.ResponseWriter, req *http.Request) {
	c, err := upgrader.Upgrade(w, req, nil)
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
	pc, _ := hello["pc_id"].(string)
	r.mu.Lock()
	pub, known := r.pcs[pc]
	revoked := r.revoked[pc]
	early := r.welcomeEarly
	wfeat := r.welcomeFeatures
	r.mu.Unlock()
	if !known {
		reject("unknown_pc", 4404)
		return
	}
	if early {
		_ = c.WriteJSON(map[string]any{"t": "welcome", "server_time": 1, "heartbeat_s": 20, "update": nil})
		_, _, _ = c.ReadMessage()
		_ = c.Close()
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
	sig, _ := base64.StdEncoding.DecodeString(proof["sig"].(string))
	pk, _ := base64.StdEncoding.DecodeString(pub)
	if !ed25519.Verify(ed25519.PublicKey(pk), PoPMessage(nonce, pc, r.project), sig) {
		reject("auth", 4401)
		return
	}
	if revoked {
		reject("revoked", 4403)
		return
	}
	wel := map[string]any{"t": "welcome", "server_time": float64(time.Now().Unix()), "heartbeat_s": 20,
		"update": map[string]any{"version": "v2", "sha256": strings.Repeat("ab", 32)}}
	if wfeat != nil {
		wel["features"] = wfeat
	}
	_ = c.WriteJSON(wel)
	r.conns <- &relayConn{c: c, pcID: pc, hello: hello}
}

func (r *fakeRelay) nextConn(t *testing.T) *relayConn {
	t.Helper()
	select {
	case rc := <-r.conns:
		return rc
	case <-time.After(10 * time.Second):
		t.Fatal("no tunnel connection")
		return nil
	}
}

func readRelay(t *testing.T, rc *relayConn) (int, []byte) {
	t.Helper()
	_ = rc.c.SetReadDeadline(time.Now().Add(10 * time.Second))
	k, b, err := rc.c.ReadMessage()
	if err != nil {
		t.Fatalf("relay read: %v", err)
	}
	return k, b
}

type recorder struct {
	connected chan Welcome
	msgs      chan Message
	bins      chan []byte
	disc      chan error
}

func newRecorder() *recorder {
	return &recorder{connected: make(chan Welcome, 8), msgs: make(chan Message, 32), bins: make(chan []byte, 32), disc: make(chan error, 8)}
}

func (h *recorder) handler() Handler {
	return HandlerFuncs{
		Connected:    func(w Welcome) { h.connected <- w },
		Msg:          func(m Message) { h.msgs <- m },
		Binary:       func(b []byte) { h.bins <- b },
		Disconnected: func(err error) { h.disc <- err },
	}
}

func testConfig(t *testing.T, r *fakeRelay, dir string, key *atomic.Value) Config {
	return Config{
		StateDir:   dir,
		EnrollURL:  r.base(),
		InstallKey: func() string { s, _ := key.Load().(string); return s },
		Version:    "261101-test",
		Hello: func() HelloInfo {
			return HelloInfo{Hostname: "PC-1", OS: OSInfo{Name: "Windows 11", Build: "22631"},
				Monitors: []Monitor{{I: 0, W: 1920, H: 1080, Primary: true}}}
		},
		Logf:       t.Logf,
		MinBackoff: 10 * time.Millisecond,
		MaxBackoff: 50 * time.Millisecond,
	}
}

func startRun(t *testing.T, l *Link, h Handler) (context.CancelFunc, chan error) {
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- l.Run(ctx, h) }()
	t.Cleanup(func() {
		cancel()
		select {
		case <-done:
		case <-time.After(5 * time.Second):
			t.Error("Run did not stop")
		}
	})
	return cancel, done
}

func waitConnected(t *testing.T, h *recorder) Welcome {
	t.Helper()
	select {
	case w := <-h.connected:
		return w
	case <-time.After(10 * time.Second):
		t.Fatal("not connected")
		return Welcome{}
	}
}

func TestEnrollHandshakeAndTraffic(t *testing.T) {
	r := newFakeRelay(t)
	dir := t.TempDir()
	var key atomic.Value
	key.Store(r.installKey)
	cleared := make(chan struct{}, 4)
	cfg := testConfig(t, r, dir, &key)
	cfg.OnInstallKeySealed = func() { key.Store(""); cleared <- struct{}{} }
	l, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	select {
	case <-cleared:
	default:
		t.Fatal("OnInstallKeySealed not called once the key is sealed, before enrollment")
	}
	h := newRecorder()
	startRun(t, l, h.handler())
	rc := r.nextConn(t)
	w := waitConnected(t, h)
	if w.HeartbeatS != 20 || w.Update == nil || w.Update.Version != "v2" {
		t.Fatalf("welcome %+v", w)
	}
	// hello per §A
	if rc.hello["proto"] != float64(1) || rc.hello["hostname"] != "PC-1" || rc.hello["daemon_version"] != "261101-test" || rc.hello["user"] != nil {
		t.Fatalf("hello %+v", rc.hello)
	}
	if f, _ := rc.hello["features"].([]any); len(f) != len(DefaultFeatures) {
		t.Fatalf("features %v", rc.hello["features"])
	}
	r.mu.Lock()
	enr := r.enrolls[0]
	r.mu.Unlock()
	if enr.DaemonPubkey != l.PublicKey() || !validMachineID(enr.MachineID) || enr.OS.Name != "Windows 11" {
		t.Fatalf("enroll body %+v", enr)
	}
	if l.PCID() != rc.pcID || !l.Connected() {
		t.Fatal("pc_id / connected state")
	}

	// ping -> pong with the same ts
	rc.send(t, map[string]any{"t": "ping", "ts": 123.5})
	_, b := readRelay(t, rc)
	if string(b) != `{"t":"pong","ts":123.5}` {
		t.Fatalf("pong %s", b)
	}
	// request -> handler -> res
	rc.send(t, map[string]any{"t": "clip_get", "id": "req-1", "session_id": "s1"})
	m := <-h.msgs
	if m.T != "clip_get" || m.ID != "req-1" || m.SessionID != "s1" {
		t.Fatalf("message %+v", m)
	}
	if err := l.Reply(m.ID, map[string]any{"text": "hi"}); err != nil {
		t.Fatal(err)
	}
	_, b = readRelay(t, rc)
	var res map[string]any
	_ = json.Unmarshal(b, &res)
	if res["t"] != "res" || res["id"] != "req-1" || res["ok"] != true || res["text"] != "hi" {
		t.Fatalf("res %s", b)
	}
	if err := l.ReplyError("req-2", "denied"); err != nil {
		t.Fatal(err)
	}
	_, b = readRelay(t, rc)
	if !strings.Contains(string(b), `"ok":false`) || !strings.Contains(string(b), `"error":"denied"`) {
		t.Fatalf("error res %s", b)
	}
	// R->D binary CHUNK reaches the handler
	chunk, _ := EncodeChunk([16]byte{1}, 0, []byte("abc"), true)
	rc.wmu.Lock()
	_ = rc.c.WriteMessage(websocket.BinaryMessage, chunk)
	rc.wmu.Unlock()
	if got := <-h.bins; string(got) != string(chunk) {
		t.Fatal("chunk not delivered")
	}

	// Restart in the same dir: same key, same machine_id, no new enrollment.
	pub := l.PublicKey()
	l2, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	if l2.PublicKey() != pub || l2.PCID() != l.PCID() {
		t.Fatal("state not persisted")
	}
	if fi, err := os.Stat(dir); err != nil || fi.Mode().Perm() != 0o700 {
		t.Fatalf("state dir mode %v %v", fi.Mode(), err)
	}
}

func TestUnknownPCReenrollsWithSealedKey(t *testing.T) {
	r := newFakeRelay(t)
	dir := t.TempDir()
	var key atomic.Value
	key.Store(r.installKey)
	cfg := testConfig(t, r, dir, &key)
	l, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	// Registry value gone after the first seal: only the sealed copy remains.
	key.Store("")
	if _, err := l.Dial(context.Background()); err != nil {
		t.Fatal(err)
	}
	first := l.PCID()
	<-r.conns
	l.takeDialed().close()

	// The relay loses its registry (e.g. state restored from nothing).
	r.mu.Lock()
	r.pcs = map[string]string{}
	r.byMachine = map[string]string{}
	r.mu.Unlock()

	h := newRecorder()
	startRun(t, l, h.handler())
	rc := r.nextConn(t)
	waitConnected(t, h)
	if l.PCID() == first || rc.pcID != l.PCID() {
		t.Fatalf("expected a new pc_id after unknown_pc, got %s (was %s)", l.PCID(), first)
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if len(r.enrolls) != 2 || r.enrolls[1].InstallKey != r.installKey || r.enrolls[1].DaemonPubkey != r.enrolls[0].DaemonPubkey {
		t.Fatalf("re-enroll must use the sealed install key and keep the device key: %+v", r.enrolls)
	}
}

func TestRevokedWaitsForKeyChange(t *testing.T) {
	r := newFakeRelay(t)
	var key atomic.Value
	key.Store(r.installKey)
	l, err := New(testConfig(t, r, t.TempDir(), &key))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := l.Dial(context.Background()); err != nil {
		t.Fatal(err)
	}
	<-r.conns
	l.takeDialed().close()
	r.mu.Lock()
	r.revoked[l.PCID()] = true
	r.enrollError = "revoked"
	r.mu.Unlock()

	_, err = l.Dial(context.Background())
	var rj *RejectError
	if !errors.As(err, &rj) || rj.Reason != "revoked" || rj.Code != 4403 {
		t.Fatalf("want revoked reject, got %v", err)
	}
	_, err = l.Dial(context.Background())
	if !errors.Is(err, ErrRevoked) {
		t.Fatalf("want ErrRevoked from re-enroll, got %v", err)
	}
	b := time.Millisecond
	if d := l.retryDelay(err, &b); d < keyWaitDelay {
		t.Fatalf("revoked retry %s < %s", d, keyWaitDelay)
	}
}

func TestBadKeyAndMissingKey(t *testing.T) {
	r := newFakeRelay(t)
	var key atomic.Value
	key.Store("")
	l, err := New(testConfig(t, r, t.TempDir(), &key))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := l.Dial(context.Background()); !errors.Is(err, ErrNoInstallKey) {
		t.Fatalf("want ErrNoInstallKey, got %v", err)
	}
	key.Store("wrong")
	if _, err := l.Dial(context.Background()); !errors.Is(err, ErrBadKey) {
		t.Fatalf("want ErrBadKey, got %v", err)
	}
	b := time.Millisecond
	if d := l.retryDelay(ErrBadKey, &b); d < keyWaitDelay {
		t.Fatalf("bad_key retry %s", d)
	}
}

func TestWelcomeBeforeProofIsRefused(t *testing.T) {
	r := newFakeRelay(t)
	var key atomic.Value
	key.Store(r.installKey)
	l, err := New(testConfig(t, r, t.TempDir(), &key))
	if err != nil {
		t.Fatal(err)
	}
	r.mu.Lock()
	r.welcomeEarly = true
	r.mu.Unlock()
	if _, err := l.Dial(context.Background()); err == nil || !strings.Contains(err.Error(), "welcome before proof") {
		t.Fatalf("want protocol violation, got %v", err)
	}
	if l.Connected() {
		t.Fatal("must not be connected")
	}
}

func TestInsecureURLRefused(t *testing.T) {
	if err := checkURL("ws://relay.example.com/support/tunnel", "wss", "ws", false); err == nil {
		t.Error("plain ws to a real host accepted")
	}
	if err := checkURL("http://relay.example.com/support", "https", "http", false); err == nil {
		t.Error("plain http enroll to a real host accepted")
	}
	for _, ok := range []string{"wss://relay.example.com/x", "ws://127.0.0.1:1/x", "ws://localhost/x", "ws://[::1]:9/x"} {
		if err := checkURL(ok, "wss", "ws", false); err != nil {
			t.Errorf("%s: %v", ok, err)
		}
	}
	if err := checkURL("ws://relay.example.com/x", "wss", "ws", true); err != nil {
		t.Errorf("AllowInsecure: %v", err)
	}
	if err := checkURL("ftp://x/y", "wss", "ws", true); err == nil {
		t.Error("ftp accepted")
	}
}

func TestFlowControlWindow(t *testing.T) {
	r := newFakeRelay(t)
	var key atomic.Value
	key.Store(r.installKey)
	l, err := New(testConfig(t, r, t.TempDir(), &key))
	if err != nil {
		t.Fatal(err)
	}
	if err := l.SendBinary(EncodeTile(Tile{})); !errors.Is(err, ErrNotConnected) {
		t.Fatalf("send before connect: %v", err)
	}
	h := newRecorder()
	startRun(t, l, h.handler())
	rc := r.nextConn(t)
	waitConnected(t, h)

	frame := func(eof bool) []byte {
		f := EncodeTile(Tile{Seq: 999, W: 64, H: 64, JPEG: []byte{0xff, 0xd8}})
		if eof {
			SetTileFlag(f, TileFlagEndOfFrame)
		}
		return f
	}
	// 4 frames of 2 tiles each fill the window.
	for i := 0; i < MaxUnackedFrames; i++ {
		if err := l.SendBinary(frame(false)); err != nil {
			t.Fatal(err)
		}
		if err := l.SendBinary(frame(true)); err != nil {
			t.Fatal(err)
		}
	}
	var seqs []uint32
	for i := 0; i < 2*MaxUnackedFrames; i++ {
		_, b := readRelay(t, rc)
		tl, err := DecodeTile(b)
		if err != nil {
			t.Fatal(err)
		}
		seqs = append(seqs, tl.Seq)
	}
	for i, s := range seqs {
		if s != uint32(i+1) {
			t.Fatalf("seqs must be rewritten 1..n, got %v", seqs)
		}
	}
	if n := l.UnackedFrames(); n != MaxUnackedFrames {
		t.Fatalf("unacked %d", n)
	}
	// The 5th frame blocks until an ack frees a slot.
	sent := make(chan error, 1)
	go func() { sent <- l.SendBinary(frame(true)) }()
	select {
	case err := <-sent:
		t.Fatalf("5th frame not held back (err=%v)", err)
	case <-time.After(200 * time.Millisecond):
	}
	rc.send(t, map[string]any{"t": "screen_ack", "session_id": "s1", "seq": seqs[1]}) // ack frame 1
	select {
	case err := <-sent:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("ack did not release the window")
	}
	_, b := readRelay(t, rc)
	if tl, _ := DecodeTile(b); tl.Seq != 9 || !tl.EndOfFrame() {
		t.Fatalf("5th frame tile %+v", tl)
	}
	// Cumulative ack frees everything up to it.
	rc.send(t, map[string]any{"t": "screen_ack", "session_id": "s1", "seq": 9})
	deadline := time.Now().Add(5 * time.Second)
	for l.UnackedFrames() != 0 && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	if n := l.UnackedFrames(); n != 0 {
		t.Fatalf("unacked after cumulative ack: %d", n)
	}
	// A blocked sender is released with ErrNotConnected when the tunnel drops.
	for i := 0; i < MaxUnackedFrames; i++ {
		_ = l.SendBinary(frame(true))
	}
	go func() { sent <- l.SendBinary(frame(true)) }()
	time.Sleep(100 * time.Millisecond)
	rc.send(t, map[string]any{"t": "reject", "reason": "replaced"})
	select {
	case err := <-sent:
		if !errors.Is(err, ErrNotConnected) {
			t.Fatalf("blocked sender: %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("blocked sender not released on disconnect")
	}
	select {
	case err := <-h.disc:
		var rj *RejectError
		if !errors.As(err, &rj) || rj.Reason != "replaced" || rj.Code != 4409 {
			t.Fatalf("disconnect error %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("no disconnect")
	}
}

func TestWindowStallAndReset(t *testing.T) {
	w := NewScreenWindow()
	now := time.Unix(1000, 0)
	w.now = func() time.Time { return now }
	ctx := context.Background()
	for i := 0; i < MaxUnackedFrames; i++ {
		s, err := w.Acquire(ctx, 0)
		if err != nil {
			t.Fatal(err)
		}
		w.Sent(0, s, 0, true)
	}
	// Tiles inside an open frame are never held back.
	w.streams[0].open = true
	if _, err := w.Acquire(ctx, 0); err != nil {
		t.Fatal(err)
	}
	w.streams[0].open = false
	// Full window: a frame start waits; past StallTimeout it is freed.
	cctx, cancel := context.WithTimeout(ctx, 50*time.Millisecond)
	if _, err := w.Acquire(cctx, 0); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("want wait, got %v", err)
	}
	cancel()
	now = now.Add(StallTimeout)
	if _, err := w.Acquire(ctx, 0); err != nil {
		t.Fatalf("stall timeout did not free the window: %v", err)
	}
	w.Reset(0)
	if w.unacked() != 0 || w.streams[0].open {
		t.Fatal("reset")
	}
	// Serial arithmetic across the uint32 wrap.
	w.inflight = []flight{{seq: 0xfffffffe}, {seq: 1}}
	w.Ack(0xffffffff)
	if len(w.inflight) != 1 || w.inflight[0].seq != 1 {
		t.Fatalf("wrap ack %+v", w.inflight)
	}
	w.Close()
	if _, err := w.Acquire(ctx, 0); !errors.Is(err, ErrNotConnected) {
		t.Fatalf("closed window: %v", err)
	}
}

func TestRegeneratedDeviceKeyForcesEnroll(t *testing.T) {
	r := newFakeRelay(t)
	dir := t.TempDir()
	var key atomic.Value
	key.Store(r.installKey)
	cfg := testConfig(t, r, dir, &key)
	l, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := l.Dial(context.Background()); err != nil {
		t.Fatal(err)
	}
	<-r.conns
	l.takeDialed().close()
	old := l.PublicKey()
	// Corrupt the device key (seed of the wrong size).
	if err := os.WriteFile(filepath.Join(dir, deviceKeyFile), []byte("garbage"), 0o600); err != nil {
		t.Fatal(err)
	}
	l2, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	if l2.PublicKey() == old || !l2.forceEnroll {
		t.Fatal("regenerated key must force a re-enroll")
	}
	if _, err := l2.Dial(context.Background()); err != nil {
		t.Fatalf("dial after regeneration: %v", err)
	}
	<-r.conns
	l2.takeDialed().close()
	r.mu.Lock()
	defer r.mu.Unlock()
	if len(r.enrolls) != 2 || r.enrolls[1].DaemonPubkey != l2.PublicKey() || r.enrolls[1].MachineID != r.enrolls[0].MachineID {
		t.Fatalf("enrolls %+v", r.enrolls)
	}
}

func TestEnrollURLJoin(t *testing.T) {
	for in, want := range map[string]string{
		"https://1001.host:8443/support":  "https://1001.host:8443/support/enroll",
		"https://1001.host:8443/support/": "https://1001.host:8443/support/enroll",
	} {
		if got := enrollEndpoint(in); got != want {
			t.Errorf("%s -> %s", in, got)
		}
	}
	if projectNumString(json.RawMessage(`1901`)) != "1901" || projectNumString(json.RawMessage(`"1901"`)) != "1901" {
		t.Error("project_num forms")
	}
}

// A regenerated device key meets the relay's 409 pc_exists: a distinct error, a wait of at least an hour,
// one clear log line, and a restart still enrolls (the dropped ws_url is persisted) instead of dialing with
// a key the relay would refuse as auth.
func TestPCExistsIsALongDistinctWait(t *testing.T) {
	r := newFakeRelay(t)
	r.strictPubkey = true
	dir := t.TempDir()
	var key atomic.Value
	key.Store(r.installKey)
	cfg := testConfig(t, r, dir, &key)
	var logMu sync.Mutex
	var logs []string
	cfg.Logf = func(f string, a ...any) {
		logMu.Lock()
		logs = append(logs, fmt.Sprintf(f, a...))
		logMu.Unlock()
	}
	l, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := l.Dial(context.Background()); err != nil {
		t.Fatal(err)
	}
	<-r.conns
	l.takeDialed().close()
	if err := os.WriteFile(filepath.Join(dir, deviceKeyFile), []byte("garbage"), 0o600); err != nil {
		t.Fatal(err)
	}
	l2, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	_, err = l2.Dial(context.Background())
	if !errors.Is(err, ErrPCExists) {
		t.Fatalf("want ErrPCExists, got %v", err)
	}
	b := time.Millisecond
	if d := l2.retryDelay(err, &b); d < time.Hour {
		t.Fatalf("pc_exists retry %s < 1h", d)
	}
	l2.logPCExists()
	l2.logPCExists()
	logMu.Lock()
	n := 0
	for _, s := range logs {
		if strings.Contains(s, "PC OFFLINE (pc_exists)") && strings.Contains(s, "support_pc_remove") {
			n++
		}
	}
	logMu.Unlock()
	if n != 1 {
		t.Fatalf("pc_exists hint logged %d times, want 1: %q", n, logs)
	}
	// A service restart: the key now opens, but the relay still holds the old one.
	l3, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := l3.Dial(context.Background()); !errors.Is(err, ErrPCExists) {
		t.Fatalf("after restart want ErrPCExists (enroll, not a dial with a refused key), got %v", err)
	}
}

// An MSI reinstall with another EnrollUrl: the next dial enrolls at the new base and uses the ws_url it
// answers, never the old relay's.
func TestEnrollURLChangeTakesANewWSURL(t *testing.T) {
	r1, r2 := newFakeRelay(t), newFakeRelay(t)
	r2.installKey = r1.installKey
	dir := t.TempDir()
	var key atomic.Value
	key.Store(r1.installKey)
	l, err := New(testConfig(t, r1, dir, &key))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := l.Dial(context.Background()); err != nil {
		t.Fatal(err)
	}
	<-r1.conns
	l.takeDialed().close()

	l2, err := New(testConfig(t, r2, dir, &key))
	if err != nil {
		t.Fatal(err)
	}
	if l2.EnrollURL() != r2.base() {
		t.Fatalf("EnrollURL %s", l2.EnrollURL())
	}
	if _, err := l2.Dial(context.Background()); err != nil {
		t.Fatal(err)
	}
	select {
	case <-r2.conns:
	case <-time.After(5 * time.Second):
		t.Fatal("the tunnel did not dial the new relay")
	}
	l2.takeDialed().close()
	r2.mu.Lock()
	n2 := len(r2.enrolls)
	r2.mu.Unlock()
	if n2 != 1 {
		t.Fatalf("new relay enrolls = %d, want 1", n2)
	}
	select {
	case <-r1.conns:
		t.Fatal("the tunnel dialed the old relay")
	default:
	}
}

func TestSupportRequestsFeatureNegotiation(t *testing.T) {
	r := newFakeRelay(t)
	r.welcomeFeatures = []string{FeatureSupportRequests}
	var key atomic.Value
	key.Store(r.installKey)
	cfg := testConfig(t, r, t.TempDir(), &key)
	cfg.ExtraFeatures = []string{FeatureSupportRequests}
	l, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	if l.FeatureAgreed(FeatureSupportRequests) {
		t.Fatal("agreed before any tunnel")
	}
	h := newRecorder()
	startRun(t, l, h.handler())
	rc := r.nextConn(t)
	w := waitConnected(t, h)
	var got []string
	for _, f := range rc.hello["features"].([]any) {
		got = append(got, f.(string))
	}
	if len(got) != len(DefaultFeatures)+1 || got[len(got)-1] != FeatureSupportRequests {
		t.Fatalf("hello features %v", got)
	}
	for _, f := range DefaultFeatures {
		if f == FeatureSupportRequests {
			t.Fatal("the feature leaked into DefaultFeatures (the quick hello would list it)")
		}
	}
	if !w.Has(FeatureSupportRequests) || !l.FeatureAgreed(FeatureSupportRequests) || l.FeatureAgreed("nope") {
		t.Fatalf("welcome %+v", w)
	}
}

func TestSupportRequestsOldRelayAndDefaultHello(t *testing.T) {
	r := newFakeRelay(t) // welcome without "features"
	var key atomic.Value
	key.Store(r.installKey)
	cfg := testConfig(t, r, t.TempDir(), &key) // no ExtraFeatures: the quick-style hello
	cfg.ExtraFeatures = nil
	l, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	h := newRecorder()
	startRun(t, l, h.handler())
	rc := r.nextConn(t)
	w := waitConnected(t, h)
	if f, _ := rc.hello["features"].([]any); len(f) != len(DefaultFeatures) {
		t.Fatalf("features %v", rc.hello["features"])
	}
	if w.Has(FeatureSupportRequests) || l.FeatureAgreed(FeatureSupportRequests) {
		t.Fatal("an old relay cannot agree")
	}
}
