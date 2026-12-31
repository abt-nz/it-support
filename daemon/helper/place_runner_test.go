// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package helper

import (
	"context"
	"encoding/json"
	"net"
	"os"
	"reflect"
	"slices"
	"testing"
	"time"
)

// indicator_place in the runner (PROTOCOL.md "Place of the session indicator"): every request is answered exactly once,
// and the backend is asked only while the indicator is up and the request has not expired.

type moveCall struct {
	corner string
	waitS  int
	until  time.Time
}

// moverBackend is a gateBackend whose indicator can be asked into another corner.
type moverBackend struct {
	*gateBackend
	calls          chan moveCall
	result, reason string
	release        chan struct{} // not nil: the window thread is busy until it is closed
}

func newMoverBackend() *moverBackend {
	return &moverBackend{gateBackend: newGateBackend(), calls: make(chan moveCall, 16), result: "moved"}
}

func (m *moverBackend) PlaceIndicator(corner string, waitS int, until time.Time) (string, string) {
	m.calls <- moveCall{corner, waitS, until}
	if m.release != nil {
		<-m.release
	}
	return m.result, m.reason
}

func (m *moverBackend) asked() []moveCall {
	var out []moveCall
	for {
		select {
		case c := <-m.calls:
			out = append(out, c)
		default:
			return out
		}
	}
}

type placeRun struct {
	t      *testing.T
	r      *runner
	peer   net.Conn
	ctx    context.Context
	frames <-chan map[string]any
}

// newPlaceRun reads up to n frames of a runner on b.
func newPlaceRun(t *testing.T, b Backend, n int) *placeRun {
	t.Helper()
	r, peer, ctx, _ := newTestRunner(t, b)
	return &placeRun{t: t, r: r, peer: peer, ctx: ctx, frames: readFrames(peer, n+1)}
}

func (p *placeRun) show() {
	p.t.Helper()
	p.r.dispatch(p.ctx, mustJSON(p.t, IndicatorShowMsg{T: "indicator_show", Operator: "Ann", Kind: "ai"}))
	if m := nextFrame(p.t, p.frames); m["t"] != "indicator_state" || m["shown"] != true {
		p.t.Fatalf("want indicator_state shown, got %v", m)
	}
}

func (p *placeRun) send(req, corner string, waitS int, expires time.Time) {
	p.t.Helper()
	msg := map[string]any{"t": "indicator_place", "req": req, "corner": corner, "expires": expires.UnixMilli()}
	if waitS != 0 {
		msg["wait_s"] = waitS
	}
	p.r.dispatch(p.ctx, mustJSON(p.t, msg))
}

func (p *placeRun) want(req, result, reason string) {
	p.t.Helper()
	want := map[string]any{"t": "indicator_place_result", "req": req, "result": result}
	if reason != "" {
		want["reason"] = reason
	}
	if got := nextFrame(p.t, p.frames); !reflect.DeepEqual(got, want) {
		p.t.Errorf("%s: got %v, want %v", req, got, want)
	}
}

// quiet wants no further frame: one request, one result.
func (p *placeRun) quiet() {
	p.t.Helper()
	select {
	case m := <-p.frames:
		p.t.Errorf("one frame too many: %v", m)
	case <-time.After(200 * time.Millisecond):
	}
}

func later() time.Time { return time.Now().Add(time.Minute) }

func TestPlaceRequestPassesOnlyWhileTheIndicatorIsUp(t *testing.T) {
	m := newMoverBackend()
	p := newPlaceRun(t, m, 5)
	p.send("before", "top_left", 0, later())
	p.want("before", "busy", "")
	if c := m.asked(); c != nil {
		t.Fatalf("asked without an indicator: %v", c)
	}
	p.show()
	// the request as it is written in the protocol
	expires := later().UnixMilli()
	raw, err := json.Marshal(expires)
	if err != nil {
		t.Fatal(err)
	}
	p.r.dispatch(p.ctx, []byte(`{"t":"indicator_place","req":"r1","corner":"top_left","wait_s":12,"expires":`+string(raw)+`}`))
	p.want("r1", "moved", "")
	calls := m.asked()
	if len(calls) != 1 || calls[0].corner != "top_left" || calls[0].waitS != 12 || calls[0].until.UnixMilli() != expires {
		t.Fatalf("asked %+v, expires %d", calls, expires)
	}
	p.send("r2", "bottom_right", 0, later())
	p.want("r2", "moved", "")
	if calls = m.asked(); len(calls) != 1 || calls[0].corner != "bottom_right" || calls[0].waitS != 0 {
		t.Fatalf("asked %+v", calls)
	}
	p.r.dispatch(p.ctx, []byte(`{"t":"indicator_hide"}`))
	p.send("after", "top_left", 0, later())
	p.want("after", "busy", "")
	if c := m.asked(); c != nil {
		t.Fatalf("asked after the hide: %v", c)
	}
	p.quiet()
}

