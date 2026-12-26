// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package ops

import (
	"context"
	"fmt"
	"slices"
	"sync"
	"testing"
	"time"
)

// Runs on a Windows box only: the job-object accounting of a real job.
func TestJobStatsOfARunningCommand(t *testing.T) {
	// Windows charges job times by the clock tick, so a short run can still read as zero: the command burns some
	// CPU first, and the sample is repeated until it shows.
	j, err := StartJob(context.Background(), ExecRequest{Shell: "cmd", Command: "(for /L %i in (1,1,100000) do @cd .) & ping -n 6 127.0.0.1 >nul", RunAs: "system", TimeoutS: 30, Self: true})
	if err != nil {
		t.Skipf("cannot start: %v", err)
	}
	defer j.Kill("test")
	var st Stats
	for deadline := time.Now().Add(10 * time.Second); ; time.Sleep(100 * time.Millisecond) {
		if st, err = j.Stats(); err != nil {
			t.Fatal(err)
		}
		if st.CPU > 0 && len(st.PIDs) > 0 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("stats = %+v", st)
		}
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
	sampleFromFreshGoroutines(t, j)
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

// A fresh goroutine has a small stack, so the stack grows (and moves) inside Stats: the buffers that Windows
// fills must still be the ones that are read.
func sampleFromFreshGoroutines(t *testing.T, j *Job) {
	t.Helper()
	const samples = 100
	var wg sync.WaitGroup
	failures := make(chan string, samples)
	for i := 0; i < samples; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			st, err := j.Stats()
			if err != nil || st.CPU < 0 || !slices.Contains(st.PIDs, j.Pid()) {
				failures <- fmt.Sprintf("sample %d: stats = %+v, err = %v", i, st, err)
			}
		}()
	}
	wg.Wait()
	close(failures)
	if n := len(failures); n > 0 {
		t.Fatalf("%d of %d samples are wrong (pid %d), the first: %s", n, samples, j.Pid(), <-failures)
	}
}
