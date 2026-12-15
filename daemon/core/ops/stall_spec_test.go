// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"context"
	"errors"
	"image"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/google/uuid"

	"github.com/abt-nz/it-support/daemon/core/winprobe"
)

// WP-D independent spec tests: the stall detector state machine (plan WP-D, PROTOCOL §A "Stall detection").

type ssClock struct{ t time.Time }

func (c *ssClock) now() time.Time { return c.t }

type ssSampler struct {
	mu   sync.Mutex
	cpu  time.Duration
	io   uint64
	pids []int
	err  error
}

func (s *ssSampler) Stats() (Stats, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.err != nil {
		return Stats{}, s.err
	}
	return Stats{CPU: s.cpu, IOBytes: s.io, PIDs: append([]int(nil), s.pids...)}, nil
}

type ssProbe struct {
	mu    sync.Mutex
	res   ProbeResult
	err   error
	calls int
	pids  [][]int
}

func (p *ssProbe) Probe(ctx context.Context, pids []int) (ProbeResult, error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.calls++
	p.pids = append(p.pids, append([]int(nil), pids...))
	return p.res, p.err
}

func (p *ssProbe) n() int { p.mu.Lock(); defer p.mu.Unlock(); return p.calls }

type ssShotTaker struct {
	shots []StallShot
	err   error
}

func (s *ssShotTaker) Shots(ctx context.Context, pr ProbeResult, pids []int) ([]StallShot, error) {
	return s.shots, s.err
}

func ssWin(pid int, title string) winprobe.Window {
	return winprobe.Window{PID: pid, Station: "WinSta0", Desktop: "Default", Title: title, Class: "#32770", Rect: [4]int{0, 0, 100, 100}, Visible: true}
}

type ssRig struct {
	d  *Detector
	c  *ssClock
	s  *ssSampler
	p  *ssProbe
	sh *ssShotTaker
}

func ssNew(t *testing.T, withWindow bool) *ssRig {
	t.Helper()
	r := &ssRig{c: &ssClock{t: time.Unix(1_700_000_000, 0)}, s: &ssSampler{pids: []int{4200, 4242}}, p: &ssProbe{}, sh: &ssShotTaker{}}
	if withWindow {
		r.p.res = ProbeResult{Windows: []winprobe.Window{ssWin(4242, "Setup")}, Desktops: []winprobe.Desktop{{Station: "WinSta0", Desktop: "Default"}}}
	}
	r.d = NewDetector(DefaultStallConfig(), r.s, r.p, r.sh, nil, r.c.now)
	return r
}

// tick advances the clock by one Tick and steps; cpu/io are added to the job's cumulative counters first.
func (r *ssRig) tick(cpu time.Duration, io uint64) StallEvent {
	r.c.t = r.c.t.Add(DefaultStallConfig().Tick)
	r.s.mu.Lock()
	r.s.cpu += cpu
	r.s.io += io
	r.s.mu.Unlock()
	return r.d.Step(context.Background())
}

// idleFor ticks idle for dur and returns every non-None event seen.
func (r *ssRig) idleFor(dur time.Duration) []StallEvent {
	var evs []StallEvent
	for el := time.Duration(0); el < dur; el += DefaultStallConfig().Tick {
		if ev := r.tick(0, 0); ev.Kind != StallNone {
			evs = append(evs, ev)
		}
	}
	return evs
}

func (r *ssRig) warm() { // first samples so a window exists
	r.d.Step(context.Background())
}

func TestStallSpecDefaults(t *testing.T) {
	c := DefaultStallConfig()
	if c.IdleFor != 60*time.Second || c.Tick != 5*time.Second || c.CPUEpsilon != 200*time.Millisecond || c.IOEpsilon != 64<<10 || c.Rearm != 10*time.Second {
		t.Fatalf("%+v", c)
	}
	if MaxStallShots != 2 || MaxStallShotBytes != 16<<20 {
		t.Fatalf("caps %d %d", MaxStallShots, MaxStallShotBytes)
	}
}

func TestStallSpecFiresOnceAfterIdleMinuteWithWindow(t *testing.T) {
	r := ssNew(t, true)
	r.warm()
	var evs []StallEvent
	var firedAt time.Duration
	start := r.c.t
	for el := time.Duration(0); el < 10*time.Minute; el += 5 * time.Second {
		if ev := r.tick(0, 0); ev.Kind != StallNone {
			evs = append(evs, ev)
			if firedAt == 0 {
				firedAt = r.c.t.Sub(start)
			}
		}
	}
	if len(evs) != 1 || evs[0].Kind != StallStalled {
		t.Fatalf("want exactly one stalled event, got %+v", evs)
	}
	if firedAt < 55*time.Second || firedAt > 85*time.Second {
		t.Fatalf("fired after %v, want about one idle minute", firedAt)
	}
	if evs[0].Seq != 1 || r.d.Seq() != 1 || !r.d.Stalled() {
		t.Fatalf("seq %d %d stalled %v", evs[0].Seq, r.d.Seq(), r.d.Stalled())
	}
	rep := evs[0].Report
	if rep == nil || rep.StallSeq != 1 || rep.IdleS < 55 || len(rep.Windows) != 1 || rep.Windows[0].Title != "Setup" {
		t.Fatalf("%+v", rep)
	}
	if r.d.IdleS() < 55 {
		t.Fatalf("IdleS %d", r.d.IdleS())
	}
}

