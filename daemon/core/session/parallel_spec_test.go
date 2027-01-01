// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/ipc"
	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/winusers"
	"github.com/google/uuid"
)

// Parallel support sessions on one PC (feature "multi_session"; PROTOCOL.md "Parallel sessions"), from the spec:
// with a TargetLauncher the manager holds several sessions keyed by session id, each pinned to its own Windows
// session, with its own helper, consent, indicator, stream number (tile byte 3), jobs, uploads and operators.
// Ending, aborting or stopping one never touches another.

// ---- a launcher that remembers which helper belongs to which support session ----

type parHelper struct {
	pid    int
	sid    string
	win    uint32
	in     chan ipc.Frame
	closed chan struct{}
	once   sync.Once

	// closeBlock, when non-nil, makes Close wait for it (a helper process that takes long to die).
	closeBlock  chan struct{}
	closeCalled atomic.Bool

	mu   sync.Mutex
	sent []map[string]any
}

func (h *parHelper) PID() int          { return h.pid }
func (h *parHelper) OSSession() uint32 { return h.win }

func (h *parHelper) push(v any) {
	b, _ := json.Marshal(v)
	select {
	case h.in <- ipc.Frame{Kind: ipc.KindJSON, Payload: b}:
	case <-h.closed:
	}
}

func (h *parHelper) pushTile(f []byte) {
	select {
	case h.in <- ipc.Frame{Kind: ipc.KindTile, Payload: f}:
	case <-h.closed:
	}
}

func (h *parHelper) Send(v any) error {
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
		go h.push(map[string]any{"t": "consent_result", "result": "granted"})
	case "indicator_show":
		go h.push(map[string]any{"t": "indicator_state", "shown": true})
	case "clip_get":
		go h.push(map[string]any{"t": "clip", "req": m["req"], "text": "clip-of-" + h.sid})
	case "clip_set":
		go h.push(map[string]any{"t": "clip_set_result", "req": m["req"]})
	}
	return nil
}

func (h *parHelper) Recv() (ipc.Frame, error) {
	select {
	case f := <-h.in:
		return f, nil
	case <-h.closed:
		return ipc.Frame{}, io.EOF
	}
}

func (h *parHelper) Close() error {
	h.closeCalled.Store(true)
	if h.closeBlock != nil {
		<-h.closeBlock
	}
	h.once.Do(func() { close(h.closed) })
	return nil
}

func (h *parHelper) isClosed() bool {
	select {
	case <-h.closed:
		return true
	default:
		return false
	}
}

func (h *parHelper) types() []string {
	h.mu.Lock()
	defer h.mu.Unlock()
	out := make([]string, 0, len(h.sent))
	for _, m := range h.sent {
		out = append(out, m["t"].(string))
	}
	return out
}

func (h *parHelper) of(typ string) []map[string]any {
	h.mu.Lock()
	defer h.mu.Unlock()
	var out []map[string]any
	for _, m := range h.sent {
		if m["t"] == typ {
			out = append(out, m)
		}
	}
	return out
}

func (h *parHelper) count(typ string) int { return len(h.of(typ)) }

func (h *parHelper) idx(typ string) int {
	for i, x := range h.types() {
		if x == typ {
			return i
		}
	}
	return -1
}

// indicatorNames is the operator list of the LAST indicator_show this helper got.
func (h *parHelper) indicatorNames() []string {
	shows := h.of("indicator_show")
	if len(shows) == 0 {
		return nil
	}
	var out []string
	ops, _ := shows[len(shows)-1]["operators"].([]any)
	for _, o := range ops {
		out = append(out, o.(map[string]any)["name"].(string))
	}
	return out
}

type parLaunch struct {
	sid   string
	win   uint32
	plain bool
}

type parTL struct {
	mu       sync.Mutex
	users    []winusers.User
	defWin   uint32
	defOK    bool
	launches []parLaunch
	helpers  map[string][]*parHelper // by support session id, one per generation
	block    map[string]chan struct{}
	pidSeq   int
}

func parSID(win uint32) string { return fmt.Sprintf("S-1-5-21-7-7-7-%d", 2000+win) }

func parTarget(win uint32) map[string]any {
	return map[string]any{"sid": parSID(win), "win_session": float64(win)}
}

// newParTL lists n active users in Windows sessions 2..n+1 (user of session w: SID parSID(w), login EXAMPLE\u<w>).
func newParTL(n int) *parTL {
	l := &parTL{helpers: map[string][]*parHelper{}, block: map[string]chan struct{}{}, defWin: 2, defOK: true}
	for i := 0; i < n; i++ {
		w := uint32(2 + i)
		l.users = append(l.users, winusers.User{WinSession: w, SID: parSID(w), Login: fmt.Sprintf(`EXAMPLE\u%d`, w), State: winusers.StateActive})
	}
	return l
}

func (l *parTL) UserPresent() bool { return true }
func (l *parTL) Users() []winusers.User {
	l.mu.Lock()
	defer l.mu.Unlock()
	return append([]winusers.User(nil), l.users...)
}
func (l *parTL) DefaultSession() (uint32, bool) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.defWin, l.defOK
}
func (l *parTL) Launch(ctx context.Context, id string) (Helper, error) { return l.launch(id, 1, true) }
func (l *parTL) LaunchIn(ctx context.Context, id string, win uint32) (Helper, error) {
	return l.launch(id, win, false)
}

func (l *parTL) launch(id string, win uint32, plain bool) (Helper, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.pidSeq++
	h := &parHelper{pid: 5000 + l.pidSeq, sid: id, win: win, in: make(chan ipc.Frame, 64), closed: make(chan struct{}), closeBlock: l.block[id]}
	l.launches = append(l.launches, parLaunch{sid: id, win: win, plain: plain})
	l.helpers[id] = append(l.helpers[id], h)
	h.in <- ipc.Frame{Kind: ipc.KindJSON, Payload: mustJSON(map[string]any{"t": "hello", "pid": h.pid, "session_id": id, "desktop": "default",
		"monitors": []map[string]any{{"i": 0, "x": 0, "y": 0, "w": 1280, "h": 720, "primary": true}}})}
	return h, nil
}

