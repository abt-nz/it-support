// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package helper

import (
	"context"
	"encoding/json"
	"image"
	"image/color"
	"image/draw"
	"math"
	"net"
	"slices"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"
)

// The hold-back of the capture (PROTOCOL.md: `stream_start.paced`, `frame_left`), with a controlled clock. The test
// end of the pipe always reads, because safeConn holds its mutex during a write.

const (
	paceSide  = 256 // the scripted screen is paceSide x paceSide: 16 tiles of 64, a full picture of two strips
	paceFPS   = 10
	paceEvery = time.Second / paceFPS
)

// paceScreen is the stub backend with a painted screen that notes when it was captured.
type paceScreen struct {
	Backend
	mu       sync.Mutex
	img      *image.RGBA
	animate  bool // every capture differs from the one before
	captures []time.Time
	cursor   int
	inputs   atomic.Int32
}

func (s *paceScreen) CaptureMonitor(int) (*image.RGBA, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.captures = append(s.captures, time.Now())
	if s.animate {
		s.paintLocked(0, 0, color.RGBA{R: uint8(20 + len(s.captures)%200), G: 90, B: 90, A: 255})
	}
	out := image.NewRGBA(s.img.Bounds())
	copy(out.Pix, s.img.Pix)
	return out, nil
}

// CursorPos moves with every call, so that a cursor message is due at every poll.
func (s *paceScreen) CursorPos() (int, int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.cursor++
	return s.cursor % 100, 1, nil
}

func (s *paceScreen) SendInputEvents(evs []ResolvedInputEvent) error {
	s.inputs.Add(int32(len(evs)))
	return nil
}

func (s *paceScreen) paintLocked(x, y int, c color.RGBA) {
	draw.Draw(s.img, image.Rect(x, y, x+64, y+64), image.NewUniform(c), image.Point{}, draw.Src)
}

// paint fills one 64x64 tile.
func (s *paceScreen) paint(x, y int, c color.RGBA) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.paintLocked(x, y, c)
}

func (s *paceScreen) setAnimate(on bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.animate = on
}

func (s *paceScreen) times() []time.Time {
	s.mu.Lock()
	defer s.mu.Unlock()
	return slices.Clone(s.captures)
}

var (
	paceBlank = color.RGBA{A: 255}
	paceRed   = color.RGBA{R: 220, A: 255}
	paceGreen = color.RGBA{G: 220, A: 255}
	paceBlue  = color.RGBA{B: 220, A: 255}
)

type paceRig struct {
	t      *testing.T
	r      *runner
	ctx    context.Context
	screen *paceScreen

	mu      sync.Mutex
	done    [][]ScreenTileHeader // frames that have their end-of-frame tile
	open    []ScreenTileHeader
	cursors int
	chunks  int
}

func newPaceRig(t *testing.T) *paceRig {
	t.Helper()
	img := image.NewRGBA(image.Rect(0, 0, paceSide, paceSide))
	draw.Draw(img, img.Bounds(), image.NewUniform(paceBlank), image.Point{}, draw.Src)
	screen := &paceScreen{Backend: newBackend(), img: img}
	r, peer, ctx, _ := newTestRunner(t, screen)
	r.setMonitors([]Monitor{{I: 0, W: paceSide, H: paceSide, Primary: true}})
	r.indicatorUp.Store(true)
	p := &paceRig{t: t, r: r, ctx: ctx, screen: screen}
	go p.read(peer)
	t.Cleanup(r.stopStream)
	return p
}

func (p *paceRig) read(peer net.Conn) {
	for {
		kind, payload, err := ReadFrame(peer)
		if err != nil {
			return
		}
		p.mu.Lock()
		switch kind {
		case frameKindTile:
			if h, _, err := DecodeScreenTile(payload); err == nil {
				p.open = append(p.open, h)
				if h.Flags&TileFlagEndOfFrame != 0 {
					p.done = append(p.done, p.open)
					p.open = nil
				}
			}
		case frameKindChunk:
			p.chunks++
		case frameKindJSON:
			var m Envelope
			if json.Unmarshal(payload, &m) == nil && m.T == "cursor" {
				p.cursors++
			}
		}
		p.mu.Unlock()
	}
}

