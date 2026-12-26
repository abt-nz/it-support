// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"context"
	"errors"
	"fmt"
	"io"
	"sync"
	"time"

	"github.com/abt-nz/it-support/daemon/brand"
)

// JobState is the state of a background job (§A job_status).
type JobState string

const (
	JobRunning  JobState = "running"
	JobExited   JobState = "exited"
	JobTimedOut JobState = "timed_out"
	JobKilled   JobState = "killed"
)

// DefaultJobTimeoutS applies when a job_start carries no timeout_s.
const DefaultJobTimeoutS = 1800

// ErrUnsupported is returned by Stats where the platform has no sampler.
var ErrUnsupported = errors.New("unsupported")

// Stats is one sample of a job's whole process tree (WP-D reads it for stall detection).
type Stats struct {
	CPU     time.Duration // user+kernel time of the whole tree
	IOBytes uint64        // read+write+other transfer count of the whole tree
	PIDs    []int
}

// Job is one started command. A background job is read while it runs (Snapshot, Read) and ends by exit, its
// timeout, Kill or its context; the sync Exec is Start followed by Wait on the same type.
type Job struct {
	req     ExecRequest
	sync    bool
	p       process
	pid     int
	started time.Time

	out, errB *headTail

	killCh   chan struct{}
	killOnce sync.Once
	done     chan struct{} // closed once the final state and the output are settled

	mu         sync.Mutex
	state      JobState
	exit       *int
	runErr     error
	killReason string
	ended      time.Time
	released   bool // the process handles are freed: Stats is no longer possible
	cancelled  bool
	notice     string
}

// StartJob starts a background command: timeout 1..MaxJobTimeoutS (default DefaultJobTimeoutS), the first and
// the last req.MaxOutput bytes of each stream kept. The job ends with ctx.
func StartJob(ctx context.Context, req ExecRequest) (*Job, error) {
	if err := req.normalize(MaxJobTimeoutS, DefaultJobTimeoutS); err != nil {
		return nil, err
	}
	return startJob(ctx, req, false)
}

func startJob(ctx context.Context, req ExecRequest, syncMode bool) (*Job, error) {
	// A command of an ended session is not started.
	if ctx.Err() != nil {
		return nil, errSessionEnded()
	}
	// startProcess returns only once the process (and, on Windows, every process it will start) is inside
	// the kill scope: a command that could outlive its timeout is never started.
	p, stdout, stderr, err := startProcess(req)
	if err != nil {
		return nil, err
	}
	tail := req.MaxOutput
	if syncMode {
		tail = 0
	}
	j := &Job{
		req: req, sync: syncMode, p: p, pid: p.Pid(), started: time.Now(),
		out: newHeadTail(req.MaxOutput, tail), errB: newHeadTail(req.MaxOutput, tail),
		killCh: make(chan struct{}), done: make(chan struct{}), state: JobRunning,
	}
	var outW, errW io.Writer = j.out, j.errB
	if req.Shell == "powershell" {
		outW, errW = newCLMWriters(req.Command, j.out, j.errB)
	}
	var drained sync.WaitGroup
	drained.Add(2)
	go drain(stdout, outW, &drained)
	go drain(stderr, errW, &drained)
	go j.supervise(ctx, stdout, stderr, &drained, outW, errW)
	return j, nil
}

// supervise waits for the exit, the timeout, a kill or ctx, whichever comes first, then settles the job.
func (j *Job) supervise(ctx context.Context, stdout, stderr interface{ Close() error }, drained *sync.WaitGroup, outW, errW io.Writer) {
	waited := make(chan exitResult, 1)
	go func() {
		code, err := j.p.Wait()
		waited <- exitResult{code, err}
	}()
	timer := time.NewTimer(time.Duration(j.req.TimeoutS) * time.Second)
	defer timer.Stop()
	var r exitResult
	final := JobExited
	killed := false
	select {
	case r = <-waited:
	case <-timer.C:
		final, killed = JobTimedOut, true
	case <-ctx.Done():
		final, killed = JobKilled, true
		j.mu.Lock()
		j.cancelled = true
		if j.killReason == "" {
			j.killReason = "session_ended"
		}
		j.mu.Unlock()
	case <-j.killCh:
		final, killed = JobKilled, true
	}
	if killed {
		j.p.KillTree()
		r = <-waited
	}
	waitTimeout(drained, outputGrace)
	// A background program may still hold a pipe: hand on what is held before the job is read and before the
	// timeout notice. The writers are locked, a later write is safe.
	flush(outW)
	flush(errW)
	// Closing the read ends unblocks a reader still held by a background program (Go cancels a pending pipe
	// read on Close). Close waits for that read to return, so it runs off this goroutine.
	go func() { _ = stdout.Close() }()
	go func() { _ = stderr.Close() }()

	if final == JobTimedOut {
		j.notice = fmt.Sprintf("\n[%s: timed out after %d s; the process tree was terminated]", brand.ProductName, j.req.TimeoutS)
		if !j.sync {
			_, _ = j.errB.Write([]byte(j.notice))
		}
	}
	j.mu.Lock()
	j.released = true
	j.mu.Unlock()
	j.p.Release()

	j.mu.Lock()
	j.state = final
	j.ended = time.Now()
	if !killed {
		if r.err != nil {
			j.runErr = r.err
		} else {
			code := r.code
			j.exit = &code
		}
	}
	j.mu.Unlock()
	close(j.done)
}

