// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package contracttest

import (
	"context"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/ops"
	"github.com/abt-nz/it-support/daemon/core/session"
	"github.com/abt-nz/it-support/daemon/core/winprobe"
)

// §A "Background jobs": the wire shapes of job_start / job_status / job_output / job_kill / job_release / job_event,
// as the relay depends on them.

func (u *fakeUplink) findEvent(typ, jobID string) jm {
	for _, m := range u.snapshot() {
		if m["t"] == typ && m["job_id"] == jobID {
			return m
		}
	}
	return nil
}

func TestBackgroundJobWireShapes(t *testing.T) {
	r := newRig(t)
	r.start("r1", "s1", jm{"mode": "no_prompt", "participant_id": "p1"})
	if res := r.waitRes("r1"); !isOK(res) {
		t.Fatal(res)
	}
	const jid = "j_00000000000000b1"
	r.deliver(jm{"t": "job_start", "id": "a", "session_id": "s1", "job_id": jid, "participant_id": "p1", "shell": "powershell",
		"command": "echo hello; sleep 0.2; exit 2", "run_as": "user", "timeout_s": 60, "max_output": 1048576})
	res := r.waitRes("a")
	if !isOK(res) {
		t.Fatalf("job_start: %v", res)
	}
	if pid, _ := res["pid"].(float64); pid <= 0 {
		t.Errorf("job_start res needs pid: %v", res)
	}
	if at, _ := res["started_at"].(float64); at <= 0 {
		t.Errorf("job_start res needs started_at: %v", res)
	}
	waitFor(t, 5*time.Second, "job_event", func() bool { return r.up.findEvent("job_event", jid) != nil })
	ev := r.up.findEvent("job_event", jid)
	for _, k := range []string{"session_id", "job_id", "seq", "event", "exit_code", "duration_ms", "stdout_total", "stderr_total", "truncated", "at"} {
		if _, ok := ev[k]; !ok {
			t.Errorf("job_event lacks %q: %v", k, ev)
		}
	}
	if ev["event"] != "exited" || ev["exit_code"] != float64(2) {
		t.Errorf("job_event: %v", ev)
	}
	r.deliver(jm{"t": "job_status", "id": "b", "session_id": "s1", "job_id": jid})
	st := r.waitRes("b")
	for _, k := range []string{"state", "pid", "exit_code", "duration_ms", "stdout_total", "stderr_total", "truncated"} {
		if _, ok := st[k]; !ok {
			t.Errorf("job_status lacks %q: %v", k, st)
		}
	}
	if st["state"] != "exited" {
		t.Errorf("job_status: %v", st)
	}
	r.deliver(jm{"t": "job_output", "id": "c", "session_id": "s1", "job_id": jid, "stream": "stdout", "offset": 0, "max_bytes": 262144})
	out := r.waitRes("c")
	for _, k := range []string{"data", "offset", "next_offset", "total", "gap", "eof"} {
		if _, ok := out[k]; !ok {
			t.Errorf("job_output lacks %q: %v", k, out)
		}
	}
	if out["data"] != "hello\n" || out["eof"] != true || out["gap"] != false {
		t.Errorf("job_output: %v", out)
	}
	r.deliver(jm{"t": "job_kill", "id": "d", "session_id": "s1", "job_id": jid, "reason": "operator"})
	if res := r.waitRes("d"); !isOK(res) {
		t.Errorf("job_kill of a finished job must be ok (idempotent): %v", res)
	}
	r.deliver(jm{"t": "job_release", "id": "e", "session_id": "s1", "job_id": jid})
	if res := r.waitRes("e"); !isOK(res) {
		t.Errorf("job_release: %v", res)
	}
	r.deliver(jm{"t": "job_status", "id": "f", "session_id": "s1", "job_id": jid})
	if res := r.waitRes("f"); isOK(res) {
		t.Errorf("a released job must be gone: %v", res)
	}
}

func TestBackgroundJobErrorsAreCoded(t *testing.T) {
	r := newRig(t)
	r.start("r1", "s1", jm{"mode": "no_prompt", "participant_id": "p1"})
	r.waitRes("r1")
	r.deliver(jm{"t": "job_start", "id": "a", "session_id": "s1", "job_id": "bad", "participant_id": "p1", "command": "echo hi"})
	res := r.waitRes("a")
	if e, _ := res["error"].(string); isOK(res) || len(e) < 11 || e[:11] != "bad_request" {
		t.Errorf("a bad job_id must be bad_request: %v", res)
	}
	r.deliver(jm{"t": "job_status", "id": "b", "session_id": "s1", "job_id": "j_00000000000000ff"})
	if res := r.waitRes("b"); isOK(res) {
		t.Errorf("unknown job: %v", res)
	}
}