// pass lets d of the bubble's time go by and waits until everything has come to rest.
func (p *paceRig) pass(d time.Duration) {
	time.Sleep(d)
	synctest.Wait()
}

func (p *paceRig) say(v any) {
	p.t.Helper()
	p.r.dispatch(p.ctx, mustJSON(p.t, v))
	synctest.Wait()
}

func (p *paceRig) start(paced bool) {
	p.say(StreamStartMsg{T: "stream_start", Monitor: 0, FPSMax: paceFPS, Quality: 60, Paced: paced})
}

func (p *paceRig) left(seq uint32) { p.say(FrameLeftMsg{T: "frame_left", Seq: seq}) }

func (p *paceRig) frames() [][]ScreenTileHeader {
	p.mu.Lock()
	defer p.mu.Unlock()
	return slices.Clone(p.done)
}

func (p *paceRig) counts() (cursors, chunks int) {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.cursors, p.chunks
}

// want checks how many captures and whole frames there have been.
func (p *paceRig) want(what string, captures, frames int) {
	p.t.Helper()
	if c, f := len(p.screen.times()), len(p.frames()); c != captures || f != frames {
		p.t.Fatalf("%s: %d captures and %d frames, want %d and %d", what, c, f, captures, frames)
	}
}

// last is the seq of the end-of-frame tile of the newest frame.
func (p *paceRig) last() uint32 {
	p.t.Helper()
	f := p.frames()
	if len(f) == 0 {
		p.t.Fatal("no frame")
	}
	newest := f[len(f)-1]
	return newest[len(newest)-1].Seq
}

// wantDiff checks that the newest frame is a difference of exactly the tile at x, y.
func (p *paceRig) wantDiff(what string, x, y int) {
	p.t.Helper()
	f := p.frames()
	got := f[len(f)-1]
	if len(got) != 1 || got[0].Flags&TileFlagKeyframe != 0 || int(got[0].X) != x || int(got[0].Y) != y || got[0].W != 64 || got[0].H != 64 {
		p.t.Fatalf("%s: frame %+v, want the one difference tile at %d,%d", what, got, x, y)
	}
}

func (p *paceRig) wantFull(what string) {
	p.t.Helper()
	f := p.frames()
	got := f[len(f)-1]
	for _, h := range got {
		if h.Flags&TileFlagKeyframe == 0 {
			p.t.Fatalf("%s: not a full picture: %+v", what, got)
		}
	}
}

func TestPaceHoldsTheNextFrameUntilFrameLeft(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		p := newPaceRig(t)
		p.start(true)
		p.want("first frame", 1, 1)
		p.wantFull("first frame")

		p.screen.paint(0, 0, paceRed)
		p.pass(1050 * time.Millisecond)
		p.screen.paint(0, 0, paceBlank) // gone again before anybody could have seen it
		p.screen.paint(64, 64, paceGreen)
		p.pass(time.Second)
		p.want("held", 1, 1)

		p.left(p.last())
		p.want("after frame_left", 2, 2)
		if at := p.screen.times()[1]; !at.Equal(time.Now()) {
			t.Fatalf("captured %v before now, want at once", time.Since(at))
		}
		p.wantDiff("the current screen against the last frame sent", 64, 64)

		p.screen.paint(128, 0, paceBlue)
		p.pass(time.Second)
		p.want("held again", 2, 2)
		p.left(p.last())
		p.want("after the second frame_left", 3, 3)
		p.wantDiff("a difference to the frame sent before", 128, 0)
	})
}

func TestPaceAnOldSeqFreesNothingAlsoAcrossTheWrap(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		p := newPaceRig(t)
		p.r.seq = math.MaxUint32 - 2 // the two strips of the first picture are the last seqs before the wrap
		p.start(true)
		p.want("first frame", 1, 1)
		first := p.frames()[0]
		p.screen.paint(0, 0, paceRed)
		old := p.last()

		p.left(first[0].Seq) // a tile of the frame, not its last
		p.pass(time.Second)
		p.want("after an older seq", 1, 1)

		p.left(old)
		p.want("after its own seq", 2, 2)
		if p.last() >= old {
			t.Fatalf("no wrap: seq %d after %d", p.last(), old)
		}

		p.screen.paint(64, 0, paceRed)
		p.left(old) // numerically above the awaited seq, but older
		p.pass(time.Second)
		p.want("after a seq from before the wrap", 2, 2)
		p.left(p.last())
		p.want("after the seq that is waited for", 3, 3)
	})
}

