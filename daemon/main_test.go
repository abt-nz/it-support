// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package main

import (
	"errors"
	"os"
	"runtime"
	"strings"
	"testing"

	"github.com/abt-nz/it-support/daemon/core/quick"
)

// calls records which mode runMode picked and which collaborators it touched.
type calls struct {
	readTrailer, runQuick, daemon int
	quickTrailer                  *quick.Trailer
}

func (c *calls) run(isService bool, trailer *quick.Trailer, trailerErr error) int {
	return runMode("state", false,
		func() bool { return isService },
		func(string) (*quick.Trailer, error) { c.readTrailer++; return trailer, trailerErr },
		func(t *quick.Trailer, _ bool) int { c.runQuick++; c.quickTrailer = t; return 11 },
		func(string, bool) int { c.daemon++; return 22 })
}

var someTrailer = &quick.Trailer{EnrollURL: "https://x/support", Ticket: "t", ProjectNum: "1", Operator: "Op"}

func TestServiceModeAlwaysWinsOverATrailer(t *testing.T) {
	var c calls
	if rc := c.run(true, someTrailer, nil); rc != 22 {
		t.Fatalf("rc=%d, want the daemon's", rc)
	}
	if c.runQuick != 0 || c.daemon != 1 {
		t.Fatalf("quick=%d daemon=%d", c.runQuick, c.daemon)
	}
	if c.readTrailer != 0 {
		t.Fatalf("the exe's tail was read under the SCM (%d times): an installed exe must not even look", c.readTrailer)
	}
}

func TestServiceModeWinsEvenWithAMalformedTrailer(t *testing.T) {
	var c calls
	if rc := c.run(true, nil, errors.New("bad")); rc != 22 || c.daemon != 1 || c.runQuick != 0 {
		t.Fatalf("rc=%d %+v", rc, c)
	}
}

func TestTrailerSelectsQuickMode(t *testing.T) {
	var c calls
	if rc := c.run(false, someTrailer, nil); rc != 11 {
		t.Fatalf("rc=%d", rc)
	}
	if c.daemon != 0 || c.runQuick != 1 || c.quickTrailer != someTrailer {
		t.Fatalf("%+v", c)
	}
}

func TestNoTrailerFallsBackToTheForegroundDaemon(t *testing.T) {
	var c calls
	if rc := c.run(false, nil, nil); rc != 22 || c.daemon != 1 || c.runQuick != 0 {
		t.Fatalf("rc=%d %+v", rc, c)
	}
}

func TestMalformedTrailerIsAnErrorNotADaemonStart(t *testing.T) {
	var c calls
	if rc := c.run(false, nil, errors.New("quick: malformed trailer")); rc != 2 {
		t.Fatalf("rc=%d, want 2", rc)
	}
	if c.daemon != 0 || c.runQuick != 0 {
		t.Fatalf("a daemon (writes a state dir) or quick run started on a malformed trailer: %+v", c)
	}
}

func TestTrayModeNeedsAPipeAndNeverRunsQuickOrDaemon(t *testing.T) {
	// --tray is a CLI mode like --helper: it is decided before the service / quick / daemon choice.
	if rc := run([]string{"--tray"}); rc != 2 {
		t.Fatalf("--tray without --pipe: rc=%d, want 2", rc)
	}
	if rc := run([]string{"--helper"}); rc != 2 {
		t.Fatalf("--helper without --pipe: rc=%d, want 2", rc)
	}
}

// --session-windows is a mode of its own: it runs neither the daemon nor quick support, and off Windows it is an
// error.
func TestSessionWindowsMode(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("on Windows the mode shows windows: the helper package tests it")
	}
	state := t.TempDir()
	said, err := os.CreateTemp(t.TempDir(), "stderr")
	if err != nil {
		t.Fatal(err)
	}
	defer said.Close()
	stdout, stderr := os.Stdout, os.Stderr
	t.Cleanup(func() { os.Stdout, os.Stderr = stdout, stderr })
	os.Stderr = said
	rc := run([]string{"--session-windows", "--state-dir", state})
	os.Stdout, os.Stderr = stdout, stderr

	text, err := os.ReadFile(said.Name())
	if err != nil {
		t.Fatal(err)
	}
	if rc == 0 || !strings.Contains(string(text), "session windows:") || !strings.Contains(string(text), "only on Windows") {
		t.Errorf("rc = %d, said %q", rc, text)
	}
	if left, err := os.ReadDir(state); err != nil || len(left) != 0 {
		t.Errorf("the state directory holds %v (%v): another mode ran", left, err)
	}
}