// Done is closed once the job's final state and output are settled.
func (j *Job) Done() <-chan struct{} { return j.done }

// Pid is the command's own process id.
func (j *Job) Pid() int { return j.pid }

// StartedAt is when the process was started.
func (j *Job) StartedAt() time.Time { return j.started }

// Kill ends the job (the whole process tree) and records reason. Idempotent; a job that already finished stays
// as it ended. The caller learns the outcome from Done.
func (j *Job) Kill(reason string) {
	j.mu.Lock()
	if j.state == JobRunning && j.killReason == "" {
		j.killReason = reason
	}
	j.mu.Unlock()
	j.killOnce.Do(func() { close(j.killCh) })
}

// Stats samples the process tree; ErrUnsupported once the job has finished or where no sampler exists.
func (j *Job) Stats() (Stats, error) {
	j.mu.Lock()
	defer j.mu.Unlock()
	if j.released {
		return Stats{}, ErrUnsupported
	}
	return j.p.Stats()
}

// JobSnapshot is the state of a job at one moment (§A job_status).
type JobSnapshot struct {
	State       JobState
	Pid         int
	ExitCode    *int
	DurationMs  int64
	StdoutTotal int64
	StderrTotal int64
	Truncated   bool
	Reason      string // why a killed job was killed
	Error       string // the command could not be waited for
}

// Snapshot returns the job's current state and output totals.
func (j *Job) Snapshot() JobSnapshot {
	j.mu.Lock()
	sn := JobSnapshot{State: j.state, Pid: j.pid, ExitCode: j.exit, Reason: j.killReason}
	if j.runErr != nil {
		sn.Error = j.runErr.Error()
	}
	end := j.ended
	running := j.state == JobRunning
	j.mu.Unlock()
	if running {
		end = time.Now()
		sn.Reason = "" // a kill is only pending
	}
	sn.DurationMs = end.Sub(j.started).Milliseconds()
	var d1, d2 bool
	sn.StdoutTotal, d1 = j.out.stats()
	sn.StderrTotal, d2 = j.errB.stats()
	sn.Truncated = d1 || d2
	return sn
}

// Read returns one page of a stream ("stdout" or "stderr") at an absolute byte offset.
func (j *Job) Read(stream string, offset int64, maxBytes int) (OutputRead, error) {
	var b *headTail
	switch stream {
	case "stdout":
		b = j.out
	case "stderr":
		b = j.errB
	default:
		return OutputRead{}, errf("bad_request", "stream must be stdout or stderr")
	}
	if offset < 0 {
		return OutputRead{}, errf("bad_request", "offset must not be negative")
	}
	if maxBytes <= 0 || maxBytes > MaxJobReadBytes {
		maxBytes = MaxJobReadBytes
	}
	return b.read(offset, maxBytes), nil
}

// Wait blocks until the job has ended and returns the sync §A `exec` result. A timeout is a result (TimedOut),
// ctx ending is the session_ended error with the partial output.
func (j *Job) Wait() (ExecResult, error) {
	<-j.done
	j.mu.Lock()
	state, exit, runErr, cancelled, notice := j.state, j.exit, j.runErr, j.cancelled, j.notice
	dur := j.ended.Sub(j.started).Milliseconds()
	j.mu.Unlock()
	res := ExecResult{Stdout: j.out.String(), Stderr: j.errB.String(), DurationMs: dur}
	_, d1 := j.out.stats()
	_, d2 := j.errB.stats()
	res.Truncated = d1 || d2
	switch {
	case state == JobTimedOut:
		res.TimedOut = true
		res.Stderr += notice
		return res, nil
	case cancelled:
		return res, errf("session_ended", "the support session ended; the process tree was terminated")
	case runErr != nil:
		return res, errf("exec_error", runErr.Error())
	}
	res.ExitCode = exit
	return res, nil
}

type exitResult struct {
	code int
	err  error
}
