// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"image"
	"image/color"
	"image/png"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/ops"
	"github.com/abt-nz/it-support/daemon/core/winprobe"
)

// Stall detection of background jobs: the detector (ops/stall_test.go) wired to jobs, the helper probe and the protocol.

// busySampler is a Sampler the test drives: CPU only grows when the test says so.
type busySampler struct {
	mu   sync.Mutex
	cpu  time.Duration
	pids []int
}

func (b *busySampler) Stats() (ops.Stats, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return ops.Stats{CPU: b.cpu, PIDs: b.pids}, nil
}

func (b *busySampler) burn(d time.Duration) {
	b.mu.Lock()
	b.cpu += d
	b.mu.Unlock()
}

type stubProbe struct {
	mu    sync.Mutex
	res   ops.ProbeResult
	err   error
	calls atomic.Int32
}

func (p *stubProbe) Probe(ctx context.Context, pids []int) (ops.ProbeResult, error) {
	p.calls.Add(1)
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.res, p.err
}

func (p *stubProbe) set(res ops.ProbeResult, err error) {
	p.mu.Lock()
	p.res, p.err = res, err
	p.mu.Unlock()
}

type stubShots struct {
	mu    sync.Mutex
	shots []ops.StallShot
	err   error
}

func (s *stubShots) Shots(ctx context.Context, pr ops.ProbeResult, pids []int) ([]ops.StallShot, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.shots, s.err
}

func (s *stubShots) set(shots []ops.StallShot) {
	s.mu.Lock()
	s.shots = shots
	s.mu.Unlock()
}

func testPNG(t *testing.T, w, h int) []byte {
	t.Helper()
	img := image.NewRGBA(image.Rect(0, 0, w, h))
	for y := 0; y < h; y++ {
		for x := 0; x < w; x++ {
			img.Set(x, y, color.RGBA{R: uint8(x * 7), G: uint8(y * 11), B: 90, A: 255})
		}
	}
	var buf bytes.Buffer
	if err := png.Encode(&buf, img); err != nil {
		t.Fatal(err)
	}
	return buf.Bytes()
}

func fastStall() ops.StallConfig {
	return ops.StallConfig{IdleFor: 120 * time.Millisecond, Tick: 20 * time.Millisecond, CPUEpsilon: 10 * time.Millisecond, IOEpsilon: 1 << 10,
		Rearm: 60 * time.Millisecond, ProbeEvery: 20 * time.Millisecond, ProbeBudget: time.Second}
}

var dialog = ops.ProbeResult{
	Desktops: []winprobe.Desktop{{Station: "WinSta0", Desktop: "Default", SessionID: 1}},
	Windows: []winprobe.Window{{PID: 4242, Station: "WinSta0", Desktop: "Default", Title: "Setup - Contoso", Class: "#32770", Rect: [4]int{10, 10, 400, 300},
		Visible: true, Controls: []winprobe.Control{{Class: "Static", Text: "Click Next to continue", ID: 65535}, {Class: "Button", Text: "&Next >", ID: 1}}}},
}

type stallRig struct {
	m  *Manager
	up *fakeUp
	l  *fakeLauncher
	bs *busySampler
	sp *stubProbe
	ss *stubShots
}

func newStallRig(t *testing.T) *stallRig {
	t.Helper()
	m, up, l := newTest(t, granted)
	r := &stallRig{m: m, up: up, l: l, bs: &busySampler{pids: []int{4242}}, sp: &stubProbe{res: dialog}, ss: &stubShots{}}
	sh, err := ops.ShotFromPNG("WinSta0", "Default", 40, 30, testPNG(t, 40, 30))
	if err != nil {
		t.Fatal(err)
	}
	r.ss.set([]ops.StallShot{sh})
	m.SetStall(&StallHooks{
		Config:  fastStall(),
		Sampler: func(*ops.Job) ops.Sampler { return r.bs },
		Probe:   func(string, bool) ops.WindowProbe { return r.sp },
		Shots:   func(string, bool) ops.ShotTaker { return r.ss },
		Procs: func(p []int) []ops.ProcInfo {
			out := []ops.ProcInfo{}
			for _, x := range p {
				out = append(out, ops.ProcInfo{PID: x, PPID: 1, Image: `C:\Windows\System32\msiexec.exe`, SessionID: 1, Alive: true})
			}
			return out
		},
	})
	activeMulti(t, m, up, l, "s_1")
	return r
}

