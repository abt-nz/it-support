// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"context"
	"errors"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/winprobe"
)

// ---- fakes: a sampler the test drives, a probe with a script, a shot source, a clock ----

type fakeSampler struct {
	cpu  time.Duration
	io   uint64
	pids []int
	err  error
}

func (f *fakeSampler) Stats() (Stats, error) {
	if f.err != nil {
		return Stats{}, f.err
	}
	return Stats{CPU: f.cpu, IOBytes: f.io, PIDs: f.pids}, nil
}

type fakeProbe struct {
	calls   atomic.Int32
	res     ProbeResult
	err     error
	gotPIDs []int
}

func (f *fakeProbe) Probe(ctx context.Context, pids []int) (ProbeResult, error) {
	f.calls.Add(1)
	f.gotPIDs = pids
	return f.res, f.err
}

type fakeShots struct {
	calls int
	shots []StallShot
	err   error
}

func (f *fakeShots) Shots(ctx context.Context, pr ProbeResult, pids []int) ([]StallShot, error) {
	f.calls++
	return f.shots, f.err
}

type rig struct {
	t     *testing.T
	d     *Detector
	s     *fakeSampler
	p     *fakeProbe
	sh    *fakeShots
	now   time.Time
	cfg   StallConfig
	steps int
}

var visibleWin = winprobe.Window{PID: 7, Station: "WinSta0", Desktop: "Default", Title: "Setup", Class: "#32770", Rect: [4]int{10, 10, 400, 300}, Visible: true}

func newRig(t *testing.T) *rig {
	cfg := DefaultStallConfig()
	r := &rig{t: t, s: &fakeSampler{pids: []int{7, 8}}, p: &fakeProbe{}, sh: &fakeShots{}, now: time.Unix(1_700_000_000, 0), cfg: cfg}
	r.p.res = ProbeResult{Windows: []winprobe.Window{visibleWin}, Desktops: []winprobe.Desktop{{Station: "WinSta0", Desktop: "Default"}}}
	shot, err := ShotFromPNG("WinSta0", "Default", 400, 300, []byte("\x89PNG-fake"))
	if err != nil {
		t.Fatal(err)
	}
	r.sh.shots = []StallShot{shot}
	r.d = NewDetector(cfg, r.s, r.p, r.sh, func(p []int) []ProcInfo {
		out := []ProcInfo{}
		for _, x := range p {
			out = append(out, ProcInfo{PID: x, Alive: true})
		}
		return out
	}, func() time.Time { return r.now })
	return r
}

// step advances the clock by one Tick, optionally adds activity, and runs one Step.
func (r *rig) step(cpu time.Duration, io uint64) StallEvent {
	r.now = r.now.Add(r.cfg.Tick)
	r.s.cpu += cpu
	r.s.io += io
	r.steps++
	return r.d.Step(context.Background())
}

// idleTicks steps n idle ticks and returns the events that were not None.
func (r *rig) idleTicks(n int) []StallEvent {
	var out []StallEvent
	for i := 0; i < n; i++ {
		if ev := r.step(0, 0); ev.Kind != StallNone {
			out = append(out, ev)
		}
	}
	return out
}

const ticksPerIdle = 12 // 60 s / 5 s

func TestDetectorFiresOnceAfterIdleWithAWindow(t *testing.T) {
	r := newRig(t)
	// a first sample, then 11 idle ticks: 55 s of history, not yet 60
	r.s.cpu = 5 * time.Second
	r.step(0, 0)
	if evs := r.idleTicks(ticksPerIdle - 1); len(evs) != 0 {
		t.Fatalf("fired before IdleFor: %v", evs)
	}
	if r.p.calls.Load() != 0 {
		t.Fatalf("the probe was asked before the job was idle")
	}
	evs := r.idleTicks(1)
	if len(evs) != 1 || evs[0].Kind != StallStalled || evs[0].Seq != 1 {
		t.Fatalf("want one stalled event, got %+v", evs)
	}
	rep := evs[0].Report
	if rep.StallSeq != 1 || rep.IdleS < 60 || len(rep.Windows) != 1 || rep.Windows[0].Title != "Setup" || len(rep.Processes) != 2 ||
		len(rep.Shots) != 1 || rep.Shots[0].Index != 0 || rep.Shots[0].Size != len("\x89PNG-fake") || rep.ShotError != "" || rep.At != r.now.Unix() {
		t.Fatalf("report = %+v", rep)
	}
	if len(evs[0].Shots) != 1 || r.p.gotPIDs[0] != 7 || len(r.p.gotPIDs) != 2 {
		t.Fatalf("shots/pids: %+v %v", evs[0].Shots, r.p.gotPIDs)
	}
	if !r.d.Stalled() || r.d.Seq() != 1 {
		t.Fatalf("state: stalled=%v seq=%d", r.d.Stalled(), r.d.Seq())
	}
	// one idle episode, one event: a long further idle does not repeat it and does not probe again
	calls := r.p.calls.Load()
	if evs := r.idleTicks(60); len(evs) != 0 {
		t.Fatalf("repeated: %v", evs)
	}
	if r.p.calls.Load() != calls {
		t.Fatalf("probed again while the stall is open")
	}
}