func TestStallSpecNotBeforeIdleFor(t *testing.T) {
	r := ssNew(t, true)
	r.warm()
	if evs := r.idleFor(50 * time.Second); len(evs) != 0 {
		t.Fatalf("fired early: %+v", evs)
	}
	if r.d.Stalled() || r.d.Seq() != 0 {
		t.Fatal("stalled early")
	}
}

func TestStallSpecProbeOnlyOnceIdle(t *testing.T) {
	r := ssNew(t, true)
	r.warm()
	// busy for 3 minutes: never probed, never stalled
	for i := 0; i < 36; i++ {
		if ev := r.tick(2*time.Second, 1<<20); ev.Kind != StallNone {
			t.Fatalf("event while busy: %+v", ev)
		}
	}
	if r.p.n() != 0 {
		t.Fatalf("probe asked %d times while busy", r.p.n())
	}
	if r.d.Stalled() || r.d.IdleS() != 0 {
		t.Fatalf("stalled=%v idle=%d", r.d.Stalled(), r.d.IdleS())
	}
	// then idle: probed with the sampler's pids
	r.idleFor(90 * time.Second)
	if r.p.n() == 0 {
		t.Fatal("never probed once idle")
	}
	for _, ps := range r.p.pids {
		if len(ps) != 2 || ps[0] != 4200 || ps[1] != 4242 {
			t.Fatalf("pids %v", ps)
		}
	}
}

func TestStallSpecNoWindowNeverStalls(t *testing.T) {
	r := ssNew(t, false) // probe works, finds nothing (Start-Sleep, network wait)
	r.warm()
	if evs := r.idleFor(30 * time.Minute); len(evs) != 0 {
		t.Fatalf("%+v", evs)
	}
	if r.d.Stalled() || r.d.Seq() != 0 || r.d.ProbeError() != "" {
		t.Fatalf("stalled=%v seq=%d probe_error=%q", r.d.Stalled(), r.d.Seq(), r.d.ProbeError())
	}
}

func TestStallSpecProbeErrorNoFireThenRecovers(t *testing.T) {
	r := ssNew(t, true)
	r.p.err = errors.New("helper not up")
	r.warm()
	if evs := r.idleFor(5 * time.Minute); len(evs) != 0 {
		t.Fatalf("a failed look must not stall: %+v", evs)
	}
	if r.d.Seq() != 0 || r.d.Stalled() {
		t.Fatal("stalled on probe error")
	}
	if !strings.Contains(r.d.ProbeError(), "helper not up") {
		t.Fatalf("probe_error %q", r.d.ProbeError())
	}
	r.p.mu.Lock()
	r.p.err = nil
	r.p.mu.Unlock()
	evs := r.idleFor(60 * time.Second)
	if len(evs) != 1 || evs[0].Kind != StallStalled {
		t.Fatalf("%+v", evs)
	}
	if r.d.ProbeError() != "" {
		t.Fatalf("probe_error not cleared: %q", r.d.ProbeError())
	}
}

func TestStallSpecPartialProbeErrorStillStalls(t *testing.T) {
	r := ssNew(t, true)
	r.p.res.Errors = []string{"desktop Winlogon: access denied"}
	r.warm()
	evs := r.idleFor(90 * time.Second)
	if len(evs) != 1 || evs[0].Kind != StallStalled {
		t.Fatalf("%+v", evs)
	}
	if !strings.Contains(r.d.ProbeError(), "access denied") && (evs[0].Report == nil || !strings.Contains(evs[0].Report.ProbeError, "access denied")) {
		t.Fatalf("partial failure lost: det=%q rep=%+v", r.d.ProbeError(), evs[0].Report)
	}
}

func TestStallSpecSamplerErrorDoesNotFire(t *testing.T) {
	r := ssNew(t, true)
	r.s.err = errors.New("QueryInformationJobObject failed")
	if evs := r.idleFor(5 * time.Minute); len(evs) != 0 {
		t.Fatalf("%+v", evs)
	}
}

