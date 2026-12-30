// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package helper

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"image"
	"net"
	"reflect"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// Why there is no screen image (PROTOCOL.md "screen_error"): the helper says it once a failure has lasted, again while
// it lasts, and sends a keyframe when the screen comes back after a report.

// screenWait bounds a wait for something that must happen; a correct run never gets near it.
const screenWait = 30 * time.Second

var errBitblt = &ScreenError{Code: "capture", Step: "bitblt", Errno: 5}

// screenBackend is the stub backend with a scripted screen.
type screenBackend struct {
	Backend
	mu       sync.Mutex
	img      *image.RGBA
	err      error
	captures atomic.Int64
}

func newScreenBackend(img *image.RGBA, err error) *screenBackend {
	return &screenBackend{Backend: newBackend(), img: img, err: err}
}

func (b *screenBackend) set(img *image.RGBA, err error) {
	b.mu.Lock()
	b.img, b.err = img, err
	b.mu.Unlock()
}

func (b *screenBackend) CaptureMonitor(int) (*image.RGBA, error) {
	b.mu.Lock()
	img, err := b.img, b.err
	b.mu.Unlock()
	b.captures.Add(1)
	return img, err
}

// moreCaptures waits until the stream loop has started n more captures, so that n-1 more frames are over.
func (b *screenBackend) moreCaptures(t *testing.T, n int64) {
	t.Helper()
	want := b.captures.Load() + n
	screenEventually(t, "more captures", func() bool { return b.captures.Load() >= want })
}

func screenEventually(t *testing.T, what string, pred func() bool) {
	t.Helper()
	end := time.Now().Add(screenWait)
	for !pred() {
		if time.Now().After(end) {
			t.Fatalf("timed out waiting for %s", what)
		}
		time.Sleep(2 * time.Millisecond)
	}
}

// screenSink keeps what the runner writes, in the order it was written.
type screenSink struct {
	mu    sync.Mutex
	msgs  []map[string]any
	tiles []ScreenTileHeader
}

func drainScreen(peer net.Conn) *screenSink {
	s := &screenSink{}
	go func() {
		for {
			kind, payload, err := ReadFrame(peer)
			if err != nil {
				return
			}
			if kind == frameKindTile {
				if h, _, err := DecodeScreenTile(payload); err == nil {
					s.mu.Lock()
					s.tiles = append(s.tiles, h)
					s.mu.Unlock()
				}
				continue
			}
			var m map[string]any
			if json.Unmarshal(payload, &m) == nil {
				s.mu.Lock()
				s.msgs = append(s.msgs, m)
				s.mu.Unlock()
			}
		}
	}()
	return s
}

func (s *screenSink) of(typ string) []map[string]any {
	s.mu.Lock()
	defer s.mu.Unlock()
	var out []map[string]any
	for _, m := range s.msgs {
		if m["t"] == typ {
			out = append(out, m)
		}
	}
	return out
}

func (s *screenSink) reports() []map[string]any { return s.of("screen_error") }

func (s *screenSink) tileList() []ScreenTileHeader {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]ScreenTileHeader(nil), s.tiles...)
}

// flush writes a marker of its own and waits for it: everything written before it has then been read.
func (s *screenSink) flush(t *testing.T, r *runner) {
	t.Helper()
	n := len(s.of("test_marker"))
	if err := r.conn.WriteJSON(map[string]any{"t": "test_marker"}); err != nil {
		t.Fatal(err)
	}
	screenEventually(t, "the marker", func() bool { return len(s.of("test_marker")) > n })
}

func (s *screenSink) waitReports(t *testing.T, n int) []map[string]any {
	t.Helper()
	screenEventually(t, fmt.Sprintf("%d screen_error", n), func() bool { return len(s.reports()) >= n })
	return s.reports()
}