func (u *fakeUp) jobEvents(jid string) []map[string]any {
	u.mu.Lock()
	defer u.mu.Unlock()
	var out []map[string]any
	for _, m := range u.msgs {
		if m["t"] == "job_event" && m["job_id"] == jid {
			out = append(out, m)
		}
	}
	return out
}

func (u *fakeUp) eventNamed(jid, name string, n int) map[string]any {
	k := 0
	for _, e := range u.jobEvents(jid) {
		if e["event"] == name {
			k++
			if k == n {
				return e
			}
		}
	}
	return nil
}

func eventNames(evs []map[string]any) []string {
	var out []string
	for _, e := range evs {
		out = append(out, e["event"].(string))
	}
	return out
}

func TestStallEventReportAndShotEndToEnd(t *testing.T) {
	r := newStallRig(t)
	jobStartMsg(t, r.m, "a", "s_1", j1, "p1", "sleep 30", 60)
	r.up.waitRes(t, "a")
	waitFor(t, 5*time.Second, "stalled event", func() bool { return r.up.eventNamed(j1, "stalled", 1) != nil })
	ev := r.up.eventNamed(j1, "stalled", 1)
	if ev["stall_seq"].(float64) != 1 || ev["windows"].(float64) != 1 || ev["session_id"] != "s_1" || ev["seq"].(float64) != 1 || ev["idle_s"] == nil || ev["at"] == nil {
		t.Fatalf("job_event = %v", ev)
	}
	// status says so
	jobReq(t, r.m, "job_status", "s", "s_1", j1, nil)
	st := r.up.waitRes(t, "s")
	if st["state"] != "running" || st["stalled"] != true || st["stall_seq"].(float64) != 1 {
		t.Fatalf("status = %v", st)
	}
	// the report
	jobReq(t, r.m, "job_report", "r", "s_1", j1, map[string]any{"stall_seq": 1})
	res := r.up.waitRes(t, "r")
	rep, _ := res["report"].(map[string]any)
	if res["ok"] != true || rep == nil || rep["stall_seq"].(float64) != 1 || rep["idle_s"].(float64) < 0 || rep["at"] == nil {
		t.Fatalf("job_report = %v", res)
	}
	ws := rep["windows"].([]any)
	w := ws[0].(map[string]any)
	if w["title"] != "Setup - Contoso" || w["class"] != "#32770" || w["visible"] != true || w["pid"].(float64) != 4242 ||
		len(w["rect"].([]any)) != 4 || len(w["controls"].([]any)) != 2 {
		t.Fatalf("window = %v", w)
	}
	if c := w["controls"].([]any)[1].(map[string]any); c["class"] != "Button" || c["text"] != "&Next >" || c["id"].(float64) != 1 {
		t.Fatalf("control = %v", c)
	}
	ps := rep["processes"].([]any)
	if p := ps[0].(map[string]any); p["pid"].(float64) != 4242 || p["image"] == "" || p["cpu_ms"] == nil || p["alive"] != true || p["ppid"] == nil || p["session_id"] == nil {
		t.Fatalf("process = %v", p)
	}
	if ds := rep["desktops"].([]any); len(ds) != 1 || ds[0].(map[string]any)["desktop"] != "Default" {
		t.Fatalf("desktops = %v", rep["desktops"])
	}
	shots := rep["shots"].([]any)
	if len(shots) != 1 {
		t.Fatalf("shots = %v", rep["shots"])
	}
	sm := shots[0].(map[string]any)
	data := testPNG(t, 40, 30)
	if sm["index"].(float64) != 0 || sm["w"].(float64) != 40 || sm["size"].(float64) != float64(len(data)) || sm["sha256"] != sha256Hex(data) {
		t.Fatalf("shot meta = %v", sm)
	}
	// the picture: res first, then the PNG as CHUNKs of the requested transfer id
	tid := "6b2d1e0a-8c43-4b1e-9d0a-0123456789ab"
	jobReq(t, r.m, "job_shot", "x", "s_1", j1, map[string]any{"stall_seq": 1, "index": 0, "transfer_id": tid})
	sres := r.up.waitRes(t, "x")
	if sres["ok"] != true || sres["w"].(float64) != 40 || sres["h"].(float64) != 30 || sres["size"].(float64) != float64(len(data)) || sres["sha256"] != sha256Hex(data) {
		t.Fatalf("job_shot res = %v", sres)
	}
	waitFor(t, 3*time.Second, "chunks", func() bool { return r.up.binCount() >= 1 })
	var got []byte
	var last bool
	r.up.mu.Lock()
	for _, f := range r.up.bins {
		ch, err := link.DecodeChunk(f)
		if err != nil {
			t.Fatal(err)
		}
		if int(ch.Offset) != len(got) {
			t.Fatalf("chunk out of order: %d vs %d", ch.Offset, len(got))
		}
		got = append(got, ch.Data...)
		last = ch.Last()
	}
	r.up.mu.Unlock()
	if !last || !bytes.Equal(got, data) {
		t.Fatalf("picture bytes differ (%d vs %d, last=%v)", len(got), len(data), last)
	}
}

