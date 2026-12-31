// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package svchost

import (
	"testing"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// The hello feature "ai_actions" (the indicator shows what the AI does): every installed agent lists it, with any
// launcher and under the PC's consent policy too; the quick EXE never does.

func TestInstalledAgentListsAIActions(t *testing.T) {
	for name, l := range consentLaunchers() {
		t.Run(name, func(t *testing.T) {
			f := features(t, consentHello(t, l, nil))
			if !has(f, link.FeatureAIActions) || !has(f, link.FeatureSupportRequests) {
				t.Fatalf("features = %v", f)
			}
		})
	}
}

func TestInstalledAgentKeepsAIActionsUnderTheConsentPolicy(t *testing.T) {
	for name, l := range consentLaunchers() {
		t.Run(name, func(t *testing.T) {
			p := &agentPolicy{}
			p.on.Store(true)
			f := features(t, consentHello(t, l, p.policy()))
			if !has(f, link.FeatureAIActions) || !has(f, link.FeatureConsentRequired) {
				t.Fatalf("features = %v", f)
			}
		})
	}
}

func TestQuickAgentNeverListsAIActions(t *testing.T) {
	r := newTRelay(t)
	store, err := link.NewMemoryStore()
	if err != nil {
		t.Fatal(err)
	}
	runAgent(t, Options{Version: "261101-test", EnrollURL: r.base(), AllowInsecure: true, Logf: t.Logf,
		Quick: true, QuickTicket: "tk", Store: store, NoUpdate: true, Launcher: &tl{users: tUsers()}})
	if f := features(t, r.nextHello()); has(f, link.FeatureAIActions) {
		t.Fatalf("the quick hello lists %v", f)
	}
}