func TestDetectorNeedsAVisibleWindow(t *testing.T) {
	r := newRig(t)
	r.p.res = ProbeResult{Windows: nil}
	r.step(0, 0)
	if evs := r.idleTicks(ticksPerIdle * 3); len(evs) != 0 {
		t.Fatalf("an idle job without a window was reported: %v", evs)
	}
	if r.p.calls.Load() == 0 {
		t.Fatalf("an idle job must be probed")
	}
	if r.d.ProbeError() != "" {
		t.Fatalf("no window is not an error: %q", r.d.ProbeError())
	}
	// a hidden window (a message-only helper window) is not a stall either
	hidden := visibleWin
	hidden.Visible = false
	r.p.res = ProbeResult{Windows: []winprobe.Window{hidden}}
	if evs := r.idleTicks(ticksPerIdle * 2); len(evs) != 0 {
		t.Fatalf("a hidden window was reported: %v", evs)
	}
	// the window appears: now it fires
	r.p.res = ProbeResult{Windows: []winprobe.Window{visibleWin}}
	if evs := r.idleTicks(ticksPerIdle); len(evs) != 1 || evs[0].Kind != StallStalled {
		t.Fatalf("want a stall once the window is there, got %v", evs)
	}
}

func TestDetectorProbeErrorNeverFiresAndIsExposed(t *testing.T) {
	r := newRig(t)
	r.p.err = errors.New("helper not up")
	r.step(0, 0)
	if evs := r.idleTicks(ticksPerIdle * 3); len(evs) != 0 {
		t.Fatalf("fired on a failed probe: %v", evs)
	}
	if pe := r.d.ProbeError(); !strings.Contains(pe, "helper not up") {
		t.Fatalf("probe error = %q", pe)
	}
	if r.d.IdleS() < 60 {
		t.Fatalf("idle_s = %d", r.d.IdleS())
	}
	// the probe recovers: the error clears and the stall is reported
	r.p.err = nil
	evs := r.idleTicks(ticksPerIdle)
	if len(evs) != 1 || r.d.ProbeError() != "" {
		t.Fatalf("events %v, probe error %q", evs, r.d.ProbeError())
	}
}

func TestDetectorPartialProbeErrorStillReports(t *testing.T) {
	r := newRig(t)
	r.p.res.Errors = []string{"user session: helper_lost", "session 0: denied"}
	r.step(0, 0)
	evs := r.idleTicks(ticksPerIdle)
	if len(evs) != 1 {
		t.Fatalf("want a stall from the source that worked: %v", evs)
	}
	if !strings.Contains(evs[0].Report.ProbeError, "helper_lost") || !strings.Contains(r.d.ProbeError(), "denied") {
		t.Fatalf("probe_error not kept: %q / %q", evs[0].Report.ProbeError, r.d.ProbeError())
	}
}

func TestDetectorActivityDefersAndSmallNoiseDoesNot(t *testing.T) {
	r := newRig(t)
	r.step(0, 0)
	// bursts of real CPU keep resetting the window: never idle for 60 s
	for i := 0; i < ticksPerIdle*3; i++ {
		cpu := time.Duration(0)
		if i%6 == 0 {
			cpu = 300 * time.Millisecond // over the epsilon within every 60 s window
		}
		if ev := r.step(cpu, 0); ev.Kind != StallNone {
			t.Fatalf("a busy job stalled at step %d", i)
		}
	}
	if r.d.IdleS() != 0 {
		t.Fatalf("idle_s = %d for a busy job", r.d.IdleS())
	}
	// disk traffic alone is activity too
	r2 := newRig(t)
	r2.step(0, 0)
	for i := 0; i < ticksPerIdle*3; i++ {
		io := uint64(0)
		if i%4 == 0 {
			io = 100 << 10
		}
		if ev := r2.step(0, io); ev.Kind != StallNone {
			t.Fatalf("a job writing to disk stalled")
		}
	}
	// noise below both epsilons over the window (50 ms CPU, 8 KiB in total) is idle
	r3 := newRig(t)
	r3.step(0, 0)
	var fired bool
	for i := 0; i < ticksPerIdle+1; i++ {
		cpu, io := time.Duration(0), uint64(0)
		if i == 3 {
			cpu, io = 50*time.Millisecond, 8<<10
		}
		if ev := r3.step(cpu, io); ev.Kind == StallStalled {
			fired = true
		}
	}
	if !fired {
		t.Fatalf("noise under the epsilons must still count as idle")
	}
}