func TestStallSpecSmallActivityBelowEpsilonStillIdle(t *testing.T) {
	r := ssNew(t, true)
	r.warm()
	var evs []StallEvent
	for i := 0; i < 24; i++ { // 2 minutes; 1 ms cpu and 100 bytes per tick: far below both epsilons per minute
		if ev := r.tick(time.Millisecond, 100); ev.Kind != StallNone {
			evs = append(evs, ev)
		}
	}
	if len(evs) != 1 || evs[0].Kind != StallStalled {
		t.Fatalf("a process is never at exactly zero: %+v", evs)
	}
}

func TestStallSpecCPUAboveEpsilonIsActivity(t *testing.T) {
	r := ssNew(t, true)
	r.warm()
	for i := 0; i < 60; i++ { // 50 ms per tick = 600 ms per minute > 200 ms
		if ev := r.tick(50*time.Millisecond, 0); ev.Kind != StallNone {
			t.Fatalf("stalled while using cpu: %+v", ev)
		}
	}
	if r.d.Stalled() {
		t.Fatal("stalled")
	}
}

func TestStallSpecIOAboveEpsilonIsActivity(t *testing.T) {
	r := ssNew(t, true)
	r.warm()
	for i := 0; i < 60; i++ { // 8 KiB per tick = 96 KiB per minute > 64 KiB
		if ev := r.tick(0, 8<<10); ev.Kind != StallNone {
			t.Fatalf("stalled while doing io: %+v", ev)
		}
	}
}

func TestStallSpecIOBelowEpsilonIsIdle(t *testing.T) {
	r := ssNew(t, true)
	r.warm()
	var n int
	for i := 0; i < 30; i++ { // 2 KiB per tick = 24 KiB per minute < 64 KiB
		if ev := r.tick(0, 2<<10); ev.Kind == StallStalled {
			n++
		}
	}
	if n != 1 {
		t.Fatalf("stalls %d", n)
	}
}

func TestStallSpecRearmAndSecondStall(t *testing.T) {
	r := ssNew(t, true)
	r.warm()
	if evs := r.idleFor(90 * time.Second); len(evs) != 1 || evs[0].Seq != 1 {
		t.Fatalf("%+v", evs)
	}
	// stays idle: no repeat for the same episode
	if evs := r.idleFor(5 * time.Minute); len(evs) != 0 {
		t.Fatalf("repeat in one episode: %+v", evs)
	}
	// activity resumes (more than 10 s of it)
	var resumed int
	for i := 0; i < 4; i++ {
		ev := r.tick(3*time.Second, 1<<20)
		if ev.Kind == StallResumed {
			resumed++
		}
		if ev.Kind == StallStalled {
			t.Fatal("stalled while active")
		}
	}
	if resumed != 1 {
		t.Fatalf("resumed events %d", resumed)
	}
	if r.d.Stalled() {
		t.Fatal("still stalled after resume")
	}
	// idle again: not immediately (needs a new idle minute), then a second stall with seq 2
	if evs := r.idleFor(30 * time.Second); len(evs) != 0 {
		t.Fatalf("re-stalled without a new idle minute: %+v", evs)
	}
	evs := r.idleFor(5 * time.Minute)
	if len(evs) != 1 || evs[0].Kind != StallStalled || evs[0].Seq != 2 || evs[0].Report.StallSeq != 2 {
		t.Fatalf("%+v", evs)
	}
	if r.d.Seq() != 2 {
		t.Fatalf("seq %d", r.d.Seq())
	}
}

func TestStallSpecShotsCappedAndReported(t *testing.T) {
	r := ssNew(t, true)
	mk := func(b byte) StallShot {
		s, err := ShotFromPNG("WinSta0", "Default", 4, 4, []byte{b, b, b})
		if err != nil {
			t.Fatal(err)
		}
		return s
	}
	r.sh.shots = []StallShot{mk(1), mk(2), mk(3)}
	r.warm()
	evs := r.idleFor(90 * time.Second)
	if len(evs) != 1 {
		t.Fatalf("%+v", evs)
	}
	ev := evs[0]
	if len(ev.Shots) > MaxStallShots || len(ev.Shots) == 0 || len(ev.Report.Shots) != len(ev.Shots) {
		t.Fatalf("shots %d report %d", len(ev.Shots), len(ev.Report.Shots))
	}
	for i, m := range ev.Report.Shots {
		if m.Index != i || m.SHA256 != ev.Shots[i].SHA256 || m.Size != len(ev.Shots[i].PNG) {
			t.Fatalf("meta %d: %+v vs shot %+v", i, m, ev.Shots[i])
		}
	}
}

