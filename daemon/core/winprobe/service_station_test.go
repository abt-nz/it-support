// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package winprobe

import (
	"context"
	"errors"
	"slices"
	"sync/atomic"
	"testing"
	"time"
)

// The window station of a LocalSystem service: it refuses to list its desktops, and its desktop window is not visible,
// so IsWindowVisible is false for every window on it.

const serviceStation = "Service-0x0-3e7$"

func TestDesktopNames(t *testing.T) {
	denied := errors.New("EnumDesktops: Access is denied.")
	other := errors.New("EnumDesktops: The handle is invalid.")
	for _, tc := range []struct {
		name    string
		names   []string
		err     error
		denied  bool
		current string
		want    []string
		wantErr error
	}{
		{name: "listed", names: []string{"Default", "Winlogon"}, current: "Default", want: []string{"Default", "Winlogon"}},
		{name: "listed, current unknown", names: []string{"Default"}, want: []string{"Default"}},
		{name: "none listed, no error", current: "Default"},
		{name: "failed after listing", names: []string{"Default"}, err: other, current: "Other", want: []string{"Default"}},
		{name: "denied after listing", names: []string{"Winlogon"}, err: denied, denied: true, current: "Other", want: []string{"Winlogon"}},
		{name: "denied, thread desktop", err: denied, denied: true, current: "Other", want: []string{"Other"}},
		{name: "denied, thread desktop unreadable", err: denied, denied: true, want: []string{"Default"}},
		{name: "another error", err: other, current: "Default", wantErr: other},
		{name: "another error, current unknown", err: other, wantErr: other},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got, err := DesktopNames(tc.names, tc.err, tc.denied, tc.current)
			if !errors.Is(err, tc.wantErr) || !slices.Equal(got, tc.want) {
				t.Fatalf("got %q, %v; want %q, %v", got, err, tc.want, tc.wantErr)
			}
		})
	}
}

func TestTopLevelVisible(t *testing.T) {
	const dialogStyle = 0x94c80844 // a dialog with WS_VISIBLE, as measured on a service station
	const hiddenStyle = dialogStyle &^ 0x10000000
	for _, tc := range []struct {
		name           string
		isVisible      bool
		station        string
		desktopVisible bool
		style          uint32
		want           bool
	}{
		{"WinSta0, visible window", true, "WinSta0", true, dialogStyle, true},
		{"WinSta0, hidden window", false, "WinSta0", true, hiddenStyle, false},
		{"WinSta0, hidden desktop window stays hidden", false, "WinSta0", false, dialogStyle, false},
		{"service station, hidden desktop window, WS_VISIBLE", false, serviceStation, false, dialogStyle, true},
		{"service station, hidden desktop window, only WS_VISIBLE", false, serviceStation, false, 0x10000000, true},
		{"service station, hidden desktop window, no WS_VISIBLE", false, serviceStation, false, hiddenStyle, false},
		{"service station, visible desktop window", false, serviceStation, true, dialogStyle, false},
		{"service station, IsWindowVisible says so", true, serviceStation, true, dialogStyle, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := TopLevelVisible(tc.isVisible, tc.station, tc.desktopVisible, tc.style); got != tc.want {
				t.Fatalf("TopLevelVisible(%v, %q, %v, %#x) = %v", tc.isVisible, tc.station, tc.desktopVisible, tc.style, got)
			}
		})
	}
}

func TestBoundedGivesUpAndDoesNotPileUp(t *testing.T) {
	slot, release := make(chan struct{}, 1), make(chan struct{})
	var started atomic.Int32
	blocked := func() (int, error) {
		started.Add(1)
		<-release
		return 1, nil
	}
	for range 3 {
		ctx, cancel := context.WithTimeout(context.Background(), 20*time.Millisecond)
		v, err := bounded(ctx, slot, blocked)
		cancel()
		if v != 0 || !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("got %d, %v", v, err)
		}
	}
	if n := started.Load(); n != 1 {
		t.Fatalf("%d calls in flight, want 1", n)
	}
	close(release)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if v, err := bounded(ctx, slot, func() (int, error) { return 2, nil }); v != 2 || err != nil {
		t.Fatalf("after the blocked call returned: %d, %v", v, err)
	}
}