func TestDetectorResumeRearmsAndSecondStallFiresAgain(t *testing.T) {
	r := newRig(t)
	r.step(0, 0)
	evs := r.idleTicks(ticksPerIdle)
	if len(evs) != 1 || evs[0].Seq != 1 {
		t.Fatalf("first stall: %v", evs)
	}
	// 10 s of real activity: resumed, exactly once
	var resumed []StallEvent
	for i := 0; i < 2; i++ {
		if ev := r.step(500*time.Millisecond, 0); ev.Kind != StallNone {
			resumed = append(resumed, ev)
		}
	}
	if len(resumed) != 1 || resumed[0].Kind != StallResumed || resumed[0].Seq != 1 {
		t.Fatalf("resumed = %v", resumed)
	}
	if r.d.Stalled() {
		t.Fatalf("still marked stalled after resuming")
	}
	// no second stall until the activity has left the 60 s window, then a new idle minute: seq 2, a new report
	var second []StallEvent
	for i := 0; i < ticksPerIdle*2+2; i++ {
		if ev := r.step(0, 0); ev.Kind != StallNone {
			second = append(second, ev)
		}
	}
	if len(second) != 1 || second[0].Kind != StallStalled || second[0].Seq != 2 || second[0].Report.StallSeq != 2 {
		t.Fatalf("second stall: %+v", second)
	}
	if r.d.Seq() != 2 {
		t.Fatalf("seq = %d", r.d.Seq())
	}
}

func TestDetectorTinyActivityDoesNotRearm(t *testing.T) {
	r := newRig(t)
	r.step(0, 0)
	r.idleTicks(ticksPerIdle)
	for i := 0; i < 20; i++ {
		if ev := r.step(5*time.Millisecond, 1<<10); ev.Kind == StallResumed {
			t.Fatalf("noise re-armed the detector")
		}
	}
	if !r.d.Stalled() {
		t.Fatalf("stall closed by noise")
	}
}

func TestDetectorProbePacing(t *testing.T) {
	r := newRig(t)
	r.p.res = ProbeResult{}
	r.step(0, 0)
	r.idleTicks(ticksPerIdle - 1)
	before := r.p.calls.Load()
	r.idleTicks(12) // another 60 s idle
	got := r.p.calls.Load() - before
	// ProbeEvery 15 s over 60 s of ticks: 4 probes, not 12
	if got < 3 || got > 5 {
		t.Fatalf("%d probes in 60 s of idle (want about 4)", got)
	}
}

func TestDetectorSamplerErrorIsQuiet(t *testing.T) {
	r := newRig(t)
	r.s.err = ErrUnsupported
	for i := 0; i < ticksPerIdle*2; i++ {
		if ev := r.step(0, 0); ev.Kind != StallNone {
			t.Fatalf("event without samples")
		}
	}
	if r.p.calls.Load() != 0 {
		t.Fatalf("probed without samples")
	}
}

func TestDetectorShotErrorIsReportedNotFatal(t *testing.T) {
	r := newRig(t)
	r.sh.shots, r.sh.err = nil, errors.New("PrintWindow gave a blank picture")
	r.step(0, 0)
	evs := r.idleTicks(ticksPerIdle)
	if len(evs) != 1 {
		t.Fatalf("a missing picture must not stop the report: %v", evs)
	}
	rep := evs[0].Report
	if len(rep.Shots) != 0 || !strings.HasPrefix(rep.ShotError, "unavailable: ") || !strings.Contains(rep.ShotError, "blank") {
		t.Fatalf("shot_error = %q shots=%v", rep.ShotError, rep.Shots)
	}
	// no ShotTaker at all
	r2 := newRig(t)
	r2.d = NewDetector(r2.cfg, r2.s, r2.p, nil, nil, func() time.Time { return r2.now })
	r2.step(0, 0)
	evs = r2.idleTicks(ticksPerIdle)
	if len(evs) != 1 || !strings.HasPrefix(evs[0].Report.ShotError, "unavailable") || len(evs[0].Report.Processes) != 2 {
		t.Fatalf("no shot source: %+v", evs)
	}
}