func TestPaceANewStreamStartsFree(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		p := newPaceRig(t)
		p.start(true)
		old := p.last()
		p.screen.paint(0, 0, paceRed)
		p.pass(time.Second)
		p.want("held", 1, 1)

		p.start(true) // restart: no frame_left for the old stream
		p.want("the new stream", 2, 2)
		p.wantFull("the new stream")

		p.screen.paint(64, 0, paceRed)
		p.left(old)
		p.pass(time.Second)
		p.want("after the old stream's frame_left", 2, 2)
		p.left(p.last())
		p.want("after its own frame_left", 3, 3)
	})
}

func TestPaceAnInPlaceChangeKeepsTheHold(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		p := newPaceRig(t)
		p.start(true)
		p.screen.paint(64, 0, paceRed)

		p.say(StreamStartMsg{T: "stream_start", Monitor: 0, FPSMax: 20, Quality: 40, Keyframe: boolp(false), Paced: true})
		p.pass(time.Second)
		p.want("after an in-place change", 1, 1)

		p.left(p.last())
		p.want("after frame_left", 2, 2)
		p.wantDiff("after an in-place change", 64, 0)

		// an in-place change updates paced too
		p.screen.setAnimate(true)
		p.say(StreamStartMsg{T: "stream_start", Monitor: 0, FPSMax: paceFPS, Quality: 60, Keyframe: boolp(false)})
		p.pass(1050 * time.Millisecond)
		if n := len(p.frames()) - 2; n < 8 {
			t.Fatalf("%d frames a second after the change to unpaced, want the stream to run free", n)
		}
	})
}

func TestPaceWithoutPacedRunsFree(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		p := newPaceRig(t)
		p.screen.setAnimate(true)
		p.start(false) // an old service: no `paced`, no frame_left
		p.pass(1050 * time.Millisecond)
		if c, f := len(p.screen.times()), len(p.frames()); c < 10 || c > 12 || f < 10 {
			t.Fatalf("%d captures and %d frames in 1.05 s at %d fps", c, f, paceFPS)
		}
	})
}

func TestPaceCapturesOnceAfterSixtySeconds(t *testing.T) {
	if paceBackstop != 60*time.Second {
		t.Fatalf("backstop %v", paceBackstop)
	}
	synctest.Test(t, func(t *testing.T) {
		p := newPaceRig(t)
		started := time.Now()
		p.start(true)
		p.screen.paint(0, 0, paceRed)
		p.pass(59950 * time.Millisecond)
		p.want("before the backstop", 1, 1)

		p.pass(300 * time.Millisecond)
		p.want("at the backstop", 2, 2)
		if d := p.screen.times()[1].Sub(started); d < 60*time.Second || d > 60*time.Second+2*paceEvery {
			t.Fatalf("captured again after %v", d)
		}

		p.screen.paint(64, 0, paceRed)
		p.pass(30 * time.Second)
		p.want("the new frame is waited for", 2, 2)
	})
}

func TestPaceCursorInputAndScreenshotDuringTheHold(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		p := newPaceRig(t)
		p.start(true)
		p.screen.paint(0, 0, paceRed)
		p.pass(150 * time.Millisecond)
		before, _ := p.counts()
		p.pass(time.Second)
		if after, _ := p.counts(); after-before < 4 {
			t.Fatalf("%d cursor messages in one second of the hold", after-before)
		}

		p.say(InputMsg{T: "input", Ev: []InputEvent{{K: "move", X: 5, Y: 6}}})
		if p.screen.inputs.Load() != 1 {
			t.Fatalf("%d input events applied during the hold", p.screen.inputs.Load())
		}

		p.say(ScreenshotMsg{T: "screenshot", Monitor: 0, TransferID: "00000000-0000-0000-0000-000000000001"})
		p.pass(100 * time.Millisecond)
		if _, chunks := p.counts(); chunks == 0 {
			t.Fatal("no screenshot during the hold")
		}
		// the one capture more is the screenshot's; it sends no tile and frees nothing
		p.pass(time.Second)
		p.want("still held", 2, 1)

		p.left(p.last())
		p.want("after frame_left", 3, 2)
	})
}

