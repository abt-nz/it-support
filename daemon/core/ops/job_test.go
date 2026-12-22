// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
	"unicode/utf8"
)

func waitDone(t *testing.T, j *Job, d time.Duration) {
	t.Helper()
	select {
	case <-j.Done():
	case <-time.After(d):
		t.Fatal("job did not finish")
	}
}

func TestJobNormalizeBounds(t *testing.T) {
	r := ExecRequest{Command: "x", TimeoutS: 99999}
	if err := r.normalize(MaxJobTimeoutS, DefaultJobTimeoutS); err != nil || r.TimeoutS != MaxJobTimeoutS {
		t.Fatalf("%+v %v", r, err)
	}
	r = ExecRequest{Command: "x"}
	if err := r.normalize(MaxJobTimeoutS, DefaultJobTimeoutS); err != nil || r.TimeoutS != DefaultJobTimeoutS {
		t.Fatalf("%+v %v", r, err)
	}
	r = ExecRequest{Command: "x", TimeoutS: 7200}
	if err := r.Normalize(); err != nil || r.TimeoutS != MaxExecTimeoutS {
		t.Fatalf("sync exec must stay capped at 600: %+v %v", r, err)
	}
}

func TestJobRunsReadsAndExits(t *testing.T) {
	j, err := StartJob(context.Background(), ExecRequest{Command: "echo out1; echo err1 >&2; sleep 0.3; echo out2; exit 7", TimeoutS: 10})
	if err != nil {
		t.Fatal(err)
	}
	if sn := j.Snapshot(); sn.State != JobRunning || sn.Pid <= 0 || sn.ExitCode != nil {
		t.Fatalf("running snapshot %+v", sn)
	}
	waitDone(t, j, 5*time.Second)
	sn := j.Snapshot()
	if sn.State != JobExited || sn.ExitCode == nil || *sn.ExitCode != 7 || sn.StdoutTotal != int64(len("out1\nout2\n")) || sn.Truncated {
		t.Fatalf("final snapshot %+v", sn)
	}
	r, err := j.Read("stdout", 0, 1000)
	if err != nil || r.Data != "out1\nout2\n" || r.NextOffset != 10 || r.Gap || r.Total != 10 {
		t.Fatalf("read %+v %v", r, err)
	}
	r, _ = j.Read("stdout", 5, 3)
	if r.Data != "out" || r.Offset != 5 || r.NextOffset != 8 {
		t.Fatalf("paged read %+v", r)
	}
	r, _ = j.Read("stdout", 99, 10)
	if r.Data != "" || r.NextOffset != 10 {
		t.Fatalf("read past end %+v", r)
	}
	if r, _ := j.Read("stderr", 0, 100); r.Data != "err1\n" {
		t.Fatalf("stderr %+v", r)
	}
	if _, err := j.Read("nope", 0, 1); Code(err) != "bad_request" {
		t.Fatalf("bad stream: %v", err)
	}
	if _, err := j.Read("stdout", -1, 1); Code(err) != "bad_request" {
		t.Fatalf("negative offset: %v", err)
	}
}

func TestJobHeadTailGap(t *testing.T) {
	// 100 numbered lines, head 20 bytes, tail 20 bytes
	j, err := StartJob(context.Background(), ExecRequest{Command: "i=0; while [ $i -lt 100 ]; do printf 'L%03d\\n' $i; i=$((i+1)); done", TimeoutS: 10, MaxOutput: 20})
	if err != nil {
		t.Fatal(err)
	}
	waitDone(t, j, 5*time.Second)
	sn := j.Snapshot()
	if sn.StdoutTotal != 500 || !sn.Truncated {
		t.Fatalf("%+v", sn)
	}
	r, _ := j.Read("stdout", 0, 1000)
	if r.Data != "L000\nL001\nL002\nL003\n" || r.Gap || r.NextOffset != 20 {
		t.Fatalf("head %+v", r)
	}
	r, _ = j.Read("stdout", 20, 1000)
	if !r.Gap || r.Offset != 480 || r.Data != "L096\nL097\nL098\nL099\n" || r.NextOffset != 500 || r.Total != 500 {
		t.Fatalf("gap read %+v", r)
	}
	// a read inside the tail is not a gap
	r, _ = j.Read("stdout", 490, 1000)
	if r.Gap || r.Data != "L098\nL099\n" {
		t.Fatalf("tail read %+v", r)
	}
}

