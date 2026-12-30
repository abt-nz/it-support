// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"context"
	"fmt"
	"math/rand/v2"
	"testing"
	"testing/synctest"
	"time"
)

// The measured rate and the limit that follows it: what may be unacked when a new frame of a stream starts is what the
// line carries in PipelineTime, never under PipelineBytes and never over MaxPipelineBytes. The clock is the window's
// own, set by hand; nothing waits.

type clockWindow struct {
	*ScreenWindow
	t          *testing.T
	start, now time.Time
}

func newClockWindow(t *testing.T) *clockWindow {
	t.Helper()
	w := &clockWindow{ScreenWindow: NewScreenWindow(), t: t, start: time.Unix(1000, 0)}
	w.now = w.start
	w.ScreenWindow.now = func() time.Time { return w.now }
	t.Cleanup(w.Close)
	return w
}

// at sets the clock to d after the start.
func (w *clockWindow) at(d time.Duration) { w.now = w.start.Add(d) }

// frame writes a frame of one tile of n bytes now.
func (w *clockWindow) frame(stream byte, n int) uint32 {
	seq := w.Assign(stream)
	w.Sent(stream, seq, n, true)
	return seq
}

func (w *clockWindow) ready(stream byte) bool {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.readyLocked(stream)
}

func (w *clockWindow) wantRate(when string, stream byte, rate int64, limit int) {
	w.t.Helper()
	if st := w.Stats(stream); st.Rate != rate || st.Limit != limit {
		w.t.Errorf("%s: stream %d has Rate %d and Limit %d, want %d and %d", when, stream, st.Rate, st.Limit, rate, limit)
	}
}

func (w *clockWindow) wantReady(when string, stream byte, want bool) {
	w.t.Helper()
	if got := w.ready(stream); got != want {
		w.t.Errorf("%s: stream %d ready=%v, want %v (%+v)", when, stream, got, want, w.Stats(stream))
	}
}

const ms = time.Millisecond

func TestRateOfOneFrame(t *testing.T) { // R1
	w := newClockWindow(t)
	seq := w.frame(0, 70_000)
	w.at(250 * ms)
	w.Ack(seq)
	w.wantRate("after the ack", 0, 280_000, 140_000)
	w.frame(0, 140_000)
	w.wantReady("140 000 unacked", 0, true)
	w.frame(0, 1)
	w.wantReady("140 001 unacked", 0, false)
}

func TestLimitStaysWithinItsBounds(t *testing.T) { // R2
	t.Run("floor", func(t *testing.T) {
		w := newClockWindow(t)
		seq := w.frame(0, 10_000)
		w.at(250 * ms)
		w.Ack(seq)
		w.wantRate("after a slow ack", 0, 40_000, 65_536)
		w.frame(0, 65_536)
		w.wantReady("65 536 unacked", 0, true)
		w.frame(0, 1)
		w.wantReady("65 537 unacked", 0, false)
	})
	t.Run("ceiling", func(t *testing.T) {
		w := newClockWindow(t)
		seq := w.frame(0, 200_000)
		w.at(250 * ms)
		w.Ack(seq)
		w.wantRate("after a fast ack", 0, 800_000, 262_144)
		w.frame(0, 262_144)
		w.wantReady("262 144 unacked", 0, true)
		w.frame(0, 1)
		w.wantReady("262 145 unacked", 0, false)
	})
	t.Run("frames", func(t *testing.T) {
		w := newClockWindow(t)
		seq := w.frame(0, 200_000)
		w.at(250 * ms)
		w.Ack(seq)
		for range 3 {
			w.frame(0, 1000)
		}
		w.wantReady("three unacked", 0, true)
		w.frame(0, 1000)
		w.wantReady("four unacked", 0, false)
	})
}

func TestRateCountsFramesInFlight(t *testing.T) { // R3
	w := newClockWindow(t)
	a := w.frame(0, 70_000)
	w.at(100 * ms)
	b := w.frame(0, 70_000)
	w.at(250 * ms)
	w.Ack(a)
	w.wantRate("after the first ack", 0, 280_000, 140_000)
	w.at(350 * ms)
	w.Ack(b)
	w.wantRate("after the second ack", 0, 400_000, 200_000)
}

func TestRateDoesNotCountWhatAnEarlierFrameHadOnTheLine(t *testing.T) { // R4: a line of 125 kB/s
	w := newClockWindow(t)
	a := w.frame(0, 60_000)
	w.at(500 * ms)
	b := w.frame(0, 5_000)
	w.at(530 * ms)
	w.Ack(a)
	w.at(570 * ms)
	w.Ack(b)
	w.wantRate("after both acks", 0, 114_035, 65_536)
}

