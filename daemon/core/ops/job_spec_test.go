// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package ops

import (
	"context"
	"strings"
	"testing"
	"time"
	"unicode/utf8"
)

func specWaitDone(t *testing.T, j *Job, d time.Duration) {
	t.Helper()
	select {
	case <-j.Done():
	case <-time.After(d):
		t.Fatalf("job did not finish within %v", d)
	}
}

func TestSpecJobReadsWithOffsetsAndWait(t *testing.T) {
	j, err := StartJob(context.Background(), ExecRequest{Command: "printf 'hello world'; printf 'oops' >&2; exit 4", TimeoutS: 10, MaxOutput: 1 << 20})
	if err != nil {
		t.Fatal(err)
	}
	specWaitDone(t, j, 10*time.Second)
	sn := j.Snapshot()
	if sn.State != JobExited || sn.ExitCode == nil || *sn.ExitCode != 4 || sn.StdoutTotal != 11 || sn.StderrTotal != 4 || sn.Truncated || sn.Pid <= 0 {
		t.Fatalf("%+v", sn)
	}
	r, err := j.Read("stdout", 6, 100)
	if err != nil || r.Data != "world" || r.Offset != 6 || r.NextOffset != 11 || r.Total != 11 || r.Gap {
		t.Fatalf("%+v %v", r, err)
	}
	r, _ = j.Read("stdout", 0, 5)
	if r.Data != "hello" || r.NextOffset != 5 {
		t.Fatalf("%+v", r)
	}
	r, _ = j.Read("stderr", 0, 100)
	if r.Data != "oops" {
		t.Fatalf("%+v", r)
	}
	if r, _ = j.Read("stdout", 11, 10); r.Data != "" {
		t.Fatalf("read at end: %+v", r)
	}
	if _, err := j.Read("stdin", 0, 1); Code(err) != "bad_request" {
		t.Fatalf("%v", err)
	}
	if _, err := j.Read("stdout", -1, 1); err == nil {
		t.Fatal("negative offset accepted")
	}
	res, err := j.Wait()
	if err != nil || res.ExitCode == nil || *res.ExitCode != 4 || res.Stdout != "hello world" {
		t.Fatalf("%+v %v", res, err)
	}
}

func TestSpecJobHeadTailGap(t *testing.T) {
	// 3000 bytes with a 1000-byte cap per head and tail: the middle 1000 bytes are dropped.
	j, err := StartJob(context.Background(), ExecRequest{Command: "i=0; while [ $i -lt 30 ]; do printf '%0100d' $i; i=$((i+1)); done", TimeoutS: 10, MaxOutput: 1000})
	if err != nil {
		t.Fatal(err)
	}
	specWaitDone(t, j, 10*time.Second)
	sn := j.Snapshot()
	if sn.StdoutTotal != 3000 || !sn.Truncated {
		t.Fatalf("%+v", sn)
	}
	r, _ := j.Read("stdout", 0, 100000)
	if r.Offset != 0 || r.Gap && r.NextOffset > 1000 {
		t.Fatalf("head read %+v", r)
	}
	r, _ = j.Read("stdout", 1500, 100000)
	if !r.Gap || r.Offset <= 1500 || r.Offset >= 3000 || r.NextOffset != 3000 || r.Total != 3000 {
		t.Fatalf("middle read must report a gap and move to the tail: %+v", r)
	}
	if !strings.HasSuffix(r.Data, strings.Repeat("0", 98)+"29") {
		t.Fatalf("tail data wrong: %q", r.Data[len(r.Data)-20:])
	}
}

func TestSpecJobUTF8Boundary(t *testing.T) {
	j, err := StartJob(context.Background(), ExecRequest{Command: "printf '\\303\\251\\303\\251\\303\\251'", TimeoutS: 10, MaxOutput: 1 << 20}) // three e-acute, 6 bytes
	if err != nil {
		t.Fatal(err)
	}
	specWaitDone(t, j, 10*time.Second)
	off, got := int64(0), ""
	for i := 0; i < 10; i++ {
		r, _ := j.Read("stdout", off, 3) // odd page size splits runes
		if !utf8.ValidString(r.Data) {
			t.Fatalf("page %d is not valid UTF-8: %q", i, r.Data)
		}
		got += r.Data
		if r.NextOffset >= r.Total {
			break
		}
		if r.NextOffset <= off {
			t.Fatalf("no progress: %+v", r)
		}
		off = r.NextOffset
	}
	if got != "ééé" {
		t.Fatalf("got %q", got)
	}
}

