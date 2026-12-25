// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/google/uuid"
)

func TestExecNormalize(t *testing.T) {
	for _, bad := range []ExecRequest{{Shell: "bash", Command: "x"}, {RunAs: "admin", Command: "x"}, {}} {
		r := bad
		if err := r.Normalize(); Code(err) != "bad_request" {
			t.Fatalf("%+v: %v", bad, err)
		}
	}
	r := ExecRequest{Command: "x", TimeoutS: 9999, MaxOutput: 1 << 30}
	if err := r.Normalize(); err != nil || r.Shell != "powershell" || r.RunAs != "system" || r.TimeoutS != 600 || r.MaxOutput != MaxOutputBytes {
		t.Fatalf("%+v %v", r, err)
	}
}

func TestExecOutputCapAndExitCode(t *testing.T) {
	res, err := Exec(context.Background(), ExecRequest{Command: "head -c 5000 /dev/zero; echo err >&2; exit 3", MaxOutput: 1000, TimeoutS: 10})
	if err != nil {
		t.Fatal(err)
	}
	if res.ExitCode == nil || *res.ExitCode != 3 || len(res.Stdout) != 1000 || !res.Truncated || strings.TrimSpace(res.Stderr) != "err" {
		t.Fatalf("%+v", res)
	}
}

func TestExecTimeoutKillsTree(t *testing.T) {
	start := time.Now()
	res, err := Exec(context.Background(), ExecRequest{Command: "echo start; sleep 30 & sleep 30", TimeoutS: 1})
	if err != nil {
		t.Fatal(err)
	}
	if !res.TimedOut || res.ExitCode != nil || time.Since(start) > 6*time.Second || !strings.Contains(res.Stdout, "start") {
		t.Fatalf("%+v after %s", res, time.Since(start))
	}
}

// A background program that inherited stdout must not hold the answer open:
// the command's own exit plus outputGrace ends it, with the output so far.
func TestExecBackgroundChildDoesNotHoldTheAnswer(t *testing.T) {
	start := time.Now()
	res, err := Exec(context.Background(), ExecRequest{Command: "echo hi; sleep 30 &", TimeoutS: 60})
	if err != nil {
		t.Fatal(err)
	}
	if res.ExitCode == nil || *res.ExitCode != 0 || strings.TrimSpace(res.Stdout) != "hi" || time.Since(start) > outputGrace+3*time.Second {
		t.Fatalf("%+v after %s", res, time.Since(start))
	}
}

func TestExecCancelledBySessionEnd(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	go func() { time.Sleep(200 * time.Millisecond); cancel() }()
	if _, err := Exec(ctx, ExecRequest{Command: "sleep 30", TimeoutS: 60}); Code(err) != "session_ended" {
		t.Fatalf("%v", err)
	}
}

func sum(b []byte) string { h := sha256.Sum256(b); return hex.EncodeToString(h[:]) }

func TestUploadsRefuseBadInput(t *testing.T) {
	u := NewUploads()
	dir := t.TempDir()
	existing := filepath.Join(dir, "a.txt")
	_ = os.WriteFile(existing, []byte("x"), 0o600)
	cases := []struct {
		req  PutRequest
		code string
	}{
		{PutRequest{TransferID: uuid.NewString(), Path: "rel/path", Size: 1, SHA256: sum([]byte("x"))}, "bad_request"},
		{PutRequest{TransferID: uuid.NewString(), Path: existing, Size: 1, SHA256: sum([]byte("x"))}, "exists"},
		{PutRequest{TransferID: uuid.NewString(), Path: filepath.Join(dir, "b"), Size: MaxTransferBytes + 1, SHA256: sum(nil)}, "too_large"},
		{PutRequest{TransferID: "nope", Path: filepath.Join(dir, "b"), Size: 1, SHA256: sum(nil)}, "bad_request"},
		{PutRequest{TransferID: uuid.NewString(), Path: dir, Size: 1, SHA256: sum(nil), Overwrite: true}, "is_a_directory"},
	}
	for _, c := range cases {
		if err := u.Begin(context.Background(), c.req, func(string, error) {}); Code(err) != c.code {
			t.Fatalf("%+v: %v, want %s", c.req, err, c.code)
		}
	}
}

func TestUploadShaMismatchLeavesNothing(t *testing.T) {
	u := NewUploads()
	dir := t.TempDir()
	dest := filepath.Join(dir, "f.bin")
	tid := uuid.New()
	done := make(chan error, 1)
	if err := u.Begin(context.Background(), PutRequest{TransferID: tid.String(), Path: dest, Size: 3, SHA256: sum([]byte("abc"))}, func(_ string, err error) { done <- err }); err != nil {
		t.Fatal(err)
	}
	c, _ := link.EncodeChunk([16]byte(tid), 0, []byte("abd"), true)
	u.Feed(c)
	if err := <-done; Code(err) != "sha256_mismatch" {
		t.Fatal(err)
	}
	ents, _ := os.ReadDir(dir)
	if len(ents) != 0 {
		t.Fatalf("left %v", ents)
	}
}

func TestUploadZeroBytesAndCancel(t *testing.T) {
	u := NewUploads()
	dir := t.TempDir()
	tid := uuid.New()
	done := make(chan string, 1)
	dest := filepath.Join(dir, "empty")
	_ = u.Begin(context.Background(), PutRequest{TransferID: tid.String(), Path: dest, Size: 0, SHA256: sum(nil)}, func(p string, err error) {
		if err != nil {
			t.Error(err)
		}
		done <- p
	})
	c, _ := link.EncodeChunk([16]byte(tid), 0, nil, true)
	u.Feed(c)
	if p := <-done; p != dest {
		t.Fatal(p)
	}
	tid2 := uuid.New()
	errc := make(chan error, 1)
	_ = u.Begin(context.Background(), PutRequest{TransferID: tid2.String(), Path: filepath.Join(dir, "x"), Size: 10, SHA256: sum(nil)}, func(_ string, err error) { errc <- err })
	u.CancelAll()
	if err := <-errc; Code(err) != "session_ended" || u.Pending() != 0 {
		t.Fatal(err)
	}
}

func TestPrepareGetLimits(t *testing.T) {
	dir := t.TempDir()
	if _, _, _, err := PrepareGet(dir, 0); Code(err) != "not_a_file" {
		t.Fatal(err)
	}
	if _, _, _, err := PrepareGet(filepath.Join(dir, "missing"), 0); Code(err) != "not_found" {
		t.Fatal(err)
	}
	p := filepath.Join(dir, "f")
	_ = os.WriteFile(p, []byte("hello"), 0o600)
	if _, _, _, err := PrepareGet(p, 3); Code(err) != "too_large" {
		t.Fatal(err)
	}
	_, n, s, err := PrepareGet(p, 0)
	if err != nil || n != 5 || s != sum([]byte("hello")) {
		t.Fatal(n, s, err)
	}
}
