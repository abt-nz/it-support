// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package crashlog

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestPath(t *testing.T) {
	if Path("") != "" {
		t.Fatal("empty dir must give an empty path")
	}
	if got := Path("d"); got != filepath.Join("d", FileName) {
		t.Fatalf("got %q", got)
	}
}

func TestOpenTruncatesOnlyWhenOver(t *testing.T) {
	p := filepath.Join(t.TempDir(), FileName)
	if err := os.WriteFile(p, []byte("0123456789"), 0o600); err != nil {
		t.Fatal(err)
	}
	f, err := open(p, 10) // exactly max: kept, appended to
	if err != nil {
		t.Fatal(err)
	}
	_, _ = f.WriteString("ab")
	_ = f.Close()
	if b, _ := os.ReadFile(p); string(b) != "0123456789ab" {
		t.Fatalf("append lost: %q", b)
	}
	f, err = open(p, 10) // now over max: emptied
	if err != nil {
		t.Fatal(err)
	}
	_ = f.Close()
	if st, _ := os.Stat(p); st.Size() != 0 {
		t.Fatalf("not truncated: %d", st.Size())
	}
}

func TestTail(t *testing.T) {
	p := filepath.Join(t.TempDir(), "c.log")
	_ = os.WriteFile(p, []byte("hello\nworld\n"), 0o600)
	if got, _ := Tail(p, 6); got != "world" {
		t.Fatalf("got %q", got)
	}
	if got, _ := Tail(p, 100); got != "hello\nworld" {
		t.Fatalf("short file: %q", got)
	}
	if _, err := Tail(filepath.Join(t.TempDir(), "none"), 5); err == nil {
		t.Fatal("missing file must error")
	}
}

func write(t *testing.T, p, text string) {
	t.Helper()
	f, err := os.OpenFile(p, os.O_WRONLY|os.O_CREATE|os.O_APPEND, 0o600)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	_, _ = f.WriteString(text)
}

func TestDescribe(t *testing.T) {
	p := filepath.Join(t.TempDir(), FileName)
	now := time.Unix(1700000000, 0)
	if got := Describe("", 1, Snapshot{}); got != "" {
		t.Fatalf("no path: %q", got)
	}
	before := Stat(p)
	if got := Describe(p, 1, before); got != "" {
		t.Fatalf("missing file: %q", got)
	}
	// helper 10 started, helper 20 started and crashed
	write(t, p, header(10, now))
	write(t, p, header(20, now))
	write(t, p, "fatal error: boom\n")
	if got := Describe(p, 20, before); !strings.Contains(got, p) || !strings.Contains(got, "fatal error: boom") {
		t.Fatalf("own trace: %q", got)
	}
	if strings.Contains(Describe(p, 20, before), "--- helper") {
		t.Fatal("the header must not be quoted")
	}
	if got := Describe(p, 10, before); got != "" {
		t.Fatalf("helper 10 must not get helper 20's trace: %q", got)
	}
	if got := Describe(p, 20, Stat(p)); got != "" {
		t.Fatalf("unchanged since spawn: %q", got)
	}
}

func TestDescribeHeaderOnlyIsSilent(t *testing.T) {
	p := filepath.Join(t.TempDir(), FileName)
	before := Stat(p)
	write(t, p, header(7, time.Now()))
	if got := Describe(p, 7, before); got != "" {
		t.Fatalf("a clean start left a trace: %q", got)
	}
}

func TestDescribeCapsTail(t *testing.T) {
	p := filepath.Join(t.TempDir(), FileName)
	before := Stat(p)
	write(t, p, header(7, time.Now())+strings.Repeat("x", 5000)+"END")
	got := Describe(p, 7, before)
	if !strings.HasSuffix(got, "END") || len(got) > TailBytes+len(p)+50 {
		t.Fatalf("tail not capped: %d bytes", len(got))
	}
}

func TestInstallWritesHeader(t *testing.T) {
	p := filepath.Join(t.TempDir(), FileName)
	if err := Install(p); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { resetCrashOutput() })
	b, _ := os.ReadFile(p)
	if !strings.HasPrefix(string(b), fmt.Sprintf("%s%d start=", headerPrefix, os.Getpid())) {
		t.Fatalf("no header: %q", b)
	}
}

func TestInstallWritesCrashOutputHandle(t *testing.T) {
	// SetCrashOutput is process-global: reset it to nil afterwards.
	p := filepath.Join(t.TempDir(), FileName)
	if err := Install(p); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { resetCrashOutput() })
	if _, err := os.Stat(p); err != nil {
		t.Fatal(err)
	}
}
