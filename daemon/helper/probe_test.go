// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package helper

import (
	"context"
	"errors"
	"testing"

	"github.com/abt-nz/it-support/daemon/core/winprobe"
)

// probeBackend is the gate backend with a scripted window probe.
type probeBackend struct {
	*gateBackend
	res  winprobe.Result
	err  error
	pids chan []int
}

func (p *probeBackend) ProbeWindows(ctx context.Context, pids []int) (winprobe.Result, error) {
	p.pids <- pids
	return p.res, p.err
}

func newProbeBackend() *probeBackend {
	return &probeBackend{gateBackend: newGateBackend(), pids: make(chan []int, 4)}
}

func showIndicator(t *testing.T, r *runner, ctx context.Context) {
	t.Helper()
	r.dispatch(ctx, mustJSON(t, IndicatorShowMsg{T: "indicator_show", Operator: "Ann", Kind: "ai"}))
}

func TestProbeWindowsIsGatedByTheIndicator(t *testing.T) {
	b := newProbeBackend()
	r, peer, ctx, _ := newTestRunner(t, b)
	frames := readFrames(peer, 2)
	// no indicator yet: ignored, nothing is looked at
	r.dispatch(ctx, mustJSON(t, ProbeWindowsMsg{T: "probe_windows", Req: "q0", PIDs: []int{5}}))
	select {
	case <-b.pids:
		t.Fatal("windows were enumerated before the indicator was up")
	default:
	}
	showIndicator(t, r, ctx)
	if f := nextFrame(t, frames); f["t"] != "indicator_state" {
		t.Fatalf("%v", f)
	}
	r.dispatch(ctx, mustJSON(t, ProbeWindowsMsg{T: "probe_windows", Req: "q1", PIDs: []int{5, 6}}))
	if f := nextFrame(t, frames); f["t"] != "probe_windows_result" || f["req"] != "q1" {
		t.Fatalf("%v", f)
	}
	if got := <-b.pids; len(got) != 2 || got[0] != 5 {
		t.Fatalf("pids = %v", got)
	}
	// indicator_hide closes the gate again
	r.dispatch(ctx, mustJSON(t, IndicatorHideMsg{T: "indicator_hide"}))
	r.dispatch(ctx, mustJSON(t, ProbeWindowsMsg{T: "probe_windows", Req: "q2", PIDs: []int{5}}))
	select {
	case <-b.pids:
		t.Fatal("windows were enumerated after indicator_hide")
	default:
	}
}

func TestProbeWindowsAnswerCarriesWindowsAndMonitors(t *testing.T) {
	b := newProbeBackend()
	b.res = winprobe.Result{
		Windows:  []winprobe.Window{{PID: 5, Title: "Setup", Visible: true, Rect: [4]int{100, 100, 300, 200}, Controls: []winprobe.Control{{Class: "Button", Text: "Next", ID: 1}}}},
		Desktops: []winprobe.Desktop{{Station: "WinSta0", Desktop: "Default", SessionID: 1}},
	}
	r, peer, ctx, _ := newTestRunner(t, b)
	frames := readFrames(peer, 2)
	showIndicator(t, r, ctx)
	nextFrame(t, frames)
	r.dispatch(ctx, mustJSON(t, ProbeWindowsMsg{T: "probe_windows", Req: "q1", PIDs: []int{5}}))
	f := nextFrame(t, frames)
	ws, _ := f["windows"].([]any)
	if f["t"] != "probe_windows_result" || len(ws) != 1 || f["error"] != nil {
		t.Fatalf("%v", f)
	}
	w := ws[0].(map[string]any)
	cs := w["controls"].([]any)
	if w["title"] != "Setup" || w["visible"] != true || cs[0].(map[string]any)["text"] != "Next" {
		t.Fatalf("%v", w)
	}
	if mons, _ := f["monitors"].([]any); len(mons) != 1 || mons[0].(float64) != 0 {
		t.Fatalf("monitors = %v", f["monitors"])
	}
	if ds, _ := f["desktops"].([]any); len(ds) != 1 {
		t.Fatalf("desktops = %v", f["desktops"])
	}
}

func TestProbeWindowsFailureAnswersWithAnError(t *testing.T) {
	b := newProbeBackend()
	b.err = errors.New("no desktop could be enumerated: access denied")
	r, peer, ctx, _ := newTestRunner(t, b)
	frames := readFrames(peer, 2)
	showIndicator(t, r, ctx)
	nextFrame(t, frames)
	r.dispatch(ctx, mustJSON(t, ProbeWindowsMsg{T: "probe_windows", Req: "q9", PIDs: []int{5}}))
	f := nextFrame(t, frames)
	if f["req"] != "q9" || f["error"] != "no desktop could be enumerated: access denied" {
		t.Fatalf("%v", f)
	}
	if ws, ok := f["windows"].([]any); !ok || len(ws) != 0 {
		t.Fatalf("windows must be an empty list, got %v", f["windows"])
	}
}

