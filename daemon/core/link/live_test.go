// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"context"
	"os"
	"sync/atomic"
	"testing"
	"time"
)

// TestLiveRelay drives a REAL relay (server/) when one is given:
//
//	SUPPORT_LIVE_RELAY_BASE=http://127.0.0.1:<port>   (the relay base, i.e. the MSI EnrollUrl)
//	SUPPORT_LIVE_INSTALL_KEY=<install key from the relay's sqlite>
//	SUPPORT_LIVE_INSECURE=1                           (only for plain http to a non-loopback dev relay)
//
// It enrolls, completes hello/challenge/proof/welcome against the Python verifier, stays up across a few
// relay pings, then redials with the persisted identity (no second enrollment). Skipped otherwise.
func TestLiveRelay(t *testing.T) {
	base, key := os.Getenv("SUPPORT_LIVE_RELAY_BASE"), os.Getenv("SUPPORT_LIVE_INSTALL_KEY")
	if base == "" || key == "" {
		t.Skip("SUPPORT_LIVE_RELAY_BASE / SUPPORT_LIVE_INSTALL_KEY not set")
	}
	dir := t.TempDir()
	var k atomic.Value
	k.Store(key)
	cfg := Config{
		StateDir: dir, EnrollURL: base, InstallKey: func() string { s, _ := k.Load().(string); return s },
		Version: "261101-live-test", AllowInsecure: os.Getenv("SUPPORT_LIVE_INSECURE") == "1",
		Hello: func() HelloInfo {
			return HelloInfo{Hostname: "GO-LIVE-TEST", OS: OSInfo{Name: "linux", Build: "test"},
				User: &User{Name: "tester"}, Monitors: []Monitor{{I: 0, W: 1280, H: 720, Primary: true}}}
		},
		Logf: t.Logf, MinBackoff: 100 * time.Millisecond, MaxBackoff: time.Second,
	}
	l, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	w, err := l.Dial(context.Background())
	if err != nil {
		t.Fatalf("dial: %v", err)
	}
	t.Logf("enrolled %s, welcome %+v", l.PCID(), *w)
	h := newRecorder()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- l.Run(ctx, h.handler()) }()
	waitConnected(t, h)
	time.Sleep(3 * time.Second) // relay pings (SUPPORT_HEARTBEAT_S) are answered by the link
	if !l.Connected() {
		t.Fatal("tunnel dropped")
	}
	select {
	case err := <-h.disc:
		t.Fatalf("disconnected: %v", err)
	default:
	}
	cancel()
	<-done

	// Second process, same state dir: same pc_id, no enrollment (the install key is gone).
	k.Store("")
	l2, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := l2.Dial(context.Background()); err != nil {
		t.Fatalf("redial: %v", err)
	}
	if l2.PCID() != l.PCID() {
		t.Fatalf("pc_id changed: %s -> %s", l.PCID(), l2.PCID())
	}
	l2.takeDialed().close()
}
