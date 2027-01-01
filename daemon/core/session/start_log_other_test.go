//go:build !windows

// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"fmt"
	"os/exec"
	"strings"
	"syscall"
	"testing"
)

// A start that really fails, through exec and job_start: the system refuses an argument with a NUL byte, which
// the request checks let through.

const (
	commandMarker = "zq7vkcommand"
	unstartable   = "echo " + commandMarker + "\x00"
	notStarted    = "command not started"
)

// startLog is a log whose lines never hold the command, and that ends with exactly *want start lines.
func startLog(t *testing.T, want *int) *logLines {
	t.Helper()
	log := newLogLines(t)
	// registered before the manager's Close, so it runs after it
	t.Cleanup(func() {
		for _, s := range log.all() {
			if strings.Contains(s, commandMarker) {
				t.Errorf("a log line holds the command text: %q", s)
			}
		}
		if got := log.with(notStarted); len(got) != *want {
			t.Errorf("start lines = %q, want %d", got, *want)
		}
	})
	return log
}

// startReply is what the relay was told before this log line existed: the code and the system's own text.
func startReply(t *testing.T) string {
	t.Helper()
	err := exec.Command("/bin/sh", "-c", unstartable).Start()
	if err == nil {
		t.Fatal("a command with a NUL byte started")
	}
	return "exec_error: " + err.Error()
}

func startLineWant(kind, runAs string) string {
	return fmt.Sprintf("session s_1: command not started: kind=%s step=create program=sh run_as=%s win_session=0 errno=%d",
		kind, runAs, int(syscall.EINVAL))
}

func TestLogOfAnExecThatDidNotStart(t *testing.T) {
	want := 0
	log := startLog(t, &want)
	up := newFakeUp()
	l := &fakeLauncher{scripts: []script{granted}}
	m := New(up, l, testTimeouts, log.logf)
	t.Cleanup(m.Close)
	activate(t, m, up, l, "s_1")
	reply := startReply(t)

	for _, tc := range []struct{ id, shell, runAs, logged string }{
		{"e1", "powershell", "", "system"},
		{"e2", "cmd", "system", "system"},
		{"e3", "powershell", "user", "user"},
		{"e4", "cmd", "user", "user"},
	} {
		m.OnMessage(msg(t, map[string]any{"t": "exec", "id": tc.id, "session_id": "s_1", "shell": tc.shell,
			"run_as": tc.runAs, "command": unstartable, "timeout_s": 10}))
		if r := up.waitRes(t, tc.id); r["ok"] != false || r["error"] != reply {
			t.Fatalf("%s: exec = %v, want error %q", tc.id, r, reply)
		}
		want++
		if got := log.waitWith(t, notStarted, want); got != startLineWant("exec", tc.logged) {
			t.Fatalf("%s: log line = %q, want %q", tc.id, got, startLineWant("exec", tc.logged))
		}
	}
}

// More failed starts than a session may run jobs, sent without waiting: one line each and no slot stays taken.
func TestLogOfJobsThatDidNotStart(t *testing.T) {
	want := 0
	log := startLog(t, &want)
	up := newFakeUp()
	l := &fakeLauncher{scripts: []script{granted}}
	m := New(up, l, testTimeouts, log.logf)
	t.Cleanup(m.Close)
	activeMulti(t, m, up, l, "s_1")
	reply := startReply(t)

	jobs := []string{j1, j2, j3, j4, j5, j1}
	for i, jid := range jobs {
		jobStartMsg(t, m, fmt.Sprintf("f%d", i), "s_1", jid, "p1", unstartable, 30)
	}
	for i := range jobs {
		id := fmt.Sprintf("f%d", i)
		if r := up.waitRes(t, id); r["ok"] != false || r["error"] != reply {
			t.Fatalf("%s: job_start = %v, want error %q", id, r, reply)
		}
	}
	want = len(jobs)
	log.waitWith(t, notStarted, want)
	for _, got := range log.with(notStarted) {
		if got != startLineWant("job", "user") {
			t.Errorf("log line = %q, want %q", got, startLineWant("job", "user"))
		}
	}
}

// A quick-support PC runs the command as the process itself, which the line calls "user".
func TestLogOfAQuickExecThatDidNotStart(t *testing.T) {
	want := 0
	log := startLog(t, &want)
	up := newFakeUp()
	l := &fakeLauncher{scripts: []script{grantedNoPrompt}}
	m := New(up, l, testTimeouts, log.logf)
	t.Cleanup(m.Close)
	el := &endLog{}
	m.SetQuick(el.add)
	startQuick(t, m, up, "r1", "s_1")

	m.OnMessage(msg(t, map[string]any{"t": "exec", "id": "e1", "session_id": "s_1", "command": unstartable, "timeout_s": 10}))
	if r := up.waitRes(t, "e1"); r["ok"] != false || r["error"] != startReply(t) {
		t.Fatalf("exec = %v", r)
	}
	want = 1
	if got := log.waitWith(t, notStarted, 1); got != startLineWant("exec", "user") {
		t.Fatalf("log line = %q, want %q", got, startLineWant("exec", "user"))
	}
}
