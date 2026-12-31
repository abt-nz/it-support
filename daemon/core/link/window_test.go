// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"context"
	"errors"
	"slices"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/gorilla/websocket"
)

// When a new screen frame may start: one window per stream, at most the limit in fewer than MaxUnackedFrames unacked
// frames. The limit follows the measured rate of acked bytes, from PipelineBytes to MaxPipelineBytes; without a rate, as
// here, large frames go one at a time (PROTOCOL.md §A "screen_ack"; the rate is in window_rate_test.go).

// windowReady says whether a new frame of stream may start now. Inside a bubble.
func windowReady(t *testing.T, w *ScreenWindow, stream byte) bool {
	t.Helper()
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- w.WaitFrame(ctx, stream) }()
	synctest.Wait()
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("WaitFrame(%d): %v", stream, err)
		}
		return true
	default:
		cancel()
		<-done
		return false
	}
}

func TestWindowLargeFrameWaitsForItsAck(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		w := NewScreenWindow()
		defer w.Close()
		seq := statsFrame(t, w, 0, PipelineBytes)
		if !windowReady(t, w, 0) {
			t.Fatal("a frame of exactly PipelineBytes is not acked: the next one must not wait")
		}
		w.Ack(seq)
		seq = statsFrame(t, w, 0, PipelineBytes+1)
		if windowReady(t, w, 0) {
			t.Fatal("the next frame did not wait for a frame over PipelineBytes")
		}
		w.Ack(seq)
		if !windowReady(t, w, 0) {
			t.Fatal("the ack did not free the stream")
		}

		// a large frame of several tiles: its own tiles never wait, the frame after it does
		first, err := w.Acquire(t.Context(), 0)
		if err != nil {
			t.Fatal(err)
		}
		w.Sent(0, first, 40_000, false)
		w.Sent(0, statsNext(t, w, 0), 40_000, false)
		last := statsNext(t, w, 0)
		w.Sent(0, last, 40_000, true)
		if windowReady(t, w, 0) {
			t.Fatal("the next frame did not wait for a frame of three tiles over PipelineBytes")
		}
		w.Ack(last)
		if !windowReady(t, w, 0) {
			t.Fatal("the ack did not free the stream")
		}
	})
}

// statsNext takes the seq of the next tile of an open frame: it must not wait.
func statsNext(t *testing.T, w *ScreenWindow, stream byte) uint32 {
	t.Helper()
	ctx, cancel := context.WithTimeout(t.Context(), time.Second)
	defer cancel()
	seq, err := w.Acquire(ctx, stream)
	if err != nil {
		t.Fatalf("a tile inside a frame was held back: %v", err)
	}
	return seq
}

func TestWindowSmallFramesShareThePipeline(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		w := NewScreenWindow()
		defer w.Close()
		first := statsFrame(t, w, 0, 10_000)
		statsFrame(t, w, 0, 10_000)
		statsFrame(t, w, 0, 10_000)
		if !windowReady(t, w, 0) {
			t.Fatal("three frames of 10 kB hold the fourth back")
		}
		last := statsFrame(t, w, 0, 10_000)
		if windowReady(t, w, 0) {
			t.Fatalf("a fifth frame may start with %d unacked", MaxUnackedFrames)
		}
		w.Ack(first)
		if !windowReady(t, w, 0) {
			t.Fatal("the ack of one frame did not free a place")
		}
		w.Ack(last)

		// the bytes count too: two frames of 30 kB are under PipelineBytes, three are over it
		first = statsFrame(t, w, 0, 30_000)
		statsFrame(t, w, 0, 30_000)
		if !windowReady(t, w, 0) {
			t.Fatal("60 000 unacked bytes hold the next frame back")
		}
		statsFrame(t, w, 0, 30_000)
		if windowReady(t, w, 0) {
			t.Fatal("90 000 unacked bytes do not hold the next frame back")
		}
		w.Ack(first)
		if !windowReady(t, w, 0) {
			t.Fatal("back to 60 000 unacked bytes, still held back")
		}
	})
}

