// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"image"
	"image/png"
	"strings"
	"sync"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/winprobe"
	"github.com/google/uuid"
)

// Stall detection for a background job (PROTOCOL.md §A "Background jobs": job_event stalled, job_report, job_shot).
//
// A job is stalled when its whole process tree has done (almost) nothing for IdleFor AND it owns a visible window: the
// usual installer waiting for somebody to click a dialog. A job that is idle without a window (Start-Sleep, a network
// wait) is never reported. The thresholds approximate "no CPU and no disk": a process is never at exactly zero.
//
// Everything here is platform independent. The Detector is fed samples by a Sampler (the Windows job object's accounting),
// asks a WindowProbe only once the job is idle, and a ShotTaker for pictures of what it found; tests inject fakes and a
// clock. The Windows halves (job accounting, EnumWindows in session 0, PrintWindow) are in exec_windows.go and
// core/winprobe and are verified on a Windows box by hand (docs/ci.md).

// MaxStallShots and MaxStallShotBytes bound what one stall keeps.
const (
	MaxStallShots     = 2
	MaxStallShotBytes = 16 << 20
)

// StallConfig holds the thresholds. DefaultStallConfig is the contract (PROTOCOL.md §A).
type StallConfig struct {
	IdleFor     time.Duration // no activity for this long ...
	Tick        time.Duration // ... measured every Tick
	CPUEpsilon  time.Duration // activity below this much CPU time per IdleFor window counts as none
	IOEpsilon   uint64        // ... and below this many transferred bytes per IdleFor window
	Rearm       time.Duration // after a stall, this much activity (the epsilons over a Rearm window) re-arms the detector
	ProbeEvery  time.Duration // an idle job is probed for windows at most this often
	ProbeBudget time.Duration // one probe (and one picture) may take this long
}

// DefaultStallConfig: 60 s idle, sampled every 5 s, 200 ms CPU and 64 KiB I/O per window, 10 s of activity to re-arm.
func DefaultStallConfig() StallConfig {
	return StallConfig{IdleFor: 60 * time.Second, Tick: 5 * time.Second, CPUEpsilon: 200 * time.Millisecond, IOEpsilon: 64 << 10,
		Rearm: 10 * time.Second, ProbeEvery: 15 * time.Second, ProbeBudget: winprobe.Budget}
}

// Sampler is the job's process-tree accounting (*Job implements it).
type Sampler interface {
	Stats() (Stats, error)
}

// ProbeResult is what the window probes saw together. Errors are partial failures (a probe that could not run, a desktop
// that could not be enumerated): the detector keeps them as probe_error and still reports the windows it did find.
type ProbeResult struct {
	Desktops []winprobe.Desktop
	Windows  []winprobe.Window
	Monitors []int // monitors of the user's session that hold a window (for the picture)
	// LocalWindows counts the visible windows the service itself found (session 0): the picture of those is drawn with
	// PrintWindow in the service, not taken by the helper.
	LocalWindows int
	Errors       []string
}

// WindowProbe lists the windows owned by pids. It returns an error only when no source could look at all.
type WindowProbe interface {
	Probe(ctx context.Context, pids []int) (ProbeResult, error)
}

// StallShot is one picture kept with a stall (a PNG).
type StallShot struct {
	Station, Desktop string
	W, H             int
	PNG              []byte
	SHA256           string
}

// ShotTaker takes the pictures of the windows found by Probe. The error is the reason no picture exists.
type ShotTaker interface {
	Shots(ctx context.Context, pr ProbeResult, pids []int) ([]StallShot, error)
}

// ShotFromImage PNG-encodes an image as a stall shot; an image over MaxStallShotBytes is refused.
func ShotFromImage(station, desktop string, img *image.RGBA) (StallShot, error) {
	if img == nil {
		return StallShot{}, errors.New("no image")
	}
	var buf bytes.Buffer
	if err := png.Encode(&buf, img); err != nil {
		return StallShot{}, err
	}
	return ShotFromPNG(station, desktop, img.Bounds().Dx(), img.Bounds().Dy(), buf.Bytes())
}

// ShotFromPNG wraps encoded PNG bytes (size-checked, hashed).
func ShotFromPNG(station, desktop string, w, h int, data []byte) (StallShot, error) {
	if len(data) > MaxStallShotBytes {
		return StallShot{}, fmt.Errorf("picture is %d bytes, over the %d limit", len(data), MaxStallShotBytes)
	}
	sum := sha256.Sum256(data)
	return StallShot{Station: station, Desktop: desktop, W: w, H: h, PNG: data, SHA256: hex.EncodeToString(sum[:])}, nil
}

// ProcInfo is one process of the job's tree in the report. Command lines are never collected (they may hold secrets).
type ProcInfo struct {
	PID       int    `json:"pid"`
	PPID      int    `json:"ppid"`
	Image     string `json:"image"`
	SessionID int    `json:"session_id"`
	CPUMs     int64  `json:"cpu_ms"`
	Alive     bool   `json:"alive"`
}

