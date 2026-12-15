// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"os"
	"strings"
	"testing"
	"time"
)

// Background jobs (feature "jobs"): job_start / job_status / job_output / job_kill / job_release, job_event.

func jobStartMsg(t *testing.T, m *Manager, id, sid, jid, pid, cmd string, timeoutS int) {
	t.Helper()
	m.OnMessage(msg(t, map[string]any{"t": "job_start", "id": id, "session_id": sid, "job_id": jid, "participant_id": pid,
		"shell": "powershell", "command": cmd, "run_as": "user", "timeout_s": timeoutS, "max_output": 1048576}))
}

func jobReq(t *testing.T, m *Manager, typ, id, sid, jid string, extra map[string]any) {
	t.Helper()
	f := map[string]any{"t": typ, "id": id, "session_id": sid, "job_id": jid}
	for k, v := range extra {
		f[k] = v
	}
	m.OnMessage(msg(t, f))
}

func (u *fakeUp) jobEvent(jid string) map[string]any {
	return u.find(func(m map[string]any) bool { return m["t"] == "job_event" && m["job_id"] == jid })
}

const (
	j1 = "j_00000000000000a1"
	j2 = "j_00000000000000a2"
	j3 = "j_00000000000000a3"
	j4 = "j_00000000000000a4"
	j5 = "j_00000000000000a5"
)

func TestJobStartStatusOutputEventRelease(t *testing.T) {
	m, up, l := newTest(t, granted)
	activeMulti(t, m, up, l, "s_1")
	jobStartMsg(t, m, "a", "s_1", j1, "p1", "echo hello; echo oops >&2; sleep 0.3; exit 3", 30)
	res := up.waitRes(t, "a")
	if res["ok"] != true || res["pid"].(float64) <= 0 || res["started_at"].(float64) <= 0 {
		t.Fatalf("job_start = %v", res)
	}
	jobReq(t, m, "job_status", "b", "s_1", j1, nil)
	if r := up.waitRes(t, "b"); r["ok"] != true || r["state"] != "running" || r["pid"] != res["pid"] {
		t.Fatalf("running status = %v", r)
	}
	waitFor(t, 5*time.Second, "job_event", func() bool { return up.jobEvent(j1) != nil })
	ev := up.jobEvent(j1)
	if ev["event"] != "exited" || ev["exit_code"].(float64) != 3 || ev["session_id"] != "s_1" || ev["seq"].(float64) != 1 ||
		ev["stdout_total"].(float64) != 6 || ev["stderr_total"].(float64) != 5 || ev["truncated"] != false || ev["at"] == nil {
		t.Fatalf("job_event = %v", ev)
	}
	jobReq(t, m, "job_status", "c", "s_1", j1, nil)
	if r := up.waitRes(t, "c"); r["state"] != "exited" || r["exit_code"].(float64) != 3 || r["stdout_total"].(float64) != 6 {
		t.Fatalf("final status = %v", r)
	}
	jobReq(t, m, "job_output", "d", "s_1", j1, map[string]any{"stream": "stdout", "offset": 0, "max_bytes": 100})
	r := up.waitRes(t, "d")
	if r["data"] != "hello\n" || r["offset"].(float64) != 0 || r["next_offset"].(float64) != 6 || r["total"].(float64) != 6 ||
		r["gap"] != false || r["eof"] != true {
		t.Fatalf("job_output = %v", r)
	}
	jobReq(t, m, "job_output", "d2", "s_1", j1, map[string]any{"stream": "stdout", "offset": 0, "max_bytes": 3})
	if r := up.waitRes(t, "d2"); r["data"] != "hel" || r["eof"] != false || r["next_offset"].(float64) != 3 {
		t.Fatalf("first page = %v", r)
	}
	jobReq(t, m, "job_output", "d3", "s_1", j1, map[string]any{"stream": "bogus"})
	if r := up.waitRes(t, "d3"); r["ok"] != false || !strings.HasPrefix(r["error"].(string), "bad_request") {
		t.Fatalf("bad stream = %v", r)
	}
	jobReq(t, m, "job_release", "e", "s_1", j1, nil)
	if r := up.waitRes(t, "e"); r["ok"] != true {
		t.Fatalf("release = %v", r)
	}
	jobReq(t, m, "job_status", "f", "s_1", j1, nil)
	if r := up.waitRes(t, "f"); r["ok"] != false || !strings.HasPrefix(r["error"].(string), "not_found") {
		t.Fatalf("status after release = %v", r)
	}
}

