// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package update

import (
	"errors"
	"fmt"
	"regexp"
	"strings"
)

// Anti-rollback: the relay is not trusted, and every signed manifest,
// signature and exe ever published stays public (publish.sh keeps the previous release). A relay could
// replay an older one and downgrade the fleet to a build with known bugs, so a manifest whose version is
// LOWER than the running build's is refused.
//
// Version ordering. A version stamp is `<snap>-<stamp>[-<rest>]` (build.sh):
//
//	snap   the snapshot directory, digits (build.sh: YYMM01 of the build month)
//	stamp  the UTC build time, digits: YYYYMMDD, YYYYMMDDHHMM or YYYYMMDDHHMMSS
//	rest   anything else (the git sha); never ordered
//
// Versions order by stamp first (zero-padded on the right to 14 digits, so 20261110 < 202611100001), then
// by snap numerically. The build time leads on purpose: re-publishing old code as a rollback is done by
// REBUILDING it, which gives it a newer stamp, and is accepted; a replayed old artifact keeps its old stamp
// and is refused. Equal stamp and snap are equal (the rest is not compared), so the same version with
// another sha is not a downgrade.
//
// A running version that does not parse (the "dev" default of a plain `go build`) has no floor. A running
// release version with a manifest version that does not parse is refused (fail closed).

// ErrDowngrade is a signed manifest whose version is lower than the running build's, or not orderable.
var ErrDowngrade = errors.New("update: refused a downgrade")

var versionRe = regexp.MustCompile(`^([0-9]{1,8})-([0-9]{8}|[0-9]{12}|[0-9]{14})(?:-[A-Za-z0-9._+-]*)?$`)

// orderKey is a parsed version: the 14-digit stamp, then the zero-padded snap, both fixed width so plain
// string comparison is numeric comparison.
type orderKey struct{ stamp, snap string }

// parseVersion returns the ordering key of v; ok=false when v is not an orderable release stamp.
func parseVersion(v string) (orderKey, bool) {
	m := versionRe.FindStringSubmatch(strings.TrimSpace(v))
	if m == nil {
		return orderKey{}, false
	}
	stamp := m[2] + strings.Repeat("0", 14-len(m[2]))
	snap := strings.Repeat("0", 8-len(m[1])) + m[1]
	return orderKey{stamp: stamp, snap: snap}, true
}

// CompareVersions orders a and b: -1, 0 or +1. ok=false when either is not an orderable stamp.
func CompareVersions(a, b string) (cmp int, ok bool) {
	ka, okA := parseVersion(a)
	kb, okB := parseVersion(b)
	if !okA || !okB {
		return 0, false
	}
	if c := strings.Compare(ka.stamp, kb.stamp); c != 0 {
		return c, true
	}
	return strings.Compare(ka.snap, kb.snap), true
}

// Orderable reports whether v is a release stamp that CompareVersions can order (build.sh refuses a
// release build whose version is not).
func Orderable(v string) bool {
	_, ok := parseVersion(v)
	return ok
}

// checkNotDowngrade refuses a manifest version below the running one (see the ordering above).
func checkNotDowngrade(running, offered string) error {
	if !Orderable(running) {
		return nil // a dev build: no floor
	}
	c, ok := CompareVersions(offered, running)
	if !ok {
		return fmt.Errorf("%w: manifest version %q is not orderable against the running %q", ErrDowngrade, offered, running)
	}
	if c < 0 {
		return fmt.Errorf("%w: manifest version %q is older than the running %q", ErrDowngrade, offered, running)
	}
	return nil
}