// cpuMsFromFiletimes converts the kernel and user times of GetProcessTimes to milliseconds. Those two are DURATIONS in 100-ns units
// (not dates), so the 1601 epoch offset that Filetime.Nanoseconds subtracts must not be applied. Negative results become 0.
func cpuMsFromFiletimes(kHigh, kLow, uHigh, uLow uint32) int64 {
	k := (int64(kHigh)<<32 | int64(kLow)) * 100
	u := (int64(uHigh)<<32 | int64(uLow)) * 100
	if k < 0 || u < 0 || k+u < 0 {
		return 0
	}
	return (k + u) / 1e6
}

// ShotMeta describes one picture held for a stall (the bytes are fetched with job_shot).
type ShotMeta struct {
	Index   int    `json:"index"`
	Station string `json:"station"`
	Desktop string `json:"desktop"`
	W       int    `json:"w"`
	H       int    `json:"h"`
	Size    int    `json:"size"`
	SHA256  string `json:"sha256"`
}

// StallReport is the job_report body.
type StallReport struct {
	StallSeq   int                `json:"stall_seq"`
	At         int64              `json:"at"`
	IdleS      int                `json:"idle_s"`
	Processes  []ProcInfo         `json:"processes"`
	Desktops   []winprobe.Desktop `json:"desktops"`
	Windows    []winprobe.Window  `json:"windows"`
	Shots      []ShotMeta         `json:"shots"`
	ShotError  string             `json:"shot_error,omitempty"`
	ProbeError string             `json:"probe_error,omitempty"`
}

// StallEvent is what one Step found.
type StallEvent struct {
	Kind   StallKind
	Seq    int
	Report *StallReport // Stalled
	Shots  []StallShot  // Stalled: index = ShotMeta.Index
}

// StallKind is the outcome of a Step.
type StallKind int

const (
	StallNone StallKind = iota
	StallStalled
	StallResumed
)

type sample struct {
	t   time.Time
	cpu time.Duration
	io  uint64
}

// Detector is the state machine of one job. Step is called every Tick by one goroutine; the getters may be called from any.
type Detector struct {
	cfg     StallConfig
	sampler Sampler
	probe   WindowProbe
	shots   ShotTaker
	procs   func(pids []int) []ProcInfo
	now     func() time.Time

	samples   []sample
	stalled   bool
	seq       int
	lastProbe time.Time

	mu       sync.Mutex
	idleS    int // >0 while the last Step found the job idle for at least IdleFor
	probeErr string
}

// NewDetector wires a detector. procs fills the report's process list (nil: the pids only); now is the clock (nil: time.Now);
// shots may be nil (no picture).
func NewDetector(cfg StallConfig, s Sampler, p WindowProbe, shots ShotTaker, procs func([]int) []ProcInfo, now func() time.Time) *Detector {
	if now == nil {
		now = time.Now
	}
	return &Detector{cfg: cfg, sampler: s, probe: p, shots: shots, procs: procs, now: now}
}

// Seq is the number of stalls reported so far.
func (d *Detector) Seq() int {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.seq
}

// Stalled reports whether a stall is open (reported and not resumed).
func (d *Detector) Stalled() bool {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.stalled
}

// IdleS is how long the job has been idle in seconds, 0 when it is not (idle for less than IdleFor counts as not idle).
func (d *Detector) IdleS() int {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.idleS
}

// ProbeError is the last probe's failure ("" when it worked): the status shows it so a job that never stalls because the
// windows cannot be looked at is not mistaken for one with no window.
func (d *Detector) ProbeError() string {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.probeErr
}

func (d *Detector) set(idleS int, probeErr *string) {
	d.mu.Lock()
	d.idleS = idleS
	if probeErr != nil {
		d.probeErr = *probeErr
	}
	d.mu.Unlock()
}

// deltaSince returns the activity between the newest sample at least span old (or the oldest sample when none is that
// old yet; covered=false then) and the latest one.
func (d *Detector) deltaSince(now time.Time, span time.Duration) (cpu time.Duration, io uint64, covered bool, anchor time.Time) {
	last := d.samples[len(d.samples)-1]
	base := d.samples[0]
	for _, s := range d.samples {
		if now.Sub(s.t) >= span {
			base = s
		} else {
			break
		}
	}
	covered = now.Sub(base.t) >= span
	return last.cpu - base.cpu, last.io - base.io, covered, base.t
}