func mustJSON(v any) []byte { b, _ := json.Marshal(v); return b }

// h is the newest helper generation of a support session (nil when none was launched).
func (l *parTL) h(sid string) *parHelper {
	l.mu.Lock()
	defer l.mu.Unlock()
	g := l.helpers[sid]
	if len(g) == 0 {
		return nil
	}
	return g[len(g)-1]
}

func (l *parTL) gens(sid string) int {
	l.mu.Lock()
	defer l.mu.Unlock()
	return len(l.helpers[sid])
}

func (l *parTL) allLaunches() []parLaunch {
	l.mu.Lock()
	defer l.mu.Unlock()
	return append([]parLaunch(nil), l.launches...)
}

func (l *parTL) launchesInWin(w uint32) int {
	n := 0
	for _, x := range l.allLaunches() {
		if !x.plain && x.win == w {
			n++
		}
	}
	return n
}

func (l *parTL) setUserSID(win uint32, sid string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	for i := range l.users {
		if l.users[i].WinSession == win {
			l.users[i].SID = sid
		}
	}
}

func (l *parTL) addUser(win uint32) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.users = append(l.users, winusers.User{WinSession: win, SID: parSID(win), Login: fmt.Sprintf(`EXAMPLE\u%d`, win), State: winusers.StateActive})
}

func newParTest(t *testing.T, users int) (*Manager, *fakeUp, *parTL) {
	t.Helper()
	up := newFakeUp()
	l := newParTL(users)
	m := New(up, l, testTimeouts, t.Logf)
	t.Cleanup(m.Close)
	return m, up, l
}

// parStart sends a session_start for the user of Windows session win; stream nil leaves the field out.
func parStart(t *testing.T, m *Manager, id, sid string, win uint32, stream any) {
	t.Helper()
	f := map[string]any{"t": "session_start", "id": id, "session_id": sid, "kind": "manual", "mode": "ask",
		"participant_id": "p1", "operator": map[string]any{"name": "Ivan Petrov"}, "purpose": "printer", "consent_timeout_s": 1,
		"target": parTarget(win)}
	if stream != nil {
		f["stream"] = stream
	}
	m.OnMessage(msg(t, f))
}

func parStartOK(t *testing.T, m *Manager, up *fakeUp, sid string, win uint32, stream any) map[string]any {
	t.Helper()
	id := "r_" + sid
	parStart(t, m, id, sid, win, stream)
	res := up.waitRes(t, id)
	if res["ok"] != true || res["consent"] != "granted" {
		t.Fatalf("start %s (win %d) res = %v", sid, win, res)
	}
	return res
}

// two runs s_1 for the user of Windows session 2 (stream 1) and s_2 for Windows session 3 (stream 2).
func two(t *testing.T) (*Manager, *fakeUp, *parTL, *parHelper, *parHelper) {
	t.Helper()
	m, up, l := newParTest(t, 4)
	parStartOK(t, m, up, "s_1", 2, 1)
	parStartOK(t, m, up, "s_2", 3, 2)
	return m, up, l, l.h("s_1"), l.h("s_2")
}

func req(t *testing.T, m *Manager, f map[string]any) { t.Helper(); m.OnMessage(msg(t, f)) }

func ended(up *fakeUp) map[string]string { // session_id -> by
	up.mu.Lock()
	defer up.mu.Unlock()
	out := map[string]string{}
	for _, m := range up.msgs {
		if m["t"] == "session_ended" {
			out[m["session_id"].(string)], _ = m["by"].(string)
		}
	}
	return out
}

func liveSessions(m *Manager) []string {
	m.mu.Lock()
	defer m.mu.Unlock()
	var out []string
	for id := range m.sessions {
		out = append(out, id)
	}
	return out
}

func isLive(m *Manager, sid string) bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.lookupLocked(sid) != nil
}

// ---- two sessions side by side ----

func TestParallelTwoTargetedSessionsRunSideBySide(t *testing.T) {
	m, up, l := newParTest(t, 4)
	res1 := parStartOK(t, m, up, "s_1", 2, 1)
	h1 := l.h("s_1")
	before := h1.types()
	res2 := parStartOK(t, m, up, "s_2", 3, 2)
	h2 := l.h("s_2")

	if tg := resTarget(t, res1); tg["win_session"] != float64(2) || tg["sid"] != parSID(2) || tg["login"] != `EXAMPLE\u2` {
		t.Fatalf("s_1 target = %v", tg)
	}
	if tg := resTarget(t, res2); tg["win_session"] != float64(3) || tg["sid"] != parSID(3) || tg["login"] != `EXAMPLE\u3` {
		t.Fatalf("s_2 target = %v", tg)
	}
	want := []parLaunch{{"s_1", 2, false}, {"s_2", 3, false}}
	if got := l.allLaunches(); !reflect.DeepEqual(got, want) {
		t.Fatalf("launches = %v, want %v (each pinned to its own Windows session, the pipe is per session id)", got, want)
	}
	if !m.Active() {
		t.Fatal("Active() false with two sessions")
	}
	if id := m.SessionID(); id != "" {
		t.Fatalf("SessionID() = %q with two sessions running, want \"\"", id)
	}
	if names := m.OperatorNames(); names != nil {
		t.Fatalf("OperatorNames() = %v with two sessions running, want nil", names)
	}
	// the second session did not touch the first one's helper
	if !reflect.DeepEqual(h1.types(), before) || h1.isClosed() || h1.closeCalled.Load() {
		t.Fatalf("starting s_2 disturbed s_1's helper: %v (closed=%v)", h1.types(), h1.closeCalled.Load())
	}
	// each helper got exactly its own consent prompt and indicator
	for name, h := range map[string]*parHelper{"s_1": h1, "s_2": h2} {
		if h.count("consent_request") != 1 || h.count("indicator_show") != 1 {
			t.Fatalf("%s helper got %v", name, h.types())
		}
	}
	if got := liveSessions(m); len(got) != 2 {
		t.Fatalf("live sessions = %v", got)
	}
	// once only one is left, the single-session accessors answer again
	req(t, m, map[string]any{"t": "session_stop", "session_id": "s_2", "reason": "operator"})
	waitFor(t, 2*time.Second, "s_2 gone", func() bool { return !isLive(m, "s_2") })
	if id := m.SessionID(); id != "s_1" {
		t.Fatalf("SessionID() = %q, want s_1", id)
	}
	if names := m.OperatorNames(); !reflect.DeepEqual(names, []string{"Ivan Petrov"}) {
		t.Fatalf("OperatorNames() = %v", names)
	}
}