func TestJobKillIsIdempotentAndEmitsEvent(t *testing.T) {
	m, up, l := newTest(t, granted)
	activeMulti(t, m, up, l, "s_1")
	jobStartMsg(t, m, "a", "s_1", j1, "p1", "sleep 30", 60)
	up.waitRes(t, "a")
	jobReq(t, m, "job_kill", "k1", "s_1", j1, map[string]any{"reason": "operator"})
	jobReq(t, m, "job_kill", "k2", "s_1", j1, map[string]any{"reason": "operator"})
	if r := up.waitRes(t, "k1"); r["ok"] != true {
		t.Fatalf("%v", r)
	}
	if r := up.waitRes(t, "k2"); r["ok"] != true {
		t.Fatalf("%v", r)
	}
	waitFor(t, 5*time.Second, "killed event", func() bool { return up.jobEvent(j1) != nil })
	if ev := up.jobEvent(j1); ev["event"] != "killed" || ev["reason"] != "operator" {
		t.Fatalf("%v", ev)
	}
	if n := up.count("job_event"); n != 1 {
		t.Fatalf("%d job_events", n)
	}
	// unknown job: still ok (idempotent)
	jobReq(t, m, "job_kill", "k3", "s_1", "j_ffffffffffffffff", nil)
	if r := up.waitRes(t, "k3"); r["ok"] != true {
		t.Fatalf("%v", r)
	}
}

func TestJobTimeoutEvent(t *testing.T) {
	m, up, l := newTest(t, granted)
	activeMulti(t, m, up, l, "s_1")
	jobStartMsg(t, m, "a", "s_1", j1, "p1", "sleep 30", 1)
	up.waitRes(t, "a")
	waitFor(t, 8*time.Second, "timeout event", func() bool { return up.jobEvent(j1) != nil })
	if ev := up.jobEvent(j1); ev["event"] != "timed_out" || ev["exit_code"] != nil {
		t.Fatalf("%v", ev)
	}
}

func TestJobLimitFourRunning(t *testing.T) {
	m, up, l := newTest(t, granted)
	activeMulti(t, m, up, l, "s_1")
	for i, id := range []string{j1, j2, j3, j4} {
		jobStartMsg(t, m, "s"+id, "s_1", id, "p1", "sleep 30", 60)
		if r := up.waitRes(t, "s"+id); r["ok"] != true {
			t.Fatalf("job %d: %v", i, r)
		}
	}
	jobStartMsg(t, m, "s5", "s_1", j5, "p1", "sleep 30", 60)
	if r := up.waitRes(t, "s5"); r["ok"] != false || !strings.HasPrefix(r["error"].(string), "busy") {
		t.Fatalf("5th job = %v", r)
	}
	// a finished job frees its slot
	jobReq(t, m, "job_kill", "k", "s_1", j1, nil)
	waitFor(t, 5*time.Second, "kill", func() bool { return up.jobEvent(j1) != nil })
	jobStartMsg(t, m, "s6", "s_1", j5, "p1", "sleep 30", 60)
	if r := up.waitRes(t, "s6"); r["ok"] != true {
		t.Fatalf("6th job after a finish = %v", r)
	}
}

func TestJobStartRefusals(t *testing.T) {
	m, up, l := newTest(t, granted)
	activeMulti(t, m, up, l, "s_1")
	for id, f := range map[string]struct{ jid, pid, want string }{
		"bad id":      {"x", "p1", "bad_request"},
		"unknown pid": {j1, "p9", "bad_request"},
		"empty pid":   {j1, "", "bad_request"},
	} {
		jobStartMsg(t, m, id, "s_1", f.jid, f.pid, "echo MUST-NOT-RUN", 10)
		if r := up.waitRes(t, id); r["ok"] != false || !strings.HasPrefix(r["error"].(string), f.want) {
			t.Fatalf("%s: %v", id, r)
		}
	}
	jobStartMsg(t, m, "empty", "s_1", j1, "p1", "", 10)
	if r := up.waitRes(t, "empty"); r["ok"] != false || !strings.HasPrefix(r["error"].(string), "bad_request") {
		t.Fatalf("empty command: %v", r)
	}
	jobStartMsg(t, m, "ok", "s_1", j1, "p1", "sleep 30", 60)
	up.waitRes(t, "ok")
	jobStartMsg(t, m, "dup", "s_1", j1, "p1", "sleep 30", 60)
	if r := up.waitRes(t, "dup"); r["ok"] != false || !strings.Contains(r["error"].(string), "in use") {
		t.Fatalf("duplicate id: %v", r)
	}
	jobStartMsg(t, m, "nosess", "s_other", j2, "p1", "sleep 30", 60)
	if r := up.waitRes(t, "nosess"); r["ok"] != false || !strings.HasPrefix(r["error"].(string), "no_session") {
		t.Fatalf("wrong session: %v", r)
	}
}

func TestJobTimeoutBoundIs7200(t *testing.T) {
	m, up, l := newTest(t, granted)
	activeMulti(t, m, up, l, "s_1")
	// a sync exec of 7200 would be clamped to 600; a job takes 7200 (clamped silently above)
	jobStartMsg(t, m, "a", "s_1", j1, "p1", "sleep 30", 7200)
	if r := up.waitRes(t, "a"); r["ok"] != true {
		t.Fatalf("%v", r)
	}
}