// Step takes one sample and decides. It may probe (up to ProbeBudget, ctx cancels it).
func (d *Detector) Step(ctx context.Context) StallEvent {
	st, err := d.sampler.Stats()
	if err != nil {
		return StallEvent{} // the job is ending or has no sampler: nothing to judge
	}
	now := d.now()
	d.samples = append(d.samples, sample{t: now, cpu: st.CPU, io: st.IOBytes})
	// keep one sample older than IdleFor as the anchor, drop the rest
	keep := 0
	for i, s := range d.samples {
		if now.Sub(s.t) >= d.cfg.IdleFor {
			keep = i
		}
	}
	d.samples = d.samples[keep:]

	if d.stalled {
		cpu, io, _, _ := d.deltaSince(now, d.cfg.Rearm)
		if cpu >= d.cfg.CPUEpsilon || io >= d.cfg.IOEpsilon {
			d.mu.Lock()
			d.stalled, d.idleS = false, 0
			seq := d.seq
			d.mu.Unlock()
			d.lastProbe = time.Time{}
			return StallEvent{Kind: StallResumed, Seq: seq}
		}
		return StallEvent{}
	}

	cpu, io, covered, anchor := d.deltaSince(now, d.cfg.IdleFor)
	if !covered || cpu >= d.cfg.CPUEpsilon || io >= d.cfg.IOEpsilon {
		d.set(0, nil)
		return StallEvent{}
	}
	idleFor := max(1, int(now.Sub(anchor)/time.Second)) // whole seconds, never 0 while idle (0 means not idle)
	d.set(idleFor, nil)
	if !d.lastProbe.IsZero() && now.Sub(d.lastProbe) < d.cfg.ProbeEvery {
		return StallEvent{}
	}
	d.lastProbe = now

	pctx, cancel := context.WithTimeout(ctx, d.cfg.ProbeBudget)
	defer cancel()
	pr, err := d.probe.Probe(pctx, st.PIDs)
	if err != nil {
		msg := cleanErr(err.Error())
		d.set(idleFor, &msg)
		return StallEvent{} // never reported on a failed look: no spam on every idle job
	}
	probeErr := cleanErr(strings.Join(pr.Errors, "; "))
	d.set(idleFor, &probeErr)
	if ctx.Err() != nil || winprobe.Visible(pr.Windows) == 0 {
		return StallEvent{}
	}

	rep := &StallReport{At: now.Unix(), IdleS: idleFor, Desktops: pr.Desktops, Windows: pr.Windows, Shots: []ShotMeta{}, ProbeError: probeErr}
	if rep.Desktops == nil {
		rep.Desktops = []winprobe.Desktop{}
	}
	if d.procs != nil {
		rep.Processes = d.procs(st.PIDs)
	} else {
		for _, p := range st.PIDs {
			rep.Processes = append(rep.Processes, ProcInfo{PID: p, Alive: true})
		}
	}
	if rep.Processes == nil {
		rep.Processes = []ProcInfo{}
	}
	var shots []StallShot
	if d.shots != nil {
		sctx, scancel := context.WithTimeout(ctx, d.cfg.ProbeBudget)
		got, serr := d.shots.Shots(sctx, pr, st.PIDs)
		scancel()
		if len(got) > MaxStallShots {
			got = got[:MaxStallShots]
		}
		for i, sh := range got {
			shots = append(shots, sh)
			rep.Shots = append(rep.Shots, ShotMeta{Index: i, Station: sh.Station, Desktop: sh.Desktop, W: sh.W, H: sh.H, Size: len(sh.PNG), SHA256: sh.SHA256})
		}
		if len(got) == 0 {
			reason := "no picture"
			if serr != nil {
				reason = cleanErr(serr.Error())
			}
			rep.ShotError = "unavailable: " + reason
		}
	} else {
		rep.ShotError = "unavailable: no screenshot source"
	}
	if ctx.Err() != nil {
		return StallEvent{}
	}
	d.mu.Lock()
	d.seq++
	d.stalled = true
	rep.StallSeq = d.seq
	d.mu.Unlock()
	return StallEvent{Kind: StallStalled, Seq: rep.StallSeq, Report: rep, Shots: shots}
}

// Run steps every Tick until ctx ends, calling on for each event.
func (d *Detector) Run(ctx context.Context, on func(StallEvent)) {
	t := time.NewTicker(d.cfg.Tick)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
		if ev := d.Step(ctx); ev.Kind != StallNone && ctx.Err() == nil {
			on(ev)
		}
	}
}

func cleanErr(s string) string {
	s = winprobe.Clean(s, 200)
	return s
}

// StreamBytes sends data as §B CHUNK frames of transferID (the same frames file_get uses): the PNG of a stall shot.
func StreamBytes(ctx context.Context, data []byte, transferID string, send func([]byte) error) error {
	tid, err := uuid.Parse(transferID)
	if err != nil {
		return errf("bad_request", "bad transfer_id")
	}
	if len(data) == 0 {
		return nil
	}
	for off := 0; off < len(data); off += ChunkSize {
		if err := ctx.Err(); err != nil {
			return errf("session_ended", "transfer cancelled")
		}
		end := off + ChunkSize
		if end > len(data) {
			end = len(data)
		}
		frame, err := link.EncodeChunk([16]byte(tid), uint64(off), data[off:end], end >= len(data))
		if err != nil {
			return err
		}
		if err := send(frame); err != nil {
			return err
		}
	}
	return nil
}