func screenRunner(t *testing.T, b Backend, after, every time.Duration) (*runner, *screenSink, context.Context) {
	t.Helper()
	r, peer, ctx, _ := newTestRunner(t, b)
	r.indicatorUp.Store(true)
	r.screenFail.after, r.screenFail.every = after, every
	t.Cleanup(r.stopStream)
	return r, drainScreen(peer), ctx
}

func screenStream() StreamStartMsg {
	return StreamStartMsg{T: "stream_start", Monitor: 0, FPSMax: 100, Quality: 40}
}

// still is a screen that does not change; wide is one that no JPEG can hold (more than 65535 pixels across).
func still() *image.RGBA { return image.NewRGBA(image.Rect(0, 0, 64, 200)) }
func wide() *image.RGBA  { return image.NewRGBA(image.Rect(0, 0, 1<<16, 1)) }

func wantReport(t *testing.T, got map[string]any, code, step string, errno uint32) {
	t.Helper()
	// exactly these keys: errno is there also when 0, and there is no session_id (the service sets it)
	want := map[string]any{"t": "screen_error", "code": code, "step": step, "errno": float64(errno)}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("report %v, want %v", got, want)
	}
}

// ---- the tracker ----

func TestScreenFailureIsToldAfterThreeSecondsThenEveryFive(t *testing.T) {
	if screenErrorAfter != 3*time.Second || screenErrorEvery != 5*time.Second {
		t.Fatalf("after %v, every %v", screenErrorAfter, screenErrorEvery)
	}
	f := &screenFailure{}
	t0 := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	ms := time.Millisecond
	for _, c := range []struct {
		at     time.Duration
		report bool
	}{
		{0, false}, {100 * ms, false}, {2999 * ms, false},
		{3000 * ms, true}, {3100 * ms, false}, {7999 * ms, false},
		{8000 * ms, true}, {12999 * ms, false},
		{13000 * ms, true},
	} {
		if got := f.failed(t0.Add(c.at)); got != c.report {
			t.Fatalf("failure at +%v: report %v, want %v", c.at, got, c.report)
		}
	}
}

func TestScreenFailureGoodFrameStartsTheWaitAgain(t *testing.T) {
	f := &screenFailure{after: 10 * time.Second, every: time.Hour}
	t0 := time.Date(2026, 1, 1, 12, 0, 0, 0, time.UTC)
	at := func(s int) time.Time { return t0.Add(time.Duration(s) * time.Second) }
	if f.failed(at(0)) || f.failed(at(9)) {
		t.Fatal("told before `after`")
	}
	f.ok() // one good frame: the failure was not unbroken
	if f.failed(at(10)) || f.failed(at(19)) {
		t.Fatal("a good frame did not start the wait again")
	}
	if !f.failed(at(20)) {
		t.Fatal("not told after `after` of unbroken failure")
	}
	if f.failed(at(30)) {
		t.Fatal("told again before `every`")
	}
	f.ok()
	if f.failed(at(31)) {
		t.Fatal("told before `after` of the new failure")
	}
	if !f.failed(at(41)) {
		t.Fatal("the new failure waits for the `every` of the old one")
	}
}

// ---- the error and the message ----

func TestScreenErrorOf(t *testing.T) {
	se := &ScreenError{Code: "desktop", Step: "open", Errno: 5}
	for name, err := range map[string]error{"plain": se, "wrapped": fmt.Errorf("capture: %w", se)} {
		if got := screenErrorOf(err); got == nil || *got != *se {
			t.Errorf("%s: %+v", name, got)
		}
	}
	want := ScreenError{Code: "capture", Step: "other", Errno: 0}
	if got := screenErrorOf(errors.New("no step")); got == nil || *got != want {
		t.Errorf("an error without a step: %+v, want %+v", got, want)
	}
	if got := (&ScreenError{Code: "monitors", Step: "none"}).Error(); got != "helper: no monitors enumerated" {
		t.Errorf("monitors/none text %q", got)
	}
}

