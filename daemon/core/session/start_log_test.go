// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"errors"
	"syscall"
	"testing"

	"github.com/abt-nz/it-support/daemon/core/ops"
)

// The service log line of a command the operating system did not start, made from the error alone.

func TestLogLineOfAFailedStart(t *testing.T) {
	// Text that an error's Msg may hold and the line must not: the command, the login, the SID, a profile path.
	const secret = `start: zq7command DESKTOP\zq7login S-1-5-21-1-2-3-1001 C:\Users\zq7login`
	cases := []struct {
		name, kind string
		err        *ops.Error
		want       string
	}{
		{"image checked", "exec",
			&ops.Error{Code: "exec_error", Msg: secret, Errno: syscall.Errno(5), Start: &ops.StartFailure{
				Step: "create", Program: "powershell.exe", RunAs: "user", WinSession: 1, Image: "ok"}},
			"session s_1: command not started: kind=exec step=create program=powershell.exe run_as=user win_session=1 errno=5 image=ok"},
		{"image not openable", "job",
			&ops.Error{Code: "exec_error", Msg: secret, Errno: syscall.Errno(5), Start: &ops.StartFailure{
				Step: "create", Program: "cmd.exe", RunAs: "system", WinSession: 0, Image: "errno=32"}},
			"session s_1: command not started: kind=job step=create program=cmd.exe run_as=system win_session=0 errno=5 image=errno=32"},
		{"image not checked", "exec",
			&ops.Error{Code: "no_user", Msg: secret, Errno: syscall.Errno(1314), Start: &ops.StartFailure{
				Step: "token", Program: "powershell.exe", RunAs: "user", WinSession: 3}},
			"session s_1: command not started: kind=exec step=token program=powershell.exe run_as=user win_session=3 errno=1314"},
		{"no error number", "job",
			&ops.Error{Code: "exec_error", Msg: secret, Start: &ops.StartFailure{
				Step: "resume", Program: "cmd.exe", RunAs: "system", WinSession: 2}},
			"session s_1: command not started: kind=job step=resume program=cmd.exe run_as=system win_session=2 errno=0"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			log := newLogLines(t)
			m := New(newFakeUp(), &fakeLauncher{}, testTimeouts, log.logf)
			t.Cleanup(m.Close)
			before := len(log.all())
			reply := tc.err.Error()

			m.logStartFailure(&sess{id: "s_1"}, tc.kind, tc.err)

			got := log.all()[before:]
			if len(got) != 1 || got[0] != tc.want {
				t.Fatalf("log = %q, want the one line %q", got, tc.want)
			}
			// what the relay is told is the code and Msg alone
			if want := tc.err.Code + ": " + secret; reply != want || tc.err.Error() != want {
				t.Fatalf("reply text = %q then %q, want %q", reply, tc.err.Error(), want)
			}
		})
	}
}

func TestNoStartLineWithoutAStartFailure(t *testing.T) {
	log := newLogLines(t)
	m := New(newFakeUp(), &fakeLauncher{}, testTimeouts, log.logf)
	t.Cleanup(m.Close)
	before := len(log.all())
	for _, err := range []error{
		&ops.Error{Code: "bad_request", Msg: "empty command"},
		&ops.Error{Code: "no_user", Msg: "no interactive session on this PC"},
		&ops.Error{Code: "exec_error", Msg: "x", Errno: syscall.Errno(5)}, // a number alone is no start failure
		errors.New("start: something else"),
	} {
		m.logStartFailure(&sess{id: "s_1"}, "exec", err)
		m.logStartFailure(&sess{id: "s_1"}, "job", err)
	}
	if got := log.all()[before:]; len(got) != 0 {
		t.Fatalf("logged %q", got)
	}
}
