// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"slices"
	"sync"
)

// inputGate stops remote input while a consent prompt is up. Its lock makes "a prompt opens" and "one event is
// sent" happen one after another. The zero value is open.
type inputGate struct {
	mu      sync.Mutex
	prompts int
	held    []ResolvedInputEvent // what remote input holds down, as the events that pressed it, oldest first
}

// send sends ev with one, unless a prompt is up: then paused is true and nothing is sent.
func (g *inputGate) send(ev ResolvedInputEvent, one func(ResolvedInputEvent) error) (paused bool, err error) {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.prompts > 0 {
		return true, nil
	}
	if err := one(ev); err != nil {
		return false, err
	}
	g.book(ev)
	return false, nil
}

// chord runs send, which presses keys and lets go of them in one call, unless a prompt is up: then paused is true and
// nothing is sent. Nothing is booked: it holds nothing down afterwards.
func (g *inputGate) chord(send func() error) (paused bool, err error) {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.prompts > 0 {
		return true, nil
	}
	return false, send()
}

// shut says whether a prompt is up.
func (g *inputGate) shut() bool {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.prompts > 0
}

// book keeps held in step with an event that was sent. g.mu is held.
func (g *inputGate) book(ev ResolvedInputEvent) {
	var press, release bool
	switch ev.Kind {
	case "down":
		press = true
	case "up":
		release = true
	case "key":
		press, release = ev.KeyDown, !ev.KeyDown
	}
	if !press && !release {
		return
	}
	i := g.find(ev)
	switch {
	case release && i >= 0:
		g.held = slices.Delete(g.held, i, i+1)
	case press && i >= 0: // pressed again: the latest press says whose it is
		g.held[i] = ev
	case press:
		g.held = append(g.held, ev)
	}
}

// find is the place in held of the button or key of ev, -1 when it is not held. g.mu is held.
func (g *inputGate) find(ev ResolvedInputEvent) int {
	return slices.IndexFunc(g.held, func(h ResolvedInputEvent) bool {
		if ev.Kind == "key" {
			return h.Kind == "key" && h.VK == ev.VK
		}
		return h.Kind == "down" && h.Button == ev.Button
	})
}

// holds says whether ev is the release of a button or key that remote input holds down.
func (g *inputGate) holds(ev ResolvedInputEvent) bool {
	if ev.Kind != "up" && (ev.Kind != "key" || ev.KeyDown) {
		return false
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.find(ev) >= 0
}

// stillHeld takes back a release of pause that failed: its press is held again, unless it was pressed anew. It goes
// in front, as it is older than what else is held and the releases come newest first.
func (g *inputGate) stillHeld(release ResolvedInputEvent) {
	switch release.Kind {
	case "up":
		release.Kind = "down"
	case "key":
		release.KeyDown = true
	default:
		return
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.find(release) < 0 {
		g.held = slices.Insert(g.held, 0, release)
	}
}

// pause closes the gate: once it has returned, send sends nothing. The first prompt gets the releases of all that
// is held, newest first, each with the mark of its press; the caller sends them.
func (g *inputGate) pause() (release []ResolvedInputEvent) {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.prompts++
	if g.prompts > 1 {
		return nil
	}
	for _, h := range slices.Backward(g.held) {
		if h.Kind == "down" {
			h.Kind = "up"
		} else {
			h.KeyDown = false
		}
		release = append(release, h)
	}
	g.held = nil
	return release
}

// resume takes back one pause.
func (g *inputGate) resume() {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.prompts > 0 {
		g.prompts--
	}
}

// byCharacter splits every text into one event per character, so that the gate can close in the middle of one.
func byCharacter(evs []ResolvedInputEvent) []ResolvedInputEvent {
	out := make([]ResolvedInputEvent, 0, len(evs))
	for _, ev := range evs {
		if ev.Kind != "text" {
			out = append(out, ev)
			continue
		}
		for _, c := range ev.Text {
			one := ev
			one.Text = string(c)
			out = append(out, one)
		}
	}
	return out
}

// countsAsRefused says whether a dropped event is counted, in input_refused and in input_failed: a button or key
// press, a wheel step or a typed character (one event of byCharacter). Releases and moves are not.
func countsAsRefused(ev ResolvedInputEvent) bool {
	switch ev.Kind {
	case "down", "wheel", "text":
		return true
	case "key":
		return ev.KeyDown
	}
	return false
}