func TestHeadTailRing(t *testing.T) {
	w := newHeadTail(4, 6)
	for _, s := range []string{"ab", "cdefg", "hi", "jklmnopqrstu", "v"} {
		_, _ = w.Write([]byte(s))
	}
	// stream: abcdefghijklmnopqrstuv (22 bytes): head abcd, tail pqrstuv's last 6 = "qrstuv"
	r := w.read(16, 100)
	if r.Data != "qrstuv" || r.Offset != 16 || r.NextOffset != 22 || r.Gap {
		t.Fatalf("%+v", r)
	}
	r = w.read(4, 100)
	if !r.Gap || r.Data != "qrstuv" || r.Offset != 16 {
		t.Fatalf("%+v", r)
	}
	r = w.read(18, 2)
	if r.Data != "st" || r.NextOffset != 20 || r.Gap {
		t.Fatalf("%+v", r)
	}
	// a write bigger than the ring in one go
	w = newHeadTail(2, 4)
	_, _ = w.Write([]byte("0123456789"))
	if r := w.read(2, 100); !r.Gap || r.Data != "6789" || r.Offset != 6 {
		t.Fatalf("%+v", r)
	}
}

func TestHeadTailUTF8Boundaries(t *testing.T) {
	// "я" is 2 bytes. Page of 3 bytes over "яяя" must not cut a rune and must make progress.
	w := newHeadTail(100, 0)
	_, _ = w.Write([]byte("яяя"))
	r := w.read(0, 3)
	if r.Data != "я" || r.NextOffset != 2 || !utf8.ValidString(r.Data) {
		t.Fatalf("%+v", r)
	}
	r = w.read(2, 3)
	if r.Data != "я" || r.NextOffset != 4 {
		t.Fatalf("%+v", r)
	}
	r = w.read(4, 3) // the last rune ends the stream
	if r.Data != "я" || r.NextOffset != 6 {
		t.Fatalf("%+v", r)
	}
	// a page smaller than one rune still returns something (no endless empty pages)
	if r := w.read(0, 1); r.Data == "" || r.NextOffset <= 0 {
		t.Fatalf("1-byte page made no progress: %+v", r)
	}
	// a gap landing inside a rune starts at the next rune boundary
	w = newHeadTail(2, 5)
	_, _ = w.Write([]byte("ab" + strings.Repeat("я", 6)))
	r = w.read(2, 100)
	if !r.Gap || !utf8.ValidString(r.Data) || r.Data == "" {
		t.Fatalf("%+v", r)
	}
}

func TestJobTimeoutKillsTree(t *testing.T) {
	start := time.Now()
	j, err := StartJob(context.Background(), ExecRequest{Command: "echo start; sleep 30 & sleep 30", TimeoutS: 1})
	if err != nil {
		t.Fatal(err)
	}
	waitDone(t, j, 8*time.Second)
	sn := j.Snapshot()
	if sn.State != JobTimedOut || sn.ExitCode != nil || time.Since(start) > 7*time.Second {
		t.Fatalf("%+v after %s", sn, time.Since(start))
	}
	r, _ := j.Read("stderr", 0, 1000)
	if !strings.Contains(r.Data, "timed out after 1 s") {
		t.Fatalf("timeout notice missing: %q", r.Data)
	}
}

func TestJobKillIsIdempotentAndKeepsTheReason(t *testing.T) {
	j, err := StartJob(context.Background(), ExecRequest{Command: "echo up; sleep 30", TimeoutS: 60})
	if err != nil {
		t.Fatal(err)
	}
	time.Sleep(100 * time.Millisecond)
	j.Kill("by_operator")
	j.Kill("other")
	waitDone(t, j, 5*time.Second)
	sn := j.Snapshot()
	if sn.State != JobKilled || sn.Reason != "by_operator" || sn.ExitCode != nil {
		t.Fatalf("%+v", sn)
	}
	j.Kill("late") // after the end: nothing changes
	if sn2 := j.Snapshot(); sn2.State != JobKilled || sn2.Reason != "by_operator" {
		t.Fatalf("%+v", sn2)
	}
}

func TestJobKillAfterNormalExitChangesNothing(t *testing.T) {
	j, err := StartJob(context.Background(), ExecRequest{Command: "exit 0", TimeoutS: 10})
	if err != nil {
		t.Fatal(err)
	}
	waitDone(t, j, 5*time.Second)
	j.Kill("late")
	if sn := j.Snapshot(); sn.State != JobExited || sn.Reason != "" {
		t.Fatalf("%+v", sn)
	}
}