func TestScreenErrorMsgPutsErrnoZeroOnTheWire(t *testing.T) {
	var m map[string]any
	if err := json.Unmarshal(mustJSON(t, ScreenErrorMsg{T: "screen_error", Code: "monitors", Step: "missing"}), &m); err != nil {
		t.Fatal(err)
	}
	wantReport(t, m, "monitors", "missing", 0)
}

func TestScreenFailedTellsTheService(t *testing.T) {
	r, sink, _ := screenRunner(t, newScreenBackend(nil, errBitblt), time.Second, time.Hour)
	r.screenFail.failed(time.Now().Add(-time.Hour)) // the screen has been failing for an hour
	if !r.screenFailed(errors.New("something")) {
		t.Fatal("not reported")
	}
	sink.flush(t, r)
	if got := sink.reports(); len(got) != 1 {
		t.Fatalf("reports %v", got)
	}
	wantReport(t, sink.reports()[0], "capture", "other", 0)
	if r.screenFailed(errBitblt) {
		t.Fatal("reported again before `every`")
	}
}

// ---- the stream ----

func TestStreamReportsACaptureFailureAndRepeatsIt(t *testing.T) {
	b := newScreenBackend(nil, errBitblt)
	r, sink, ctx := screenRunner(t, b, time.Millisecond, time.Millisecond)
	r.startStream(ctx, screenStream())
	for _, m := range sink.waitReports(t, 3)[:3] {
		wantReport(t, m, "capture", "bitblt", 5)
	}
	if n := len(sink.tileList()); n != 0 {
		t.Fatalf("%d tiles from a screen that cannot be copied", n)
	}
	// each report carries what fails now
	b.set(nil, &ScreenError{Code: "desktop", Step: "open", Errno: 170})
	screenEventually(t, "the new cause", func() bool {
		got := sink.reports()
		return got[len(got)-1]["code"] == "desktop"
	})
	got := sink.reports()
	wantReport(t, got[len(got)-1], "desktop", "open", 170)
}

func TestStreamTellsNothingOfAShortFailure(t *testing.T) {
	b := newScreenBackend(nil, errBitblt)
	r, sink, ctx := screenRunner(t, b, time.Hour, time.Millisecond)
	r.startStream(ctx, screenStream())
	b.moreCaptures(t, 6)
	sink.flush(t, r)
	if got := sink.reports(); len(got) != 0 {
		t.Fatalf("reported before `after`: %v", got)
	}
}

func TestStreamDoesNotRepeatBeforeEvery(t *testing.T) {
	b := newScreenBackend(nil, errBitblt)
	r, sink, ctx := screenRunner(t, b, time.Millisecond, time.Hour)
	r.startStream(ctx, screenStream())
	sink.waitReports(t, 1)
	b.moreCaptures(t, 6)
	sink.flush(t, r)
	if got := sink.reports(); len(got) != 1 {
		t.Fatalf("%d reports within `every`", len(got))
	}
}

// A keyframe request or a monitor switch restarts the stream loop; the failure goes on all the same.
func TestStreamRestartDoesNotStartTheWaitAgain(t *testing.T) {
	b := newScreenBackend(nil, errBitblt)
	r, sink, ctx := screenRunner(t, b, time.Second, time.Hour)
	r.setMonitors([]Monitor{stubMonitor, {I: 1, X: stubMonitor.W, W: 800, H: 600}})
	i := 0
	screenEventually(t, "a report while the stream restarts over and over", func() bool {
		msg := screenStream()
		msg.Monitor = i % 2
		i++
		before := b.captures.Load()
		r.startStream(ctx, msg)
		screenEventually(t, "a capture of the new loop", func() bool { return b.captures.Load() > before })
		time.Sleep(5 * time.Millisecond)
		return len(sink.reports()) > 0
	})
	wantReport(t, sink.reports()[0], "capture", "bitblt", 5)
}

