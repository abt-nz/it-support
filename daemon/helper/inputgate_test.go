// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package helper

import (
	"errors"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// The pause gate: while a consent prompt is up no remote input is sent, and what remote input holds down is released.

// gateSent records what the gate let through.
type gateSent struct {
	evs  []ResolvedInputEvent
	fail error // returned by the next sends
}

func (s *gateSent) one(ev ResolvedInputEvent) error {
	s.evs = append(s.evs, ev)
	return s.fail
}

// through sends ev and fails the test when the gate is paused.
func through(t *testing.T, g *inputGate, evs ...ResolvedInputEvent) {
	t.Helper()
	var s gateSent
	for _, ev := range evs {
		if paused, err := g.send(ev, s.one); paused || err != nil {
			t.Fatalf("send %+v: paused=%v err=%v", ev, paused, err)
		}
	}
	if !reflect.DeepEqual(s.evs, evs) {
		t.Fatalf("sent %+v, want %+v", s.evs, evs)
	}
}

func gatePaused(t *testing.T, g *inputGate) bool {
	t.Helper()
	var s gateSent
	paused, err := g.send(ResolvedInputEvent{Kind: "move", AbsX: 1, AbsY: 2}, s.one)
	if err != nil {
		t.Fatal(err)
	}
	if paused == (len(s.evs) == 1) {
		t.Fatalf("paused=%v with %d events sent", paused, len(s.evs))
	}
	return paused
}

func buttonDown(b string, viewer bool) ResolvedInputEvent {
	return ResolvedInputEvent{Kind: "down", Button: b, Viewer: viewer}
}

func buttonUp(b string, viewer bool) ResolvedInputEvent {
	return ResolvedInputEvent{Kind: "up", Button: b, Viewer: viewer}
}

func keyEvent(vk uint16, down, viewer bool) ResolvedInputEvent {
	return ResolvedInputEvent{Kind: "key", VK: vk, KeyDown: down, Viewer: viewer}
}

func TestInputGatePausesAndResumes(t *testing.T) {
	var g inputGate
	through(t, &g, ResolvedInputEvent{Kind: "move", AbsX: 3, AbsY: 4})

	s := gateSent{fail: errors.New("SendInput failed")}
	if paused, err := g.send(ResolvedInputEvent{Kind: "wheel", Wheel: 120}, s.one); paused || err != s.fail {
		t.Fatalf("paused=%v err=%v", paused, err)
	}

	if rel := g.pause(); len(rel) != 0 {
		t.Fatalf("nothing is held, released %+v", rel)
	}
	for _, ev := range []ResolvedInputEvent{
		{Kind: "move"}, buttonDown("left", true), buttonUp("left", false), {Kind: "wheel", Wheel: -120},
		keyEvent(0x41, true, false), keyEvent(0x41, false, true), {Kind: "text", Text: "a"},
	} {
		var s gateSent
		if paused, err := g.send(ev, s.one); !paused || err != nil || len(s.evs) != 0 {
			t.Fatalf("%+v while paused: paused=%v err=%v sent=%d", ev, paused, err, len(s.evs))
		}
	}
	g.resume()
	if gatePaused(t, &g) {
		t.Fatal("still paused")
	}
}

func TestInputGateReleasesWhatIsHeldNewestFirst(t *testing.T) {
	var g inputGate
	through(t, &g,
		buttonDown("left", true),
		keyEvent(0x10, true, false),
		keyEvent(0x41, true, false), keyEvent(0x41, false, false), // pressed and released
		buttonDown("right", false), buttonUp("right", false),
		ResolvedInputEvent{Kind: "move", AbsX: 5, AbsY: 6},
		ResolvedInputEvent{Kind: "wheel", Wheel: 120},
		ResolvedInputEvent{Kind: "text", Text: "x"},
		keyEvent(0x11, true, true),
	)
	// a press that failed holds nothing
	s := gateSent{fail: errors.New("SendInput failed")}
	_, _ = g.send(buttonDown("middle", false), s.one)
	_, _ = g.send(keyEvent(0x42, true, false), s.one)

	// each release keeps the viewer mark of its press
	want := []ResolvedInputEvent{keyEvent(0x11, false, true), keyEvent(0x10, false, false), buttonUp("left", true)}
	if got := g.pause(); !reflect.DeepEqual(got, want) {
		t.Fatalf("released %+v, want %+v", got, want)
	}
	g.resume()
	if got := g.pause(); len(got) != 0 {
		t.Fatalf("released twice: %+v", got)
	}
}

func TestInputGateRepeatedPressOneReleaseHoldsNothing(t *testing.T) {
	var g inputGate
	through(t, &g,
		keyEvent(0x10, true, false), keyEvent(0x10, true, false), keyEvent(0x10, true, false), keyEvent(0x10, false, false))
	if got := g.pause(); len(got) != 0 {
		t.Fatalf("released %+v", got)
	}
}

func TestInputGateNestedPrompts(t *testing.T) {
	var g inputGate
	through(t, &g, buttonDown("left", false))
	if got := g.pause(); len(got) != 1 {
		t.Fatalf("the first prompt released %+v", got)
	}
	if got := g.pause(); len(got) != 0 {
		t.Fatalf("the second prompt released %+v", got)
	}
	g.resume()
	if !gatePaused(t, &g) {
		t.Fatal("resumed while a prompt is still up")
	}
	g.resume()
	if gatePaused(t, &g) {
		t.Fatal("still paused after both prompts")
	}
}

// holds says whether an event is the release of something that remote input holds: only those are sent after a failure.
func TestInputGateHoldsOnlyReleasesOfWhatIsHeld(t *testing.T) {
	var g inputGate
	failing := gateSent{fail: errors.New("SendInput failed")}
	check := func(what string, ev ResolvedInputEvent, want bool) {
		t.Helper()
		if got := g.holds(ev); got != want {
			t.Errorf("%s: holds(%+v) = %v, want %v", what, ev, got, want)
		}
	}
	check("nothing pressed", buttonUp("left", false), false)

	_, _ = g.send(buttonDown("middle", false), failing.one)
	_, _ = g.send(keyEvent(0x42, true, false), failing.one)
	check("a press that failed", buttonUp("middle", false), false)
	check("a press that failed", keyEvent(0x42, false, false), false)

	through(t, &g, buttonDown("left", false), keyEvent(0x10, true, false))
	check("held button", buttonUp("left", false), true)
	check("held key", keyEvent(0x10, false, false), true)
	check("a press of what is held", buttonDown("left", false), false)
	check("a press of what is held", keyEvent(0x10, true, false), false)
	check("another button", buttonUp("right", false), false)
	check("another key", keyEvent(0x11, false, false), false)
	check("not a release", ResolvedInputEvent{Kind: "wheel", Wheel: 120}, false)
	check("not a release", ResolvedInputEvent{Kind: "move"}, false)

	_, _ = g.send(buttonUp("left", false), failing.one)
	check("a release that failed", buttonUp("left", false), true)
	through(t, &g, buttonUp("left", false))
	check("released", buttonUp("left", false), false)
}

// A release of a prompt that Windows did not take is still held, so the next prompt tries it again.
func TestInputGateStillHeld(t *testing.T) {
	var g inputGate
	through(t, &g, keyEvent(0x10, true, true))
	release := keyEvent(0x10, false, true)
	if got := g.pause(); !reflect.DeepEqual(got, []ResolvedInputEvent{release}) {
		t.Fatalf("released %+v", got)
	}
	g.stillHeld(release)
	g.stillHeld(release) // no double entry
	g.resume()
	if !g.holds(release) {
		t.Fatal("not held")
	}
	through(t, &g, buttonDown("left", false))
	want := []ResolvedInputEvent{buttonUp("left", false), release}
	if got := g.pause(); !reflect.DeepEqual(got, want) {
		t.Fatalf("released %+v, want %+v", got, want)
	}
}

// Race test: once pause has returned, no event is sent, and whatever was pressed and not released is in the release.
func TestInputGateNothingIsSentAfterPauseReturned(t *testing.T) {
	for round := 0; round < 50; round++ {
		var g inputGate
		var closed atomic.Bool
		var mu sync.Mutex
		held := map[uint16]bool{}
		var sent atomic.Int32
		var wg sync.WaitGroup
		for w := 0; w < 4; w++ {
			vk := uint16(0x41 + w)
			wg.Add(1)
			go func() {
				defer wg.Done()
				for i := 0; i < 1000; i++ {
					paused, _ := g.send(keyEvent(vk, i%2 == 0, false), func(ev ResolvedInputEvent) error {
						if closed.Load() {
							t.Error("an event was sent after pause had returned")
						}
						mu.Lock()
						if ev.KeyDown {
							held[ev.VK] = true
						} else {
							delete(held, ev.VK)
						}
						mu.Unlock()
						sent.Add(1)
						return nil
					})
					if paused {
						return
					}
				}
			}()
		}
		for sent.Load() < int32(round) {
			time.Sleep(10 * time.Microsecond)
		}
		release := g.pause()
		closed.Store(true)
		wg.Wait()
		released := map[uint16]bool{}
		for _, ev := range release {
			released[ev.VK] = true
		}
		if len(release) != len(released) || !reflect.DeepEqual(released, held) {
			t.Fatalf("round %d: released %+v, held %v", round, release, held)
		}
	}
}

// slowTextBackend takes a moment for every event, as SendInput does, so that a prompt arrives inside a long text.
type slowTextBackend struct {
	Backend
	mu    sync.Mutex
	calls [][]ResolvedInputEvent
	n     atomic.Int32
}

func (b *slowTextBackend) SendInputEvents(evs []ResolvedInputEvent) error {
	b.mu.Lock()
	b.calls = append(b.calls, append([]ResolvedInputEvent(nil), evs...))
	b.mu.Unlock()
	b.n.Add(1)
	time.Sleep(200 * time.Microsecond)
	return nil
}

// A text goes to the backend one character at a time, so a prompt stops it in the middle.
func TestAPromptStopsATextInTheMiddle(t *testing.T) {
	b := &slowTextBackend{Backend: newBackend()}
	r, peer, ctx, _ := newTestRunner(t, b)
	go func() {
		for {
			if _, _, err := ReadFrame(peer); err != nil {
				return
			}
		}
	}()
	r.indicatorUp.Store(true)
	text := strings.Repeat("h\u00e9llo \u20ac\U0001F600 ", 200)
	payload := mustJSON(t, InputMsg{T: "input", Ev: []InputEvent{{K: "text", S: text}}})
	done := make(chan struct{})
	go func() {
		defer close(done)
		r.dispatch(ctx, payload)
	}()
	deadline := time.Now().Add(3 * time.Second)
	for b.n.Load() < 3 {
		if time.Now().After(deadline) {
			t.Fatal("the text never reached the backend")
		}
		time.Sleep(time.Millisecond)
	}
	r.gate.pause()
	at := b.n.Load()
	select {
	case <-done:
	case <-time.After(3 * time.Second):
		t.Fatal("the input did not end")
	}
	if n := b.n.Load(); n != at {
		t.Fatalf("%d characters were sent after pause had returned", n-at)
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	runes := []rune(text)
	if len(b.calls) >= len(runes) {
		t.Fatalf("the whole text of %d characters was sent", len(runes))
	}
	for i, evs := range b.calls {
		if len(evs) != 1 || evs[0].Kind != "text" || evs[0].Text != string(runes[i]) {
			t.Fatalf("call %d: %+v, want the one character %q", i, evs, string(runes[i]))
		}
	}
}
