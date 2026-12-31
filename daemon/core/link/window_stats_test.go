// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"context"
	"testing"
	"testing/synctest"
	"time"
)

// What the flow-control window reports about each stream's pictures (ScreenStats). The clock is that of the bubble, so
// every duration is exact.

// statsFrame writes a frame of one tile of n bytes, which takes no time.
func statsFrame(t *testing.T, w *ScreenWindow, stream byte, n int) uint32 {
	t.Helper()
	seq, err := w.Acquire(t.Context(), stream)
	if err != nil {
		t.Fatal(err)
	}
	w.Sent(stream, seq, n, true)
	return seq
}

// statsWaiter asks for one more frame on its own goroutine; the channel gives the seq once the window lets it go.
func statsWaiter(t *testing.T, w *ScreenWindow, stream byte) <-chan uint32 {
	got := make(chan uint32, 1)
	ctx := t.Context()
	go func() {
		seq, err := w.Acquire(ctx, stream)
		if err == nil {
			got <- seq
		}
	}()
	synctest.Wait()
	return got
}

func statsFreed(t *testing.T, got <-chan uint32) uint32 {
	t.Helper()
	synctest.Wait()
	select {
	case seq := <-got:
		return seq
	default:
		t.Fatal("the frame is still waiting for a slot")
		return 0
	}
}

func TestScreenStatsAckTimesLandInTheirBucket(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		w := NewScreenWindow()
		defer w.Close()
		var want [len(AckBounds) + 1]uint64
		ack := func(after time.Duration, bucket int) {
			t.Helper()
			seq := statsFrame(t, w, 0, 10)
			time.Sleep(after)
			w.Ack(seq)
			want[bucket]++
			if got := w.Stats(0).Acks; got != want {
				t.Fatalf("an ack after %v: buckets %v, want %v", after, got, want)
			}
		}
		for i, bound := range AckBounds {
			ack(bound, i)                   // exactly on the bound: still within it
			ack(bound+time.Nanosecond, i+1) // just past it: the next one
		}
		ack(10*time.Second, len(AckBounds))
		if got := w.Stats(0).AckMax; got != 10*time.Second {
			t.Errorf("AckMax = %v, want 10s", got)
		}

		// the time runs from the end of writing the frame, not from its start
		seq, err := w.Acquire(t.Context(), 0)
		if err != nil {
			t.Fatal(err)
		}
		time.Sleep(time.Second)
		w.Sent(0, seq, 10, true)
		time.Sleep(50 * time.Millisecond)
		w.Ack(seq)
		want[0]++
		if got := w.Stats(0).Acks; got != want {
			t.Errorf("a slow write counted into the ack time: buckets %v, want %v", got, want)
		}
	})
}

func TestScreenStatsACumulativeAckCountsEveryFrame(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		w := NewScreenWindow()
		defer w.Close()
		statsFrame(t, w, 0, 1000)
		time.Sleep(300 * time.Millisecond)
		statsFrame(t, w, 0, 1000)
		time.Sleep(300 * time.Millisecond)
		last := statsFrame(t, w, 0, 1000)
		time.Sleep(100 * time.Millisecond)
		w.Ack(last)
		// 700 ms, 400 ms and 100 ms
		want := [len(AckBounds) + 1]uint64{0: 1, 2: 1, 3: 1}
		st := w.Stats(0)
		if st.Acks != want || st.AckedBytes != 3000 || st.WrittenBytes != 3000 || st.Unacked != 0 || st.OldestUnacked != 0 ||
			st.AckMax != 700*time.Millisecond {
			t.Errorf("after one ack for three frames: %+v", st)
		}
	})
}

func TestScreenStatsWaitingAndWritingAreKeptApart(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		w := NewScreenWindow()
		defer w.Close()
		check := func(when string, wait, write time.Duration) {
			t.Helper()
			if st := w.Stats(0); st.AckWait != wait || st.Write != write {
				t.Fatalf("%s: AckWait %v Write %v, want %v and %v", when, st.AckWait, st.Write, wait, write)
			}
		}
		first, err := w.Acquire(t.Context(), 0)
		if err != nil {
			t.Fatal(err)
		}
		time.Sleep(300 * time.Millisecond)
		check("while the tile is being written", 0, 300*time.Millisecond)
		w.Sent(0, first, 1000, true)
		time.Sleep(200 * time.Millisecond)
		check("after the write", 0, 300*time.Millisecond)
		for i := 1; i < MaxUnackedFrames; i++ {
			statsFrame(t, w, 0, 1000)
		}
		got := statsWaiter(t, w, 0)
		time.Sleep(2 * time.Second)
		synctest.Wait()
		check("while a frame waits for a slot", 2*time.Second, 300*time.Millisecond)
		w.Ack(first)
		seq := statsFreed(t, got)
		check("after the wait", 2*time.Second, 300*time.Millisecond)
		time.Sleep(time.Second)
		check("while the freed frame is written", 2*time.Second, 1300*time.Millisecond)
		w.Sent(0, seq, 1000, true)
		check("at the end", 2*time.Second, 1300*time.Millisecond)
	})
}