func TestWindowStreamsDoNotWaitForEachOther(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		w := NewScreenWindow()
		defer w.Close()
		ready := func(when string, one, two bool) {
			t.Helper()
			if got1, got2 := windowReady(t, w, 1), windowReady(t, w, 2); got1 != one || got2 != two {
				t.Fatalf("%s: stream 1 ready=%v, stream 2 ready=%v, want %v and %v", when, got1, got2, one, two)
			}
		}
		statsFrame(t, w, 1, 100_000)
		ready("stream 1 has a large frame out", false, true)
		b := statsFrame(t, w, 2, 100_000)
		ready("both have one out", false, false)
		w.Ack(b) // cumulative over all streams
		ready("one ack for both", true, true)

		statsFrame(t, w, 1, 100_000)
		statsFrame(t, w, 2, 100_000)
		w.Reset(2)
		ready("stream 2 is reset", false, true)
		if one, two := w.Stats(1).Unacked, w.Stats(2).Unacked; one != 1 || two != 0 {
			t.Fatalf("unacked after the reset of stream 2: %d and %d", one, two)
		}
		statsFrame(t, w, 2, 100_000)
		w.ResetAll()
		ready("all reset", true, true)

		// a frame left open is forgotten by a reset
		seq, err := w.Acquire(t.Context(), 1)
		if err != nil {
			t.Fatal(err)
		}
		w.Sent(1, seq, 100, false)
		w.Reset(1)
		ready("after the reset of an open frame", true, true)
	})
}

func TestWindowSeqWrapsOverTwoStreams(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		w := NewScreenWindow()
		defer w.Close()
		w.seq = 0xfffffffd
		a := statsFrame(t, w, 1, 10_000)
		b := statsFrame(t, w, 2, 10_000)
		c := statsFrame(t, w, 1, 10_000)
		d := statsFrame(t, w, 2, 10_000)
		if b != a+1 || c >= a || int32(c-b) <= 0 || int32(d-c) <= 0 {
			t.Fatalf("one counter over both streams across the wrap: %d %d %d %d", a, b, c, d)
		}
		unacked := func(when string, one, two int) {
			t.Helper()
			if got1, got2 := w.Stats(1).Unacked, w.Stats(2).Unacked; got1 != one || got2 != two {
				t.Fatalf("%s: unacked %d and %d, want %d and %d", when, got1, got2, one, two)
			}
		}
		w.Ack(b)
		unacked("ack before the wrap", 1, 1)
		w.Ack(c)
		unacked("ack after the wrap", 0, 1)
		w.Ack(a) // an old ack frees nothing
		unacked("an old ack", 0, 1)
		w.Ack(d)
		unacked("the last ack", 0, 0)
	})
}

func TestWindowWaitFrameEnds(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		w := NewScreenWindow()
		defer w.Close()
		wait := func(ctx context.Context) <-chan error {
			done := make(chan error, 1)
			go func() { done <- w.WaitFrame(ctx, 0) }()
			synctest.Wait()
			select {
			case err := <-done:
				t.Fatalf("WaitFrame did not wait: %v", err)
			default:
			}
			return done
		}
		ended := func(when string, done <-chan error, want error) {
			t.Helper()
			synctest.Wait()
			select {
			case err := <-done:
				if !errors.Is(err, want) {
					t.Fatalf("%s: %v, want %v", when, err, want)
				}
			default:
				t.Fatalf("%s: still waiting", when)
			}
		}

		seq := statsFrame(t, w, 0, 100_000)
		done := wait(t.Context())
		w.Ack(seq)
		ended("ack", done, nil)

		statsFrame(t, w, 0, 100_000)
		ctx, cancel := context.WithCancel(t.Context())
		done = wait(ctx)
		cancel()
		ended("cancelled context", done, context.Canceled)

		done = wait(t.Context())
		time.Sleep(StallTimeout - time.Millisecond)
		synctest.Wait()
		select {
		case err := <-done:
			t.Fatalf("freed before StallTimeout: %v", err)
		default:
		}
		time.Sleep(2 * time.Millisecond)
		ended("StallTimeout", done, nil)
		if n := w.Stats(0).StallClears; n != 1 {
			t.Errorf("StallClears = %d, want 1", n)
		}

		statsFrame(t, w, 0, 100_000)
		done = wait(t.Context())
		w.Close()
		ended("closed window", done, ErrNotConnected)
		if err := w.WaitFrame(t.Context(), 5); !errors.Is(err, ErrNotConnected) {
			t.Errorf("WaitFrame on a closed window: %v", err)
		}
	})
}