func TestProbeWindowsCapsThePidList(t *testing.T) {
	b := newProbeBackend()
	r, peer, ctx, _ := newTestRunner(t, b)
	frames := readFrames(peer, 2)
	showIndicator(t, r, ctx)
	nextFrame(t, frames)
	pids := make([]int, 1000)
	r.dispatch(ctx, mustJSON(t, ProbeWindowsMsg{T: "probe_windows", Req: "q", PIDs: pids}))
	nextFrame(t, frames)
	if got := <-b.pids; len(got) != maxProbePIDs {
		t.Fatalf("%d pids passed on", len(got))
	}
}

func TestProbeWithoutBackendSupportIsReportedUnsupported(t *testing.T) {
	g := newGateBackend() // no ProbeWindows: the platform probe runs, which is ErrUnsupported on linux
	r, peer, ctx, _ := newTestRunner(t, g)
	frames := readFrames(peer, 2)
	showIndicator(t, r, ctx)
	nextFrame(t, frames)
	r.dispatch(ctx, mustJSON(t, ProbeWindowsMsg{T: "probe_windows", Req: "q", PIDs: []int{1}}))
	if f := nextFrame(t, frames); f["error"] != "unsupported" {
		t.Fatalf("%v", f)
	}
}

func TestProbeShotSendsAScreenshotChunkStream(t *testing.T) {
	g := newGateBackend()
	r, peer, ctx, _ := newTestRunner(t, g)
	got := make(chan byte, 4)
	go func() {
		for {
			kind, _, err := ReadFrame(peer)
			if err != nil {
				return
			}
			got <- kind
		}
	}()
	// gated like screenshot
	r.dispatch(ctx, mustJSON(t, ProbeShotMsg{T: "probe_shot", Req: "p", Monitor: 0, TransferID: "6b2d1e0a-8c43-4b1e-9d0a-0123456789ab"}))
	if g.captures.Load() != 0 {
		t.Fatal("captured before the indicator was up")
	}
	showIndicator(t, r, ctx)
	r.dispatch(ctx, mustJSON(t, ProbeShotMsg{T: "probe_shot", Req: "p", Monitor: 0, TransferID: "6b2d1e0a-8c43-4b1e-9d0a-0123456789ab"}))
	sawChunk := false
	for i := 0; i < 20 && !sawChunk; i++ {
		select {
		case k := <-got:
			sawChunk = k == frameKindChunk
		case <-ctxDone(ctx):
		}
	}
	if !sawChunk || g.captures.Load() != 1 {
		t.Fatalf("chunk=%v captures=%d", sawChunk, g.captures.Load())
	}
}

func ctxDone(ctx context.Context) <-chan struct{} { return ctx.Done() }

func TestMonitorsHolding(t *testing.T) {
	mons := []Monitor{{I: 0, X: 0, Y: 0, W: 1920, H: 1080}, {I: 1, X: 1920, Y: 0, W: 1920, H: 1080}, {I: 2, X: -1920, Y: 0, W: 1920, H: 1080}}
	win := func(x, y, w, h int, vis bool) winprobe.Window {
		return winprobe.Window{Visible: vis, Rect: [4]int{x, y, w, h}}
	}
	cases := []struct {
		name string
		ws   []winprobe.Window
		want []int
	}{
		{"none", nil, []int{}},
		{"inside 0", []winprobe.Window{win(10, 10, 300, 200, true)}, []int{0}},
		{"spans 0 and 1", []winprobe.Window{win(1800, 100, 400, 300, true)}, []int{0, 1}},
		{"left monitor", []winprobe.Window{win(-500, 0, 100, 100, true)}, []int{2}},
		{"hidden ignored", []winprobe.Window{win(10, 10, 300, 200, false)}, []int{}},
		{"off screen", []winprobe.Window{win(9000, 9000, 10, 10, true)}, []int{}},
		{"empty rect", []winprobe.Window{win(10, 10, 0, 0, true)}, []int{}},
	}
	for _, c := range cases {
		got := MonitorsHolding(mons, c.ws)
		if len(got) != len(c.want) {
			t.Fatalf("%s: %v want %v", c.name, got, c.want)
		}
		for i := range got {
			if got[i] != c.want[i] {
				t.Fatalf("%s: %v want %v", c.name, got, c.want)
			}
		}
	}
}
