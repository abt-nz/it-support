// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"sync/atomic"
	"testing"

	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// hello.win_users (feature target_user): nil = the key is absent, non-nil empty = [], a list uses the exact WinUser keys.

func helloWith(t *testing.T, users []winusers.User, extra []string) map[string]any {
	t.Helper()
	r := newFakeRelay(t)
	var key atomic.Value
	key.Store(r.installKey)
	cfg := testConfig(t, r, t.TempDir(), &key)
	cfg.ExtraFeatures = extra
	base := cfg.Hello
	cfg.Hello = func() HelloInfo {
		h := base()
		h.WinUsers = users
		return h
	}
	l, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	h := newRecorder()
	startRun(t, l, h.handler())
	rc := r.nextConn(t)
	waitConnected(t, h)
	return rc.hello
}

func TestHelloWinUsersNilSendsNoKey(t *testing.T) {
	hello := helloWith(t, nil, nil)
	if _, ok := hello["win_users"]; ok {
		t.Fatalf("a nil WinUsers must not put win_users in the hello: %v", hello["win_users"])
	}
}

func TestHelloWinUsersEmptyIsAnEmptyArray(t *testing.T) {
	hello := helloWith(t, []winusers.User{}, []string{FeatureTargetUser})
	v, ok := hello["win_users"]
	if !ok {
		t.Fatal("a non-nil empty WinUsers must send win_users:[]")
	}
	arr, isArr := v.([]any)
	if !isArr || len(arr) != 0 {
		t.Fatalf("win_users = %#v, want []", v)
	}
}

func TestHelloWinUsersListUsesTheExactKeys(t *testing.T) {
	users := []winusers.User{
		{WinSession: 9, SID: "S-1-5-21-1-1-1-1001", Login: `EXAMPLE\aaron`, State: winusers.StateActive, Console: true},
		{WinSession: 21, SID: "S-1-5-21-1-1-1-1003", Login: `bob`, State: winusers.StateDisconnected},
	}
	hello := helloWith(t, users, []string{FeatureTargetUser})
	arr, _ := hello["win_users"].([]any)
	if len(arr) != 2 {
		t.Fatalf("win_users = %#v", hello["win_users"])
	}
	e0, _ := arr[0].(map[string]any)
	if len(e0) != 5 || e0["win_session"] != float64(9) || e0["sid"] != "S-1-5-21-1-1-1-1001" || e0["login"] != `EXAMPLE\aaron` ||
		e0["state"] != "active" || e0["console"] != true {
		t.Fatalf("entry 0 = %v", e0)
	}
	e1, _ := arr[1].(map[string]any)
	if len(e1) != 5 || e1["win_session"] != float64(21) || e1["login"] != "bob" || e1["state"] != "disconnected" || e1["console"] != false {
		t.Fatalf("entry 1 = %v (console must be a present false)", e1)
	}
}

func TestHelloTargetUserFeatureIsExtraNotDefault(t *testing.T) {
	if FeatureTargetUser != "target_user" {
		t.Fatalf("FeatureTargetUser = %q", FeatureTargetUser)
	}
	for _, f := range DefaultFeatures {
		if f == FeatureTargetUser {
			t.Fatal("target_user is in DefaultFeatures: the quick EXE would list it")
		}
	}
	hello := helloWith(t, []winusers.User{}, []string{FeatureSupportRequests, FeatureTargetUser})
	got := ctHelloFeatures(t, hello)
	if !ctContains(got, "target_user") || !ctContains(got, "support_requests") {
		t.Fatalf("features %v", got)
	}
	for _, f := range DefaultFeatures {
		if !ctContains(got, f) {
			t.Errorf("lost default feature %s: %v", f, got)
		}
	}
	// no ExtraFeatures: not listed
	hello = helloWith(t, nil, nil)
	if ctContains(ctHelloFeatures(t, hello), "target_user") {
		t.Fatal("a hello without ExtraFeatures lists target_user")
	}
}
