// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import "testing"

// The feature "ai_actions" (PROTOCOL.md "AI actions"): the hello lists it only where it is asked for, like
// support_requests; that the installed agent asks for it and the quick one does not is svchost's test.
func TestAIActionsFeatureOnTheWire(t *testing.T) {
	if FeatureAIActions != "ai_actions" {
		t.Fatalf("FeatureAIActions = %q", FeatureAIActions)
	}
	if ctContains(DefaultFeatures, FeatureAIActions) {
		t.Fatal("DefaultFeatures lists ai_actions: quick would list it too")
	}
	rc, w, l := ctDial(t, []string{"support_requests", "ai_actions"}, []string{FeatureSupportRequests, FeatureAIActions})
	if got := ctHelloFeatures(t, rc.hello); !ctContains(got, "ai_actions") || !ctContains(got, "support_requests") {
		t.Fatalf("hello features = %v", got)
	}
	if !w.Has(FeatureAIActions) || !l.FeatureAgreed(FeatureAIActions) {
		t.Fatalf("not agreed: %v", w.Features)
	}
	rc, w, _ = ctDial(t, nil, nil) // an old relay, and a hello without the extra feature
	if got := ctHelloFeatures(t, rc.hello); ctContains(got, "ai_actions") {
		t.Fatalf("hello features = %v", got)
	}
	if w.Has(FeatureAIActions) {
		t.Fatalf("agreed with an old relay: %v", w.Features)
	}
}
