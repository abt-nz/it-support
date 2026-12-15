// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package update

import (
	"context"
	"errors"
	"sync/atomic"
	"testing"
)

func TestCompareVersions(t *testing.T) {
	cases := []struct {
		a, b string
		want int
		ok   bool
	}{
		{"261101-20261110-abc1234", "261101-20261110-def5678", 0, true},    // same stamp: the sha is not ordered
		{"261101-20261109-abc", "261101-20261110-abc", -1, true},           // older day
		{"261101-202611101530-abc", "261101-202611101529-abc", 1, true},    // minutes
		{"261101-20261110-abc", "261101-202611100001-abc", -1, true},       // a date stamp is the start of that day
		{"261101-20261110-abc", "261101-202611100000-abc", 0, true},        // same instant
		{"261201-20261101-abc", "261101-20261110-abc", -1, true},           // build time leads, not the snapshot
		{"261101-20261210-abc", "261201-20261110-abc", 1, true},            // a rebuild of old code is newer
		{"261101-20261110-abc", "261201-20261110-abc", -1, true},           // same stamp: snapshot breaks the tie
		{"9-20261110", "10-20261110", -1, true},                            // snap is numeric
		{"261101-20261110120000-x", "261101-202611101200-y", 0, true},      // 14 vs 12 digits
		{"261101-20261110-120000-abc1234", "261101-20261110-abc", 0, true}, // trailing parts are not ordered
		{"dev", "261101-20261110-abc", 0, false},                           // not a release stamp
		{"261101-2026111-abc", "261101-20261110-abc", 0, false},            // 7-digit stamp
		{"261101-20261110-a b", "261101-20261110-abc", 0, false},           // bad characters
		{"v1.2.3", "v1.2.4", 0, false},                                     // semver is not this scheme
	}
	for _, c := range cases {
		got, ok := CompareVersions(c.a, c.b)
		if got != c.want || ok != c.ok {
			t.Errorf("CompareVersions(%q, %q) = %d,%v want %d,%v", c.a, c.b, got, ok, c.want, c.ok)
		}
		if c.ok {
			if back, _ := CompareVersions(c.b, c.a); back != -c.want {
				t.Errorf("not antisymmetric: %q %q", c.a, c.b)
			}
		}
	}
}

func TestCheckNotDowngrade(t *testing.T) {
	for _, c := range []struct {
		running, offered string
		refused          bool
	}{
		{"261101-20261110-aaa", "261101-20261111-bbb", false},
		{"261101-20261110-aaa", "261101-20261110-bbb", false}, // same version, other sha
		{"261101-20261110-aaa", "261101-20261109-bbb", true},
		{"261101-20261110-aaa", "nightly", true}, // not orderable against a release: fail closed
		{"dev", "261101-20200101-old", false},    // a dev build has no floor
	} {
		err := checkNotDowngrade(c.running, c.offered)
		if (err != nil) != c.refused || (err != nil && !errors.Is(err, ErrDowngrade)) {
			t.Errorf("running %q offered %q: %v, refused=%v", c.running, c.offered, err, c.refused)
		}
	}
}

// A validly signed manifest of an OLDER release (a replay by a compromised relay) is never downloaded or
// installed.
func TestSignedOlderManifestIsRefused(t *testing.T) {
	f := newFixture(t)
	f.d.publish(t, f.priv, "261101-20261101-old", newBinary, "")
	u := f.updater(t, func(c *Config) { c.Version = "261101-20261110-cur" })
	res, err := u.CheckNow(context.Background())
	if !errors.Is(err, ErrDowngrade) || res == Installed {
		t.Fatalf("CheckNow = %v, %v; want a refused downgrade", res, err)
	}
	if atomic.LoadInt32(&f.d.fileHits) != 0 {
		t.Fatal("a downgrade must not even be downloaded")
	}
	assertExe(t, f, oldBinary)

	// The same build published later (rebuilt: a newer stamp) is a normal update.
	f.d.publish(t, f.priv, "261101-20261111-old", newBinary, "")
	if res, err := u.CheckNow(context.Background()); res != Installed || err != nil {
		t.Fatalf("newer stamp: %v, %v", res, err)
	}
	assertExe(t, f, newBinary)
}