func TestJobsNeedAnActiveSession(t *testing.T) {
	m, up, _ := newTest(t, granted)
	jobStartMsg(t, m, "a", "s_1", j1, "p1", "echo hi", 10)
	if r := up.waitRes(t, "a"); r["ok"] != false || !strings.HasPrefix(r["error"].(string), "no_session") {
		t.Fatalf("%v", r)
	}
}

func TestOwnerLeaveKillsOnlyItsJobs(t *testing.T) {
	m, up, l := newTest(t, granted)
	activeMulti(t, m, up, l, "s_1")
	sendJoin(t, m, "j2", "s_1", "ask", "p2", "AI of Ivan", "ai")
	if r := up.waitRes(t, "j2"); r["ok"] != true {
		t.Fatalf("join %v", r)
	}
	jobStartMsg(t, m, "a1", "s_1", j1, "p2", "sleep 30", 60) // the AI place's job
	jobStartMsg(t, m, "a2", "s_1", j2, "p1", "sleep 30", 60) // the manual place's job
	up.waitRes(t, "a1")
	up.waitRes(t, "a2")
	sendLeave(t, m, "l1", "s_1", "p2")
	up.waitRes(t, "l1")
	waitFor(t, 5*time.Second, "owner_left event", func() bool { return up.jobEvent(j1) != nil })
	if ev := up.jobEvent(j1); ev["event"] != "killed" || ev["reason"] != "owner_left" {
		t.Fatalf("%v", ev)
	}
	time.Sleep(200 * time.Millisecond)
	if ev := up.jobEvent(j2); ev != nil {
		t.Fatalf("another place's job was killed: %v", ev)
	}
	jobReq(t, m, "job_status", "s", "s_1", j2, nil)
	if r := up.waitRes(t, "s"); r["state"] != "running" {
		t.Fatalf("%v", r)
	}
	// a job_start for the place that left is refused
	jobStartMsg(t, m, "a3", "s_1", j3, "p2", "echo MUST-NOT-RUN", 10)
	if r := up.waitRes(t, "a3"); r["ok"] != false {
		t.Fatalf("job for a departed owner: %v", r)
	}
}

func TestSessionEndKillsJobs(t *testing.T) {
	m, up, l := newTest(t, granted)
	activeMulti(t, m, up, l, "s_1")
	marker := t.TempDir() + "/alive"
	jobStartMsg(t, m, "a", "s_1", j1, "p1", "sleep 1; touch "+marker+"; sleep 30", 60)
	up.waitRes(t, "a")
	m.OnMessage(msg(t, map[string]any{"t": "session_stop", "id": "st", "session_id": "s_1", "reason": "operator_close"}))
	waitFor(t, 3*time.Second, "session ended", func() bool { return !m.Active() })
	time.Sleep(1500 * time.Millisecond)
	if _, err := statFile(marker); err == nil {
		t.Fatal("the job kept running after the session ended")
	}
	if n := up.count("job_event"); n != 0 {
		t.Fatalf("job_event sent for an ended session: %d", n)
	}
}

func TestQuickJobRefusesSystemAndRunsUser(t *testing.T) {
	m, up, _, _ := newQuick(t, grantedNoPrompt)
	m.OnMessage(msg(t, map[string]any{"t": "session_start", "id": "r1", "session_id": "s_1", "kind": "manual", "mode": "no_prompt",
		"participant_id": "p1", "operator": map[string]any{"name": "Anna"}, "purpose": "x", "consent_timeout_s": 1}))
	up.waitRes(t, "r1")
	m.OnMessage(msg(t, map[string]any{"t": "job_start", "id": "a", "session_id": "s_1", "job_id": j1, "participant_id": "p1",
		"command": "echo MUST-NOT-RUN", "run_as": "system", "timeout_s": 10}))
	r := up.waitRes(t, "a")
	if e, _ := r["error"].(string); r["ok"] != false || !strings.HasPrefix(e, "bad_request") || !strings.Contains(e, "run_as=system") {
		t.Fatalf("system job = %v", r)
	}
	jobStartMsg(t, m, "b", "s_1", j2, "p1", "echo quick-ok", 10)
	if r := up.waitRes(t, "b"); r["ok"] != true {
		t.Fatalf("user job = %v", r)
	}
	waitFor(t, 5*time.Second, "event", func() bool { return up.jobEvent(j2) != nil })
	jobReq(t, m, "job_output", "o", "s_1", j2, map[string]any{"stream": "stdout"})
	if r := up.waitRes(t, "o"); !strings.Contains(r["data"].(string), "quick-ok") {
		t.Fatalf("%v", r)
	}
}

func statFile(p string) (any, error) { return os.Stat(p) }
