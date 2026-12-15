// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package svchost

import (
	"testing"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/session"
)

// The hello feature "logon_screen": listed only with "target_user" and only by a launcher that knows the console
// session (session.ConsoleLauncher); never by the quick EXE.

// cl is a ConsoleLauncher: tl plus the console's Windows session.
type cl struct{ tl }

func (l *cl) ConsoleSession() (uint32, bool) { return 9, true }

var _ session.ConsoleLauncher = (*cl)(nil)

func TestHelloListsLogonScreenForAConsoleLauncher(t *testing.T) {
	r := newTRelay(t)
	runAgent(t, serviceOpts(t, r, &cl{tl{users: tUsers()}}))
	f := features(t, r.nextHello())
	if !has(f, "logon_screen") || !has(f, "target_user") || !has(f, "multi_session") {
		t.Fatalf("features %v lack logon_screen with target_user", f)
	}
}

func TestHelloWithATargetLauncherOnlyHasNoLogonScreen(t *testing.T) {
	r := newTRelay(t)
	runAgent(t, serviceOpts(t, r, &tl{users: tUsers()}))
	if f := features(t, r.nextHello()); has(f, "logon_screen") {
		t.Fatalf("features %v: logon_screen needs a launcher that knows the console", f)
	}
}

func TestHelloQuickNeverListsLogonScreen(t *testing.T) {
	r := newTRelay(t)
	store, err := link.NewMemoryStore()
	if err != nil {
		t.Fatal(err)
	}
	runAgent(t, Options{Version: "261101-test", EnrollURL: r.base(), AllowInsecure: true, Logf: t.Logf,
		Quick: true, QuickTicket: "tk", Store: store, NoUpdate: true, Launcher: &cl{tl{users: tUsers()}}})
	if f := features(t, r.nextHello()); has(f, "logon_screen") {
		t.Fatalf("the quick hello lists logon_screen: %v", f)
	}
}