func TestStallSpecNoPictureStillStalls(t *testing.T) {
	r := ssNew(t, true)
	r.sh.err = errors.New("PrintWindow gave a black frame")
	r.warm()
	evs := r.idleFor(90 * time.Second)
	if len(evs) != 1 || evs[0].Kind != StallStalled || len(evs[0].Shots) != 0 {
		t.Fatalf("%+v", evs)
	}
	if evs[0].Report.ShotError == "" {
		t.Fatal("shot_error missing")
	}
	// nil ShotTaker
	r2 := ssNew(t, true)
	r2.d = NewDetector(DefaultStallConfig(), r2.s, r2.p, nil, nil, r2.c.now)
	r2.warm()
	if evs := r2.idleFor(90 * time.Second); len(evs) != 1 || evs[0].Kind != StallStalled {
		t.Fatalf("%+v", evs)
	}
}

func TestStallSpecProcsCallbackFillsReport(t *testing.T) {
	r := ssNew(t, true)
	r.d = NewDetector(DefaultStallConfig(), r.s, r.p, nil, func(pids []int) []ProcInfo {
		var out []ProcInfo
		for _, p := range pids {
			out = append(out, ProcInfo{PID: p, PPID: 1, Image: `C:\Windows\System32\msiexec.exe`, SessionID: 1, Alive: true})
		}
		return out
	}, r.c.now)
	r.warm()
	evs := r.idleFor(90 * time.Second)
	if len(evs) != 1 || len(evs[0].Report.Processes) != 2 || evs[0].Report.Processes[1].PID != 4242 {
		t.Fatalf("%+v", evs)
	}
}

func TestStallSpecRunStopsOnCancelAndDelivers(t *testing.T) {
	cfg := StallConfig{IdleFor: 40 * time.Millisecond, Tick: 5 * time.Millisecond, CPUEpsilon: 200 * time.Millisecond, IOEpsilon: 64 << 10,
		Rearm: 20 * time.Millisecond, ProbeEvery: 5 * time.Millisecond, ProbeBudget: time.Second}
	s := &ssSampler{pids: []int{1}}
	p := &ssProbe{res: ProbeResult{Windows: []winprobe.Window{ssWin(1, "x")}}}
	d := NewDetector(cfg, s, p, nil, nil, nil)
	ctx, cancel := context.WithCancel(context.Background())
	got := make(chan StallEvent, 8)
	done := make(chan struct{})
	go func() { d.Run(ctx, func(e StallEvent) { got <- e }); close(done) }()
	select {
	case e := <-got:
		if e.Kind != StallStalled {
			t.Fatalf("%+v", e)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("no stall from Run")
	}
	cancel()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("Run did not return on cancel")
	}
}

func TestStallSpecShotFromPNGLimitsAndHash(t *testing.T) {
	s, err := ShotFromPNG("a", "b", 2, 3, []byte("abc"))
	if err != nil || s.W != 2 || s.H != 3 || s.Station != "a" || s.Desktop != "b" {
		t.Fatalf("%+v %v", s, err)
	}
	if s.SHA256 != "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad" {
		t.Fatalf("sha %s", s.SHA256)
	}
	if _, err := ShotFromPNG("a", "b", 1, 1, make([]byte, MaxStallShotBytes+1)); err == nil {
		t.Fatal("over-limit picture accepted")
	}
	if _, err := ShotFromPNG("a", "b", 1, 1, make([]byte, MaxStallShotBytes)); err != nil {
		t.Fatalf("exact limit refused: %v", err)
	}
	if _, err := ShotFromImage("a", "b", nil); err == nil {
		t.Fatal("nil image accepted")
	}
	img := image.NewRGBA(image.Rect(0, 0, 8, 6))
	si, err := ShotFromImage("a", "b", img)
	if err != nil || si.W != 8 || si.H != 6 || len(si.PNG) < 8 || string(si.PNG[1:4]) != "PNG" {
		t.Fatalf("%+v %v", si, err)
	}
}

func TestStallSpecStreamBytes(t *testing.T) {
	tid := uuid.New().String()
	data := make([]byte, ChunkSize*2+10)
	var frames int
	if err := StreamBytes(context.Background(), data, tid, func([]byte) error { frames++; return nil }); err != nil {
		t.Fatal(err)
	}
	if frames != 3 {
		t.Fatalf("frames %d", frames)
	}
	frames = 0
	if err := StreamBytes(context.Background(), nil, tid, func([]byte) error { frames++; return nil }); err != nil || frames != 0 {
		t.Fatalf("empty: %v %d", err, frames)
	}
	if err := StreamBytes(context.Background(), data, "not-a-uuid", func([]byte) error { return nil }); err == nil {
		t.Fatal("bad transfer id accepted")
	}
	want := errors.New("send failed")
	if err := StreamBytes(context.Background(), data, tid, func([]byte) error { return want }); err == nil {
		t.Fatal("send error swallowed")
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if err := StreamBytes(ctx, data, tid, func([]byte) error { return nil }); err == nil {
		t.Fatal("cancelled transfer succeeded")
	}
}