// ---- the link, in real time ----

// streamTile is a frame of one SCREEN_TILE of n bytes of a stream.
func streamTile(stream byte, n int, eof bool) []byte {
	f := EncodeTile(Tile{Stream: stream, W: 64, H: 64, JPEG: make([]byte, n-TileHeaderLen)})
	if eof {
		SetTileFlag(f, TileFlagEndOfFrame)
	}
	return f
}

// connectedLink is a link with a tunnel to a fake relay.
func connectedLink(t *testing.T) (*Link, *relayConn, *recorder) {
	t.Helper()
	r := newFakeRelay(t)
	var key atomic.Value
	key.Store(r.installKey)
	l, err := New(testConfig(t, r, t.TempDir(), &key))
	if err != nil {
		t.Fatal(err)
	}
	h := newRecorder()
	startRun(t, l, h.handler())
	rc := r.nextConn(t)
	waitConnected(t, h)
	return l, rc, h
}

// readTile is the next SCREEN_TILE at the relay.
func readTile(t *testing.T, rc *relayConn) Tile {
	t.Helper()
	for {
		kind, b := readRelay(t, rc)
		if kind != websocket.BinaryMessage {
			continue
		}
		tile, err := DecodeTile(b)
		if err != nil {
			t.Fatal(err)
		}
		return tile
	}
}

func mustReturn(t *testing.T, what string, done <-chan error) error {
	t.Helper()
	select {
	case err := <-done:
		return err
	case <-time.After(5 * time.Second):
		t.Fatalf("%s did not return", what)
		return nil
	}
}

func mustWait(t *testing.T, what string, done <-chan error) {
	t.Helper()
	select {
	case err := <-done:
		t.Fatalf("%s did not wait: %v", what, err)
	case <-time.After(100 * time.Millisecond):
	}
}

func TestLinkWaitScreen(t *testing.T) {
	r := newFakeRelay(t)
	var key atomic.Value
	key.Store(r.installKey)
	l, err := New(testConfig(t, r, t.TempDir(), &key))
	if err != nil {
		t.Fatal(err)
	}
	if err := l.WaitScreen(t.Context(), 0); !errors.Is(err, ErrNotConnected) {
		t.Fatalf("before the tunnel: %v", err)
	}
	h := newRecorder()
	startRun(t, l, h.handler())
	rc := r.nextConn(t)
	waitConnected(t, h)

	send := func() uint32 {
		t.Helper()
		// over the largest limit: it holds the stream whatever rate the acks before it showed
		if err := l.SendBinary(streamTile(0, MaxPipelineBytes+1, true)); err != nil {
			t.Fatal(err)
		}
		return readTile(t, rc).Seq
	}
	wait := func(ctx context.Context, stream byte) <-chan error {
		done := make(chan error, 1)
		go func() { done <- l.WaitScreen(ctx, stream) }()
		return done
	}

	if err := mustReturn(t, "WaitScreen with nothing sent", wait(t.Context(), 0)); err != nil {
		t.Fatal(err)
	}
	seq := send()
	ctx, cancel := context.WithTimeout(t.Context(), 100*time.Millisecond)
	defer cancel()
	if err := mustReturn(t, "WaitScreen with a context", wait(ctx, 0)); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("with a large frame out: %v", err)
	}
	if err := mustReturn(t, "WaitScreen of another stream", wait(t.Context(), 1)); err != nil {
		t.Fatal(err)
	}
	done := wait(t.Context(), 0)
	mustWait(t, "WaitScreen", done)
	rc.send(t, map[string]any{"t": "screen_ack", "session_id": "s1", "seq": seq})
	if err := mustReturn(t, "WaitScreen after the ack", done); err != nil {
		t.Fatal(err)
	}

	send()
	done = wait(t.Context(), 0)
	mustWait(t, "WaitScreen", done)
	l.ResetScreen(0)
	if err := mustReturn(t, "WaitScreen after ResetScreen", done); err != nil {
		t.Fatal(err)
	}

	send()
	done = wait(t.Context(), 0)
	mustWait(t, "WaitScreen", done)
	rc.send(t, map[string]any{"t": "reject", "reason": "replaced"})
	if err := mustReturn(t, "WaitScreen on a dropped tunnel", done); !errors.Is(err, ErrNotConnected) {
		t.Fatalf("dropped tunnel: %v", err)
	}
}