func TestJobContextCancelKillsIt(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	j, err := StartJob(ctx, ExecRequest{Command: "sleep 30", TimeoutS: 60})
	if err != nil {
		t.Fatal(err)
	}
	time.Sleep(100 * time.Millisecond)
	cancel()
	waitDone(t, j, 5*time.Second)
	if sn := j.Snapshot(); sn.State != JobKilled || sn.Reason != "session_ended" {
		t.Fatalf("%+v", sn)
	}
}

func TestJobStatsUnsupportedOnLinux(t *testing.T) {
	j, err := StartJob(context.Background(), ExecRequest{Command: "exit 0", TimeoutS: 10})
	if err != nil {
		t.Fatal(err)
	}
	waitDone(t, j, 5*time.Second)
	if _, err := j.Stats(); err != ErrUnsupported {
		t.Fatalf("%v", err)
	}
}

func TestJobConcurrentReadWhileRunning(t *testing.T) {
	j, err := StartJob(context.Background(), ExecRequest{Command: "i=0; while [ $i -lt 200 ]; do echo line$i; i=$((i+1)); done", TimeoutS: 10, MaxOutput: 64})
	if err != nil {
		t.Fatal(err)
	}
	var wg sync.WaitGroup
	for k := 0; k < 4; k++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := 0; i < 50; i++ {
				_, _ = j.Read("stdout", int64(i), 16)
				_ = j.Snapshot()
			}
		}()
	}
	wg.Wait()
	waitDone(t, j, 5*time.Second)
}

func TestSyncExecStillCapsFirstBytesOnly(t *testing.T) {
	res, err := Exec(context.Background(), ExecRequest{Command: "printf 'abcdefghij'", MaxOutput: 4, TimeoutS: 10})
	if err != nil || res.Stdout != "abcd" || !res.Truncated {
		t.Fatalf("%+v %v", res, err)
	}
}