func TestStreamSendsAKeyframeAfterAReportedFailureOnAnUnchangedScreen(t *testing.T) {
	img := still()
	b := newScreenBackend(img, nil)
	r, sink, ctx := screenRunner(t, b, time.Millisecond, time.Hour)
	r.startStream(ctx, screenStream())
	frameEnded := func(from int) func() bool {
		return func() bool {
			got := sink.tileList()
			return len(got) > from && got[len(got)-1].Flags&TileFlagEndOfFrame != 0
		}
	}
	screenEventually(t, "the first keyframe", frameEnded(0))

	b.set(nil, errBitblt)
	sink.waitReports(t, 1)
	n := len(sink.tileList()) // all written before the report
	b.set(img, nil)
	screenEventually(t, "a picture after the report", frameEnded(n))
	for _, h := range sink.tileList()[n:] {
		if h.Flags&TileFlagKeyframe == 0 {
			t.Fatalf("a tile after a reported failure is not of a keyframe: %+v", h)
		}
	}

	// the good frame ended the failure: the next one is a new failure, not held back by the `every` of the first
	b.moreCaptures(t, 2)
	b.set(nil, errBitblt)
	sink.waitReports(t, 2)
}

func TestStreamKeepsItsBaseThroughAFailureThatWasNotReported(t *testing.T) {
	img := still()
	b := newScreenBackend(img, nil)
	r, sink, ctx := screenRunner(t, b, time.Hour, time.Hour)
	r.startStream(ctx, screenStream())
	screenEventually(t, "the first keyframe", func() bool {
		got := sink.tileList()
		return len(got) > 0 && got[len(got)-1].Flags&TileFlagEndOfFrame != 0
	})
	b.set(nil, errBitblt)
	b.moreCaptures(t, 3)
	n := len(sink.tileList())
	b.set(img, nil)
	b.moreCaptures(t, 4)
	sink.flush(t, r)
	if got := len(sink.tileList()); got != n {
		t.Fatalf("an unchanged screen sent %d more tiles after a short failure", got-n)
	}
}

func TestStreamReportsAPictureWithoutAnArea(t *testing.T) {
	b := newScreenBackend(image.NewRGBA(image.Rectangle{}), nil)
	r, sink, ctx := screenRunner(t, b, time.Millisecond, time.Hour)
	r.startStream(ctx, screenStream())
	wantReport(t, sink.waitReports(t, 1)[0], "monitors", "empty", 0)
}

// A frame of which no tile can be encoded is a failure, and it is not the base of the next: an unchanged screen is
// tried again, so the failure lasts and is told.
func TestStreamReportsAFrameOfWhichNoTileCanBeEncoded(t *testing.T) {
	b := newScreenBackend(wide(), nil)
	r, sink, ctx := screenRunner(t, b, time.Millisecond, time.Millisecond)
	r.startStream(ctx, screenStream())
	for _, m := range sink.waitReports(t, 2)[:2] {
		wantReport(t, m, "encode", "jpeg", 0)
	}
}

func TestSendTilesFailsOnlyWhenNoTileWasEncoded(t *testing.T) {
	r, sink, ctx := screenRunner(t, newScreenBackend(nil, errBitblt), time.Hour, time.Hour)
	img := wide()
	bad := img.Bounds()
	good := image.Rect(0, 0, 64, 1)

	_, _, err := r.sendTiles(ctx, 0, true, img, []image.Rectangle{bad}, 40)
	var se *ScreenError
	if !errors.As(err, &se) || *se != (ScreenError{Code: "encode", Step: "jpeg"}) {
		t.Fatalf("no tile encoded: %v", err)
	}
	if _, _, err := r.sendTiles(ctx, 0, true, img, nil, 40); err != nil {
		t.Fatalf("no tiles at all: %v", err)
	}
	if _, _, err := r.sendTiles(ctx, 0, true, img, []image.Rectangle{good, bad}, 40); err != nil {
		t.Fatalf("some tiles encoded: %v", err)
	}
	sink.flush(t, r)
	if n := len(sink.tileList()); n != 1 {
		t.Fatalf("%d tiles on the wire, want the one that encodes", n)
	}
	gone, cancel := context.WithCancel(ctx)
	cancel()
	if _, _, err := r.sendTiles(gone, 0, true, img, []image.Rectangle{bad}, 40); err != nil {
		t.Fatalf("a cancelled frame: %v", err)
	}
}