func TestParallelSecondStartInTheSameWindowsSessionIsBusy(t *testing.T) {
	m, up, l := newParTest(t, 3)
	parStartOK(t, m, up, "s_1", 2, 1)
	h1 := l.h("s_1")
	before := h1.types()

	parStart(t, m, "r2", "s_2", 2, 2) // another support session id for the same Windows session
	res := up.waitRes(t, "r2")
	if res["ok"] != false || res["error"] != "busy" {
		t.Fatalf("res = %v, want busy", res)
	}
	if d, _ := res["detail"].(string); !strings.Contains(d, "windows session 2 already has a support session") {
		t.Fatalf("busy detail = %q", d)
	}
	if n := l.launchesInWin(2); n != 1 || l.gens("s_2") != 0 {
		t.Fatalf("a second helper was launched in Windows session 2 (%d launches, s_2 gens %d)", n, l.gens("s_2"))
	}
	if up.count("consent_request") != 0 {
		t.Fatal("the refused start prompted somebody")
	}
	if !reflect.DeepEqual(h1.types(), before) || h1.isClosed() || !isLive(m, "s_1") || isLive(m, "s_2") {
		t.Fatalf("s_1 was touched by the refused start: %v", h1.types())
	}
	if len(ended(up)) != 0 {
		t.Fatalf("a refused start sent session_ended: %v", ended(up))
	}
	// SID-only target of the same user: the same Windows session, the same refusal
	f := map[string]any{"t": "session_start", "id": "r3", "session_id": "s_3", "kind": "manual", "mode": "ask",
		"operator": map[string]any{"name": "Ivan Petrov"}, "purpose": "x", "consent_timeout_s": 1,
		"target": map[string]any{"sid": parSID(2)}}
	m.OnMessage(msg(t, f))
	if res := up.waitRes(t, "r3"); res["ok"] != false || res["error"] != "busy" {
		t.Fatalf("SID-only start for the running user: %v", res)
	}
	// another user is not blocked
	parStartOK(t, m, up, "s_4", 3, 3)
}

func TestParallelConcurrentStartsPickingTheSameWindowsSession(t *testing.T) {
	for i := 0; i < 15; i++ {
		m, up, l := newParTest(t, 3)
		parStart(t, m, "ra", "s_a", 3, 1)
		parStart(t, m, "rb", "s_b", 3, 2)
		ra, rb := up.waitRes(t, "ra"), up.waitRes(t, "rb")
		oks := 0
		for _, r := range []map[string]any{ra, rb} {
			if r["ok"] == true {
				oks++
			} else if r["error"] != "busy" {
				t.Fatalf("loser res = %v, want busy", r)
			}
		}
		if oks != 1 {
			t.Fatalf("run %d: %d starts succeeded for one Windows session (ra=%v rb=%v)", i, oks, ra, rb)
		}
		if n := l.launchesInWin(3); n != 1 {
			t.Fatalf("run %d: %d helpers launched in Windows session 3", i, n)
		}
		if got := liveSessions(m); len(got) != 1 {
			t.Fatalf("run %d: live sessions %v", i, got)
		}
		m.Close()
	}
}

func TestParallelConcurrentStartsForDifferentUsersBothSucceed(t *testing.T) {
	m, up, l := newParTest(t, 4)
	parStart(t, m, "ra", "s_a", 2, 1)
	parStart(t, m, "rb", "s_b", 3, 2)
	parStart(t, m, "rc", "s_c", 4, 3)
	for _, id := range []string{"ra", "rb", "rc"} {
		if r := up.waitRes(t, id); r["ok"] != true {
			t.Fatalf("%s: %v", id, r)
		}
	}
	if len(liveSessions(m)) != 3 || l.gens("s_a") != 1 || l.gens("s_b") != 1 || l.gens("s_c") != 1 {
		t.Fatalf("live %v", liveSessions(m))
	}
}

// ---- stream number: byte 3 of every tile ----

func parTile(marker uint16, eof bool, byte3 byte) []byte {
	fl := byte(link.TileFlagKeyframe)
	if eof {
		fl |= link.TileFlagEndOfFrame
	}
	f := tile(1, fl)
	f[3] = byte3
	f[8], f[9] = byte(marker>>8), byte(marker)
	return f
}

func TestParallelTilesCarryTheirSessionsStreamNumber(t *testing.T) {
	m, up, l := newParTest(t, 4)
	parStartOK(t, m, up, "s_1", 2, 1)
	parStartOK(t, m, up, "s_2", 3, 2)
	parStartOK(t, m, up, "s_3", 4, nil) // an old relay: no stream
	h1, h2, h3 := l.h("s_1"), l.h("s_2"), l.h("s_3")
	// frames of two tiles for s_1, one for the others; the helpers write byte 3 = 0 (s_3's writes junk: it must not count)
	h1.pushTile(parTile(1, false, 0))
	h1.pushTile(parTile(1, true, 0))
	h2.pushTile(parTile(2, true, 0))
	h3.pushTile(parTile(3, true, 99))
	waitFor(t, 3*time.Second, "4 tiles", func() bool { return up.binCount() >= 4 })
	time.Sleep(100 * time.Millisecond)
	up.mu.Lock()
	bins := append([][]byte(nil), up.bins...)
	up.mu.Unlock()
	if len(bins) != 4 {
		t.Fatalf("%d frames left the PC, want 4", len(bins))
	}
	want := map[uint16]byte{1: 1, 2: 2, 3: 0}
	seen := map[uint16]int{}
	for _, b := range bins {
		marker := uint16(b[8])<<8 | uint16(b[9])
		w, ok := want[marker]
		if !ok {
			t.Fatalf("unknown tile marker %d", marker)
		}
		if b[3] != w {
			t.Fatalf("tile of session marker %d carries byte 3 = %d, want %d", marker, b[3], w)
		}
		seen[marker]++
	}
	if seen[1] != 2 || seen[2] != 1 || seen[3] != 1 {
		t.Fatalf("tiles per session = %v", seen)
	}
}

