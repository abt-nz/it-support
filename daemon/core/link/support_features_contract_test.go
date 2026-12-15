// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"sync/atomic"
	"testing"
)

func ctHelloFeatures(t *testing.T, hello map[string]any) []string {
	t.Helper()
	raw, ok := hello["features"].([]any)
	if !ok {
		t.Fatalf("hello has no features: %v", hello)
	}
	var out []string
	for _, f := range raw {
		out = append(out, f.(string))
	}
	return out
}

func ctContains(list []string, s string) bool {
	for _, x := range list {
		if x == s {
			return true
		}
	}
	return false
}

func ctDial(t *testing.T, welcome []string, extra []string) (*relayConn, Welcome, *Link) {
	t.Helper()
	r := newFakeRelay(t)
	r.welcomeFeatures = welcome
	var key atomic.Value
	key.Store(r.installKey)
	cfg := testConfig(t, r, t.TempDir(), &key)
	cfg.ExtraFeatures = extra
	l, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	h := newRecorder()
	startRun(t, l, h.handler())
	rc := r.nextConn(t)
	w := waitConnected(t, h)
	return rc, w, l
}

func TestCT_WelcomeFeaturesAreParsed(t *testing.T) {
	_, w, _ := ctDial(t, []string{"support_requests", "future_thing"}, nil)
	if len(w.Features) != 2 || !w.Has("support_requests") || !w.Has("future_thing") || w.Has("exec") {
		t.Fatalf("%+v", w.Features)
	}
	_, w, l := ctDial(t, nil, nil) // an old relay: the key is absent
	if len(w.Features) != 0 || w.Has("support_requests") {
		t.Fatalf("%+v", w.Features)
	}
	if l.FeatureAgreed("support_requests") {
		t.Fatal("agreed with an old relay")
	}
}

func TestCT_HelloListsSupportRequestsOnlyForTheInstalledAgent(t *testing.T) {
	// installed service: the extra feature is added to the defaults, nothing else is dropped
	rc, _, _ := ctDial(t, []string{"support_requests"}, []string{FeatureSupportRequests})
	got := ctHelloFeatures(t, rc.hello)
	if !ctContains(got, "support_requests") {
		t.Fatalf("installed hello lacks support_requests: %v", got)
	}
	for _, f := range DefaultFeatures {
		if !ctContains(got, f) {
			t.Errorf("installed hello lost %s: %v", f, got)
		}
	}
	// quick mode builds its Link without ExtraFeatures: the hello must not list the feature
	rc, _, _ = ctDial(t, nil, nil)
	got = ctHelloFeatures(t, rc.hello)
	if ctContains(got, "support_requests") {
		t.Fatalf("a hello without ExtraFeatures lists support_requests: %v", got)
	}
	if ctContains(DefaultFeatures, "support_requests") {
		t.Fatal("DefaultFeatures lists support_requests: quick would list it too")
	}
	// the shared default slice is never modified by an installed agent (aliasing)
	n := len(DefaultFeatures)
	_, _, _ = ctDial(t, nil, []string{FeatureSupportRequests})
	if len(DefaultFeatures) != n || ctContains(DefaultFeatures, "support_requests") {
		t.Fatal("DefaultFeatures was modified")
	}
}

func TestCT_FeatureAgreedNeedsALiveTunnelAndTheWelcome(t *testing.T) {
	_, w, l := ctDial(t, []string{"support_requests"}, []string{FeatureSupportRequests})
	if !w.Has("support_requests") || !l.FeatureAgreed("support_requests") {
		t.Fatal("not agreed on a live tunnel with the feature on both sides")
	}
}