func TestRateOfBunchedAcks(t *testing.T) { // R5
	w := newClockWindow(t)
	a, b, c := w.frame(0, 10_000), w.frame(0, 10_000), w.frame(0, 10_000)
	w.at(time.Second)
	w.Ack(a)
	d := w.frame(0, 1_000)
	w.Ack(b)
	w.Ack(c)
	w.at(1058 * ms)
	w.Ack(d)
	w.wantRate("after the bunch and the next ack", 0, 30_000, 65_536)
}

func TestRateIsForgotten(t *testing.T) { // R6
	w := newClockWindow(t)
	a := w.frame(0, 200_000)
	w.at(250 * ms)
	w.Ack(a)
	w.wantRate("the first sample", 0, 800_000, 262_144)
	w.at(time.Second)
	b := w.frame(0, 70_000)
	w.at(1250 * ms)
	w.Ack(b)
	w.wantRate("a smaller sample does not replace it", 0, 800_000, 262_144)
	w.at(2250 * ms)
	w.wantRate("2 s after its ack", 0, 800_000, 262_144)
	w.at(2250*ms + time.Nanosecond)
	w.wantRate("just over 2 s after its ack", 0, 280_000, 140_000)
	w.at(3250*ms + time.Nanosecond)
	w.wantRate("2 s after the last ack", 0, 0, 65_536)
}

func TestRateAfterIdle(t *testing.T) { // R7
	w := newClockWindow(t)
	a := w.frame(0, 70_000)
	w.at(250 * ms)
	w.Ack(a)
	w.wantRate("before the idle time", 0, 280_000, 140_000)
	w.at(10 * time.Second)
	w.wantRate("after the idle time", 0, 0, 65_536)
	w.wantReady("after the idle time", 0, true)
	b := w.frame(0, 70_000)
	w.at(10250 * ms)
	w.Ack(b)
	w.wantRate("the first ack after the idle time", 0, 280_000, 140_000)
}

// R8
func TestResetForgetsTheRate(t *testing.T) {
	// two gives each stream a rate of its own: 280 000 and 400 000.
	two := func(t *testing.T) *clockWindow {
		w := newClockWindow(t)
		a := w.frame(1, 70_000)
		w.at(250 * ms)
		w.Ack(a)
		b := w.frame(2, 100_000)
		w.at(500 * ms)
		w.Ack(b)
		w.wantRate("before the reset", 1, 280_000, 140_000)
		w.wantRate("before the reset", 2, 400_000, 200_000)
		return w
	}
	t.Run("Reset", func(t *testing.T) {
		w := two(t)
		w.Reset(1)
		w.wantRate("the reset stream", 1, 0, 65_536)
		w.wantRate("the other stream", 2, 400_000, 200_000)
	})
	t.Run("ResetAll", func(t *testing.T) {
		w := two(t)
		w.ResetAll()
		w.wantRate("all reset", 1, 0, 65_536)
		w.wantRate("all reset", 2, 0, 65_536)
	})

	// next is a frame of 10 000 at 1.0, acked at 1.1: nothing from before the reset is counted with it.
	next := func(w *clockWindow) {
		w.at(time.Second)
		seq := w.frame(1, 10_000)
		w.at(1100 * ms)
		w.Ack(seq)
		w.wantRate("the frame after the reset", 1, 100_000, 65_536)
	}
	for _, r := range []struct {
		name  string
		reset func(w *clockWindow)
	}{
		{"Reset", func(w *clockWindow) { w.Reset(1) }},
		{"ResetAll", func(w *clockWindow) { w.ResetAll() }},
	} {
		t.Run(r.name+" with a frame unacked", func(t *testing.T) {
			w := newClockWindow(t)
			w.frame(1, 50_000)
			w.at(100 * ms)
			r.reset(w)
			w.wantRate("after the reset", 1, 0, 65_536)
			next(w)
		})
		for _, eof := range []bool{true, false} {
			t.Run(fmt.Sprintf("%s between Assign and Sent, end of frame %v", r.name, eof), func(t *testing.T) {
				w := newClockWindow(t)
				a := w.frame(1, 5_000)
				w.at(10 * ms)
				w.Ack(a)
				w.wantRate("before the reset", 1, 500_000, 250_000)
				// a tile that does not end its frame is larger, so that counting it into the next frame shows
				n := 5_000
				if !eof {
					n = 50_000
				}
				seq := w.Assign(1)
				r.reset(w)
				w.Sent(1, seq, n, eof)
				w.wantRate("after the reset", 1, 0, 65_536)
				w.at(500 * ms)
				w.Ack(seq)
				w.wantRate("the frame that spans the reset gives no sample", 1, 0, 65_536)
				next(w)
				if got := w.Stats(1).MaxUnackedBytes; got != 10_000 {
					t.Errorf("MaxUnackedBytes = %d, want 10000: the next frame counts its own bytes only", got)
				}
			})
		}
	}
}