func TestPaceNeverExceedsTheFPSLimit(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		p := newPaceRig(t)
		p.screen.setAnimate(true)
		p.start(true)
		// frame_left late and at once in turn: the capture after a late one is off the grid of the ticker
		for i := range 20 {
			for waited := 0; len(p.frames()) <= i; waited++ {
				if waited > 1000 {
					t.Fatalf("frame %d did not come", i+1)
				}
				p.pass(time.Millisecond)
			}
			if i%2 == 0 {
				p.pass(250 * time.Millisecond)
			}
			p.left(p.last())
		}
		times := p.screen.times()
		for i := 1; i < len(times); i++ {
			if gap := times[i].Sub(times[i-1]); gap < paceEvery || gap > 3*paceEvery {
				t.Errorf("capture %d came %v after the one before, want %v to %v", i, gap, paceEvery, 3*paceEvery)
			}
		}
	})
}

func TestPaceAStillScreenWaitsForNothing(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		p := newPaceRig(t)
		p.start(true)
		p.left(p.last())
		p.pass(1050 * time.Millisecond)
		if c, f := len(p.screen.times()), len(p.frames()); c < 10 || f != 1 {
			t.Fatalf("still screen: %d captures and %d frames", c, f)
		}

		p.screen.paint(64, 64, paceRed)
		p.pass(paceEvery)
		if len(p.frames()) != 2 {
			t.Fatalf("the change was not captured at the next tick: %d frames", len(p.frames()))
		}
		p.wantDiff("after a still screen", 64, 64)

		p.screen.paint(128, 64, paceRed)
		p.pass(time.Second)
		if len(p.frames()) != 2 {
			t.Fatalf("that frame is not waited for: %d frames", len(p.frames()))
		}
	})
}

func TestPaceFrameLeftWithoutTheIndicatorIsIgnored(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		p := newPaceRig(t)
		p.start(true)
		p.screen.paint(0, 0, paceRed)
		p.r.indicatorUp.Store(false)
		p.left(p.last())
		p.r.indicatorUp.Store(true)
		p.pass(time.Second)
		p.want("frame_left while the indicator was down", 1, 1)
	})
}

// The hold itself, without a stream.
func TestFramePace(t *testing.T) {
	t0 := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	newPace := func(paced bool) *framePace {
		p := &framePace{free: make(chan struct{}, 1)}
		p.set(paced)
		return p
	}
	freed := func(p *framePace) bool {
		select {
		case <-p.free:
			return true
		default:
			return false
		}
	}

	unpaced := newPace(false)
	unpaced.sent(5, t0)
	if unpaced.blocked(t0) {
		t.Fatal("blocked without paced")
	}

	p := newPace(true)
	if p.blocked(t0) {
		t.Fatal("blocked before anything was sent")
	}
	p.sent(10, t0)
	if !p.blocked(t0) {
		t.Fatal("not blocked after a frame was sent")
	}
	p.left(9)
	if !p.blocked(t0) || freed(p) {
		t.Fatal("an older seq freed")
	}
	p.left(10)
	if p.blocked(t0) || !freed(p) {
		t.Fatal("its own seq did not free")
	}
	p.sent(12, t0)
	p.left(20)
	if p.blocked(t0) {
		t.Fatal("a later seq did not free")
	}

	wrap := newPace(true)
	wrap.sent(math.MaxUint32-1, t0)
	wrap.left(2)
	if wrap.blocked(t0) {
		t.Fatal("a seq after the wrap did not free")
	}
	wrap.sent(3, t0)
	wrap.left(math.MaxUint32 - 15)
	if !wrap.blocked(t0) {
		t.Fatal("a seq from before the wrap freed")
	}

	old := newPace(true)
	old.sent(30, t0)
	if !old.blocked(t0.Add(paceBackstop)) {
		t.Fatal("freed at 60 s already")
	}
	if old.blocked(t0.Add(paceBackstop + time.Nanosecond)) {
		t.Fatal("still blocked after 60 s")
	}

	early := newPace(true)
	early.left(41) // frame_left overtook the note of the sending
	early.sent(40, t0)
	if early.blocked(t0) {
		t.Fatal("blocked for a frame that has left")
	}
}