func TestSpecJobTimeoutKillsTree(t *testing.T) {
	j, err := StartJob(context.Background(), ExecRequest{Command: "sleep 30 & sleep 30; wait", TimeoutS: 1, MaxOutput: 1000})
	if err != nil {
		t.Fatal(err)
	}
	specWaitDone(t, j, 10*time.Second)
	sn := j.Snapshot()
	if sn.State != JobTimedOut || sn.DurationMs < 900 || sn.DurationMs > 8000 {
		t.Fatalf("%+v", sn)
	}
	if res, err := j.Wait(); err != nil || !res.TimedOut {
		t.Fatalf("%+v %v", res, err)
	}
}

func TestSpecJobKillIdempotentWithReason(t *testing.T) {
	j, err := StartJob(context.Background(), ExecRequest{Command: "echo started; sleep 60", TimeoutS: 100, MaxOutput: 1000})
	if err != nil {
		t.Fatal(err)
	}
	if sn := j.Snapshot(); sn.State != JobRunning {
		t.Fatalf("%+v", sn)
	}
	j.Kill("owner_left")
	j.Kill("something else")
	specWaitDone(t, j, 10*time.Second)
	sn := j.Snapshot()
	if sn.State != JobKilled || sn.Reason != "owner_left" {
		t.Fatalf("%+v", sn)
	}
	j.Kill("late") // after the end: stays as it ended
	if sn2 := j.Snapshot(); sn2.State != JobKilled || sn2.Reason != "owner_left" {
		t.Fatalf("%+v", sn2)
	}
}

func TestSpecJobKillAfterNormalExitKeepsExited(t *testing.T) {
	j, err := StartJob(context.Background(), ExecRequest{Command: "true", TimeoutS: 10, MaxOutput: 1000})
	if err != nil {
		t.Fatal(err)
	}
	specWaitDone(t, j, 10*time.Second)
	j.Kill("x")
	if sn := j.Snapshot(); sn.State != JobExited {
		t.Fatalf("%+v", sn)
	}
}

func TestSpecJobCtxCancelEndsJob(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	j, err := StartJob(ctx, ExecRequest{Command: "sleep 60", TimeoutS: 100, MaxOutput: 1000})
	if err != nil {
		t.Fatal(err)
	}
	time.Sleep(100 * time.Millisecond)
	cancel()
	specWaitDone(t, j, 10*time.Second)
	if sn := j.Snapshot(); sn.State == JobRunning {
		t.Fatalf("%+v", sn)
	}
	if _, err := j.Wait(); Code(err) != "session_ended" {
		t.Fatalf("want session_ended, got %v", err)
	}
}

func TestSpecJobTimeoutBounds(t *testing.T) {
	for _, ok := range []int{1, 7200} {
		j, err := StartJob(context.Background(), ExecRequest{Command: "true", TimeoutS: ok})
		if err != nil {
			t.Fatalf("timeout %d: %v", ok, err)
		}
		specWaitDone(t, j, 10*time.Second)
	}
	// the sync Exec keeps its 600 s clamp
	r := ExecRequest{Command: "x", TimeoutS: 7200}
	if err := r.Normalize(); err != nil || r.TimeoutS != MaxExecTimeoutS || MaxExecTimeoutS != 600 {
		t.Fatalf("%+v %v", r, err)
	}
	if MaxJobTimeoutS != 7200 {
		t.Fatal(MaxJobTimeoutS)
	}
	if _, err := StartJob(context.Background(), ExecRequest{Command: "", TimeoutS: 5}); Code(err) != "bad_request" {
		t.Fatalf("%v", err)
	}
}

func TestSpecSyncExecStillWorks(t *testing.T) {
	res, err := Exec(context.Background(), ExecRequest{Command: "echo hi; exit 2", TimeoutS: 10})
	if err != nil || res.ExitCode == nil || *res.ExitCode != 2 || strings.TrimSpace(res.Stdout) != "hi" {
		t.Fatalf("%+v %v", res, err)
	}
}
