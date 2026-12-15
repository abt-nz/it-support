// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package svchost

import (
	"testing"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// The hello feature "multi_session" (parallel support sessions, one per Windows user): listed ONLY together with
// "target_user", i.e. by the installed service with a session.TargetLauncher; never by the quick EXE nor with a
// plain launcher.

func TestAgentWithATargetLauncherListsMultiSessionBesideTargetUser(t *testing.T) {
	r := newTRelay(t)
	runAgent(t, serviceOpts(t, r, &tl{users: tUsers()}))
	f := features(t, r.nextHello())
	if !has(f, link.FeatureMultiSession) || !has(f, "multi_session") {
		t.Fatalf("features %v lack multi_session", f)
	}
	if !has(f, "target_user") {
		t.Fatalf("features %v lack target_user (multi_session is only listed together with it)", f)
	}
	for _, d := range link.DefaultFeatures {
		if !has(f, d) {
			t.Fatalf("features %v lost %s", f, d)
		}
	}
	if !has(f, "support_requests") {
		t.Fatalf("features %v lost support_requests", f)
	}
}

func TestAgentWithAPlainLauncherNeverListsMultiSession(t *testing.T) {
	r := newTRelay(t)
	runAgent(t, serviceOpts(t, r, plainL{}))
	f := features(t, r.nextHello())
	if has(f, "multi_session") {
		t.Fatalf("a plain launcher lists multi_session: %v", f)
	}
}

func TestQuickAgentNeverListsMultiSessionEvenWithATargetLauncher(t *testing.T) {
	r := newTRelay(t)
	store, err := link.NewMemoryStore()
	if err != nil {
		t.Fatal(err)
	}
	runAgent(t, Options{Version: "261101-test", EnrollURL: r.base(), AllowInsecure: true, Logf: t.Logf,
		Quick: true, QuickTicket: "tk", Store: store, NoUpdate: true, Launcher: &tl{users: tUsers()}})
	f := features(t, r.nextHello())
	if has(f, "multi_session") || has(f, "target_user") {
		t.Fatalf("the quick hello lists %v", f)
	}
}
