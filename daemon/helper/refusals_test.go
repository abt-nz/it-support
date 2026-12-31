// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"context"
	"reflect"
	"sync"
	"testing"
	"time"
)

// The helper's reports of what it dropped: the first at once, then at most one round per 5 s, the sums per window and
// per viewer or agent. note is called in a window hook, so it never blocks.

type reportAt struct {
	msg InputRefusedMsg
	at  time.Time
}

// newTestRefusals returns a reporter whose messages arrive on the channel. Each send first waits for gate, if any.
func newTestRefusals(t *testing.T, gate <-chan struct{}) (*refusals, <-chan reportAt) {
	ch := make(chan reportAt, 1024)
	r := newRefusals(func(m InputRefusedMsg) {
		if gate != nil {
			<-gate
		}
		ch <- reportAt{m, time.Now()}
	})
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	go r.run(ctx)
	return r, ch
}

func nextReport(t *testing.T, ch <-chan reportAt, within time.Duration) reportAt {
	t.Helper()
	select {
	case r := <-ch:
		return r
	case <-time.After(within):
		t.Fatalf("no report within %v", within)
	}
	return reportAt{}
}

func report(window, by string, count int) InputRefusedMsg {
	return InputRefusedMsg{T: "input_refused", Window: window, By: by, Count: count}
}

func TestRefusalsTheFirstAtOnceThenOneRoundPerFiveSeconds(t *testing.T) {
	t.Parallel()
	r, ch := newTestRefusals(t, nil)
	start := time.Now()
	r.note("prompt", false, 3)
	first := nextReport(t, ch, time.Second)
	if want := report("prompt", "agent", 3); !reflect.DeepEqual(first.msg, want) {
		t.Fatalf("first report %+v, want %+v", first.msg, want)
	}

	r.note("prompt", false, 1)
	r.note("indicator", false, 4)
	r.note("prompt", true, 1)
	r.note("indicator", true, 1)
	r.note("prompt", false, 1)

	got := map[[2]string]int{}
	for len(got) < 4 {
		m := nextReport(t, ch, 8*time.Second)
		if since := m.at.Sub(start); since < 4900*time.Millisecond {
			t.Fatalf("a second round %v after the first: %+v", since, m.msg)
		}
		k := [2]string{m.msg.Window, m.msg.By}
		if _, twice := got[k]; twice || m.msg.T != "input_refused" {
			t.Fatalf("one message per pair: %+v", m.msg)
		}
		got[k] = m.msg.Count
	}
	want := map[[2]string]int{{"prompt", "agent"}: 2, {"prompt", "viewer"}: 1, {"indicator", "agent"}: 4, {"indicator", "viewer"}: 1}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("sums %v, want %v", got, want)
	}
	select {
	case m := <-ch:
		t.Fatalf("a report with nothing counted: %+v", m.msg)
	case <-time.After(300 * time.Millisecond):
	}
}

// Race test: many callers while the sender is stuck. No call waits for it, and nothing is lost.
func TestRefusalsNoteNeverBlocksAndCountsEverything(t *testing.T) {
	t.Parallel()
	gate := make(chan struct{})
	r, ch := newTestRefusals(t, gate)
	const workers, each = 8, 500
	done := make(chan struct{})
	go func() {
		defer close(done)
		var wg sync.WaitGroup
		for w := 0; w < workers; w++ {
			wg.Add(1)
			go func() {
				defer wg.Done()
				for i := 0; i < each; i++ {
					r.note("indicator", w%2 == 0, 1)
				}
			}()
		}
		wg.Wait()
	}()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		close(gate)
		t.Fatal("note blocked on the sender")
	}
	close(gate)
	sums := map[string]int{}
	for sums["viewer"]+sums["agent"] < workers*each {
		m := nextReport(t, ch, 12*time.Second).msg
		if m.Window != "indicator" {
			t.Fatalf("report %+v", m)
		}
		sums[m.By] += m.Count
	}
	if sums["viewer"] != workers*each/2 || sums["agent"] != workers*each/2 {
		t.Fatalf("sums %v", sums)
	}
}