func TestStallReportRefusals(t *testing.T) {
	r := newStallRig(t)
	jobStartMsg(t, r.m, "a", "s_1", j1, "p1", "sleep 30", 60)
	r.up.waitRes(t, "a")
	waitFor(t, 5*time.Second, "stalled", func() bool { return r.up.eventNamed(j1, "stalled", 1) != nil })
	tid := "6b2d1e0a-8c43-4b1e-9d0a-0123456789ab"
	cases := map[string]struct {
		typ   string
		extra map[string]any
		jid   string
		want  string
	}{
		"stale seq":     {"job_report", map[string]any{"stall_seq": 7}, j1, "not_found"},
		"no seq":        {"job_report", nil, j1, "not_found"},
		"unknown job":   {"job_report", map[string]any{"stall_seq": 1}, j2, "not_found"},
		"shot bad idx":  {"job_shot", map[string]any{"stall_seq": 1, "index": 5, "transfer_id": tid}, j1, "not_found"},
		"shot neg idx":  {"job_shot", map[string]any{"stall_seq": 1, "index": -1, "transfer_id": tid}, j1, "not_found"},
		"shot stale":    {"job_shot", map[string]any{"stall_seq": 9, "index": 0, "transfer_id": tid}, j1, "not_found"},
		"shot bad tid":  {"job_shot", map[string]any{"stall_seq": 1, "index": 0, "transfer_id": "zz"}, j1, "bad_request"},
		"wrong session": {"job_report", map[string]any{"stall_seq": 1}, j1, "no_session"},
	}
	for name, c := range cases {
		sid := "s_1"
		if name == "wrong session" {
			sid = "s_other"
		}
		jobReq(t, r.m, c.typ, name, sid, c.jid, c.extra)
		res := r.up.waitRes(t, name)
		if e, _ := res["error"].(string); res["ok"] != false || !strings.HasPrefix(e, c.want) {
			t.Fatalf("%s: %v", name, res)
		}
	}
	if r.up.binCount() != 0 {
		t.Fatal("a refused job_shot streamed bytes")
	}
}

func TestStallResumeAndSecondStall(t *testing.T) {
	r := newStallRig(t)
	jobStartMsg(t, r.m, "a", "s_1", j1, "p1", "sleep 30", 60)
	r.up.waitRes(t, "a")
	waitFor(t, 5*time.Second, "first stall", func() bool { return r.up.eventNamed(j1, "stalled", 1) != nil })
	// activity resumes: a "resumed" event, not a stall
	stop := make(chan struct{})
	go func() {
		for {
			select {
			case <-stop:
				return
			case <-time.After(10 * time.Millisecond):
				r.bs.burn(20 * time.Millisecond)
			}
		}
	}()
	waitFor(t, 5*time.Second, "resumed", func() bool { return r.up.eventNamed(j1, "resumed", 1) != nil })
	close(stop)
	if ev := r.up.eventNamed(j1, "resumed", 1); ev["stall_seq"].(float64) != 1 || ev["seq"].(float64) != 2 {
		t.Fatalf("resumed = %v", ev)
	}
	jobReq(t, r.m, "job_status", "s1", "s_1", j1, nil)
	if st := r.up.waitRes(t, "s1"); st["stalled"] != false {
		t.Fatalf("status after resume = %v", st)
	}
	// idle again: the second stall is pushed again with the next seq, and replaces the first report
	waitFor(t, 5*time.Second, "second stall", func() bool { return r.up.eventNamed(j1, "stalled", 2) != nil })
	if ev := r.up.eventNamed(j1, "stalled", 2); ev["stall_seq"].(float64) != 2 || ev["seq"].(float64) != 3 {
		t.Fatalf("second stall = %v", ev)
	}
	jobReq(t, r.m, "job_report", "old", "s_1", j1, map[string]any{"stall_seq": 1})
	if res := r.up.waitRes(t, "old"); res["ok"] != false {
		t.Fatalf("the replaced report is still served: %v", res)
	}
	jobReq(t, r.m, "job_report", "new", "s_1", j1, map[string]any{"stall_seq": 2})
	if res := r.up.waitRes(t, "new"); res["ok"] != true || res["report"].(map[string]any)["stall_seq"].(float64) != 2 {
		t.Fatalf("%v", res)
	}
}

