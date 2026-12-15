// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import "testing"

func TestNormalizeToVirtualDesktop_SingleMonitor(t *testing.T) {
	mons := []Monitor{{I: 0, X: 0, Y: 0, W: 1920, H: 1080, Primary: true}}

	nx, ny, err := NormalizeToVirtualDesktop(mons, 0, 0, 0)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if nx != 0 || ny != 0 {
		t.Fatalf("top-left: got (%d,%d), want (0,0)", nx, ny)
	}

	// Center of a 1920x1080 monitor should land near the midpoint of the
	// 0..65535 range.
	nx, ny, err = NormalizeToVirtualDesktop(mons, 0, 960, 540)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if nx < 32000 || nx > 33200 {
		t.Fatalf("center x out of range: %d", nx)
	}
	if ny < 32000 || ny > 33200 {
		t.Fatalf("center y out of range: %d", ny)
	}

	// Bottom-right-most pixel should clamp near, but not exceed, 65535.
	nx, ny, err = NormalizeToVirtualDesktop(mons, 0, 1919, 1079)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if nx > 65535 || ny > 65535 {
		t.Fatalf("overflowed uint16 range: (%d,%d)", nx, ny)
	}
}

func TestNormalizeToVirtualDesktop_MultiMonitorNegativeOffset(t *testing.T) {
	// A secondary monitor placed to the LEFT of the primary — negative X —
	// is an explicit edge case.
	mons := []Monitor{
		{I: 0, X: 0, Y: 0, W: 1920, H: 1080, Primary: true},
		{I: 1, X: -1920, Y: 0, W: 1920, H: 1080, Primary: false},
	}

	// Left edge of the secondary monitor is the left edge of the virtual
	// desktop → normalized x = 0.
	nx, _, err := NormalizeToVirtualDesktop(mons, 1, 0, 0)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if nx != 0 {
		t.Fatalf("secondary monitor left edge: got nx=%d, want 0", nx)
	}

	// The primary monitor's own left edge sits at the virtual-desktop
	// midpoint (half of a 3840-wide virtual desktop) when a same-size
	// secondary monitor is attached to its left.
	nx, _, err = NormalizeToVirtualDesktop(mons, 0, 0, 0)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if nx < 32500 || nx > 33000 {
		t.Fatalf("primary monitor left edge: got nx=%d, want ~32768", nx)
	}
}

func TestNormalizeToVirtualDesktop_UnknownMonitor(t *testing.T) {
	mons := []Monitor{{I: 0, X: 0, Y: 0, W: 1920, H: 1080, Primary: true}}
	if _, _, err := NormalizeToVirtualDesktop(mons, 7, 0, 0); err == nil {
		t.Fatalf("expected error for unknown monitor index")
	}
}

func TestNormalizeToVirtualDesktop_NoMonitors(t *testing.T) {
	if _, _, err := NormalizeToVirtualDesktop(nil, 0, 0, 0); err == nil {
		t.Fatalf("expected error for empty monitor list")
	}
}

func TestMarkPrimary(t *testing.T) {
	// already flagged: unchanged, input not modified
	in := []Monitor{{I: 0, X: -1920, W: 1920, H: 1080}, {I: 1, W: 1920, H: 1080, Primary: true}}
	out := MarkPrimary(in)
	if out[0].Primary || !out[1].Primary {
		t.Fatalf("flagged primary lost: %+v", out)
	}
	// none flagged: the monitor holding the origin wins, not index 0
	in = []Monitor{{I: 0, X: -1920, W: 1920, H: 1080}, {I: 1, W: 1920, H: 1080}}
	out = MarkPrimary(in)
	if out[0].Primary || !out[1].Primary {
		t.Fatalf("origin monitor not picked: %+v", out)
	}
	if in[1].Primary {
		t.Fatal("input slice modified")
	}
	// none flagged, none at origin: first
	out = MarkPrimary([]Monitor{{I: 0, X: 100, Y: 100, W: 10, H: 10}, {I: 1, X: 200, Y: 200, W: 10, H: 10}})
	if !out[0].Primary || out[1].Primary {
		t.Fatalf("fallback: %+v", out)
	}
	// several flagged: exactly one stays
	out = MarkPrimary([]Monitor{{I: 0, W: 1, H: 1, Primary: true}, {I: 1, X: 1, W: 1, H: 1, Primary: true}})
	if !out[0].Primary || out[1].Primary {
		t.Fatalf("duplicates: %+v", out)
	}
	if len(MarkPrimary(nil)) != 0 {
		t.Fatal("empty list must stay empty")
	}
}
