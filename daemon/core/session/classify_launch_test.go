// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"errors"
	"fmt"
	"syscall"
	"testing"
)

func TestClassifyLaunchError(t *testing.T) {
	if got := ClassifyLaunchError(nil); got != "" {
		t.Fatalf("nil -> %q, want empty", got)
	}
	for _, n := range []syscall.Errno{5, 225, 226, 1260, 4551, 786} {
		// A bare errno (pipe / token step) is NOT a block: only the spawn step
		// wraps ErrHelperBlocked.
		if got := ClassifyLaunchError(n); got != "helper_failed" {
			t.Errorf("bare errno %d -> %q, want helper_failed", uintptr(n), got)
		}
		w := fmt.Errorf("pipe: %w", n)
		if got := ClassifyLaunchError(w); got != "helper_failed" {
			t.Errorf("wrapped bare errno %d -> %q, want helper_failed", uintptr(n), got)
		}
		if !IsBlockedSpawnErrno(w) {
			t.Errorf("errno %d must be in the blocked-spawn list", uintptr(n))
		}
		// A blocked spawn (what svchost builds) is helper_blocked.
		sp := fmt.Errorf("svchost: start helper: %w: %w", ErrHelperBlocked, n)
		if got := ClassifyLaunchError(sp); got != "helper_blocked" {
			t.Errorf("blocked spawn errno %d -> %q, want helper_blocked", uintptr(n), got)
		}
	}
	if got := ClassifyLaunchError(fmt.Errorf("x: %w", ErrHelperBlocked)); got != "helper_blocked" {
		t.Errorf("wrapped ErrHelperBlocked -> %q", got)
	}
	if got := ClassifyLaunchError(ErrHelperBlocked); got != "helper_blocked" {
		t.Errorf("ErrHelperBlocked -> %q", got)
	}
	if IsBlockedSpawnErrno(syscall.Errno(2)) || IsBlockedSpawnErrno(errors.New("boom")) {
		t.Error("errno 2 / plain error are not blocked-spawn")
	}
	for _, e := range []error{syscall.Errno(2), errors.New("boom")} {
		if got := ClassifyLaunchError(e); got != "helper_failed" {
			t.Errorf("%v -> %q, want helper_failed", e, got)
		}
	}
}