func TestStallThenTimeoutSendsBothEventsInOrder(t *testing.T) {
	r := newStallRig(t)
	jobStartMsg(t, r.m, "a", "s_1", j1, "p1", "sleep 30", 1) // times out one second in; the stall comes at ~150 ms
	r.up.waitRes(t, "a")
	waitFor(t, 8*time.Second, "timed_out event", func() bool { return r.up.eventNamed(j1, "timed_out", 1) != nil })
	names := eventNames(r.up.jobEvents(j1))
	if len(names) < 2 || names[0] != "stalled" || names[len(names)-1] != "timed_out" {
		t.Fatalf("events = %v", names)
	}
	evs := r.up.jobEvents(j1)
	prev := float64(0)
	for _, e := range evs {
		if e["seq"].(float64) <= prev {
			t.Fatalf("job_event seq not increasing: %v", evs)
		}
		prev = e["seq"].(float64)
	}
	// nothing after the final event
	time.Sleep(200 * time.Millisecond)
	if after := r.up.jobEvents(j1); len(after) != len(evs) {
		t.Fatalf("events after the end: %v", eventNames(after))
	}
}

func TestStallNeedsAWindowAndProbeErrorIsShown(t *testing.T) {
	r := newStallRig(t)
	r.sp.set(ops.ProbeResult{}, nil) // idle, no window: never reported
	jobStartMsg(t, r.m, "a", "s_1", j1, "p1", "sleep 30", 60)
	r.up.waitRes(t, "a")
	waitFor(t, 5*time.Second, "probed", func() bool { return r.sp.calls.Load() >= 2 })
	if r.up.eventNamed(j1, "stalled", 1) != nil {
		t.Fatal("an idle job without a window was reported")
	}
	jobReq(t, r.m, "job_status", "s1", "s_1", j1, nil)
	st := r.up.waitRes(t, "s1")
	if st["stalled"] != false || st["idle_s"] == nil || st["probe_error"] != nil {
		t.Fatalf("status = %v", st)
	}
	// the probe cannot look: never reported, and the status names why
	r.sp.set(ops.ProbeResult{}, errors.New("user session: the helper is not up"))
	waitFor(t, 5*time.Second, "probe_error", func() bool {
		id := "p" + time.Now().Format("150405.000000")
		jobReq(t, r.m, "job_status", id, "s_1", j1, nil)
		return r.up.waitRes(t, id)["probe_error"] != nil
	})
	if r.up.eventNamed(j1, "stalled", 1) != nil {
		t.Fatal("reported on a failed probe")
	}
	// a window appears: now it is a stall, and the error is gone
	r.sp.set(dialog, nil)
	waitFor(t, 5*time.Second, "stall", func() bool { return r.up.eventNamed(j1, "stalled", 1) != nil })
}

func TestStallDetectorStopsWithTheJobAndSession(t *testing.T) {
	r := newStallRig(t)
	r.sp.set(ops.ProbeResult{}, nil)
	jobStartMsg(t, r.m, "a", "s_1", j1, "p1", "sleep 30", 60)
	r.up.waitRes(t, "a")
	waitFor(t, 5*time.Second, "probing", func() bool { return r.sp.calls.Load() >= 1 })
	jobReq(t, r.m, "job_kill", "k", "s_1", j1, map[string]any{"reason": "operator"})
	r.up.waitRes(t, "k")
	waitFor(t, 5*time.Second, "killed", func() bool { return r.up.eventNamed(j1, "killed", 1) != nil })
	time.Sleep(100 * time.Millisecond)
	n := r.sp.calls.Load()
	time.Sleep(200 * time.Millisecond)
	if r.sp.calls.Load() != n {
		t.Fatal("the detector kept probing after the job ended")
	}
}

