// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package ops

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"

	"golang.org/x/sys/windows"
)

// ownSession is the Windows session of the test process, where a command with its own token is meant to run.
func ownSession(t *testing.T) uint32 {
	t.Helper()
	var sid uint32
	if err := windows.ProcessIdToSessionId(windows.GetCurrentProcessId(), &sid); err != nil {
		t.Fatal(err)
	}
	return sid
}

// startError is the error of a command that must not start.
func startError(t *testing.T, req ExecRequest) *Error {
	t.Helper()
	_, err := Exec(context.Background(), req)
	var e *Error
	if !errors.As(err, &e) {
		t.Fatalf("error = %#v, want an *Error", err)
	}
	return e
}

// createFailure checks a start that CreateProcess failed and returns what it says.
func createFailure(t *testing.T, e *Error) StartFailure {
	t.Helper()
	if e.Start == nil || e.Start.Step != "create" {
		t.Fatalf("error = %v, start = %+v, want step create", e, e.Start)
	}
	if e.Errno == 0 {
		t.Fatalf("no error number with %v", e)
	}
	if want := "start: " + e.Errno.Error(); e.Code != "exec_error" || e.Msg != want {
		t.Fatalf("code %q msg %q, want exec_error %q", e.Code, e.Msg, want)
	}
	return *e.Start
}

// setDACL replaces the access list of path.
func setDACL(t *testing.T, path, sddl string) {
	t.Helper()
	sd, err := windows.SecurityDescriptorFromString(sddl)
	if err != nil {
		t.Fatal(err)
	}
	dacl, _, err := sd.DACL()
	if err != nil {
		t.Fatal(err)
	}
	if err := windows.SetNamedSecurityInfo(path, windows.SE_FILE_OBJECT,
		windows.DACL_SECURITY_INFORMATION|windows.PROTECTED_DACL_SECURITY_INFORMATION, nil, nil, dacl, nil); err != nil {
		t.Fatal(err)
	}
}

// denyExecute leaves everybody only the right to read path.
func denyExecute(t *testing.T, path string) {
	t.Helper()
	setDACL(t, path, "D:P(A;;FR;;;WD)")
	t.Cleanup(func() { setDACL(t, path, "D:P(A;;FA;;;WD)") })
}