func TestParallelStreamValidation(t *testing.T) {
	m, up, l := newParTest(t, 5)
	parStartOK(t, m, up, "s_1", 2, 5)
	h1 := l.h("s_1")
	before := h1.types()
	for _, tc := range []struct {
		name   string
		stream any
		err    string
	}{
		{"256", 256, "bad_request: invalid stream"},
		{"-1", -1, "bad_request: invalid stream"},
		{"1000", 1000, "bad_request: invalid stream"},
		{"held by a live session", 5, "bad_request: stream in use"},
	} {
		id := "r_" + tc.name
		parStart(t, m, id, "s_x"+strings.ReplaceAll(tc.name, " ", ""), 3, tc.stream)
		res := up.waitRes(t, id)
		if res["ok"] != false || res["error"] != tc.err {
			t.Fatalf("%s: res = %v, want %s", tc.name, res, tc.err)
		}
	}
	if l.launchesInWin(3) != 0 || up.count("consent_request") != 0 {
		t.Fatal("a refused stream launched or prompted")
	}
	if len(liveSessions(m)) != 1 || !reflect.DeepEqual(h1.types(), before) {
		t.Fatalf("the first session was disturbed: %v", liveSessions(m))
	}
	// the edges are fine, and 0 / absent mean none
	parStartOK(t, m, up, "s_255", 3, 255)
	parStartOK(t, m, up, "s_zero", 4, 0)
	// a number is free again once its session is gone
	req(t, m, map[string]any{"t": "session_stop", "session_id": "s_1"})
	waitFor(t, 2*time.Second, "s_1 gone", func() bool { return !isLive(m, "s_1") })
	parStartOK(t, m, up, "s_again", 2, 5)
}

// ---- isolation of one session from the other ----

func TestParallelStopOfOneSessionLeavesTheOtherServing(t *testing.T) {
	m, up, l, h1, h2 := two(t)
	// but for `frame_left`: s_2's helper is told that its own picture has left, and again on every tick
	besidesFrameLeft := func() []string {
		return slices.DeleteFunc(h2.types(), func(typ string) bool { return typ == "frame_left" })
	}
	h2before := besidesFrameLeft()
	h2.pushTile(parTile(2, true, 0))
	waitFor(t, 2*time.Second, "s_2 tile", func() bool { return up.binCount() >= 1 })

	req(t, m, map[string]any{"t": "session_stop", "session_id": "s_1", "reason": "operator"})
	waitFor(t, 3*time.Second, "s_1 helper closed", func() bool { return h1.isClosed() })
	si, hi := h1.idx("stream_stop"), h1.idx("indicator_hide")
	if si < 0 || hi < 0 || si > hi {
		t.Fatalf("s_1 helper got %v: want stream_stop, then indicator_hide", h1.types())
	}
	if isLive(m, "s_1") || !isLive(m, "s_2") {
		t.Fatalf("live = %v", liveSessions(m))
	}
	// s_2's helper got nothing from it and still serves
	if !reflect.DeepEqual(besidesFrameLeft(), h2before) || h2.isClosed() {
		t.Fatalf("s_2's helper was touched: %v", h2.types())
	}
	n := up.binCount()
	h1.pushTile(parTile(1, true, 0)) // a late tile of the ended session goes nowhere
	h2.pushTile(parTile(2, true, 0))
	waitFor(t, 2*time.Second, "s_2 keeps streaming", func() bool { return up.binCount() > n })
	time.Sleep(50 * time.Millisecond)
	if up.binCount() != n+1 {
		t.Fatalf("tile count %d after one tile of each, want %d", up.binCount(), n+1)
	}

	req(t, m, map[string]any{"t": "input", "session_id": "s_2", "ev": []map[string]any{{"k": "move", "x": 1, "y": 2}}})
	waitFor(t, 2*time.Second, "input at s_2", func() bool { return h2.count("input") == 1 })
	req(t, m, map[string]any{"t": "input", "session_id": "s_1", "ev": []map[string]any{{"k": "move", "x": 1, "y": 2}}})
	time.Sleep(50 * time.Millisecond)
	if h1.count("input") != 0 || h2.count("input") != 1 {
		t.Fatalf("input leaked: s_1 %d, s_2 %d", h1.count("input"), h2.count("input"))
	}

	req(t, m, map[string]any{"t": "clip_get", "id": "c2", "session_id": "s_2"})
	if r := up.waitRes(t, "c2"); r["ok"] != true || r["text"] != "clip-of-s_2" {
		t.Fatalf("clip_get s_2 = %v", r)
	}
	req(t, m, map[string]any{"t": "clip_get", "id": "c1", "session_id": "s_1"})
	if r := up.waitRes(t, "c1"); r["ok"] != false || !strings.HasPrefix(r["error"].(string), "no_session") {
		t.Fatalf("clip_get of the stopped session = %v", r)
	}
	// exec of s_2 is pinned to its Windows session
	m.mu.Lock()
	got := execWinSession(m.lookupLocked("s_2"))
	gotSID := execTargetSID(m.lookupLocked("s_2"))
	m.mu.Unlock()
	if got != 3 || gotSID != parSID(3) {
		t.Fatalf("exec of s_2 targets win %d sid %q, want 3 / %s", got, gotSID, parSID(3))
	}
	if len(ended(up)) != 0 {
		t.Fatalf("session_ended sent for a relay stop: %v", ended(up))
	}
	_ = l
}