func TestNoStallHooksMeansNoStallFields(t *testing.T) {
	m, up, l := newTest(t, granted)
	m.SetStall(nil)
	activeMulti(t, m, up, l, "s_1")
	jobStartMsg(t, m, "a", "s_1", j1, "p1", "sleep 30", 60)
	up.waitRes(t, "a")
	jobReq(t, m, "job_status", "s", "s_1", j1, nil)
	st := up.waitRes(t, "s")
	if _, has := st["stalled"]; has || st["state"] != "running" {
		t.Fatalf("%v", st)
	}
	jobReq(t, m, "job_report", "r", "s_1", j1, map[string]any{"stall_seq": 1})
	if res := up.waitRes(t, "r"); res["ok"] != false {
		t.Fatalf("%v", res)
	}
}

func TestOffWindowsThereIsNoPlatformStall(t *testing.T) {
	if winprobe.Supported {
		t.Skip("windows")
	}
	m, _, _ := newTest(t, granted)
	if m.stallHooks() != nil {
		t.Fatal("stall detection must be off where no probe exists (the feature is not advertised either)")
	}
	for _, f := range link.DefaultFeatures {
		if f == "job_stall" {
			t.Fatal("job_stall advertised off Windows")
		}
	}
}

// ---- the platform probe through a (fake) helper: probe_windows / probe_shot over the helper pipe ----

func helperRig(t *testing.T, sc script) *stallRig {
	t.Helper()
	m, up, l := newTest(t, sc)
	r := &stallRig{m: m, up: up, l: l, bs: &busySampler{pids: []int{4242}}}
	cfg := fastStall()
	cfg.ProbeBudget = 400 * time.Millisecond
	m.SetStall(&StallHooks{Config: cfg, Sampler: func(*ops.Job) ops.Sampler { return r.bs },
		Procs: func(p []int) []ops.ProcInfo { return []ops.ProcInfo{{PID: p[0], Alive: true}} }})
	activeMulti(t, m, up, l, "s_1")
	return r
}

func TestPlatformProbeThroughTheHelper(t *testing.T) {
	data := testPNG(t, 64, 48)
	wins, _ := json.Marshal(dialog.Windows)
	var winsAny []any
	_ = json.Unmarshal(wins, &winsAny)
	r := helperRig(t, script{consent: "granted", indicator: "yes", probeWindows: map[string]any{
		"windows": winsAny, "desktops": []any{map[string]any{"station": "WinSta0", "desktop": "Default", "session_id": 1}},
		"monitors": []any{0}}, shotPNG: data})
	jobStartMsg(t, r.m, "a", "s_1", j1, "p1", "sleep 30", 60) // run_as=user: only the helper is asked
	r.up.waitRes(t, "a")
	waitFor(t, 5*time.Second, "stalled via helper", func() bool { return r.up.eventNamed(j1, "stalled", 1) != nil })
	h := r.l.helper(0)
	pw := h.sentOf("probe_windows")
	if len(pw) == 0 || pw[0]["req"] == "" || pw[0]["pids"].([]any)[0].(float64) != 4242 {
		t.Fatalf("probe_windows sent: %v", pw)
	}
	ps := h.sentOf("probe_shot")
	if len(ps) == 0 || ps[0]["monitor"].(float64) != 0 || ps[0]["transfer_id"] == "" {
		t.Fatalf("probe_shot sent: %v", ps)
	}
	jobReq(t, r.m, "job_report", "r", "s_1", j1, map[string]any{"stall_seq": 1})
	res := r.up.waitRes(t, "r")
	rep := res["report"].(map[string]any)
	if len(rep["windows"].([]any)) != 1 || rep["windows"].([]any)[0].(map[string]any)["title"] != "Setup - Contoso" {
		t.Fatalf("report = %v", rep)
	}
	sm := rep["shots"].([]any)[0].(map[string]any)
	if sm["w"].(float64) != 64 || sm["h"].(float64) != 48 || sm["sha256"] != sha256Hex(data) || sm["size"].(float64) != float64(len(data)) {
		t.Fatalf("shot meta = %v", sm)
	}
	// the picture came from the helper into the daemon's memory only: nothing was forwarded to the relay until job_shot
	if r.up.binCount() != 0 {
		t.Fatalf("%d frames reached the relay before job_shot", r.up.binCount())
	}
	jobReq(t, r.m, "job_shot", "x", "s_1", j1, map[string]any{"stall_seq": 1, "index": 0, "transfer_id": "6b2d1e0a-8c43-4b1e-9d0a-0123456789ab"})
	r.up.waitRes(t, "x")
	waitFor(t, 3*time.Second, "chunks", func() bool { return r.up.binCount() >= 1 })
	var got []byte
	r.up.mu.Lock()
	for _, f := range r.up.bins {
		ch, _ := link.DecodeChunk(f)
		got = append(got, ch.Data...)
	}
	r.up.mu.Unlock()
	if !bytes.Equal(got, data) {
		t.Fatal("the relay got different bytes than the helper sent")
	}
}

