// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"context"
	"io"
	"os"
	"sync"
	"time"
)

// ExecRequest is the §A `exec` request body.
type ExecRequest struct {
	Shell     string // "powershell" | "cmd"
	Command   string
	RunAs     string // "system" | "user"
	TimeoutS  int    // 1..600 (1..7200 for a background job)
	MaxOutput int    // per stream, <= 1 MiB
	// WinSession is the Windows session whose user run_as=user runs as (the session manager sets it to the
	// support session's target user); 0 = ActiveSessionID(), the console session if active, else the first
	// active one. Not a wire value; ignored off Windows.
	WinSession uint32
	// TargetSID is the user SID the session is pinned to ("" = pinned to a session where nobody was logged on).
	// With WinSession != 0, run_as=user runs only when the session's user token is TargetSID's (else it is
	// refused); ignored off Windows and when WinSession is 0.
	TargetSID string
	// Self runs the command with this process's own token and desktop, whatever RunAs says. It is set by
	// the session manager in quick mode (the exe has no service and runs with the user's rights); it is not
	// a wire value.
	Self bool
}

// ExecResult is the §A `exec` res body.
type ExecResult struct {
	ExitCode   *int   `json:"exit_code"`
	Stdout     string `json:"stdout"`
	Stderr     string `json:"stderr"`
	Truncated  bool   `json:"truncated"`
	DurationMs int64  `json:"duration_ms"`
	TimedOut   bool   `json:"timed_out,omitempty"`
}

// Normalize validates and clamps a request. An unknown shell or run_as is
// refused rather than guessed.
func (r *ExecRequest) Normalize() error { return r.normalize(MaxExecTimeoutS, 60) }

// normalize is Normalize with the timeout bounds of the caller (sync exec 600 s, a background job 7200 s).
func (r *ExecRequest) normalize(maxTimeoutS, defTimeoutS int) error {
	switch r.Shell {
	case "":
		r.Shell = "powershell"
	case "powershell", "cmd":
	default:
		return errf("bad_request", "shell must be powershell or cmd")
	}
	switch r.RunAs {
	case "":
		r.RunAs = "system"
	case "system", "user":
	default:
		return errf("bad_request", "run_as must be system or user")
	}
	if r.Command == "" {
		return errf("bad_request", "empty command")
	}
	if len(r.Command) > 32<<10 {
		return errf("bad_request", "command longer than 32 KiB")
	}
	if r.TimeoutS <= 0 {
		r.TimeoutS = defTimeoutS
	}
	if r.TimeoutS > maxTimeoutS {
		r.TimeoutS = maxTimeoutS
	}
	if r.MaxOutput <= 0 || r.MaxOutput > MaxOutputBytes {
		r.MaxOutput = MaxOutputBytes
	}
	return nil
}

// outputGrace is how long a command keeps being read after its own process
// has exited. A background program the command started on purpose (an
// installer via Start-Process, `start`) may have inherited the pipes and
// would otherwise hold the answer open until it exits.
const outputGrace = 2 * time.Second

// process is one started command (the platform part: exec_windows.go,
// exec_other.go).
type process interface {
	// Pid is the command's own process id.
	Pid() int
	// Wait blocks until the command's own process exits and returns its
	// exit code.
	Wait() (int, error)
	// KillTree terminates the command and every process it started. It is
	// safe to call while Wait runs; it is never called after Release.
	KillTree()
	// Release frees the OS handles. The job calls it once, after Wait returned.
	Release()
	// Stats samples the whole process tree (cpu, io, pids) for stall detection (WP-D).
	// ErrUnsupported where the platform has no sampler.
	Stats() (Stats, error)
}

// Exec runs one command and waits for it, the timeout or ctx (the session
// ending), whichever comes first. On timeout or cancellation the whole
// process tree is terminated; the partial output is returned.
func Exec(ctx context.Context, req ExecRequest) (ExecResult, error) {
	if err := req.Normalize(); err != nil {
		return ExecResult{}, err
	}
	j, err := startJob(ctx, req, true)
	if err != nil {
		return ExecResult{}, err
	}
	return j.Wait()
}

func drain(f *os.File, w io.Writer, wg *sync.WaitGroup) {
	defer wg.Done()
	_, _ = io.Copy(w, f)
	flush(w)
}

// flush hands on what a decoding writer (clmout.go) still holds.
func flush(w io.Writer) {
	if f, ok := w.(interface{ flush() }); ok {
		f.flush()
	}
}

func waitTimeout(wg *sync.WaitGroup, d time.Duration) {
	ch := make(chan struct{})
	go func() { wg.Wait(); close(ch) }()
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-ch:
	case <-t.C:
	}
}
