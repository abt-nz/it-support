// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"syscall"
	"testing"
	"time"
)

// The helper's reports of input that Windows did not take: the sums per kind and per viewer or agent, the first at
// once, then one round per period. The 5 s of that period are covered by the tests of refusals, which share the clock.

func failedReport(kind, by string, count int, errno uint32) InputFailedMsg {
	return InputFailedMsg{T: "input_failed", Kind: kind, By: by, Count: count, Errno: errno}
}

func TestInputFailedMessageHasEveryField(t *testing.T) {
	b, err := json.Marshal(failedReport("move", "agent", 0, 0))
	if err != nil {
		t.Fatal(err)
	}
	var got map[string]any
	if err := json.Unmarshal(b, &got); err != nil {
		t.Fatal(err)
	}
	want := map[string]any{"t": "input_failed", "kind": "move", "by": "agent", "count": float64(0), "errno": float64(0)}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("message %v, want %v", got, want)
	}
}

func TestInputFailuresSumsOneMessagePerKindAndSender(t *testing.T) {
	f := newInputFailures(func(InputFailedMsg) {})
	if got := f.take(); len(got) != 0 {
		t.Fatalf("nothing was noted: %+v", got)
	}
	f.note("move", false, 0, 5) // count 0 is a report too
	f.note("button", false, 1, 5)
	f.note("key", true, 1, 0)
	f.note("text", false, 3, 5)
	f.note("text", true, 1, 1)
	f.note("wheel", false, 2, 5)
	f.note("text", false, 4, 6) // the counts are summed, the error number is the newest
	f.note("wheel", false, 0, 9)
	want := []InputFailedMsg{
		failedReport("text", "viewer", 1, 1),
		failedReport("text", "agent", 7, 6),
		failedReport("key", "viewer", 1, 0),
		failedReport("button", "agent", 1, 5),
		failedReport("wheel", "agent", 2, 9),
		failedReport("move", "agent", 0, 5),
	}
	if got := f.take(); !reflect.DeepEqual(got, want) {
		t.Fatalf("taken %+v, want %+v", got, want)
	}
	if got := f.take(); len(got) != 0 {
		t.Fatalf("taken twice: %+v", got)
	}
}

func TestInputFailuresCountStaysInTheLimit(t *testing.T) {
	f := newInputFailures(func(InputFailedMsg) {})
	f.note("text", false, 999999, 1)
	f.note("text", false, 5, 2)
	want := []InputFailedMsg{failedReport("text", "agent", 1000000, 2)}
	if got := f.take(); !reflect.DeepEqual(got, want) {
		t.Fatalf("taken %+v, want %+v", got, want)
	}
}

func TestNoteOnNoInputFailuresDoesNothing(t *testing.T) {
	var f *inputFailures
	f.note("text", false, 1, 5)
}

type failureAt struct {
	msg InputFailedMsg
	at  time.Time
}

func newTestFailures(t *testing.T, every time.Duration) (*inputFailures, <-chan failureAt) {
	ch := make(chan failureAt, 64)
	f := newInputFailures(func(m InputFailedMsg) { ch <- failureAt{m, time.Now()} })
	f.every = every
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	go f.run(ctx)
	return f, ch
}

func nextFailure(t *testing.T, ch <-chan failureAt) failureAt {
	t.Helper()
	select {
	case m := <-ch:
		return m
	case <-time.After(5 * time.Second):
		t.Fatal("no report")
	}
	return failureAt{}
}

func TestInputFailuresTheFirstAtOnce(t *testing.T) {
	f, ch := newTestFailures(t, time.Hour)
	f.note("move", false, 0, 5)
	if got, want := nextFailure(t, ch).msg, failedReport("move", "agent", 0, 5); got != want {
		t.Fatalf("first report %+v, want %+v", got, want)
	}
	f.note("text", false, 2, 5)
	select {
	case m := <-ch:
		t.Fatalf("a second report inside the period: %+v", m.msg)
	case <-time.After(200 * time.Millisecond):
	}
}

func TestInputFailuresTheNextRoundAfterThePeriod(t *testing.T) {
	const every = 200 * time.Millisecond
	f, ch := newTestFailures(t, every)
	f.note("text", false, 1, 5)
	last := nextFailure(t, ch)
	f.note("text", false, 2, 6)
	f.note("text", false, 3, 7)
	// a slow runner may spread the two over two rounds; each round still waits the period
	for sum := 0; sum < 5; {
		m := nextFailure(t, ch)
		if gap := m.at.Sub(last.at); gap < every {
			t.Fatalf("a round %v after the one before: %+v", gap, m.msg)
		}
		if m.msg.Kind != "text" || m.msg.By != "agent" || (m.msg.Errno != 6 && m.msg.Errno != 7) {
			t.Fatalf("report %+v", m.msg)
		}
		sum, last = sum+m.msg.Count, m
		if sum > 5 || (sum == 5 && m.msg.Errno != 7) {
			t.Fatalf("sum %d with %+v", sum, m.msg)
		}
	}
}

func TestFailedKind(t *testing.T) {
	for kind, want := range map[string]string{
		"down": "button", "up": "button", "text": "text", "key": "key", "wheel": "wheel", "move": "move",
	} {
		if got := failedKind(ResolvedInputEvent{Kind: kind}); got != want {
			t.Errorf("failedKind(%q) = %q, want %q", kind, got, want)
		}
	}
}

func TestInputFailedErrno(t *testing.T) {
	for _, c := range []struct {
		err  error
		want uint32
	}{
		{fmt.Errorf("helper: SendInput(key): %w", syscall.Errno(5)), 5},
		{syscall.Errno(0), 0},
		{errors.New("unknown button"), 0},
	} {
		if got := callErrno(c.err); got != c.want {
			t.Errorf("callErrno(%v) = %d, want %d", c.err, got, c.want)
		}
	}
}