func TestLinkOneStreamsWaitDoesNotHoldAnother(t *testing.T) {
	l, rc, _ := connectedLink(t)
	send := func(stream byte) <-chan error {
		done := make(chan error, 1)
		go func() { done <- l.SendBinary(streamTile(stream, 100_000, true)) }()
		return done
	}
	if err := mustReturn(t, "the first frame of stream 1", send(1)); err != nil {
		t.Fatal(err)
	}
	first := readTile(t, rc)
	held := send(1)
	mustWait(t, "the second frame of stream 1", held)
	if err := mustReturn(t, "a frame of stream 2 while stream 1 waits", send(2)); err != nil {
		t.Fatal(err)
	}
	other := readTile(t, rc)
	if other.Stream != 2 || other.Seq != first.Seq+1 {
		t.Fatalf("after %d of stream 1: stream %d seq %d", first.Seq, other.Stream, other.Seq)
	}
	rc.send(t, map[string]any{"t": "screen_ack", "session_id": "s1", "seq": first.Seq})
	if err := mustReturn(t, "the second frame of stream 1 after its ack", held); err != nil {
		t.Fatal(err)
	}
	if got := readTile(t, rc); got.Stream != 1 || got.Seq != other.Seq+1 {
		t.Fatalf("the held frame: stream %d seq %d", got.Stream, got.Seq)
	}
}

func TestLinkSeqsStayInOrderOnTheWireWithTwoSenders(t *testing.T) {
	l, rc, _ := connectedLink(t)
	const frames = 150
	var wg sync.WaitGroup
	failed := make(chan error, 2)
	for _, stream := range []byte{1, 2} {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for range frames {
				for _, eof := range []bool{false, true} {
					if err := l.SendBinary(streamTile(stream, 1000, eof)); err != nil {
						failed <- err
						return
					}
				}
			}
		}()
	}
	var last uint32
	got := map[byte]int{}
	for range 2 * 2 * frames {
		tile := readTile(t, rc)
		if last != 0 && tile.Seq != last+1 {
			t.Fatalf("seq %d follows %d on the wire", tile.Seq, last)
		}
		last = tile.Seq
		got[tile.Stream]++
		if tile.EndOfFrame() {
			rc.send(t, map[string]any{"t": "screen_ack", "session_id": "s1", "seq": tile.Seq})
		}
	}
	wg.Wait()
	select {
	case err := <-failed:
		t.Fatal(err)
	default:
	}
	if got[1] != 2*frames || got[2] != 2*frames {
		t.Fatalf("tiles by stream: %v", got)
	}
}

func TestPictureLateIsADefaultFeature(t *testing.T) {
	if FeaturePictureLate != "picture_late" || !slices.Contains(DefaultFeatures, FeaturePictureLate) {
		t.Fatalf("feature %q, default features %q", FeaturePictureLate, DefaultFeatures)
	}
}