func TestPlatformProbeHelperSilentIsAProbeError(t *testing.T) {
	r := helperRig(t, script{consent: "granted", indicator: "yes"}) // never answers probe_windows
	jobStartMsg(t, r.m, "a", "s_1", j1, "p1", "sleep 30", 60)
	r.up.waitRes(t, "a")
	waitFor(t, 8*time.Second, "probe_error", func() bool {
		id := "p" + time.Now().Format("150405.000000")
		jobReq(t, r.m, "job_status", id, "s_1", j1, nil)
		pe, _ := r.up.waitRes(t, id)["probe_error"].(string)
		return strings.Contains(pe, "user session") && strings.Contains(pe, "in time")
	})
	if r.up.eventNamed(j1, "stalled", 1) != nil {
		t.Fatal("a stall without any probe answer")
	}
}

func TestPlatformProbeHelperErrorAnswer(t *testing.T) {
	r := helperRig(t, script{consent: "granted", indicator: "yes", probeWindows: map[string]any{"error": "no desktop could be enumerated: access denied"}})
	jobStartMsg(t, r.m, "a", "s_1", j1, "p1", "sleep 30", 60)
	r.up.waitRes(t, "a")
	waitFor(t, 5*time.Second, "probe_error", func() bool {
		id := "p" + time.Now().Format("150405.000000")
		jobReq(t, r.m, "job_status", id, "s_1", j1, nil)
		pe, _ := r.up.waitRes(t, id)["probe_error"].(string)
		return strings.Contains(pe, "access denied")
	})
}

func TestPlatformProbeShotFailureStillReportsTheWindows(t *testing.T) {
	wins, _ := json.Marshal(dialog.Windows)
	var winsAny []any
	_ = json.Unmarshal(wins, &winsAny)
	r := helperRig(t, script{consent: "granted", indicator: "yes", probeWindows: map[string]any{"windows": winsAny, "monitors": []any{0}}}) // no PNG ever comes
	jobStartMsg(t, r.m, "a", "s_1", j1, "p1", "sleep 30", 60)
	r.up.waitRes(t, "a")
	waitFor(t, 8*time.Second, "stalled", func() bool { return r.up.eventNamed(j1, "stalled", 1) != nil })
	jobReq(t, r.m, "job_report", "r", "s_1", j1, map[string]any{"stall_seq": 1})
	rep := r.up.waitRes(t, "r")["report"].(map[string]any)
	if len(rep["shots"].([]any)) != 0 || !strings.HasPrefix(rep["shot_error"].(string), "unavailable: ") || len(rep["windows"].([]any)) != 1 {
		t.Fatalf("report = %v", rep)
	}
}

func TestHelperProbeAnswerIsSanitized(t *testing.T) {
	var many []any
	for i := 0; i < 30; i++ {
		many = append(many, map[string]any{"pid": 4242, "title": "t\u0000x", "visible": true, "rect": []any{0, 0, 10, 10}, "controls": []any{}})
	}
	r := helperRig(t, script{consent: "granted", indicator: "yes", probeWindows: map[string]any{"windows": many, "monitors": []any{}}})
	jobStartMsg(t, r.m, "a", "s_1", j1, "p1", "sleep 30", 60)
	r.up.waitRes(t, "a")
	waitFor(t, 8*time.Second, "stalled", func() bool { return r.up.eventNamed(j1, "stalled", 1) != nil })
	jobReq(t, r.m, "job_report", "r", "s_1", j1, map[string]any{"stall_seq": 1})
	rep := r.up.waitRes(t, "r")["report"].(map[string]any)
	ws := rep["windows"].([]any)
	if len(ws) != winprobe.MaxWindows || ws[0].(map[string]any)["title"] != "t x" {
		t.Fatalf("%d windows, first %v", len(ws), ws[0])
	}
}
