//go:build !windows

// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"context"
	"errors"
	"os/exec"
	"syscall"
	"testing"
)

// The system refuses an argument with a NUL byte: a start that fails after every request check passed.
func TestFailedStartSaysWhatWasNotStarted(t *testing.T) {
	const command = "echo a\x00"
	cause := exec.Command("/bin/sh", "-c", command).Start()
	if cause == nil {
		t.Fatal("a command with a NUL byte started")
	}
	starts := map[string]func(ExecRequest) error{
		"exec": func(r ExecRequest) error { _, err := Exec(context.Background(), r); return err },
		"job":  func(r ExecRequest) error { _, err := StartJob(context.Background(), r); return err },
	}
	for name, start := range starts {
		for _, tc := range []struct {
			req   ExecRequest
			runAs string
		}{
			{ExecRequest{Command: command}, "system"},
			{ExecRequest{Command: command, Shell: "cmd", RunAs: "system"}, "system"},
			{ExecRequest{Command: command, RunAs: "user"}, "user"},
			{ExecRequest{Command: command, RunAs: "system", Self: true}, "user"},
		} {
			err := start(tc.req)
			var e *Error
			if !errors.As(err, &e) || e.Start == nil {
				t.Fatalf("%s %+v: error = %#v, want a start failure", name, tc.req, err)
			}
			if want := (StartFailure{Step: "create", Program: "sh", RunAs: tc.runAs}); *e.Start != want {
				t.Errorf("%s %+v: start = %+v, want %+v", name, tc.req, *e.Start, want)
			}
			if e.Errno != syscall.EINVAL {
				t.Errorf("%s: errno = %d, want %d", name, e.Errno, syscall.EINVAL)
			}
			if e.Code != "exec_error" || e.Msg != cause.Error() || e.Error() != "exec_error: "+cause.Error() {
				t.Errorf("%s: code %q msg %q text %q", name, e.Code, e.Msg, e.Error())
			}
		}
	}
}

func TestRefusedRequestIsNoStartFailure(t *testing.T) {
	for _, r := range []ExecRequest{{}, {Command: "echo", Shell: "bash"}, {Command: "echo", RunAs: "root"}} {
		_, err := Exec(context.Background(), r)
		var e *Error
		if !errors.As(err, &e) || e.Code != "bad_request" || e.Start != nil {
			t.Errorf("%+v: error = %#v", r, err)
		}
	}
}