// clmStub is a command for the shell stub that prints what PowerShell would in
// Constrained Language Mode: the mark and stdout, then (after the wrapper's
// pause) stderr. A command cannot contain its own mark, so it prints files.
func clmStub(t *testing.T, tail string, stdout, stderr []byte) (command string) {
	t.Helper()
	dir := t.TempDir()
	outF, errF := filepath.Join(dir, "out"), filepath.Join(dir, "err")
	command = "cat '" + outF + "'; sleep 0.3; cat '" + errF + "' >&2" + tail
	for name, data := range map[string][]byte{outF: append([]byte(clmMark(command)+"\n"), stdout...), errF: stderr} {
		if err := os.WriteFile(name, data, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	return command
}

func clixmlError(msg []byte) []byte {
	b := append([]byte("#< CLIXML\r\n"+xmlOpen+`<S S="Error">`), msg...)
	return append(b, "_x000A_</S>"+xmlClose...)
}

func TestExecCLMOutputIsDecoded(t *testing.T) {
	injectOEM(t, cp866)
	cmd := clmStub(t, "; exit 5", toCP866("Привет\n"), clixmlError(toCP866("Ошибка")))
	res, err := Exec(context.Background(), ExecRequest{Command: cmd, TimeoutS: 10})
	if err != nil || res.ExitCode == nil || *res.ExitCode != 5 || res.Stdout != "Привет\n" || res.Stderr != "Ошибка\n" || res.Truncated {
		t.Fatalf("%+v %v", res, err)
	}
}

func TestJobCLMOffsetsCountDecodedText(t *testing.T) {
	injectOEM(t, cp866)
	const out, errText = "Привет, мир\n", "Ошибка\n"
	cmd := clmStub(t, "", toCP866(out), clixmlError(toCP866("Ошибка")))
	j, err := StartJob(context.Background(), ExecRequest{Command: cmd, TimeoutS: 10})
	if err != nil {
		t.Fatal(err)
	}
	waitDone(t, j, 8*time.Second)
	sn := j.Snapshot()
	if sn.StdoutTotal != int64(len(out)) || sn.StderrTotal != int64(len(errText)) || sn.Truncated {
		t.Fatalf("%+v", sn)
	}
	r, err := j.Read("stdout", 0, 1000)
	if err != nil || r.Data != out || r.NextOffset != int64(len(out)) || r.Total != int64(len(out)) || r.Gap {
		t.Fatalf("%+v %v", r, err)
	}
	off := int64(len("Привет"))
	r, _ = j.Read("stdout", off, 1000)
	if r.Data != ", мир\n" || r.Offset != off {
		t.Fatalf("%+v", r)
	}
	if r, _ := j.Read("stderr", 0, 1000); r.Data != errText {
		t.Fatalf("%+v", r)
	}
}

func TestCLMCapCountsDecodedBytes(t *testing.T) {
	injectOEM(t, cp866)
	// 15 bytes from the program, 30 after decoding
	cmd := clmStub(t, "", toCP866(strings.Repeat("я", 15)), nil)
	res, err := Exec(context.Background(), ExecRequest{Command: cmd, MaxOutput: 20, TimeoutS: 10})
	if err != nil || res.Stdout != strings.Repeat("я", 10) || !res.Truncated {
		t.Fatalf("%+v %v", res, err)
	}
	cmd = clmStub(t, "", toCP866(strings.Repeat("я", 100)), nil)
	j, err := StartJob(context.Background(), ExecRequest{Command: cmd, MaxOutput: 20, TimeoutS: 10})
	if err != nil {
		t.Fatal(err)
	}
	waitDone(t, j, 8*time.Second)
	if sn := j.Snapshot(); sn.StdoutTotal != 200 || !sn.Truncated {
		t.Fatalf("%+v", sn)
	}
	if r, _ := j.Read("stdout", 0, 1000); r.Data != strings.Repeat("я", 10) || r.NextOffset != 20 {
		t.Fatalf("head %+v", r)
	}
	if r, _ := j.Read("stdout", 20, 1000); !r.Gap || r.Offset != 180 || r.Data != strings.Repeat("я", 10) {
		t.Fatalf("tail %+v", r)
	}
}

// A program outside the killed group keeps the pipes open: what the decoder
// still holds (here a "<") must be written before the timeout notice.
func TestJobCLMHeldOutputComesBeforeTheTimeoutNotice(t *testing.T) {
	injectOEM(t, cp866)
	cmd := clmStub(t, "; setsid sleep 8 & sleep 30", toCP866("да\n"), append(toCP866("Ошибка "), '<'))
	j, err := StartJob(context.Background(), ExecRequest{Command: cmd, TimeoutS: 1})
	if err != nil {
		t.Fatal(err)
	}
	waitDone(t, j, 10*time.Second)
	if sn := j.Snapshot(); sn.State != JobTimedOut {
		t.Fatalf("%+v", sn)
	}
	r, _ := j.Read("stderr", 0, 1000)
	if !strings.HasPrefix(r.Data, "Ошибка <") || !strings.Contains(r.Data, "timed out after 1 s") {
		t.Fatalf("stderr %q", r.Data)
	}
	if r, _ := j.Read("stdout", 0, 1000); r.Data != "да\n" {
		t.Fatalf("stdout %q", r.Data)
	}
}

func TestExecHeldOutputIsFlushedWhenABackgroundProgramHoldsThePipes(t *testing.T) {
	injectOEM(t, cp866)
	// outside CLM: stdout that could still turn into the mark
	res, err := Exec(context.Background(), ExecRequest{Command: "printf '\\036sup'; setsid sleep 8 &", TimeoutS: 60})
	if err != nil || res.Stdout != "\x1esup" {
		t.Fatalf("%+v %v", res, err)
	}
	// in CLM: stderr that could still turn into CLIXML
	cmd := clmStub(t, "; setsid sleep 8 &", nil, []byte("a <"))
	res, err = Exec(context.Background(), ExecRequest{Command: cmd, TimeoutS: 60})
	if err != nil || res.Stdout != "" || res.Stderr != "a <" {
		t.Fatalf("%+v %v", res, err)
	}
}

func TestExecFullModeAndCmdShellAreNotDecoded(t *testing.T) {
	injectOEM(t, cp866)
	const raw = "\x80\x81\xff"
	res, err := Exec(context.Background(), ExecRequest{Command: "printf '\\200\\201\\377'; printf '\\200\\201\\377' >&2", TimeoutS: 10})
	if err != nil || res.Stdout != raw || res.Stderr != raw {
		t.Fatalf("%q %q %v", res.Stdout, res.Stderr, err)
	}
	// only PowerShell prints the mark: shell=cmd is not touched
	cmd := clmStub(t, "", []byte(raw), []byte(raw))
	res, err = Exec(context.Background(), ExecRequest{Shell: "cmd", Command: cmd, TimeoutS: 10})
	if err != nil || res.Stdout != clmMark(cmd)+"\n"+raw || res.Stderr != raw {
		t.Fatalf("%q %q %v", res.Stdout, res.Stderr, err)
	}
}
