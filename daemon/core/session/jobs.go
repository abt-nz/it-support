// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"regexp"
	"sort"
	"sync"
	"sync/atomic"
	"time"

	"github.com/abt-nz/it-support/daemon/core/ops"
)

// Background exec jobs (feature "jobs", PROTOCOL.md §A "Background jobs"). A job belongs to the operator place
// that started it (participant_id) and to the session: the session context is the job's parent context, so the
// session ending kills it, and the owner leaving kills it (the indicator on the PC names the operator; a job
// running after that operator left would be unlabelled activity).

const (
	// MaxJobsPerSession is how many jobs may run at once in one session (the relay enforces the same number).
	MaxJobsPerSession = 4
	// maxJobTable bounds finished-but-unreleased jobs kept for the relay's final output fetch.
	maxJobTable = 16
)

var jobIDRe = regexp.MustCompile(`^j_[0-9a-f]{16}$`)

type jobRec struct {
	job     *ops.Job
	owner   string // participant_id of the starting operator place
	started time.Time
	seq     int
	// actionDone ends the job's row on the indicator (actions.go); set before watchJob starts, read only there.
	actionDone func()

	// stall detection (stall.go); det is nil when the platform has none
	det       *ops.Detector
	stallDone chan struct{} // closed when the detector loop has ended
	evSeq     atomic.Int64  // job_event sequence
	stallMu   sync.Mutex
	report    *ops.StallReport // the latest stall (replaced by the next one)
	shots     []ops.StallShot
}

type jobTable struct {
	mu sync.Mutex
	m  map[string]*jobRec
	n  int // insertion counter
}

func (t *jobTable) get(id string) *jobRec {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.m[id]
}

// runningLocked counts running jobs.
func (t *jobTable) runningLocked() int {
	n := 0
	for _, r := range t.m {
		if r.job.Snapshot().State == ops.JobRunning {
			n++
		}
	}
	return n
}

func (m *Manager) jobStart(req request) {
	s, _, code := m.gate(req.SessionID)
	if code != "" {
		m.replyErr(req.ID, code)
		return
	}
	if !jobIDRe.MatchString(req.JobID) {
		m.replyErr(req.ID, "bad_request: bad job_id")
		return
	}
	owner := cleanText(req.ParticipantID, 64)
	m.mu.Lock()
	quick := m.quick
	win, targetSID := execWinSession(s), execTargetSID(s)
	m.mu.Unlock()
	if !m.operatorConnected(s, owner) {
		m.replyErr(req.ID, "bad_request: participant_id is not connected to this session")
		return
	}
	er := ops.ExecRequest{Shell: req.Shell, Command: req.Command, RunAs: req.RunAs,
		TimeoutS: req.TimeoutS, MaxOutput: req.MaxOutput, WinSession: win, TargetSID: targetSID}
	if quick {
		if er.RunAs == "system" {
			m.replyErr(req.ID, "bad_request: run_as=system is unavailable on a quick-support PC (no service; the program runs with the user's rights)")
			return
		}
		er.Self = true
	}

	t := &s.jobs
	t.mu.Lock()
	if t.m == nil {
		t.m = map[string]*jobRec{}
	}
	if _, dup := t.m[req.JobID]; dup {
		t.mu.Unlock()
		m.replyErr(req.ID, "bad_request: job_id in use")
		return
	}
	if t.runningLocked() >= MaxJobsPerSession {
		t.mu.Unlock()
		m.replyErr(req.ID, "busy: too many running jobs in this session")
		return
	}
	if len(t.m) >= maxJobTable && !t.evictFinishedLocked() {
		t.mu.Unlock()
		m.replyErr(req.ID, "busy: too many jobs in this session")
		return
	}
	// The slot is held while the process starts (the start is quick and holding the lock keeps the 4-job limit exact).
	job, err := ops.StartJob(s.ctx, er)
	if err != nil {
		t.mu.Unlock()
		m.logStartFailure(s, "job", err)
		m.replyErr(req.ID, err.Error())
		return
	}
	t.n++
	rec := &jobRec{job: job, owner: owner, started: job.StartedAt(), seq: t.n}
	t.m[req.JobID] = rec
	t.mu.Unlock()

	// The owner may have left between the check above and the insert: leave kills the owner's jobs, removes the
	// operator, and kills again, so either this check fails or that second kill sees the job.
	if !m.operatorConnected(s, owner) {
		job.Kill("owner_left")
	}
	m.logf("session %s: job %s started (pid %d, owner %s)", s.id, req.JobID, job.Pid(), owner)
	m.startStallWatch(s, req.JobID, rec, er)
	n := er
	_ = n.Normalize() // StartJob accepted it: this only fills in the default shell and run_as
	m.noteAction(s, req.AIAction)
	rec.actionDone = m.beginCommand(s, req.AIAction, n.Shell, n.RunAs)
	go m.watchJob(s, req.JobID, rec)
	m.reply(req.ID, map[string]any{"pid": job.Pid(), "started_at": job.StartedAt().Unix()})
}

