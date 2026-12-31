// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package helper

import (
	"context"
	"encoding/json"
	"errors"
	"image"
	"net"
	"reflect"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// gateBackend is the stub backend with a switchable indicator failure and
// counters for what the runner let through.
type gateBackend struct {
	Backend
	indicatorErr error
	lost         chan error // when set, stands in for the backend's IndicatorLost
	inputs       atomic.Int32
	captures     atomic.Int32
	shows        atomic.Int32 // calls of ShowIndicator
}

func newGateBackend() *gateBackend { return &gateBackend{Backend: newBackend()} }

func (g *gateBackend) ShowIndicator(ops []IndicatorOperator) error {
	g.shows.Add(1)
	if g.indicatorErr != nil {
		return g.indicatorErr
	}
	return g.Backend.ShowIndicator(ops)
}

func (g *gateBackend) IndicatorLost() <-chan error {
	if g.lost != nil {
		return g.lost
	}
	return g.Backend.IndicatorLost()
}

func (g *gateBackend) SendInputEvents(evs []ResolvedInputEvent) error {
	g.inputs.Add(int32(len(evs)))
	return nil
}

func (g *gateBackend) CaptureMonitor(m int) (*image.RGBA, error) {
	g.captures.Add(1)
	return g.Backend.CaptureMonitor(m)
}

// newTestRunner wires a runner to one end of an in-memory pipe and returns
// the other end plus the cancel counter.
func newTestRunner(t *testing.T, b Backend) (*runner, net.Conn, context.Context, *atomic.Int32) {
	t.Helper()
	a, peer := net.Pipe()
	t.Cleanup(func() { a.Close(); peer.Close() })
	var cancels atomic.Int32
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	r := &runner{conn: &safeConn{c: a}, backend: b, sessionID: "t1"}
	r.cancelRun = func() { cancels.Add(1); cancel() }
	r.setMonitors([]Monitor{stubMonitor})
	return r, peer, ctx, &cancels
}

func mustJSON(t *testing.T, v any) []byte {
	t.Helper()
	b, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	return b
}

// readFrames decodes up to n JSON frames from peer into the returned channel
// (nil is sent when the pipe ends first).
func readFrames(peer net.Conn, n int) <-chan map[string]any {
	ch := make(chan map[string]any, n+1)
	go func() {
		for i := 0; i < n; i++ {
			_, payload, err := ReadFrame(peer)
			if err != nil {
				ch <- nil
				return
			}
			var m map[string]any
			_ = json.Unmarshal(payload, &m)
			ch <- m
		}
	}()
	return ch
}

func nextFrame(t *testing.T, ch <-chan map[string]any) map[string]any {
	t.Helper()
	select {
	case m := <-ch:
		if m == nil {
			t.Fatal("pipe closed before the expected frame")
		}
		return m
	case <-time.After(3 * time.Second):
		t.Fatal("expected frame not sent")
	}
	return nil
}

func TestIndicatorFailureReportsNotShownAndNeverStreamsOrAcceptsInput(t *testing.T) {
	g := newGateBackend()
	g.indicatorErr = errors.New("cannot create window")
	r, peer, ctx, cancels := newTestRunner(t, g)

	frames := readFrames(peer, 2)

	r.dispatch(ctx, mustJSON(t, IndicatorShowMsg{T: "indicator_show", Operator: "Ann", Kind: "manual"}))

	// indicator_state {shown:false,error} and nothing else: `abort` is the PC user's own end of a session.
	st := nextFrame(t, frames)
	if st["t"] != "indicator_state" || st["shown"] != false || st["error"] != "cannot create window" {
		t.Fatalf("want indicator_state shown:false + error, got %v", st)
	}
	_ = r.conn.c.Close() // dispatch has returned: whatever it wrote has been read
	if extra := <-frames; extra != nil {
		t.Fatalf("frame after indicator_state: %v", extra)
	}
	if cancels.Load() != 1 {
		t.Fatalf("run not cancelled after indicator failure (%d)", cancels.Load())
	}

	// stream_start and input after the failure are ignored.
	r.dispatch(context.Background(), mustJSON(t, StreamStartMsg{T: "stream_start", Monitor: 0, FPSMax: 30, Quality: 50}))
	r.dispatch(context.Background(), mustJSON(t, InputMsg{T: "input", Ev: []InputEvent{{K: "down", B: "left"}}}))
	time.Sleep(150 * time.Millisecond)
	r.streamMu.Lock()
	streaming := r.streamCancel != nil
	r.streamMu.Unlock()
	if streaming {
		t.Fatal("stream started although the indicator is not shown")
	}
	if g.inputs.Load() != 0 || g.captures.Load() != 0 {
		t.Fatalf("input/capture ran without an indicator: inputs=%d captures=%d", g.inputs.Load(), g.captures.Load())
	}
}

func TestStreamAndInputGatedUntilIndicatorShown(t *testing.T) {
	g := newGateBackend()
	r, peer, ctx, _ := newTestRunner(t, g)
	go func() { // drain whatever the runner writes
		for {
			if _, _, err := ReadFrame(peer); err != nil {
				return
			}
		}
	}()
	ev := mustJSON(t, InputMsg{T: "input", Ev: []InputEvent{{K: "down", B: "left"}}})
	start := mustJSON(t, StreamStartMsg{T: "stream_start", Monitor: 0, FPSMax: 30, Quality: 50})

	// before indicator_show: both ignored
	r.dispatch(ctx, ev)
	r.dispatch(ctx, start)
	time.Sleep(100 * time.Millisecond)
	if g.inputs.Load() != 0 || g.captures.Load() != 0 {
		t.Fatalf("gate open before indicator: inputs=%d captures=%d", g.inputs.Load(), g.captures.Load())
	}

	// after a successful indicator_show: both accepted
	r.dispatch(ctx, mustJSON(t, IndicatorShowMsg{T: "indicator_show", Operator: "Ann", Kind: "ai"}))
	r.dispatch(ctx, ev)
	r.dispatch(ctx, start)
	deadline := time.Now().Add(3 * time.Second)
	for (g.inputs.Load() == 0 || g.captures.Load() == 0) && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	if g.inputs.Load() == 0 || g.captures.Load() == 0 {
		t.Fatalf("not accepted after indicator shown: inputs=%d captures=%d", g.inputs.Load(), g.captures.Load())
	}

	// indicator_hide closes the gate again and stops the stream
	r.dispatch(ctx, mustJSON(t, IndicatorHideMsg{T: "indicator_hide"}))
	r.streamMu.Lock()
	streaming := r.streamCancel != nil
	r.streamMu.Unlock()
	if streaming {
		t.Fatal("stream still running after indicator_hide")
	}
	before := g.inputs.Load()
	r.dispatch(ctx, ev)
	if g.inputs.Load() != before {
		t.Fatal("input accepted after indicator_hide")
	}
	r.stopStream()
}

// Every indicator_show is answered with indicator_state {shown:true}: the
// first open, a respawned helper (a fresh runner receiving indicator_show
// again) and a re-label of a live indicator. The service waits for it.
func TestIndicatorShownConfirmedOnEveryShow(t *testing.T) {
	for _, name := range []string{"first open", "respawned helper", "re-label"} {
		t.Run(name, func(t *testing.T) {
			g := newGateBackend()
			r, peer, ctx, cancels := newTestRunner(t, g)
			frames := readFrames(peer, 2)
			r.dispatch(ctx, mustJSON(t, IndicatorShowMsg{T: "indicator_show", Operator: "Ann", Kind: "manual"}))
			st := nextFrame(t, frames)
			if st["t"] != "indicator_state" || st["shown"] != true {
				t.Fatalf("want indicator_state shown:true, got %v", st)
			}
			if _, has := st["error"]; has {
				t.Fatalf("shown:true must carry no error: %v", st)
			}
			if !r.indicatorUp.Load() {
				t.Fatal("gate not open after a confirmed indicator")
			}
			if name == "re-label" {
				r.dispatch(ctx, mustJSON(t, IndicatorShowMsg{T: "indicator_show", Operator: "Bob", Kind: "ai"}))
				if st := nextFrame(t, frames); st["t"] != "indicator_state" || st["shown"] != true {
					t.Fatalf("re-label not confirmed: %v", st)
				}
			}
			if cancels.Load() != 0 {
				t.Fatal("run cancelled although the indicator is up")
			}
		})
	}
}

// The non-Windows stub's own ShowIndicator succeeds, so the stub helper
// confirms the indicator too (dev / e2e flow).
func TestStubBackendConfirmsIndicator(t *testing.T) {
	r, peer, ctx, _ := newTestRunner(t, newBackend())
	frames := readFrames(peer, 1)
	r.dispatch(ctx, mustJSON(t, IndicatorShowMsg{T: "indicator_show", Operator: "Ann", Kind: "ai"}))
	if st := nextFrame(t, frames); st["t"] != "indicator_state" || st["shown"] != true {
		t.Fatalf("stub did not confirm the indicator: %v", st)
	}
}

// noPrimaryBackend reports monitors with no primary flag, hello and hot-plug.
type noPrimaryBackend struct {
	Backend
	hello []Monitor
	cur   []Monitor
}

func (b *noPrimaryBackend) Hello() (int, string, []Monitor) { return 1, "default", b.hello }
func (b *noPrimaryBackend) CurrentMonitors() ([]Monitor, error) {
	return b.cur, nil
}

func primaryIdx(t *testing.T, raw any) int {
	t.Helper()
	list, ok := raw.([]any)
	if !ok {
		t.Fatalf("monitors list missing: %v", raw)
	}
	idx, n := -1, 0
	for _, e := range list {
		m := e.(map[string]any)
		p, has := m["primary"]
		if !has {
			t.Fatalf("monitor without a primary field: %v", m)
		}
		if p == true {
			idx, n = int(m["i"].(float64)), n+1
		}
	}
	if n != 1 {
		t.Fatalf("%d primary monitors in %v", n, list)
	}
	return idx
}

func TestMonitorsListsAlwaysMarkPrimary(t *testing.T) {
	left := Monitor{I: 0, X: -1920, Y: 0, W: 1920, H: 1080}
	main := Monitor{I: 1, X: 0, Y: 0, W: 1920, H: 1080}
	third := Monitor{I: 2, X: 1920, Y: 0, W: 1280, H: 720}
	b := &noPrimaryBackend{Backend: newBackend(), hello: []Monitor{left, main}, cur: []Monitor{left, main, third}}

	a, peer := net.Pipe()
	t.Cleanup(func() { a.Close(); peer.Close() })
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	r := &runner{conn: &safeConn{c: a}, backend: b, sessionID: "t1"}
	go func() { _ = r.run(ctx) }()

	frames := readFrames(peer, 2)
	hello := nextFrame(t, frames)
	if hello["t"] != "hello" || primaryIdx(t, hello["monitors"]) != 1 {
		t.Fatalf("hello: primary must be the origin monitor: %v", hello)
	}
	// hot-plug poll (2s tick) reports the new list, primary still marked
	select {
	case m := <-frames:
		if m == nil || m["t"] != "monitors" || primaryIdx(t, m["list"]) != 1 {
			t.Fatalf("monitors: %v", m)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("no monitors message after hot-plug")
	}
}

// A clipboard over 1 MiB is not sent: the helper answers clip{error:"too_large"} so the daemon can map it.
func TestClipGetTooLargeSendsError(t *testing.T) {
	g := newGateBackend()
	g.Backend.SetClipboardText(string(make([]byte, MaxClipBytes+1)))
	r, peer, _, _ := newTestRunner(t, g)
	frames := readFrames(peer, 1)
	go r.handleClipGet()
	m := nextFrame(t, frames)
	if m["t"] != "clip" || m["error"] != "too_large" || m["text"] != "" {
		t.Fatalf("want clip too_large, got %v", m)
	}
}

// lose hands the watcher a report over an unbuffered channel.
func lose(t *testing.T, lost chan<- error, why string) {
	t.Helper()
	select {
	case lost <- errors.New(why):
	case <-time.After(3 * time.Second):
		t.Fatal("nobody listens for a lost indicator")
	}
}

func TestIndicatorLostInSession(t *testing.T) {
	g := newGateBackend()
	g.lost = make(chan error)
	r, peer, ctx, cancels := newTestRunner(t, g)
	go r.watchIndicator(ctx)
	got := make(chan map[string]any, 4096) // every JSON frame; closed when the pipe ends
	go func() {
		defer close(got)
		for {
			_, payload, err := ReadFrame(peer)
			if err != nil {
				return
			}
			var m map[string]any
			if json.Unmarshal(payload, &m) == nil {
				got <- m
			}
		}
	}()
	state := func() map[string]any {
		t.Helper()
		for {
			if m := nextFrame(t, got); m["t"] == "indicator_state" {
				return m
			}
		}
	}

	r.dispatch(ctx, mustJSON(t, IndicatorShowMsg{T: "indicator_show", Operator: "Ann", Kind: "ai"}))
	if st := state(); st["shown"] != true {
		t.Fatalf("not shown: %v", st)
	}
	r.dispatch(ctx, mustJSON(t, StreamStartMsg{T: "stream_start", Monitor: 0, FPSMax: 30, Quality: 50}))

	lose(t, g.lost, "window is gone")
	if st := state(); st["shown"] != false || st["error"] != "window is gone" {
		t.Fatalf("want indicator_state shown:false + error, got %v", st)
	}
	r.indMu.Lock() // the report is handled under indMu: this waits for its end
	up := r.indicatorUp.Load()
	r.indMu.Unlock()
	if up {
		t.Fatal("gate still open")
	}
	if cancels.Load() != 1 {
		t.Fatalf("run cancelled %d times", cancels.Load())
	}
	r.streamMu.Lock()
	streaming := r.streamCancel != nil
	r.streamMu.Unlock()
	if streaming {
		t.Fatal("stream still running without an indicator")
	}

	// input and screenshots are ignored from here on
	time.Sleep(150 * time.Millisecond) // a capture of the stopped stream finishes
	inputs, captures := g.inputs.Load(), g.captures.Load()
	r.dispatch(context.Background(), mustJSON(t, InputMsg{T: "input", Ev: []InputEvent{{K: "down", B: "left"}}}))
	r.dispatch(context.Background(), mustJSON(t, ScreenshotMsg{T: "screenshot", Monitor: 0, TransferID: "00000000-0000-0000-0000-000000000001"}))
	time.Sleep(150 * time.Millisecond)
	if g.inputs.Load() != inputs || g.captures.Load() != captures {
		t.Fatalf("input or capture without an indicator: inputs %d->%d captures %d->%d", inputs, g.inputs.Load(), captures, g.captures.Load())
	}
	_ = r.conn.c.Close()
	for m := range got {
		if m["t"] == "abort" || m["t"] == "indicator_state" {
			t.Fatalf("unexpected frame after the report: %v", m)
		}
	}
}

// A report while no indicator is up is about one that is gone. The second send returns only when the
// watcher has finished with the first.
func TestIndicatorLostBeforeShownIsIgnored(t *testing.T) {
	g := newGateBackend()
	g.lost = make(chan error)
	r, peer, ctx, cancels := newTestRunner(t, g)
	go r.watchIndicator(ctx)
	frames := readFrames(peer, 1)
	lose(t, g.lost, "stale")
	lose(t, g.lost, "stale")
	r.dispatch(ctx, mustJSON(t, IndicatorShowMsg{T: "indicator_show", Operator: "Ann", Kind: "ai"}))
	if st := nextFrame(t, frames); st["t"] != "indicator_state" || st["shown"] != true {
		t.Fatalf("want indicator_state shown:true, got %v", st)
	}
	if cancels.Load() != 0 {
		t.Fatal("run cancelled by a report about no indicator")
	}
}

func TestLostAfterHideIsIgnored(t *testing.T) {
	g := newGateBackend()
	g.lost = make(chan error)
	r, peer, ctx, cancels := newTestRunner(t, g)
	go r.watchIndicator(ctx)
	frames := readFrames(peer, 2)
	show := mustJSON(t, IndicatorShowMsg{T: "indicator_show", Operator: "Ann", Kind: "ai"})
	r.dispatch(ctx, show)
	if st := nextFrame(t, frames); st["shown"] != true {
		t.Fatalf("not shown: %v", st)
	}
	r.dispatch(ctx, mustJSON(t, IndicatorHideMsg{T: "indicator_hide"}))
	lose(t, g.lost, "stale")
	lose(t, g.lost, "stale")
	r.dispatch(ctx, show)
	if st := nextFrame(t, frames); st["t"] != "indicator_state" || st["shown"] != true {
		t.Fatalf("want indicator_state shown:true, got %v", st)
	}
	if cancels.Load() != 0 {
		t.Fatal("run cancelled by a report about a hidden indicator")
	}
}

// A run whose indicator was lost shows none again: a later indicator_show is neither shown nor answered.
func TestNoIndicatorAfterALostOne(t *testing.T) {
	g := newGateBackend()
	g.lost = make(chan error)
	r, peer, ctx, _ := newTestRunner(t, g)
	go r.watchIndicator(ctx)
	frames := readFrames(peer, 3)
	show := mustJSON(t, IndicatorShowMsg{T: "indicator_show", Operator: "Ann", Kind: "ai"})
	r.dispatch(ctx, show)
	if st := nextFrame(t, frames); st["shown"] != true {
		t.Fatalf("not shown: %v", st)
	}
	lose(t, g.lost, "window is gone")
	if st := nextFrame(t, frames); st["t"] != "indicator_state" || st["shown"] != false {
		t.Fatalf("want indicator_state shown:false, got %v", st)
	}
	r.dispatch(ctx, show)
	if n := g.shows.Load(); n != 1 {
		t.Fatalf("ShowIndicator called %d times, want 1", n)
	}
	if r.indicatorUp.Load() {
		t.Fatal("gate open again")
	}
	_ = r.conn.c.Close()
	select {
	case m := <-frames:
		if m != nil {
			t.Fatalf("a frame after the report: %v", m)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("pipe not closed")
	}
}

// ---- remote input and the consent prompt ----

// promptBackend records the input that got through, hands out the countdown of a prompt and keeps the prompt "on
// screen" until the test closes the channel of its CloseConsentDialog.
type promptBackend struct {
	Backend
	mu     sync.Mutex
	got    []ResolvedInputEvent
	fail   func(ResolvedInputEvent) bool // when set, the send ends at the first event it picks, as SendInput's does
	shown  chan *ConsentCountdown
	closed chan chan struct{}
}

func (b *promptBackend) SendInputEvents(evs []ResolvedInputEvent) error {
	b.mu.Lock()
	defer b.mu.Unlock()
	for _, ev := range evs {
		if b.fail != nil && b.fail(ev) {
			return errors.New("SendInput failed")
		}
		b.got = append(b.got, ev)
	}
	return nil
}

func (b *promptBackend) ShowConsentDialog(_ ConsentRequestMsg, countdown *ConsentCountdown) {
	b.shown <- countdown
}

func (b *promptBackend) CloseConsentDialog() <-chan struct{} {
	gone := make(chan struct{})
	b.closed <- gone
	return gone
}

func (b *promptBackend) events() []ResolvedInputEvent {
	b.mu.Lock()
	defer b.mu.Unlock()
	return append([]ResolvedInputEvent(nil), b.got...)
}

// promptRun is a whole run of the helper over a pipe, with a confirmed indicator.
type promptRun struct {
	t    *testing.T
	b    *promptBackend
	peer net.Conn
	in   chan map[string]any
	kept []map[string]any // frames read while another type was waited for
}

func startPromptRun(t *testing.T) *promptRun {
	t.Helper()
	b := &promptBackend{Backend: newBackend(), shown: make(chan *ConsentCountdown, 4), closed: make(chan chan struct{}, 4)}
	a, peer := net.Pipe()
	ctx, cancel := context.WithCancel(context.Background())
	r := &runner{conn: &safeConn{c: a}, backend: b, sessionID: "t1"}
	done := make(chan struct{})
	go func() {
		defer close(done)
		_ = r.run(ctx)
	}()
	p := &promptRun{t: t, b: b, peer: peer, in: make(chan map[string]any, 1024)}
	go func() {
		for {
			_, payload, err := ReadFrame(peer)
			if err != nil {
				return
			}
			var m map[string]any
			if json.Unmarshal(payload, &m) == nil {
				p.in <- m
			}
		}
	}()
	t.Cleanup(func() {
		cancel()
		_ = peer.Close()
		select {
		case <-done:
		case <-time.After(3 * time.Second):
			t.Error("the run did not end")
		}
	})
	p.next("hello", 3*time.Second)
	p.send(IndicatorShowMsg{T: "indicator_show", Operator: "Ann", Kind: "manual"})
	if st := p.next("indicator_state", 3*time.Second); st["shown"] != true {
		t.Fatalf("not shown: %v", st)
	}
	return p
}

func (p *promptRun) send(v any) {
	p.t.Helper()
	_ = p.peer.SetWriteDeadline(time.Now().Add(3 * time.Second))
	if err := WriteJSON(p.peer, v); err != nil {
		p.t.Fatalf("send: %v", err)
	}
}

// next returns the oldest frame of this type not yet returned.
func (p *promptRun) next(typ string, within time.Duration) map[string]any {
	p.t.Helper()
	for i, m := range p.kept {
		if m["t"] == typ {
			p.kept = append(p.kept[:i], p.kept[i+1:]...)
			return m
		}
	}
	timeout := time.After(within)
	for {
		select {
		case m := <-p.in:
			if m["t"] == typ {
				return m
			}
			p.kept = append(p.kept, m)
		case <-timeout:
			p.t.Fatalf("no %s within %v", typ, within)
		}
	}
}

// input sends one `input`; it returns once the helper is through with it: the clipboard is read on the same worker,
// behind it.
func (p *promptRun) input(viewer bool, ev ...map[string]any) {
	p.t.Helper()
	m := map[string]any{"t": "input", "ev": ev}
	if viewer {
		m["viewer"] = true
	}
	p.send(m)
	p.send(map[string]any{"t": "clip_get"})
	p.next("clip", 3*time.Second)
}

func (p *promptRun) waitEvents(n int) []ResolvedInputEvent {
	p.t.Helper()
	deadline := time.Now().Add(3 * time.Second)
	for len(p.b.events()) < n {
		if time.Now().After(deadline) {
			p.t.Fatalf("the backend got %+v, want %d events", p.b.events(), n)
		}
		time.Sleep(5 * time.Millisecond)
	}
	return p.b.events()
}

// ask opens one more consent prompt and returns its countdown; the gate is paused by then.
func (p *promptRun) ask() *ConsentCountdown {
	p.t.Helper()
	p.send(map[string]any{"t": "consent_request", "operator": "Bob", "mode": "ask", "kind": "manual", "timeout_s": 60, "join": true})
	select {
	case c := <-p.b.shown:
		return c
	case <-time.After(3 * time.Second):
		p.t.Fatal("no prompt")
	}
	return nil
}

// answer allows the prompt and returns the channel that the test closes when the prompt is off the screen. The
// result is sent before that.
func (p *promptRun) answer(c *ConsentCountdown) chan struct{} {
	p.t.Helper()
	c.Grant()
	var gone chan struct{}
	select {
	case gone = <-p.b.closed:
	case <-time.After(3 * time.Second):
		p.t.Fatal("the prompt was not closed")
	}
	if m := p.next("consent_result", 3*time.Second); m["result"] != "granted" {
		p.t.Fatalf("consent_result %v", m)
	}
	return gone
}

func keyMsg(code string, down bool) map[string]any {
	return map[string]any{"k": "key", "code": code, "down": down}
}

var (
	moveMsg  = map[string]any{"k": "move", "x": 10, "y": 20}
	downMsg  = map[string]any{"k": "down", "b": "left"}
	upMsg    = map[string]any{"k": "up", "b": "left"}
	wheelMsg = map[string]any{"k": "wheel", "dy": 40}
	textMsg  = map[string]any{"k": "text", "s": "a\u20ac"}
)

// resumed waits until remote input reaches the backend again.
func (p *promptRun) resumed() {
	p.t.Helper()
	before := len(p.b.events())
	deadline := time.Now().Add(3 * time.Second)
	for len(p.b.events()) == before {
		if time.Now().After(deadline) {
			p.t.Fatal("input stays paused after the prompt is gone")
		}
		p.input(false, moveMsg)
	}
}

func TestViewerMarkReachesTheBackend(t *testing.T) {
	p := startPromptRun(t)
	all := []map[string]any{moveMsg, downMsg, upMsg, wheelMsg, keyMsg("KeyA", true), keyMsg("KeyA", false), textMsg}
	kinds := []string{"move", "down", "up", "wheel", "key", "key", "text", "text"}
	p.input(true, all...)
	p.input(false, all...)
	got := p.waitEvents(2 * len(kinds))
	if len(got) != 2*len(kinds) {
		t.Fatalf("got %+v", got)
	}
	for i, ev := range got {
		if ev.Kind != kinds[i%len(kinds)] || ev.Viewer != (i < len(kinds)) {
			t.Fatalf("event %d: %+v, want %s viewer %v", i, ev, kinds[i%len(kinds)], i < len(kinds))
		}
	}
	if got[6].Text != "a" || got[7].Text != "\u20ac" {
		t.Fatalf("text %q %q, want one character each", got[6].Text, got[7].Text)
	}
}

func TestConsentPromptPausesRemoteInput(t *testing.T) {
	p := startPromptRun(t)
	shift, ok := CodeToVK("ShiftLeft")
	if !ok {
		t.Fatal("no VK for ShiftLeft")
	}
	p.input(true, downMsg)
	p.input(false, keyMsg("ShiftLeft", true))
	p.waitEvents(2)

	countdown := p.ask()
	// what remote input held is released, newest first, each with the mark of its press
	got := p.waitEvents(4)
	want := []ResolvedInputEvent{
		{Kind: "key", VK: shift},
		{Kind: "up", Button: "left", Viewer: true},
	}
	if !reflect.DeepEqual(got[2:], want) {
		t.Fatalf("released %+v, want %+v", got[2:], want)
	}

	all := []map[string]any{moveMsg, downMsg, upMsg, wheelMsg, keyMsg("KeyA", true), keyMsg("KeyA", false), textMsg}
	p.input(true, all...)
	p.input(false, all...)
	if got := p.b.events(); len(got) != 4 {
		t.Fatalf("input during a prompt: %+v", got[4:])
	}

	gone := p.answer(countdown) // consent_result does not wait for the prompt to be off the screen
	time.Sleep(100 * time.Millisecond)
	p.input(false, downMsg)
	if got := p.b.events(); len(got) != 4 {
		t.Fatalf("input while the prompt is still on screen: %+v", got[4:])
	}
	close(gone)
	p.resumed()
}

func TestAFailedReleaseDoesNotStopTheOthers(t *testing.T) {
	p := startPromptRun(t)
	p.input(true, downMsg)
	p.input(false, keyMsg("ShiftLeft", true))
	p.waitEvents(2)
	p.b.mu.Lock()
	p.b.fail = func(ev ResolvedInputEvent) bool { return ev.Kind == "key" && !ev.KeyDown } // the first release
	p.b.mu.Unlock()

	p.ask()
	got := p.waitEvents(3)
	if want := (ResolvedInputEvent{Kind: "up", Button: "left", Viewer: true}); !reflect.DeepEqual(got[2:], []ResolvedInputEvent{want}) {
		t.Fatalf("released %+v, want %+v", got[2:], want)
	}
}

func TestASecondPromptKeepsInputPaused(t *testing.T) {
	p := startPromptRun(t)
	first, second := p.ask(), p.ask()
	close(p.answer(first))
	time.Sleep(100 * time.Millisecond)
	p.input(false, downMsg)
	if got := p.b.events(); len(got) != 0 {
		t.Fatalf("input while the second prompt is up: %+v", got)
	}
	close(p.answer(second))
	p.resumed()
}

// What the pause drops is reported: presses, wheel messages and key presses, each typed character one; not releases
// and not moves.
func TestInputDroppedDuringAPromptIsReported(t *testing.T) {
	p := startPromptRun(t)
	countdown := p.ask()
	check := func(within time.Duration, by string, count int) {
		t.Helper()
		got := p.next("input_refused", within)
		want := map[string]any{"t": "input_refused", "window": "prompt", "by": by, "count": float64(count)}
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("report %v, want %v", got, want)
		}
	}
	p.input(false, moveMsg, upMsg, downMsg, keyMsg("KeyA", false))
	check(3*time.Second, "agent", 1)
	p.input(false, moveMsg, upMsg)
	p.input(true, moveMsg, downMsg, upMsg, wheelMsg, keyMsg("KeyA", true), keyMsg("KeyA", false), textMsg)
	check(8*time.Second, "viewer", 5)
	close(p.answer(countdown))
}