// ---- the input desktop ----

func TestCaptureReturnsTheAttachErrorOnlyWhenTheCaptureFailedToo(t *testing.T) {
	attach := &ScreenError{Code: "desktop", Step: "open", Errno: 5}
	img := still()
	b := newScreenBackend(img, nil)
	r, _, _, _ := newTestRunner(t, b)
	f := &fakeFollower{kinds: []string{"default"}, err: attach}
	r.desk = newDeskWorker(f, "default", func(string) {}, 0)
	defer r.desk.Stop()
	setAttach := func(err error) {
		f.mu.Lock()
		f.err = err
		f.mu.Unlock()
	}

	if got, err := r.capture(0); err != nil || got != img {
		t.Fatalf("attach failed, capture good: %v %v", got != nil, err)
	}
	b.set(nil, errBitblt)
	if _, err := r.capture(0); screenErrorOf(err) == nil || *screenErrorOf(err) != *attach {
		t.Fatalf("attach and capture failed: %v, want the attach error", err)
	}
	setAttach(nil) // the next attach succeeds: its old error is forgotten
	if _, err := r.capture(0); err == nil || *screenErrorOf(err) != *errBitblt {
		t.Fatalf("only the capture failed: %v", err)
	}
}

func TestStreamReportsTheDesktopItCannotAttach(t *testing.T) {
	b := newScreenBackend(nil, errBitblt)
	r, sink, ctx := screenRunner(t, b, time.Millisecond, time.Hour)
	f := &fakeFollower{err: &ScreenError{Code: "desktop", Step: "attach", Errno: 170}}
	r.desk = newDeskWorker(f, "default", func(string) {}, 0)
	t.Cleanup(r.desk.Stop)
	r.startStream(ctx, screenStream())
	wantReport(t, sink.waitReports(t, 1)[0], "desktop", "attach", 170)
}

// ---- an old loop says nothing ----

type heldBackend struct {
	Backend
	entered, release chan struct{}
}

func (b *heldBackend) CaptureMonitor(int) (*image.RGBA, error) {
	select {
	case b.entered <- struct{}{}:
	default:
	}
	<-b.release
	return nil, errBitblt
}

func TestCancelledStreamDoesNotReport(t *testing.T) {
	b := &heldBackend{Backend: newBackend(), entered: make(chan struct{}, 1), release: make(chan struct{})}
	r, sink, ctx := screenRunner(t, b, time.Second, time.Millisecond)
	r.screenFail.failed(time.Now().Add(-time.Hour)) // any failure of a live loop would be told at once
	stream, cancel := context.WithCancel(ctx)
	defer cancel()
	r.startStream(stream, screenStream())
	select {
	case <-b.entered:
	case <-time.After(screenWait):
		t.Fatal("no capture")
	}
	cancel()
	close(b.release)
	time.Sleep(200 * time.Millisecond) // nothing to wait for: the old loop must stay silent
	sink.flush(t, r)
	if got := sink.reports(); len(got) != 0 {
		t.Fatalf("a cancelled loop reported %v", got)
	}
}

func TestStoppedDesktopWorkerIsNotReported(t *testing.T) {
	r, sink, ctx := screenRunner(t, newScreenBackend(still(), nil), time.Second, time.Millisecond)
	r.desk = newDeskWorker(nil, "default", func(string) {}, 0)
	r.desk.Stop()
	<-r.desk.dead
	r.screenFail.failed(time.Now().Add(-time.Hour))
	r.startStream(ctx, screenStream())
	time.Sleep(200 * time.Millisecond) // several frame intervals
	sink.flush(t, r)
	if got := sink.reports(); len(got) != 0 {
		t.Fatalf("a stopped worker reported %v", got)
	}
}