// clearedWhileOpen is a window where a frame of 2 000 bytes spans the stall clear of 15 s: its end is written at 16 and not
// acked; the returned seq is that of its end.
func clearedWhileOpen(t *testing.T) (*clockWindow, uint32) {
	t.Helper()
	w := newClockWindow(t)
	w.frame(0, 60_000)
	w.at(time.Second)
	first := w.Assign(0)
	w.Sent(0, first, 1_000, false)
	w.at(15 * time.Second)
	if st := w.Stats(0); st.StallClears != 1 {
		t.Fatalf("at 15 s: %+v", st)
	}
	w.at(16 * time.Second)
	end := w.Assign(0)
	w.Sent(0, end, 1_000, true)
	return w, end
}

func TestNoSampleSpansTheStallClear(t *testing.T) { // R9
	w, end := clearedWhileOpen(t)
	w.at(16100 * ms)
	w.Ack(end)
	w.wantRate("the frame that was open at the clear", 0, 0, 65_536)
	w.at(17 * time.Second)
	seq := w.frame(0, 70_000)
	w.at(17250 * ms)
	w.Ack(seq)
	w.wantRate("the next frame", 0, 280_000, 140_000)
	if n := w.Stats(0).StallClears; n != 1 {
		t.Errorf("StallClears = %d, want 1", n)
	}

	// A frame that starts before the ack of the spanning one is sampled from its own first tile.
	w, _ = clearedWhileOpen(t)
	w.at(16050 * ms)
	seq = w.frame(0, 60_000)
	w.at(16300 * ms)
	w.Ack(seq)
	w.wantRate("the frame written while the spanning one was unacked", 0, 240_000, 120_000)
}

// lateAckState is a window with a rate of 800 000 from an ack at 0.25 and 100 000 bytes written then and not acked.
func lateAckState(t *testing.T) (*clockWindow, uint32) {
	t.Helper()
	w := newClockWindow(t)
	a := w.frame(0, 200_000)
	w.at(250 * ms)
	w.Ack(a)
	return w, w.frame(0, 100_000)
}

func TestLateAckShrinksTheLimit(t *testing.T) { // R10
	w, seq := lateAckState(t)
	w.at(1250 * ms)
	w.wantRate("an ack 1 s late", 0, 800_000, 262_144)
	w.wantReady("an ack 1 s late", 0, true)
	w.at(1250*ms + time.Nanosecond)
	w.wantRate("an ack over 1 s late", 0, 800_000, 65_536)
	w.wantReady("an ack over 1 s late", 0, false)
	w.Ack(seq)
	w.wantReady("after the ack", 0, true)
}

// R11: between events the limit never rises, so a waiter needs no timer for it.
func TestTheLimitOnlyShrinksWithTime(t *testing.T) {
	t.Run("clock", func(t *testing.T) {
		w, _ := lateAckState(t)
		limit := w.Stats(0).Limit
		for d := 250 * ms; d <= 15*time.Second; d += 10 * ms {
			w.at(d)
			got := w.Stats(0).Limit
			if got > limit {
				t.Fatalf("at %v the limit rose from %d to %d", d, limit, got)
			}
			limit = got
		}
		if limit != 65_536 {
			t.Errorf("the limit at 15 s is %d", limit)
		}
	})
	t.Run("waiter", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			w := NewScreenWindow()
			defer w.Close()
			a := statsFrame(t, w, 0, 200_000)
			time.Sleep(250 * ms)
			w.Ack(a)
			seq := statsFrame(t, w, 0, 300_000)
			start := time.Now()
			done := make(chan time.Duration, 1)
			go func() {
				if err := w.WaitFrame(context.Background(), 0); err == nil {
					done <- time.Since(start)
				}
			}()
			for _, d := range []time.Duration{10 * ms, time.Second + time.Nanosecond, 2500 * ms, 10 * time.Second} {
				time.Sleep(time.Until(start.Add(d)))
				synctest.Wait()
				select {
				case got := <-done:
					t.Fatalf("the waiter left after %v without an ack", got)
				default:
				}
			}
			w.Ack(seq)
			synctest.Wait()
			select {
			case got := <-done:
				if got != 10*time.Second {
					t.Errorf("the waiter left after %v, want at the ack after 10s", got)
				}
			default:
				t.Fatal("the ack did not free the waiter")
			}
		})
	})
}