func putMsg(t *testing.T, m *Manager, id, sid, path string, data []byte) (transfer uuid.UUID) {
	t.Helper()
	transfer = uuid.New()
	sum := sha256.Sum256(data)
	req(t, m, map[string]any{"t": "file_put", "id": id, "session_id": sid, "transfer_id": transfer.String(), "path": path,
		"size": len(data), "sha256": hex.EncodeToString(sum[:])})
	return transfer
}

func TestParallelStopCancelsOnlyItsOwnUploads(t *testing.T) {
	m, up, _, h1, _ := two(t)
	dir1, dir2 := t.TempDir(), t.TempDir()
	d1, d2 := []byte("data-of-session-1"), []byte("data-of-session-2")
	tid1 := putMsg(t, m, "put1", "s_1", filepath.Join(dir1, "f1"), d1)
	tid2 := putMsg(t, m, "put2", "s_2", filepath.Join(dir2, "f2"), d2)
	// half of each, so both are in flight
	half := func(tid uuid.UUID, d []byte) {
		f, err := link.EncodeChunk([16]byte(tid), 0, d[:5], false)
		if err != nil {
			t.Fatal(err)
		}
		m.OnBinary(f)
	}
	half(tid1, d1)
	half(tid2, d2)

	req(t, m, map[string]any{"t": "session_stop", "session_id": "s_1"})
	if r := up.waitRes(t, "put1"); r["ok"] != false {
		t.Fatalf("the upload of the stopped session = %v, want an error", r)
	}
	waitFor(t, 2*time.Second, "s_1 helper closed", func() bool { return h1.isClosed() })
	if ents, _ := os.ReadDir(dir1); len(ents) != 0 {
		t.Fatalf("temp files left of the cancelled upload: %v", ents)
	}
	if up.find(func(x map[string]any) bool { return x["t"] == "res" && x["id"] == "put2" }) != nil {
		t.Fatal("the other session's upload was answered/cancelled")
	}
	last, err := link.EncodeChunk([16]byte(tid2), 5, d2[5:], true)
	if err != nil {
		t.Fatal(err)
	}
	m.OnBinary(last)
	r := up.waitRes(t, "put2")
	if r["ok"] != true || r["path"] != filepath.Join(dir2, "f2") {
		t.Fatalf("put2 = %v", r)
	}
	if b, err := os.ReadFile(filepath.Join(dir2, "f2")); err != nil || string(b) != string(d2) {
		t.Fatalf("file of s_2: %q %v", b, err)
	}
}

// ---- OS events ----

func TestParallelLogoffEndsOnlyTheSessionPinnedThere(t *testing.T) {
	m, up, l, h1, h2 := two(t)
	m.SessionEvent(EvLogoff, 2)
	waitFor(t, 2*time.Second, "s_1 session_ended", func() bool { return ended(up)["s_1"] != "" })
	if got := ended(up); !reflect.DeepEqual(got, map[string]string{"s_1": "user_logoff"}) {
		t.Fatalf("session_ended = %v", got)
	}
	waitFor(t, 3*time.Second, "s_1 helper closed", func() bool { return h1.isClosed() })
	if h2.isClosed() || !isLive(m, "s_2") || l.gens("s_2") != 1 {
		t.Fatal("s_2 was affected by the logoff of another Windows session")
	}
	// a disconnect of the other session ends s_2 as well, s_1 is long gone and not ended twice
	m.SessionEvent(EvDisconnect, 3)
	waitFor(t, 2*time.Second, "s_2 session_ended", func() bool { return ended(up)["s_2"] != "" })
	if up.count("session_ended") != 2 || ended(up)["s_2"] != "user_logoff" {
		t.Fatalf("session_ended = %v", ended(up))
	}
}

func TestParallelLockRespawnsOnlyThePinnedSession(t *testing.T) {
	m, up, l, h1, h2 := two(t)
	m.SessionEvent(EvLock, 3)
	waitFor(t, 3*time.Second, "s_2 helper respawn", func() bool { return l.gens("s_2") == 2 })
	waitFor(t, 3*time.Second, "old s_2 helper closed", func() bool { return h2.isClosed() })
	nh := l.h("s_2")
	waitFor(t, 3*time.Second, "new helper indicator", func() bool { return nh.count("indicator_show") >= 1 })
	if l.gens("s_1") != 1 || h1.isClosed() || h1.count("stream_stop") != 0 {
		t.Fatalf("s_1 was respawned by a lock in another Windows session (gens %d)", l.gens("s_1"))
	}
	if got := l.allLaunches()[len(l.allLaunches())-1]; got.sid != "s_2" || got.win != 3 {
		t.Fatalf("respawn launched %v, want s_2 in Windows session 3", got)
	}
	if len(ended(up)) != 0 {
		t.Fatalf("a lock ended a session: %v", ended(up))
	}
	_ = m
}

func TestParallelForeignLogonAndConnectAreIgnoredByEverySession(t *testing.T) {
	m, up, l, h1, h2 := two(t)
	l.addUser(4)
	m.SessionEvent(EvLogon, 4)
	m.SessionEvent(EvConnect, 4)
	m.SessionEvent(EvLogoff, 4) // the logoff of a Windows session nobody is pinned to
	m.SessionEvent(EvDisconnect, 4)
	time.Sleep(150 * time.Millisecond)
	if len(ended(up)) != 0 || h1.isClosed() || h2.isClosed() || l.gens("s_1") != 1 || l.gens("s_2") != 1 {
		t.Fatalf("a foreign Windows session's event reached a session: ended=%v", ended(up))
	}
	if len(liveSessions(m)) != 2 {
		t.Fatalf("live %v", liveSessions(m))
	}
}