func TestPlaceResultIsTheBackendsAndOnlyOne(t *testing.T) {
	for _, c := range []struct{ result, reason string }{
		{"moved", ""}, {"unchanged", ""}, {"busy", ""}, {"refused", "screen_locked"}, {"refused", "being_dragged"},
		{"refused", "person_placed"}, {"refused", "prompt_open"}, {"refused", "pointer_near"}, {"refused", "too_soon"},
	} {
		m := newMoverBackend()
		m.result, m.reason = c.result, c.reason
		p := newPlaceRun(t, m, 2)
		p.show()
		p.send("r", "top_right", 0, later())
		p.want("r", c.result, c.reason)
		p.quiet()
		if n := len(m.asked()); n != 1 {
			t.Errorf("%+v: asked %d times", c, n)
		}
	}
}

func TestPlaceBusyWithoutAskingTheBackend(t *testing.T) {
	m := newMoverBackend()
	p := newPlaceRun(t, m, 5)
	p.show()
	p.send("expired", "top_left", 0, time.Now().Add(-time.Second))
	p.want("expired", "busy", "")
	p.send("unknown", "middle", 0, later())
	p.want("unknown", "busy", "")
	p.send("empty", "", 0, later())
	p.want("empty", "busy", "")
	p.r.dispatch(p.ctx, []byte(`{"t":"indicator_place","req":"never","corner":"top_left"}`)) // no expires: expired
	p.want("never", "busy", "")
	p.quiet()
	if c := m.asked(); c != nil {
		t.Errorf("asked: %v", c)
	}

	// a backend that cannot move its indicator
	p = newPlaceRun(t, newGateBackend(), 2)
	p.show()
	p.send("fixed", "top_left", 0, later())
	p.want("fixed", "busy", "")
	p.quiet()
}

// The backend waits for the window thread; the pipe reader does not wait for the backend.
func TestPlaceDoesNotHoldUpThePipeReader(t *testing.T) {
	m := newMoverBackend()
	m.release = make(chan struct{})
	p := newPlaceRun(t, m, 3)
	p.show()
	read := make(chan struct{})
	go func() {
		p.send("a", "top_left", 0, later())
		p.send("b", "top_right", 0, later())
		close(read)
	}()
	select {
	case <-read:
	case <-time.After(2 * time.Second):
		close(m.release)
		t.Fatal("dispatch waits for the backend")
	}
	close(m.release)
	got := map[any]any{}
	for range 2 {
		f := nextFrame(t, p.frames)
		got[f["req"]] = f["result"]
	}
	if !reflect.DeepEqual(got, map[any]any{"a": "moved", "b": "moved"}) {
		t.Errorf("results %v", got)
	}
	p.quiet()
}

// The quick window is not moved: its backend embeds Backend, so it is no IndicatorMover whatever it wraps.
func TestPlaceOnTheQuickSurfaceIsBusy(t *testing.T) {
	if _, ok := any(&surfaceBackend{}).(IndicatorMover); ok {
		t.Fatal("surfaceBackend moves an indicator")
	}
	m := newMoverBackend()
	p := newPlaceRun(t, &surfaceBackend{Backend: m, surface: &spySurface{}}, 2)
	p.show()
	p.send("q", "top_left", 0, later())
	p.want("q", "busy", "")
	p.quiet()
	if c := m.asked(); c != nil {
		t.Errorf("asked: %v", c)
	}
}

func TestPlaceWordsAreTheVectors(t *testing.T) {
	b, err := os.ReadFile("../../server/tests/vectors/indicator_place_v1.json")
	if err != nil {
		t.Fatal(err)
	}
	var v struct {
		Corners []string `json:"corners"`
		Results []string `json:"results"`
		Reasons []string `json:"reasons"`
	}
	if err := json.Unmarshal(b, &v); err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(placeCorners, v.Corners) {
		t.Errorf("corners %q, vectors %q", placeCorners, v.Corners)
	}
	results, reasons := map[string]bool{"busy": true}, map[string]bool{} // "busy" is not a verdict of the facts
	for n := range 1 << 7 {
		bit := func(i int) bool { return n&(1<<i) != 0 }
		f := moveFacts{locked: bit(0), held: bit(1), same: bit(2), person: bit(3), prompt: bit(4), pointer: bit(5)}
		if bit(6) {
			f.waitS = 30
		}
		result, reason := f.decide()
		results[result] = true
		if (result == "refused") != (reason != "") {
			t.Errorf("%+v: %q with reason %q", f, result, reason)
		}
		if reason != "" {
			reasons[reason] = true
		}
	}
	for name, c := range map[string]struct {
		got  map[string]bool
		want []string
	}{"results": {results, v.Results}, "reasons": {reasons, v.Reasons}} {
		var got []string
		for k := range c.got {
			got = append(got, k)
		}
		slices.Sort(got)
		want := slices.Sorted(slices.Values(c.want))
		if !slices.Equal(got, want) {
			t.Errorf("%s %q, vectors %q", name, got, want)
		}
	}
}