// §A "Background jobs" stall additions: job_event stalled, job_report, job_shot.

type contractSampler struct{}

func (contractSampler) Stats() (ops.Stats, error) {
	return ops.Stats{CPU: time.Second, PIDs: []int{77}}, nil
}

type contractProbe struct{}

func (contractProbe) Probe(ctx context.Context, pids []int) (ops.ProbeResult, error) {
	return ops.ProbeResult{Windows: []winprobe.Window{{PID: 77, Station: "WinSta0", Desktop: "Default", Title: "Installer", Class: "#32770",
		Rect: [4]int{1, 2, 300, 200}, Visible: true, Controls: []winprobe.Control{{Class: "Button", Text: "Next", ID: 1}}}}}, nil
}

type contractShots struct{}

func (contractShots) Shots(ctx context.Context, pr ops.ProbeResult, pids []int) ([]ops.StallShot, error) {
	sh, err := ops.ShotFromPNG("WinSta0", "Default", 3, 2, []byte("\x89PNG\r\n\x1a\nxx"))
	return []ops.StallShot{sh}, err
}

func TestBackgroundJobStallWireShapes(t *testing.T) {
	r := newRig(t)
	r.m.SetStall(&session.StallHooks{
		Config: ops.StallConfig{IdleFor: 100 * time.Millisecond, Tick: 20 * time.Millisecond, CPUEpsilon: time.Millisecond, IOEpsilon: 1,
			Rearm: 50 * time.Millisecond, ProbeEvery: 20 * time.Millisecond, ProbeBudget: time.Second},
		Sampler: func(*ops.Job) ops.Sampler { return contractSampler{} },
		Probe:   func(_ string, _ bool) ops.WindowProbe { return contractProbe{} },
		Shots:   func(_ string, _ bool) ops.ShotTaker { return contractShots{} },
	})
	r.start("r1", "s1", jm{"mode": "no_prompt", "participant_id": "p1"})
	r.waitRes("r1")
	const jid = "j_00000000000000c1"
	r.deliver(jm{"t": "job_start", "id": "a", "session_id": "s1", "job_id": jid, "participant_id": "p1", "command": "sleep 30", "run_as": "user", "timeout_s": 60})
	r.waitRes("a")
	waitFor(t, 5*time.Second, "stalled", func() bool {
		ev := r.up.findEvent("job_event", jid)
		return ev != nil && ev["event"] == "stalled"
	})
	ev := r.up.findEvent("job_event", jid)
	for _, k := range []string{"session_id", "job_id", "seq", "event", "stall_seq", "windows", "at"} {
		if _, ok := ev[k]; !ok {
			t.Errorf("stalled job_event lacks %q: %v", k, ev)
		}
	}
	r.deliver(jm{"t": "job_report", "id": "b", "session_id": "s1", "job_id": jid, "stall_seq": 1})
	res := r.waitRes("b")
	rep, _ := res["report"].(map[string]any)
	for _, k := range []string{"stall_seq", "at", "idle_s", "processes", "desktops", "windows", "shots"} {
		if _, ok := rep[k]; !ok {
			t.Errorf("job_report lacks %q: %v", k, rep)
		}
	}
	w := rep["windows"].([]any)[0].(map[string]any)
	for _, k := range []string{"pid", "station", "desktop", "title", "class", "rect", "visible", "controls"} {
		if _, ok := w[k]; !ok {
			t.Errorf("window lacks %q: %v", k, w)
		}
	}
	sh := rep["shots"].([]any)[0].(map[string]any)
	for _, k := range []string{"index", "station", "desktop", "w", "h", "size", "sha256"} {
		if _, ok := sh[k]; !ok {
			t.Errorf("shot lacks %q: %v", k, sh)
		}
	}
	r.deliver(jm{"t": "job_shot", "id": "c", "session_id": "s1", "job_id": jid, "stall_seq": 1, "index": 0, "transfer_id": "6b2d1e0a-8c43-4b1e-9d0a-0123456789ab"})
	sres := r.waitRes("c")
	for _, k := range []string{"w", "h", "size", "sha256"} {
		if _, ok := sres[k]; !ok {
			t.Errorf("job_shot res lacks %q: %v", k, sres)
		}
	}
	r.deliver(jm{"t": "job_kill", "id": "d", "session_id": "s1", "job_id": jid, "reason": "operator"})
	r.waitRes("d")
}