func TestParallelAnotherUserLoggingOnToAPinnedSessionEndsOnlyThatOne(t *testing.T) {
	m, up, l, h1, _ := two(t)
	l.setUserSID(3, parSID(99)) // somebody else is now in Windows session 3
	m.SessionEvent(EvLogon, 3)
	waitFor(t, 2*time.Second, "s_2 ended", func() bool { return ended(up)["s_2"] != "" })
	time.Sleep(50 * time.Millisecond)
	if got := ended(up); !reflect.DeepEqual(got, map[string]string{"s_2": "user_logoff"}) {
		t.Fatalf("session_ended = %v", got)
	}
	if h1.isClosed() || !isLive(m, "s_1") {
		t.Fatal("s_1 ended with s_2")
	}
}

func TestParallelAbortOnOnePCEndsOnlyThatSession(t *testing.T) {
	m, up, _, h1, h2 := two(t)
	h1.push(map[string]any{"t": "abort"})
	waitFor(t, 2*time.Second, "s_1 session_ended", func() bool { return ended(up)["s_1"] != "" })
	if got := ended(up); !reflect.DeepEqual(got, map[string]string{"s_1": "client_abort"}) {
		t.Fatalf("session_ended = %v", got)
	}
	waitFor(t, 3*time.Second, "s_1 helper closed", func() bool { return h1.isClosed() })
	time.Sleep(50 * time.Millisecond)
	if h2.isClosed() || !isLive(m, "s_2") || len(ended(up)) != 1 {
		t.Fatalf("s_2 was affected by the abort of s_1: %v", ended(up))
	}
	if h2.count("stream_stop") != 0 || h2.count("indicator_hide") != 0 {
		t.Fatalf("s_2's helper got %v", h2.types())
	}
}

// ---- jobs ----

func TestParallelJobsAreOwnedByTheirSession(t *testing.T) {
	m, up, _, _, _ := two(t)
	jobStartMsg(t, m, "a2", "s_2", j1, "p1", "sleep 30", 60)
	if r := up.waitRes(t, "a2"); r["ok"] != true {
		t.Fatalf("job_start in s_2 = %v", r)
	}
	jobStartMsg(t, m, "a1", "s_1", j2, "p1", "echo hi", 30)
	if r := up.waitRes(t, "a1"); r["ok"] != true {
		t.Fatalf("job_start in s_1 = %v", r)
	}
	// the job of s_2 is not reachable through s_1's id
	jobReq(t, m, "job_status", "x1", "s_1", j1, nil)
	if r := up.waitRes(t, "x1"); r["ok"] != false || !strings.HasPrefix(r["error"].(string), "not_found") {
		t.Fatalf("job_status of s_2's job via s_1 = %v", r)
	}
	// kill and release naming the wrong session never touch it
	jobReq(t, m, "job_kill", "k1", "s_1", j1, map[string]any{"reason": "operator"})
	if r := up.waitRes(t, "k1"); r["ok"] != true {
		t.Fatalf("job_kill = %v", r)
	}
	jobReq(t, m, "job_release", "e1", "s_1", j1, nil)
	up.waitRes(t, "e1")
	jobReq(t, m, "job_status", "s2a", "s_2", j1, nil)
	if r := up.waitRes(t, "s2a"); r["ok"] != true || r["state"] != "running" {
		t.Fatalf("s_2's job after kill/release naming s_1 = %v", r)
	}
	// a FINISHED job of s_1 released with s_2's id stays in s_1
	waitFor(t, 5*time.Second, "s_1 job finished", func() bool { return up.jobEvent(j2) != nil })
	jobReq(t, m, "job_release", "e2", "s_2", j2, nil)
	up.waitRes(t, "e2")
	jobReq(t, m, "job_status", "s1a", "s_1", j2, nil)
	if r := up.waitRes(t, "s1a"); r["ok"] != true || r["state"] != "exited" {
		t.Fatalf("s_1's finished job after a release naming s_2 = %v", r)
	}
	// ending s_1 leaves s_2's job running, with no job_event for it
	req(t, m, map[string]any{"t": "session_stop", "session_id": "s_1"})
	waitFor(t, 2*time.Second, "s_1 gone", func() bool { return !isLive(m, "s_1") })
	jobReq(t, m, "job_status", "gone", "s_1", j1, nil)
	if r := up.waitRes(t, "gone"); r["ok"] != false {
		t.Fatalf("job_status via the ended session = %v", r)
	}
	jobReq(t, m, "job_status", "s2b", "s_2", j1, nil)
	if r := up.waitRes(t, "s2b"); r["ok"] != true || r["state"] != "running" {
		t.Fatalf("s_2's job after s_1 ended = %v", r)
	}
	if up.jobEvent(j1) != nil {
		t.Fatalf("job_event for the job of the session that is still running: %v", up.jobEvent(j1))
	}
	// and it is killed with its own session
	req(t, m, map[string]any{"t": "session_stop", "session_id": "s_2"})
	waitFor(t, 2*time.Second, "s_2 gone", func() bool { return !isLive(m, "s_2") })
}

// ---- join / leave / screen_config ----

func TestParallelJoinAndLeaveAffectOnlyTheirSession(t *testing.T) {
	m, up, _, h1, h2 := two(t)
	joinT(t, m, "j1", "s_2", "ask", "p2", parTarget(3))
	if r := up.waitRes(t, "j1"); r["ok"] != true {
		t.Fatalf("join = %v", r)
	}
	if got := h2.indicatorNames(); !reflect.DeepEqual(got, []string{"Ivan Petrov", "Anna p2"}) {
		t.Fatalf("s_2 indicator = %v", got)
	}
	if h1.count("indicator_show") != 1 || h1.count("consent_request") != 1 || !reflect.DeepEqual(h1.indicatorNames(), []string{"Ivan Petrov"}) {
		t.Fatalf("s_1's helper heard about the join: %v", h1.types())
	}
	// a join carrying the other user's target is refused before any prompt
	joinT(t, m, "j2", "s_1", "ask", "p3", parTarget(3))
	if r := up.waitRes(t, "j2"); r["ok"] != false || r["error"] != "busy_other_user" {
		t.Fatalf("join with the wrong user's target = %v", r)
	}
	if h1.count("consent_request") != 1 {
		t.Fatal("a refused join prompted the user")
	}
	req(t, m, map[string]any{"t": "session_leave", "id": "l1", "session_id": "s_2", "participant_id": "p2", "reason": "done"})
	if r := up.waitRes(t, "l1"); r["ok"] != true {
		t.Fatalf("leave = %v", r)
	}
	waitFor(t, 2*time.Second, "indicator relabel", func() bool { return reflect.DeepEqual(h2.indicatorNames(), []string{"Ivan Petrov"}) })
	if h1.count("indicator_show") != 1 {
		t.Fatalf("s_1's indicator changed on a leave in s_2: %v", h1.types())
	}
	// leaving a session that is not there stays idempotent
	req(t, m, map[string]any{"t": "session_leave", "id": "l2", "session_id": "s_nope", "participant_id": "p2"})
	if r := up.waitRes(t, "l2"); r["ok"] != true {
		t.Fatalf("leave of an unknown session = %v", r)
	}
}