func TestRatesOfTwoStreams(t *testing.T) { // R12
	w := newClockWindow(t)
	w.frame(1, 100_000)
	w.at(100 * ms)
	b := w.frame(2, 50_000)
	w.at(500 * ms)
	w.Ack(b) // cumulative over all streams
	w.wantRate("one ack for both", 1, 200_000, 100_000)
	w.wantRate("one ack for both", 2, 125_000, 65_536)
}

func TestAckWithoutElapsedTimeGivesNoRate(t *testing.T) { // R13
	w := newClockWindow(t)
	w.Ack(w.frame(0, 70_000))
	w.wantRate("an ack at the time of the frame", 0, 0, 65_536)
}

// R14: a FIFO line, frames of random sizes and acks that come 50 ms after the arrival, some held longer, one at a time
// and each followed at once by a frame when the window lets one start. Whatever the acks do, the rate is never read
// above that of the line.
func TestTheRateIsNeverAboveTheLine(t *testing.T) {
	sizes := []int{500, 5_000, 20_000, 70_000, 200_000}
	for _, line := range []int{32_000, 125_000, 500_000, 2_500_000} {
		t.Run(fmt.Sprintf("%d B/s", line), func(t *testing.T) {
			for seed := range uint64(20) {
				rng := rand.New(rand.NewPCG(seed, uint64(line)))
				w := newClockWindow(t)
				type ack struct {
					at  time.Duration
					seq uint32
				}
				var due []ack
				var now, free, last time.Duration
				var peak int64
				for sent := 0; sent < 2000; {
					switch r := rng.IntN(50); {
					case r < 30: // at once
					case r < 49:
						now += time.Duration(rng.Int64N(int64(70*ms) + 1))
					default:
						now += time.Duration(rng.Int64N(int64(3*time.Second) + 1))
					}
					w.at(now)
					if len(due) > 0 && (due[0].at <= now || !w.ready(0)) {
						now = max(now, due[0].at)
						w.at(now)
						w.Ack(due[0].seq)
						due = due[1:]
						rate := w.Stats(0).Rate
						if rate > int64(line)+1 {
							t.Fatalf("seed %d, after %d frames at %v: rate %d on a line of %d", seed, sent, now, rate, line)
						}
						peak = max(peak, rate)
					}
					if !w.ready(0) {
						if len(due) == 0 {
							t.Fatalf("seed %d: not ready with nothing to ack: %+v", seed, w.Stats(0))
						}
						continue
					}
					n := sizes[rng.IntN(len(sizes))]
					seq := w.frame(0, n)
					sent++
					free = max(free, now) + time.Duration(n)*time.Second/time.Duration(line)
					var hold time.Duration
					if rng.IntN(5) == 0 {
						hold = time.Duration(rng.Int64N(int64(600*ms) + 1))
					}
					last = max(last, free+50*ms+hold)
					due = append(due, ack{last, seq})
				}
				if peak == 0 {
					t.Errorf("seed %d: no rate was ever measured", seed)
				}
			}
		})
	}
}

func TestMaxUnackedBytes(t *testing.T) { // R15
	w := newClockWindow(t)
	w.frame(0, 30_000)
	b := w.frame(0, 30_000)
	w.at(250 * ms)
	w.Ack(b)
	w.frame(0, 10_000)
	st := w.Stats(0)
	if st.MaxUnackedBytes != 60_000 {
		t.Errorf("MaxUnackedBytes = %d, want 60000", st.MaxUnackedBytes)
	}
	// Sub leaves the three gauges as those of the later reading
	if got := st.Sub(st); got.MaxUnackedBytes != st.MaxUnackedBytes || got.Limit != st.Limit || got.Rate != st.Rate {
		t.Errorf("Sub = %+v of %+v", got, st)
	}
	w.Reset(0)
	if got := w.Stats(0).MaxUnackedBytes; got != 60_000 {
		t.Errorf("after a reset MaxUnackedBytes = %d, want 60000", got)
	}
}
