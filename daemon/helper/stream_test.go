// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package helper

import (
	"context"
	"image"
	"image/color"
	"math/rand"
	"net"
	"sync"
	"testing"
	"time"
)

// tileSink drains the peer end of a runner pipe, collecting decoded tiles; JSON frames (cursor) are ignored.
type tileSink struct {
	mu    sync.Mutex
	tiles []tileRec
	at    []time.Time
}

type tileRec struct {
	h    ScreenTileHeader
	jpeg []byte
}

func drainTiles(peer net.Conn) *tileSink {
	s := &tileSink{}
	go func() {
		for {
			kind, payload, err := ReadFrame(peer)
			if err != nil {
				return
			}
			if kind != frameKindTile {
				continue
			}
			h, j, err := DecodeScreenTile(payload) // ReadFrame returns the whole §B frame, type byte included
			if err != nil {
				continue
			}
			s.mu.Lock()
			s.tiles = append(s.tiles, tileRec{h, j})
			s.at = append(s.at, time.Now())
			s.mu.Unlock()
		}
	}()
	return s
}

func (s *tileSink) snapshot() []tileRec {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]tileRec(nil), s.tiles...)
}

func (s *tileSink) waitFor(t *testing.T, d time.Duration, what string, pred func([]tileRec) bool) []tileRec {
	t.Helper()
	end := time.Now().Add(d)
	for time.Now().Before(end) {
		if got := s.snapshot(); pred(got) {
			return got
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("timeout waiting for %s; have %d tiles", what, len(s.snapshot()))
	return nil
}

func streamRunner(t *testing.T) (*runner, *tileSink, context.Context) {
	t.Helper()
	r, peer, ctx, _ := newTestRunner(t, newGateBackend())
	r.indicatorUp.Store(true)
	return r, drainTiles(peer), ctx
}

func boolp(b bool) *bool { return &b }

func TestStreamFirstFrameDoesNotWaitOneTickerInterval(t *testing.T) {
	r, sink, ctx := streamRunner(t)
	start := time.Now()
	r.startStream(ctx, StreamStartMsg{T: "stream_start", Monitor: 0, FPSMax: 1, Quality: 40}) // interval = 1s
	defer r.stopStream()
	sink.waitFor(t, 800*time.Millisecond, "first tile before one 1s interval", func(g []tileRec) bool { return len(g) > 0 })
	if d := time.Since(start); d >= 900*time.Millisecond {
		t.Fatalf("first tile took %v, want well under one 1s ticker interval", d)
	}
}

func TestKeyframeIsSentAsFullWidthStrips(t *testing.T) {
	r, sink, ctx := streamRunner(t)
	r.startStream(ctx, StreamStartMsg{T: "stream_start", Monitor: 0, FPSMax: 1, Quality: 40})
	defer r.stopStream()
	got := sink.waitFor(t, 2*time.Second, "whole keyframe", func(g []tileRec) bool {
		return len(g) > 0 && g[len(g)-1].h.Flags&TileFlagEndOfFrame != 0
	})
	wantStrips := (stubMonitor.H + keyframeStripH - 1) / keyframeStripH
	if len(got) != wantStrips {
		t.Fatalf("keyframe = %d tiles, want %d strips (not 64x64 tiles)", len(got), wantStrips)
	}
	y := 0
	for i, tr := range got {
		h := tr.h
		if h.Flags&TileFlagKeyframe == 0 {
			t.Fatalf("tile %d lacks the keyframe flag", i)
		}
		if h.X != 0 || int(h.W) != stubMonitor.W || int(h.ScreenW) != stubMonitor.W || int(h.ScreenH) != stubMonitor.H {
			t.Fatalf("tile %d not full width: %+v", i, h)
		}
		if int(h.Y) != y || int(h.H) > keyframeStripH || h.H == 0 {
			t.Fatalf("tile %d strip y/h = %d/%d, want y=%d h<=%d", i, h.Y, h.H, y, keyframeStripH)
		}
		y += int(h.H)
		if (h.Flags&TileFlagEndOfFrame != 0) != (i == len(got)-1) {
			t.Fatalf("end-of-frame flag wrong at tile %d", i)
		}
	}
	if y != stubMonitor.H {
		t.Fatalf("strips cover %d rows, want %d", y, stubMonitor.H)
	}
}

func TestFpsQualityOnlyChangeKeepsStreamWithoutKeyframe(t *testing.T) {
	r, sink, ctx := streamRunner(t)
	r.startStream(ctx, StreamStartMsg{T: "stream_start", Monitor: 0, FPSMax: 20, Quality: 40})
	defer r.stopStream()
	sink.waitFor(t, 2*time.Second, "first keyframe", func(g []tileRec) bool {
		return len(g) > 0 && g[len(g)-1].h.Flags&TileFlagEndOfFrame != 0
	})
	r.streamMu.Lock()
	h0 := r.streamCur
	r.streamMu.Unlock()
	before := len(sink.snapshot())

	r.startStream(ctx, StreamStartMsg{T: "stream_start", Monitor: 0, FPSMax: 25, Quality: 70, Keyframe: boolp(false)})

	r.streamMu.Lock()
	h1 := r.streamCur
	r.streamMu.Unlock()
	if h0 != h1 {
		t.Fatal("keyframe:false restarted the stream (new handle) instead of changing it in place")
	}
	if p := h1.params.Load(); p.quality != 70 || p.interval != time.Second/25 {
		t.Fatalf("params not updated in place: %+v", p)
	}
	got := sink.waitFor(t, 3*time.Second, "delta frames after the change", func(g []tileRec) bool { return len(g) > before+3 })
	for i, tr := range got[before:] {
		if tr.h.Flags&TileFlagKeyframe != 0 {
			t.Fatalf("tile %d after an fps/quality-only change is a keyframe: %+v", i, tr.h)
		}
	}
}

func TestKeyframeTrueConfigRestartsWithFullKeyframe(t *testing.T) {
	for name, kf := range map[string]*bool{"explicit true": boolp(true), "absent": nil} {
		t.Run(name, func(t *testing.T) {
			r, sink, ctx := streamRunner(t)
			r.startStream(ctx, StreamStartMsg{T: "stream_start", Monitor: 0, FPSMax: 20, Quality: 40})
			defer r.stopStream()
			sink.waitFor(t, 2*time.Second, "first keyframe", func(g []tileRec) bool {
				return len(g) > 0 && g[len(g)-1].h.Flags&TileFlagEndOfFrame != 0
			})
			r.streamMu.Lock()
			h0 := r.streamCur
			r.streamMu.Unlock()
			before := len(sink.snapshot())

			r.startStream(ctx, StreamStartMsg{T: "stream_start", Monitor: 0, FPSMax: 20, Quality: 40, Keyframe: kf})

			r.streamMu.Lock()
			h1 := r.streamCur
			r.streamMu.Unlock()
			if h0 == h1 {
				t.Fatal("keyframe request did not restart the stream")
			}
			wantStrips := (stubMonitor.H + keyframeStripH - 1) / keyframeStripH
			// a keyframe frame: wantStrips consecutive keyframe-flagged tiles right after the restart (old frame may still be in flight)
			got := sink.waitFor(t, 3*time.Second, "new keyframe", func(g []tileRec) bool {
				n := 0
				for _, tr := range g[before:] {
					if tr.h.Flags&TileFlagKeyframe != 0 && tr.h.Flags&TileFlagEndOfFrame != 0 {
						n++
					}
				}
				return n >= 1
			})
			n := 0
			for _, tr := range got[before:] {
				if tr.h.Flags&TileFlagKeyframe != 0 {
					n++
				}
			}
			if n < wantStrips {
				t.Fatalf("restart sent %d keyframe tiles, want a full keyframe of %d strips", n, wantStrips)
			}
		})
	}
}

func TestKeyframeFalseOnAnotherMonitorOrNoStreamStillStartsKeyframe(t *testing.T) {
	r, sink, ctx := streamRunner(t)
	// no stream running: keyframe:false cannot change one in place, so a fresh stream begins with a keyframe
	r.startStream(ctx, StreamStartMsg{T: "stream_start", Monitor: 0, FPSMax: 20, Quality: 40, Keyframe: boolp(false)})
	defer r.stopStream()
	got := sink.waitFor(t, 2*time.Second, "first frame", func(g []tileRec) bool { return len(g) > 0 })
	if got[0].h.Flags&TileFlagKeyframe == 0 {
		t.Fatal("a new stream's first frame must be a keyframe")
	}
}

func noisyImage(w, h int, seed int64) *image.RGBA {
	rng := rand.New(rand.NewSource(seed))
	img := image.NewRGBA(image.Rect(0, 0, w, h))
	for y := 0; y < h; y++ {
		for x := 0; x < w; x++ {
			// alternate noisy and flat 64-row bands so tile encode times differ a lot
			if (y/64)%2 == 0 {
				img.SetRGBA(x, y, color.RGBA{R: uint8(rng.Intn(256)), G: uint8(rng.Intn(256)), B: uint8(rng.Intn(256)), A: 255})
			} else {
				img.SetRGBA(x, y, color.RGBA{R: 9, G: 9, B: 9, A: 255})
			}
		}
	}
	return img
}

func TestParallelTileEncodingKeepsMessageOrder(t *testing.T) {
	r, sink, ctx := streamRunner(t)
	cur := noisyImage(1024, 768, 1)
	tiles := DiffTiles(nil, cur, 64) // 16x12 = 192 tiles, encoded on up to maxEncodeWorkers goroutines
	for round := 0; round < 3; round++ {
		before := len(sink.snapshot())
		seq0 := r.seq
		r.sendTiles(ctx, 0, false, cur, tiles, 60)
		got := sink.waitFor(t, 5*time.Second, "all tiles", func(g []tileRec) bool { return len(g) >= before+len(tiles) })[before:]
		if len(got) != len(tiles) {
			t.Fatalf("round %d: got %d tiles, want %d", round, len(got), len(tiles))
		}
		for i, tr := range got {
			w := tiles[i]
			if int(tr.h.X) != w.Min.X || int(tr.h.Y) != w.Min.Y || int(tr.h.W) != w.Dx() || int(tr.h.H) != w.Dy() {
				t.Fatalf("round %d: tile %d out of order: got %+v want rect %v", round, i, tr.h, w)
			}
			if tr.h.Seq != seq0+uint32(i)+1 {
				t.Fatalf("round %d: tile %d seq %d, want %d", round, i, tr.h.Seq, seq0+uint32(i)+1)
			}
			if (tr.h.Flags&TileFlagEndOfFrame != 0) != (i == len(got)-1) {
				t.Fatalf("round %d: end-of-frame flag wrong at tile %d", round, i)
			}
			if len(tr.jpeg) < 2 || tr.jpeg[0] != 0xff || tr.jpeg[1] != 0xd8 {
				t.Fatalf("round %d: tile %d body is not a JPEG", round, i)
			}
		}
	}
}