func TestParallelScreenConfigRestartsOnlyItsOwnStream(t *testing.T) {
	m, _, _, h1, h2 := two(t)
	cfg := func(sid string, kf bool) {
		req(t, m, map[string]any{"t": "screen_config", "session_id": sid, "monitor": 0, "fps_max": 5, "quality": 60, "keyframe": kf})
	}
	// the full picture that answers each request: one that does not come is asked for again
	full := link.TileFlagKeyframe | link.TileFlagEndOfFrame
	cfg("s_2", true)
	waitFor(t, 2*time.Second, "s_2 stream_start", func() bool { return h2.count("stream_start") == 1 })
	h2.pushTile(tile(1, full))
	time.Sleep(50 * time.Millisecond)
	if h1.count("stream_start") != 0 {
		t.Fatal("screen_config for s_2 reached s_1's helper")
	}
	cfg("s_1", true)
	waitFor(t, 2*time.Second, "s_1 stream_start", func() bool { return h1.count("stream_start") == 1 })
	h1.pushTile(tile(1, full))
	cfg("s_nope", true)
	time.Sleep(50 * time.Millisecond)
	if h1.count("stream_start") != 1 || h2.count("stream_start") != 1 {
		t.Fatalf("stream_start counts %d / %d", h1.count("stream_start"), h2.count("stream_start"))
	}
}

// ---- manager-wide operations ----

func TestParallelOnDisconnectedEndsBothWithoutSessionEnded(t *testing.T) {
	m, up, _, h1, h2 := two(t)
	m.OnDisconnected(nil)
	waitFor(t, 3*time.Second, "both helpers closed", func() bool { return h1.isClosed() && h2.isClosed() })
	if m.Active() || len(liveSessions(m)) != 0 {
		t.Fatal("a session survived the tunnel")
	}
	if n := up.count("session_ended"); n != 0 {
		t.Fatalf("session_ended sent over a lost tunnel (%d)", n)
	}
	if h1.idx("indicator_hide") < 0 || h2.idx("indicator_hide") < 0 {
		t.Fatalf("indicator not hidden: %v / %v", h1.types(), h2.types())
	}
}

func TestParallelShutdownEndsBothAndTellsTheRelayWhy(t *testing.T) {
	m, up, _, h1, h2 := two(t)
	m.Shutdown("service_stop")
	if !h1.isClosed() || !h2.isClosed() {
		t.Fatal("Shutdown returned with a helper still running")
	}
	if got := ended(up); !reflect.DeepEqual(got, map[string]string{"s_1": "service_stop", "s_2": "service_stop"}) || up.count("session_ended") != 2 {
		t.Fatalf("session_ended = %v", got)
	}
	if m.Active() {
		t.Fatal("Active after Shutdown")
	}
}

func TestParallelHoldIdleRefusesWhileAnySessionRuns(t *testing.T) {
	m, up, _, _, _ := two(t)
	if rel, ok := m.HoldIdle(); ok {
		rel()
		t.Fatal("HoldIdle ok with two sessions")
	}
	req(t, m, map[string]any{"t": "session_stop", "session_id": "s_1"})
	waitFor(t, 2*time.Second, "s_1 gone", func() bool { return !isLive(m, "s_1") })
	if rel, ok := m.HoldIdle(); ok {
		rel()
		t.Fatal("HoldIdle ok with one session still running")
	}
	req(t, m, map[string]any{"t": "session_stop", "session_id": "s_2"})
	waitFor(t, 2*time.Second, "s_2 gone", func() bool { return !m.Active() })
	rel, ok := m.HoldIdle()
	if !ok {
		t.Fatal("HoldIdle refused with nothing running")
	}
	parStart(t, m, "rh", "s_h", 4, nil)
	if r := up.waitRes(t, "rh"); r["ok"] != false || r["error"] != "busy" {
		t.Fatalf("start while held = %v", r)
	}
	rel()
	parStartOK(t, m, up, "s_h2", 4, nil)
}

// ---- limits ----

func TestParallelPlainLauncherKeepsOneSession(t *testing.T) {
	m, up, l := newTest(t, granted)
	m.OnMessage(startMsg(t, "r1", "s_1", "ask"))
	if r := up.waitRes(t, "r1"); r["ok"] != true {
		t.Fatalf("first start = %v", r)
	}
	m.OnMessage(startMsg(t, "r2", "s_2", "ask"))
	if r := up.waitRes(t, "r2"); r["ok"] != false || r["error"] != "busy" {
		t.Fatalf("second start on a plain launcher = %v", r)
	}
	if l.launches() != 1 || !m.Active() || m.SessionID() != "s_1" {
		t.Fatalf("launches %d, session %q", l.launches(), m.SessionID())
	}
	// a stream number changes nothing for a plain launcher
	f := map[string]any{"t": "session_start", "id": "r3", "session_id": "s_3", "kind": "manual", "mode": "ask",
		"operator": map[string]any{"name": "X"}, "consent_timeout_s": 1, "stream": 4}
	m.OnMessage(msg(t, f))
	if r := up.waitRes(t, "r3"); r["ok"] != false || r["error"] != "busy" {
		t.Fatalf("third start = %v", r)
	}
}

