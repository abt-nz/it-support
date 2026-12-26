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
