// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package svchost

import (
	"testing"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// The hello feature "indicator_place" (the relay may ask the indicator into another corner): every installed agent
// lists it, with any launcher and under the PC's consent policy too; the quick EXE never does.

func TestInstalledAgentListsIndicatorPlace(t *testing.T) {
	for name, l := range consentLaunchers() {
		t.Run(name, func(t *testing.T) {
			if f := features(t, consentHello(t, l, nil)); !has(f, link.FeatureIndicatorPlace) {
				t.Fatalf("features = %v", f)
			}
			p := &agentPolicy{}
			p.on.Store(true)
			if f := features(t, consentHello(t, l, p.policy())); !has(f, link.FeatureIndicatorPlace) {
				t.Fatalf("features under the consent policy = %v", f)
			}
		})
	}
}

func TestQuickAgentNeverListsIndicatorPlace(t *testing.T) {
	r := newTRelay(t)
	store, err := link.NewMemoryStore()
	if err != nil {
		t.Fatal(err)
	}
	runAgent(t, Options{Version: "261101-test", EnrollURL: r.base(), AllowInsecure: true, Logf: t.Logf,
		Quick: true, QuickTicket: "tk", Store: store, NoUpdate: true, Launcher: &tl{users: tUsers()}})
	if f := features(t, r.nextHello()); has(f, link.FeatureIndicatorPlace) {
		t.Fatalf("the quick hello lists %v", f)
	}
}
