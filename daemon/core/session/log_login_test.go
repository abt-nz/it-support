// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"strings"
	"testing"

	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// The service log names a PC user's Windows session, never their login. The operator's name stays in it.

// A login that cannot occur by accident in any other text.
const (
	logName  = "zq7vkxlogin"
	logLogin = `QZDOM\` + logName
)

// loginFreeLog captures the service log and fails the test if any line of it, up to the end of the manager's
// Close, holds the login. Call it before t.Cleanup(m.Close): cleanups run last-in first-out.
func loginFreeLog(t *testing.T) *logLines {
	t.Helper()
	log := newLogLines(t)
	t.Cleanup(func() {
		// the bare name also catches DOMAIN\name, plain or escaped by %q
		for _, s := range log.all() {
			if strings.Contains(strings.ToLower(s), logName) {
				t.Errorf("a log line holds the user's login: %q", s)
			}
		}
	})
	return log
}

func TestLogOfAPinnedStartHasTheWindowsSessionNotTheLogin(t *testing.T) {
	up := newFakeUp()
	users := rdsUsers()
	for i := range users {
		if users[i].WinSession == 18 {
			users[i].Login = logLogin
		}
	}
	l := &fakeTL{fakeLauncher: &fakeLauncher{scripts: []script{granted}}, users: users, defWin: 9, defOK: true, gone: map[uint32]bool{}}
	log := loginFreeLog(t)
	m := New(up, l, testTimeouts, log.logf)
	t.Cleanup(m.Close)

	startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
	res := up.waitRes(t, "r1")
	// the manager did know the login: it is what the relay is told
	if tg := resTarget(t, res); tg["login"] != logLogin {
		t.Fatalf("res.target = %v", tg)
	}
	log.waitWith(t, "session s_1: pinned to Windows session 18", 1)
	if start := log.waitWith(t, "session s_1: start mode=", 1); !strings.Contains(start, `operator="Ivan Petrov"`) {
		t.Fatalf("the start line lost the operator's name: %q", start)
	}
}

func TestLogOfASignInAtTheLogonScreenHasTheWindowsSessionNotTheLogin(t *testing.T) {
	up := newFakeUp()
	tl := &fakeTL{fakeLauncher: &fakeLauncher{scripts: []script{grantedNoPrompt}}, gone: map[uint32]bool{}, tokens: map[uint32]string{}}
	l := &fakeConsoleTL{fakeTL: tl, console: 3, consoleOK: true}
	log := loginFreeLog(t)
	m := New(up, l, logonTimeouts(), log.logf)
	t.Cleanup(m.Close)

	l.setUsers()
	startLogon(t, m, "r1", "s_1", "no_prompt", nil)
	up.waitRes(t, "r1")
	waitTarget(t, up, 3, "logon")
	m.SessionEvent(EvLogon, 3)
	l.setUsers(lw(3, "1001", logLogin, winusers.StateActive, false))
	tg := waitTarget(t, up, 3, "desktop")
	if tt, _ := tg["target"].(map[string]any); tt["login"] != logLogin {
		t.Fatalf("session_target = %v", tg)
	}
	log.waitWith(t, "session s_1: a user signed in to Windows session 3", 1)
}
