// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package ops

import (
	"context"
	"testing"
	"time"
)

// Runs on a Windows box only: the job-object accounting of a real job.
func TestJobStatsOfARunningCommand(t *testing.T) {
	j, err := StartJob(context.Background(), ExecRequest{Shell: "cmd", Command: "ping -n 4 127.0.0.1 >nul", RunAs: "system", TimeoutS: 30, Self: true})
	if err != nil {
		t.Skipf("cannot start: %v", err)
	}
	defer j.Kill("test")
	time.Sleep(500 * time.Millisecond)
	st, err := j.Stats()
	if err != nil {
		t.Fatal(err)
	}
	if st.CPU <= 0 || len(st.PIDs) == 0 {
		t.Fatalf("stats = %+v", st)
	}
	found := false
	for _, p := range st.PIDs {
		if p == j.Pid() {
			found = true
		}
	}
	if !found {
		t.Fatalf("the command's own pid %d is not in %v", j.Pid(), st.PIDs)
	}
	procs := ProcessTree(st.PIDs)
	if len(procs) != len(st.PIDs) || procs[0].PID == 0 {
		t.Fatalf("process tree = %+v", procs)
	}
	j.Kill("test")
	<-j.Done()
	if _, err := j.Stats(); err != ErrUnsupported {
		t.Fatalf("Stats after the job ended = %v", err)
	}
}
