// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"slices"
	"testing"
	"time"
)

// The one limiter of the action rows' redraws (PROTOCOL.md "AI actions"), with a clock and a UI thread the test moves.

type paceClock struct {
	at      time.Time
	waiting []paceCall
}

type paceCall struct {
	due time.Time
	f   func()
}

func (c *paceClock) now() time.Time { return c.at }

func (c *paceClock) after(d time.Duration, f func()) {
	c.waiting = append(c.waiting, paceCall{c.at.Add(max(0, d)), f})
}

// run makes every call that is due, as a free UI thread does.
func (c *paceClock) run() {
	for i := 0; i < len(c.waiting); i++ {
		if call := c.waiting[i]; !call.due.After(c.at) {
			c.waiting = slices.Delete(c.waiting, i, i+1)
			i = -1
			call.f()
		}
	}
}

func (c *paceClock) pass(d time.Duration) {
	c.at = c.at.Add(d)
	c.run()
}

func newPace(c *paceClock, run func(int)) *latest[int] {
	return &latest[int]{every: 250 * time.Millisecond, now: c.now, after: c.after, run: run}
}

func TestPaceLimitsRedrawsAndDrawsTheLast(t *testing.T) {
	c := &paceClock{at: time.Unix(1000, 0)}
	var drawnAt []time.Time
	var values []int
	p := newPace(c, func(v int) { drawnAt, values = append(drawnAt, c.at), append(values, v) })
	p.put(0)
	c.run()
	if !slices.Equal(values, []int{0}) {
		t.Fatalf("the first value does not wait: %v", values)
	}
	for i := 1; i < 1000; i++ {
		c.pass(time.Millisecond)
		p.put(i)
		if len(c.waiting) > 1 {
			t.Fatalf("%d calls wait", len(c.waiting))
		}
	}
	if len(values) > 5 {
		t.Fatalf("%d redraws within 1 s: %v", len(values), values)
	}
	c.pass(time.Second)
	if values[len(values)-1] != 999 || len(c.waiting) != 0 {
		t.Fatalf("drawn %v, %d waiting", values, len(c.waiting))
	}
	for i := 1; i < len(drawnAt); i++ {
		if d := drawnAt[i].Sub(drawnAt[i-1]); d < 250*time.Millisecond {
			t.Fatalf("redraws %v apart", d)
		}
	}
}

// While the UI thread is held (the user drags the window) at most one call waits; it then draws the newest state.
func TestPaceKeepsOneCallWhileTheThreadIsHeld(t *testing.T) {
	c := &paceClock{at: time.Unix(1000, 0)}
	var values []int
	p := newPace(c, func(v int) { values = append(values, v) })
	for i := 0; i < 5000; i++ {
		c.at = c.at.Add(time.Millisecond)
		p.put(i)
		if len(c.waiting) != 1 {
			t.Fatalf("after %d puts %d calls wait", i+1, len(c.waiting))
		}
	}
	c.run()
	if !slices.Equal(values, []int{4999}) {
		t.Fatalf("drawn %v", values)
	}
	c.pass(time.Second)
	if len(values) != 1 {
		t.Fatalf("drawn again without a new value: %v", values)
	}
}

func TestPaceTakesAValuePutWhileDrawing(t *testing.T) {
	c := &paceClock{at: time.Unix(1000, 0)}
	var values []int
	var p *latest[int]
	p = newPace(c, func(v int) {
		values = append(values, v)
		if v == 1 {
			p.put(2)
		}
	})
	p.put(1)
	c.run()
	c.pass(250 * time.Millisecond)
	if !slices.Equal(values, []int{1, 2}) {
		t.Fatalf("drawn %v", values)
	}
}