func TestParallelDuplicateSessionIDIsBusy(t *testing.T) {
	m, up, l := newParTest(t, 3)
	parStartOK(t, m, up, "s_1", 2, 1)
	parStart(t, m, "rdup", "s_1", 3, 2)
	if r := up.waitRes(t, "rdup"); r["ok"] != false || r["error"] != "busy" {
		t.Fatalf("duplicate session id = %v", r)
	}
	if l.launchesInWin(3) != 0 || l.gens("s_1") != 1 || !isLive(m, "s_1") || l.h("s_1").isClosed() {
		t.Fatal("the duplicate start disturbed the running session")
	}
}

func TestParallelMaxSessionsPlusOneIsBusy(t *testing.T) {
	m, up, l := newParTest(t, MaxSessions+1)
	for i := 0; i < MaxSessions; i++ {
		parStartOK(t, m, up, fmt.Sprintf("s_%d", i+1), uint32(2+i), i+1)
	}
	n := len(l.allLaunches())
	parStart(t, m, "rx", "s_x", uint32(2+MaxSessions), MaxSessions+1)
	if r := up.waitRes(t, "rx"); r["ok"] != false || r["error"] != "busy" {
		t.Fatalf("session %d = %v, want busy", MaxSessions+1, r)
	}
	if len(l.allLaunches()) != n || len(liveSessions(m)) != MaxSessions {
		t.Fatalf("the refused session launched something (%d launches) or changed the live set (%d)", len(l.allLaunches()), len(liveSessions(m)))
	}
}

// ---- a slow helper teardown must not hold up another session ----

func TestParallelStopReturnsEvenWhenTheHelperIsSlowToDie(t *testing.T) {
	m, up, l := newParTest(t, 3)
	release := make(chan struct{})
	l.block["s_1"] = release // s_1's helper blocks in Close
	var once sync.Once
	t.Cleanup(func() { once.Do(func() { close(release) }) }) // runs before m.Close (cleanups are LIFO)
	parStartOK(t, m, up, "s_1", 2, 1)
	parStartOK(t, m, up, "s_2", 3, 2)
	h1, h2 := l.h("s_1"), l.h("s_2")

	begun := time.Now()
	req(t, m, map[string]any{"t": "session_stop", "session_id": "s_1"}) // runs on the link's read goroutine
	if d := time.Since(begun); d > 700*time.Millisecond {
		t.Fatalf("stop of s_1 took %v: it waited for the helper teardown", d)
	}
	req(t, m, map[string]any{"t": "input", "session_id": "s_2", "ev": []map[string]any{{"k": "move", "x": 1, "y": 1}}})
	waitFor(t, 500*time.Millisecond, "s_2 input delivered while s_1's helper is still dying", func() bool { return h2.count("input") == 1 })
	if h1.isClosed() {
		t.Fatal("the test helper closed early")
	}
	waitFor(t, 2*time.Second, "s_1 teardown reached the helper", func() bool { return h1.closeCalled.Load() })
	if isLive(m, "s_1") {
		t.Fatal("s_1 still in the manager")
	}
	once.Do(func() { close(release) })
	waitFor(t, 2*time.Second, "s_1 helper closed", func() bool { return h1.isClosed() })
	if si, hi := h1.idx("stream_stop"), h1.idx("indicator_hide"); si < 0 || hi < 0 || si > hi {
		t.Fatalf("s_1 teardown order: %v", h1.types())
	}
}

func TestParallelSessionEndedIsSentEvenWhileTheHelperIsSlowToDie(t *testing.T) {
	m, up, l := newParTest(t, 3)
	release := make(chan struct{})
	l.block["s_1"] = release
	var once sync.Once
	t.Cleanup(func() { once.Do(func() { close(release) }) })
	parStartOK(t, m, up, "s_1", 2, 1)
	parStartOK(t, m, up, "s_2", 3, 2)
	l.h("s_1").push(map[string]any{"t": "abort"})
	waitFor(t, 700*time.Millisecond, "session_ended before the helper is gone", func() bool { return ended(up)["s_1"] == "client_abort" })
	if !isLive(m, "s_2") {
		t.Fatal("s_2 ended")
	}
	once.Do(func() { close(release) })
}

// ---- Shutdown vs. concurrent teardowns (review finding) ----

// teardownGroup is reused while Shutdown waits: Add after the counter reached zero must not panic (a sync.WaitGroup would).
func TestTeardownGroupToleratesAddAfterZeroWhileWaiting(t *testing.T) {
	var g teardownGroup
	var wg sync.WaitGroup
	stop := make(chan struct{})
	wg.Add(1)
	go func() { // keeps adding and finishing teardowns the way end() does while Shutdown waits
		defer wg.Done()
		for {
			select {
			case <-stop:
				return
			default:
			}
			g.Add(1)
			go g.Done()
		}
	}()
	for i := 0; i < 2000; i++ {
		g.Wait()
	}
	close(stop)
	wg.Wait()
	g.Wait()
	g.mu.Lock()
	n := g.n
	g.mu.Unlock()
	if n != 0 {
		t.Fatalf("counter = %d after everything finished", n)
	}
}

func TestParallelStartWhileShutdownDrainsIsBusyAndNothingIsLaunched(t *testing.T) {
	m, up, l := newParTest(t, 4)
	parStartOK(t, m, up, "s_1", 2, 1)
	m.mu.Lock()
	m.down = true // what Shutdown holds while it ends the sessions and waits for the helper teardowns
	m.mu.Unlock()
	before := len(l.allLaunches())
	parStart(t, m, "r_late", "s_late", 3, 2)
	res := up.waitRes(t, "r_late")
	if res["ok"] == true || res["error"] != "busy" {
		t.Fatalf("start during Shutdown: %v", res)
	}
	if len(l.allLaunches()) != before {
		t.Fatal("a session was launched during Shutdown")
	}
	m.mu.Lock()
	m.down = false
	m.mu.Unlock()
	// Shutdown lifts the hold once drained: the manager can start again
	m.Shutdown("service_stop")
	parStartOK(t, m, up, "s_2", 3, 2)
}