func plainFile(t *testing.T, path string) string {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte("not a program"), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestWindowsImageCheck(t *testing.T) {
	if got := imageCheck(system32("cmd.exe")); got != "ok" {
		t.Errorf("cmd.exe: %q, want ok", got)
	}
	if got := imageCheck(filepath.Join(t.TempDir(), "missing.exe")); got != "errno=2" {
		t.Errorf("missing file: %q, want errno=2", got)
	}
	denied := plainFile(t, filepath.Join(t.TempDir(), "denied.exe"))
	denyExecute(t, denied)
	if got := imageCheck(denied); got != "errno=5" {
		t.Errorf("no right to execute: %q, want errno=5", got)
	}
}

// The check shares reading, writing and deleting, and keeps no handle.
func TestWindowsImageCheckSharesAndCloses(t *testing.T) {
	path := plainFile(t, filepath.Join(t.TempDir(), "held.exe"))
	name, err := windows.UTF16PtrFromString(path)
	if err != nil {
		t.Fatal(err)
	}
	const all = windows.FILE_SHARE_READ | windows.FILE_SHARE_WRITE | windows.FILE_SHARE_DELETE
	held, err := windows.CreateFile(name, windows.GENERIC_READ|windows.GENERIC_WRITE|windows.DELETE, all, nil,
		windows.OPEN_EXISTING, 0, 0)
	if err != nil {
		t.Fatal(err)
	}
	got := imageCheck(path)
	_ = windows.CloseHandle(held)
	if got != "ok" {
		t.Errorf("a file open for writing and deleting: %q, want ok", got)
	}
	alone, err := windows.CreateFile(name, windows.GENERIC_READ, 0, nil, windows.OPEN_EXISTING, 0, 0)
	if err != nil {
		t.Fatalf("the file is still open after the check: %v", err)
	}
	_ = windows.CloseHandle(alone)
}

// A command line over 32767 characters, from a command the request checks allow, makes CreateProcess fail.
func TestWindowsFailedStartSaysWhatWasNotStarted(t *testing.T) {
	long := strings.Repeat("a", 32<<10)
	own := ownSession(t)
	for _, tc := range []struct {
		req            ExecRequest
		program, runAs string
	}{
		{ExecRequest{Command: long}, "powershell.exe", "system"},
		{ExecRequest{Command: long, Shell: "cmd", RunAs: "system"}, "cmd.exe", "system"},
		{ExecRequest{Command: long, RunAs: "user", Self: true}, "powershell.exe", "user"},
		{ExecRequest{Command: long, Shell: "cmd", RunAs: "system", Self: true}, "cmd.exe", "user"},
	} {
		got := createFailure(t, startError(t, tc.req))
		if want := (StartFailure{Step: "create", Program: tc.program, RunAs: tc.runAs, WinSession: own}); got != want {
			t.Errorf("%s %s self=%v: start = %+v, want %+v", tc.req.Shell, tc.req.RunAs, tc.req.Self, got, want)
		}
	}
}

// The shells are taken from SystemRoot, so a folder of the test's own decides what CreateProcess finds there.
func TestWindowsImageIsCheckedOnlyAfterAccessDenied(t *testing.T) {
	own := ownSession(t)
	root := t.TempDir()
	cmdExe := filepath.Join(root, "System32", "cmd.exe")
	if err := os.MkdirAll(filepath.Dir(cmdExe), 0o700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("SystemRoot", root)
	req := ExecRequest{Shell: "cmd", Command: "echo x"}
	want := StartFailure{Step: "create", Program: "cmd.exe", RunAs: "system", WinSession: own}

	// no such file: another error than access denied, so no check
	e := startError(t, req)
	if got := createFailure(t, e); got != want || e.Errno != syscall.Errno(windows.ERROR_FILE_NOT_FOUND) {
		t.Fatalf("missing shell: start = %+v errno=%d, want %+v errno=2", got, e.Errno, want)
	}

	plainFile(t, cmdExe)
	denyExecute(t, cmdExe)
	e = startError(t, req)
	want.Image = "errno=5"
	if got := createFailure(t, e); got != want || e.Errno != syscall.Errno(windows.ERROR_ACCESS_DENIED) {
		t.Fatalf("no right to execute: start = %+v errno=%d, want %+v errno=5", got, e.Errno, want)
	}
}

// WTSQueryUserToken fails for a session that does not exist: the reply stays no_user, the log gets the reason.
func TestWindowsFailedUserTokenIsAStartFailure(t *testing.T) {
	const noSuchSession = 4000
	e := startError(t, ExecRequest{Command: "echo x", RunAs: "user", WinSession: noSuchSession})
	if e.Code != "no_user" || e.Msg != "nobody is logged on to the active session" {
		t.Fatalf("code %q msg %q", e.Code, e.Msg)
	}
	want := StartFailure{Step: "token", Program: "powershell.exe", RunAs: "user", WinSession: noSuchSession}
	if e.Start == nil || *e.Start != want || e.Errno == 0 {
		t.Fatalf("start = %+v errno=%d, want %+v and a number", e.Start, e.Errno, want)
	}
}

// With no session named, the one that was resolved is reported. What a test machine has differs: with no
// interactive session this is a refusal, not a Windows failure; with one, an account that may not take its
// token fails at that step; LocalSystem starts the command.
func TestWindowsUserStartWithoutANamedSession(t *testing.T) {
	sid, present := ActiveSessionID()
	_, err := Exec(context.Background(), ExecRequest{Command: "exit 0", RunAs: "user"})
	var e *Error
	switch {
	case !present:
		if !errors.As(err, &e) || e.Code != "no_user" || e.Start != nil || e.Errno != 0 {
			t.Fatalf("no interactive session: error = %#v", err)
		}
	case err != nil:
		if !errors.As(err, &e) || e.Start == nil || e.Start.Step != "token" || e.Start.WinSession != sid || e.Errno == 0 {
			t.Fatalf("session %d: error = %#v", sid, err)
		}
	}
}

func TestWindowsRefusedCommandIsNoStartFailure(t *testing.T) {
	e := startError(t, ExecRequest{Shell: "cmd", Command: "echo a\x00"})
	if e.Code != "bad_request" || e.Msg != "command contains a NUL character" || e.Start != nil {
		t.Fatalf("error = %#v", e)
	}
}
