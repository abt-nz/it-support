// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"reflect"
	"testing"
)

var testMonitors = []Monitor{{I: 0, X: 0, Y: 0, W: 1920, H: 1080, Primary: true}}

func TestResolveInputEvents_Move(t *testing.T) {
	out, err := ResolveInputEvents(testMonitors, 0, []InputEvent{{K: "move", X: 960, Y: 540}})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(out) != 1 || out[0].Kind != "move" {
		t.Fatalf("got %+v", out)
	}
	if out[0].AbsX == 0 || out[0].AbsY == 0 {
		t.Fatalf("center move resolved to zero: %+v", out[0])
	}
}

func TestResolveInputEvents_MoveUnknownMonitorErrors(t *testing.T) {
	_, err := ResolveInputEvents(testMonitors, 9, []InputEvent{{K: "move", X: 0, Y: 0}})
	if err == nil {
		t.Fatalf("expected error for unknown monitor")
	}
}

func TestResolveInputEvents_ButtonsAndWheel(t *testing.T) {
	evs := []InputEvent{
		{K: "down", B: "left"},
		{K: "up", B: "left"},
		{K: "wheel", Dy: 40},
	}
	out, err := ResolveInputEvents(testMonitors, 0, evs)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(out) != 3 {
		t.Fatalf("got %d events, want 3", len(out))
	}
	if out[0].Kind != "down" || out[0].Button != "left" {
		t.Fatalf("down event: %+v", out[0])
	}
	if out[2].Kind != "wheel" || out[2].Wheel != -120 {
		t.Fatalf("wheel event: %+v", out[2])
	}
}

func TestWheelDeltaFromPixels(t *testing.T) {
	cases := []struct {
		dy   int
		want int16
	}{
		{0, 0},
		{40, -120},   // one line down (positive dy) = one notch down (negative WHEEL_DELTA)
		{-40, 120},   // one line up
		{400, -1200}, // page mode
		{-400, 1200},
		{20, -60}, // sub-notch scrolls are scaled, not rounded away
		{1, -3},
		{100000, -32768}, // relay allows +-100000: clamped, never wraps around
		{-100000, 32767},
		{1 << 40, -32768},
		{-(1 << 40), 32767},
	}
	for _, c := range cases {
		if got := WheelDeltaFromPixels(c.dy); got != c.want {
			t.Errorf("WheelDeltaFromPixels(%d) = %d, want %d", c.dy, got, c.want)
		}
	}
}

func TestResolveInputEvents_WheelDirectionAndClamp(t *testing.T) {
	out, err := ResolveInputEvents(testMonitors, 0, []InputEvent{
		{K: "wheel", Dy: 80},
		{K: "wheel", Dy: -80},
		{K: "wheel", Dy: 100000},
	})
	if err != nil {
		t.Fatal(err)
	}
	if out[0].Wheel != -240 || out[1].Wheel != 240 || out[2].Wheel != -32768 {
		t.Fatalf("wheel: %+v", out)
	}
}

func TestResolveInputEvents_KeyKnownAndUnknown(t *testing.T) {
	evs := []InputEvent{
		{K: "key", Code: "KeyA", Down: true},
		{K: "key", Code: "NotAKey", Down: true}, // dropped, not an error
	}
	out, err := ResolveInputEvents(testMonitors, 0, evs)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(out) != 1 {
		t.Fatalf("got %d events, want 1 (unknown code dropped)", len(out))
	}
	if out[0].VK != 0x41 || !out[0].KeyDown {
		t.Fatalf("got %+v", out[0])
	}
}

func TestResolveInputEvents_Text(t *testing.T) {
	out, err := ResolveInputEvents(testMonitors, 0, []InputEvent{{K: "text", S: "hello"}})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(out) != 1 || out[0].Text != "hello" {
		t.Fatalf("got %+v", out)
	}
}

func TestResolveInputEvents_UnknownKindSkipped(t *testing.T) {
	out, err := ResolveInputEvents(testMonitors, 0, []InputEvent{{K: "bogus"}})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(out) != 0 {
		t.Fatalf("got %d events, want 0", len(out))
	}
}

// An unknown monitor leaves out the moves only: the caller learns what else the batch held.
func TestResolveInputEvents_UnknownMonitorKeepsTheOtherEvents(t *testing.T) {
	out, err := ResolveInputEvents(testMonitors, 9, []InputEvent{
		{K: "move", X: 1, Y: 1}, {K: "down", B: "left"}, {K: "move", X: 2, Y: 2}, {K: "up", B: "left"}, {K: "text", S: "ab"},
	})
	if err == nil {
		t.Fatal("expected error for unknown monitor")
	}
	var kinds []string
	for _, ev := range out {
		kinds = append(kinds, ev.Kind)
	}
	if want := []string{"down", "up", "text"}; !reflect.DeepEqual(kinds, want) {
		t.Fatalf("events %v, want %v", kinds, want)
	}
}