func (m *Manager) operatorConnected(s *sess, pid string) bool {
	if pid == "" {
		return false
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	for _, o := range s.operators {
		if o.pid == pid {
			return true
		}
	}
	return false
}

// evictFinishedLocked drops the oldest finished job; false when every job is still running.
func (t *jobTable) evictFinishedLocked() bool {
	var ids []string
	for id, r := range t.m {
		if r.job.Snapshot().State != ops.JobRunning {
			ids = append(ids, id)
		}
	}
	if len(ids) == 0 {
		return false
	}
	sort.Slice(ids, func(i, j int) bool { return t.m[ids[i]].seq < t.m[ids[j]].seq })
	delete(t.m, ids[0])
	return true
}

// watchJob sends the job_event when the job finishes (exit, timeout, kill). Nothing is sent once the session is
// over: the relay ends its side of the jobs itself and the tunnel may be gone.
func (m *Manager) watchJob(s *sess, id string, rec *jobRec) {
	<-rec.job.Done()
	rec.actionDone() // the row ends with the command, also when the session is over
	if rec.stallDone != nil {
		<-rec.stallDone // a stalled/resumed event still being sent goes out before the final one
	}
	if s.ctx.Err() != nil {
		return
	}
	sn := rec.job.Snapshot()
	ev := map[string]any{"t": "job_event", "session_id": s.id, "job_id": id, "seq": rec.evSeq.Add(1), "event": eventName(sn.State),
		"duration_ms": sn.DurationMs, "stdout_total": sn.StdoutTotal, "stderr_total": sn.StderrTotal,
		"truncated": sn.Truncated, "at": m.now().Unix()}
	if sn.ExitCode != nil {
		ev["exit_code"] = *sn.ExitCode
	}
	if sn.Reason != "" {
		ev["reason"] = sn.Reason
	}
	if err := m.up.Send(ev); err != nil {
		m.logf("session %s: job_event %s: %v", s.id, id, err)
	}
}

func eventName(st ops.JobState) string {
	switch st {
	case ops.JobTimedOut:
		return "timed_out"
	case ops.JobKilled:
		return "killed"
	}
	return "exited"
}

// killJobsOf kills every running job the participant owns.
func (m *Manager) killJobsOf(s *sess, pid, reason string) {
	t := &s.jobs
	t.mu.Lock()
	var recs []*jobRec
	for _, r := range t.m {
		if r.owner == pid {
			recs = append(recs, r)
		}
	}
	t.mu.Unlock()
	for _, r := range recs {
		r.job.Kill(reason)
	}
}

// jobFor resolves a request's job after the session check.
func (m *Manager) jobFor(req request, needActive bool) (*sess, *jobRec, bool) {
	var s *sess
	if needActive {
		var code string
		s, _, code = m.gate(req.SessionID)
		if code != "" {
			m.replyErr(req.ID, code)
			return nil, nil, false
		}
	} else {
		m.mu.Lock()
		s = m.lookupLocked(req.SessionID)
		m.mu.Unlock()
		if s == nil {
			m.replyErr(req.ID, "no_session: no such session on this PC")
			return nil, nil, false
		}
	}
	rec := s.jobs.get(req.JobID)
	if rec == nil {
		m.replyErr(req.ID, "not_found: no such job")
		return nil, nil, false
	}
	return s, rec, true
}

func (m *Manager) jobStatus(req request) {
	_, rec, ok := m.jobFor(req, true)
	if !ok {
		return
	}
	sn := rec.job.Snapshot()
	res := map[string]any{"state": string(sn.State), "pid": sn.Pid, "duration_ms": sn.DurationMs,
		"stdout_total": sn.StdoutTotal, "stderr_total": sn.StderrTotal, "truncated": sn.Truncated}
	if sn.ExitCode != nil {
		res["exit_code"] = *sn.ExitCode
	}
	if sn.Reason != "" {
		res["reason"] = sn.Reason
	}
	if sn.Error != "" {
		res["error_detail"] = cleanText(sn.Error, 200)
	}
	if d := rec.det; d != nil {
		res["stalled"], res["stall_seq"] = d.Stalled(), d.Seq()
		if idle := d.IdleS(); idle > 0 && sn.State == ops.JobRunning {
			res["idle_s"] = idle
		}
		if pe := d.ProbeError(); pe != "" {
			res["probe_error"] = pe
		}
	}
	m.reply(req.ID, res)
}

func (m *Manager) jobOutput(req request) {
	_, rec, ok := m.jobFor(req, true)
	if !ok {
		return
	}
	pr, err := rec.job.Read(req.Stream, req.Offset, int(req.MaxBytes))
	if err != nil {
		m.replyErr(req.ID, err.Error())
		return
	}
	finished := rec.job.Snapshot().State != ops.JobRunning
	m.reply(req.ID, map[string]any{"data": pr.Data, "offset": pr.Offset, "next_offset": pr.NextOffset,
		"total": pr.Total, "gap": pr.Gap, "eof": finished && pr.NextOffset >= pr.Total})
}

// jobKill is idempotent and, unlike the others, needs only the session: stopping something must not wait for the
// indicator (a respawning helper) to be back.
func (m *Manager) jobKill(req request) {
	m.mu.Lock()
	s := m.lookupLocked(req.SessionID)
	m.mu.Unlock()
	if s != nil {
		m.noteAction(s, req.AIAction)
		if rec := s.jobs.get(req.JobID); rec != nil {
			rec.job.Kill(cleanText(req.Reason, 40))
		}
	}
	m.reply(req.ID, nil)
}

// jobRelease forgets a finished job (the relay has fetched its final output). A running job is left alone.
func (m *Manager) jobRelease(req request) {
	m.mu.Lock()
	s := m.lookupLocked(req.SessionID)
	m.mu.Unlock()
	if s != nil {
		t := &s.jobs
		t.mu.Lock()
		if r := t.m[req.JobID]; r != nil && r.job.Snapshot().State != ops.JobRunning {
			delete(t.m, req.JobID)
		}
		t.mu.Unlock()
	}
	m.reply(req.ID, nil)
}