func TestDetectorKeepsAtMostTwoShots(t *testing.T) {
	r := newRig(t)
	one, _ := ShotFromPNG("a", "b", 1, 1, []byte("x"))
	r.sh.shots = []StallShot{one, one, one}
	r.step(0, 0)
	evs := r.idleTicks(ticksPerIdle)
	if len(evs) != 1 || len(evs[0].Shots) != 2 || len(evs[0].Report.Shots) != 2 || evs[0].Report.Shots[1].Index != 1 {
		t.Fatalf("%+v", evs)
	}
}

func TestDetectorCancelledContextDoesNotReport(t *testing.T) {
	r := newRig(t)
	r.step(0, 0)
	r.idleTicks(ticksPerIdle - 1)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	r.now = r.now.Add(r.cfg.Tick)
	if ev := r.d.Step(ctx); ev.Kind != StallNone {
		t.Fatalf("reported on a cancelled context: %+v", ev)
	}
}

func TestDetectorRunTicksAndStopsWithContext(t *testing.T) {
	cfg := StallConfig{IdleFor: 40 * time.Millisecond, Tick: 10 * time.Millisecond, CPUEpsilon: time.Millisecond, IOEpsilon: 10, Rearm: 20 * time.Millisecond,
		ProbeEvery: 10 * time.Millisecond, ProbeBudget: time.Second}
	s := &fakeSampler{pids: []int{1}}
	p := &fakeProbe{res: ProbeResult{Windows: []winprobe.Window{visibleWin}}}
	d := NewDetector(cfg, s, p, nil, nil, nil)
	ctx, cancel := context.WithCancel(context.Background())
	got := make(chan StallEvent, 4)
	done := make(chan struct{})
	go func() { d.Run(ctx, func(ev StallEvent) { got <- ev }); close(done) }()
	select {
	case ev := <-got:
		if ev.Kind != StallStalled {
			t.Fatalf("%+v", ev)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("no stall from Run")
	}
	cancel()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("Run did not stop with its context")
	}
}

func TestShotFromPNGLimits(t *testing.T) {
	if _, err := ShotFromPNG("s", "d", 1, 1, make([]byte, MaxStallShotBytes+1)); err == nil {
		t.Fatal("a picture over 16 MiB must be refused")
	}
	sh, err := ShotFromPNG("s", "d", 3, 2, []byte("abc"))
	if err != nil || sh.SHA256 != "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad" || sh.W != 3 {
		t.Fatalf("%+v %v", sh, err)
	}
}

func TestStreamBytesChunksAndLastFlag(t *testing.T) {
	data := make([]byte, ChunkSize*2+10)
	var frames [][]byte
	err := StreamBytes(context.Background(), data, "6b2d1e0a-8c43-4b1e-9d0a-0123456789ab", func(f []byte) error {
		frames = append(frames, append([]byte(nil), f...))
		return nil
	})
	if err != nil || len(frames) != 3 {
		t.Fatalf("%d frames, err %v", len(frames), err)
	}
	if err := StreamBytes(context.Background(), data, "nope", func([]byte) error { return nil }); Code(err) != "bad_request" {
		t.Fatalf("bad transfer id: %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if err := StreamBytes(ctx, data, "6b2d1e0a-8c43-4b1e-9d0a-0123456789ab", func([]byte) error { return nil }); Code(err) != "session_ended" {
		t.Fatalf("cancelled: %v", err)
	}
}

func TestCPUMsFromFiletimesAreDurationsNotDates(t *testing.T) {
	// 1.5 s kernel (15,000,000 x 100 ns) + 2.5 s user: 4000 ms. Treating them as dates (1601 epoch) would give garbage or overflow.
	if got := cpuMsFromFiletimes(0, 15_000_000, 0, 25_000_000); got != 4000 {
		t.Fatalf("cpu ms = %d, want 4000", got)
	}
	// the high dword counts: 1<<32 units of 100 ns = 429496729600 ns
	if got := cpuMsFromFiletimes(1, 0, 0, 0); got != 429496 {
		t.Fatalf("cpu ms = %d, want 429496", got)
	}
	if got := cpuMsFromFiletimes(0, 0, 0, 0); got != 0 {
		t.Fatalf("zero: %d", got)
	}
	// a huge value must not wrap into a negative number
	if got := cpuMsFromFiletimes(0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF); got < 0 {
		t.Fatalf("negative: %d", got)
	}
}
