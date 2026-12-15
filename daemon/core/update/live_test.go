// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package update

import (
	"bytes"
	"context"
	"os"
	"path/filepath"
	"testing"
)

// TestLiveRelayDist installs from a REAL relay's /dist when one is given:
//
//	SUPPORT_LIVE_RELAY_BASE=http://127.0.0.1:<port>  (relay base)
//	SUPPORT_LIVE_PUBKEY=<b64 release public key that signed the relay's manifest.sig>
//	SUPPORT_LIVE_ARTIFACT=<path of the artifact bytes the manifest lists for windows/amd64>
//
// Skipped otherwise.
func TestLiveRelayDist(t *testing.T) {
	base, pub, art := os.Getenv("SUPPORT_LIVE_RELAY_BASE"), os.Getenv("SUPPORT_LIVE_PUBKEY"), os.Getenv("SUPPORT_LIVE_ARTIFACT")
	if base == "" || pub == "" || art == "" {
		t.Skip("SUPPORT_LIVE_RELAY_BASE / SUPPORT_LIVE_PUBKEY / SUPPORT_LIVE_ARTIFACT not set")
	}
	want, err := os.ReadFile(art)
	if err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	exe := filepath.Join(dir, "it-support.exe")
	if err := os.WriteFile(exe, []byte("MZ running binary"), 0o755); err != nil {
		t.Fatal(err)
	}
	restarted := ""
	u, err := New(Config{StateDir: dir, ExePath: exe, BaseURL: func() string { return base }, Keys: ParsePublicKeys(pub),
		Restart: func(r string) { restarted = r }, Logf: safeLogf(t), GOOS: "windows", GOARCH: "amd64"})
	if err != nil {
		t.Fatal(err)
	}
	res, err := u.CheckNow(context.Background())
	if err != nil || res != Installed || restarted == "" {
		t.Fatalf("CheckNow = %v, %v (restart %q)", res, err, restarted)
	}
	got, _ := os.ReadFile(exe)
	if !bytes.Equal(got, want) {
		t.Fatal("installed bytes differ from the artifact")
	}
	// The same relay with a different trusted key: refused, nothing swapped.
	other := ParsePublicKeys("cSZR9FC6BbY4mLme9fe6RWMujiUn9/cVzWcexAJMxR4=")
	exe2 := filepath.Join(t.TempDir(), "it-support.exe")
	_ = os.WriteFile(exe2, []byte("MZ running binary"), 0o755)
	u2, _ := New(Config{StateDir: filepath.Dir(exe2), ExePath: exe2, BaseURL: func() string { return base }, Keys: other,
		Logf: safeLogf(t), GOOS: "windows", GOARCH: "amd64"})
	if res, err := u2.CheckNow(context.Background()); res == Installed || err == nil {
		t.Fatalf("wrong key installed: %v %v", res, err)
	}
}