func TestScreenStatsAStallClearIsCountedAndIsNotAnAck(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		w := NewScreenWindow()
		defer w.Close()
		var last uint32
		for range MaxUnackedFrames {
			last = statsFrame(t, w, 0, 1000)
		}
		got := statsWaiter(t, w, 0)
		time.Sleep(StallTimeout - time.Millisecond)
		synctest.Wait()
		if st := w.Stats(0); st.StallClears != 0 || st.Unacked != MaxUnackedFrames {
			t.Fatalf("before StallTimeout: %+v", st)
		}
		time.Sleep(2 * time.Millisecond)
		seq := statsFreed(t, got)

		noAck := func(when string, clears uint64) {
			t.Helper()
			st := w.Stats(0)
			if st.StallClears != clears || st.Acks != [len(AckBounds) + 1]uint64{} || st.AckedBytes != 0 || st.AckMax != 0 {
				t.Fatalf("%s: %+v", when, st)
			}
		}
		noAck("after the clear", 1)
		if st := w.Stats(0); st.Unacked != 0 || st.AckWait < StallTimeout || st.AckWait > StallTimeout+time.Millisecond {
			t.Fatalf("after the clear: %+v", st)
		}
		w.Ack(last) // the ack of a cleared frame comes too late to count
		noAck("after a late ack", 1)

		w.Sent(0, seq, 1000, true)
		w.Reset(0)
		noAck("after a reset", 1)
		if st := w.Stats(0); st.Unacked != 0 || st.OldestUnacked != 0 || st.WrittenBytes != 1000*(MaxUnackedFrames+1) {
			t.Fatalf("after a reset: %+v", st)
		}
		w.Ack(seq)
		noAck("after the ack of a forgotten frame", 1)
	})
}

func TestAckPeakIsTheLongestAckSinceTheCallBefore(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		w := NewScreenWindow()
		defer w.Close()
		statsFrame(t, w, 1, 100)
		time.Sleep(3 * time.Second)
		b := statsFrame(t, w, 1, 100)
		time.Sleep(time.Second)
		if p := w.AckPeak(1); p != 0 {
			t.Errorf("before an ack: %v", p)
		}
		w.Ack(b) // acks both: 4 s and 1 s
		w.Reset(1)
		if p, other := w.AckPeak(1), w.AckPeak(2); p != 4*time.Second || other != 0 {
			t.Errorf("peaks %v and %v, want 4s and 0", p, other)
		}
		if p := w.AckPeak(1); p != 0 {
			t.Errorf("read twice: %v", p)
		}
	})
}

func TestScreenStatsOfTwoStreamsAndSub(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		w := NewScreenWindow()
		defer w.Close()
		ctx := context.Background()
		// stream 1: one frame of two tiles
		a, err := w.Acquire(ctx, 1)
		if err != nil {
			t.Fatal(err)
		}
		w.Sent(1, a, 100, false)
		b, err := w.Acquire(ctx, 1)
		if err != nil {
			t.Fatal(err)
		}
		w.Sent(1, b, 50, true)
		time.Sleep(200 * time.Millisecond)
		c := statsFrame(t, w, 2, 700)
		time.Sleep(time.Second)

		s1, s2 := w.Stats(1), w.Stats(2)
		if s1.WrittenBytes != 150 || s1.Unacked != 1 || s1.OldestUnacked != 1200*time.Millisecond {
			t.Errorf("stream 1: %+v", s1)
		}
		if s2.WrittenBytes != 700 || s2.Unacked != 1 || s2.OldestUnacked != time.Second {
			t.Errorf("stream 2: %+v", s2)
		}
		if other := w.Stats(9); other != (ScreenStats{}) {
			t.Errorf("a stream with no picture: %+v", other)
		}
		w.Ack(b)
		s1, s2 = w.Stats(1), w.Stats(2)
		if s1.AckedBytes != 150 || s1.Acks != ([len(AckBounds) + 1]uint64{4: 1}) || s1.AckMax != 1200*time.Millisecond || s1.Unacked != 0 {
			t.Errorf("stream 1 after its ack: %+v", s1)
		}
		if s2.AckedBytes != 0 || s2.Acks != ([len(AckBounds) + 1]uint64{}) || s2.Unacked != 1 {
			t.Errorf("stream 2 after the ack of stream 1: %+v", s2)
		}
		w.Ack(c)
		if s2 = w.Stats(2); s2.AckedBytes != 700 || s2.Acks != ([len(AckBounds) + 1]uint64{3: 1}) || s2.AckMax != time.Second {
			t.Errorf("stream 2 after its ack: %+v", s2)
		}

		before := w.Stats(1)
		d, err := w.Acquire(ctx, 1)
		if err != nil {
			t.Fatal(err)
		}
		time.Sleep(5 * time.Millisecond)
		w.Sent(1, d, 300, true)
		time.Sleep(50 * time.Millisecond)
		w.Ack(d)
		statsFrame(t, w, 1, 40)
		time.Sleep(10 * time.Millisecond)
		got := w.Stats(1).Sub(before)
		want := ScreenStats{Write: 5 * time.Millisecond, WrittenBytes: 340, AckedBytes: 300, Acks: [len(AckBounds) + 1]uint64{0: 1},
			AckMax: 1200 * time.Millisecond, Unacked: 1, OldestUnacked: 10 * time.Millisecond,
			// the gauges are those of the later reading: 300 bytes in 55 ms, and the most that was unacked at once
			Limit: 65536, Rate: 5454, MaxUnackedBytes: 300}
		if got != want {
			t.Errorf("Sub = %+v, want %+v", got, want)
		}
	})
}
