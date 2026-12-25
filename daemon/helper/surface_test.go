// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package helper

import (
	"context"
	"errors"
	"net"
	"sync/atomic"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/brand"
)

type spySurface struct {
	shows, hides atomic.Int32
	showErr      error
	abort        chan struct{}
	lost         chan error
}

func (s *spySurface) ShowIndicator([]IndicatorOperator) error { s.shows.Add(1); return s.showErr }
func (s *spySurface) HideIndicator()                          { s.hides.Add(1) }
func (s *spySurface) AbortChan() <-chan struct{}              { return s.abort }
func (s *spySurface) IndicatorLost() <-chan error             { return s.lost }

func runHelper(t *testing.T, surface IndicatorSurface, withSurface bool) (net.Conn, <-chan error) {
	t.Helper()
	svc, hlp := net.Pipe()
	t.Cleanup(func() { svc.Close() })
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	done := make(chan error, 1)
	go func() {
		if withSurface {
			done <- RunConnWith(ctx, hlp, "s_0123456789abcdef0123", surface)
		} else {
			done <- RunConn(ctx, hlp, "s_0123456789abcdef0123")
		}
	}()
	frames := readFrames(svc, 1)
	if h := nextFrame(t, frames); h["t"] != "hello" {
		t.Fatalf("want hello, got %v", h)
	}
	return svc, done
}

// Quick mode: the helper draws the indicator on the handed surface (the one window), and a click there is
// the `abort` frame.
func TestRunConnWithRoutesIndicatorToSurface(t *testing.T) {
	s := &spySurface{abort: make(chan struct{}, 1)}
	svc, _ := runHelper(t, s, true)
	frames := readFrames(svc, 2)
	if err := WriteJSON(svc, IndicatorShowMsg{T: "indicator_show", Operator: "Ann", Kind: "manual"}); err != nil {
		t.Fatal(err)
	}
	if st := nextFrame(t, frames); st["t"] != "indicator_state" || st["shown"] != true {
		t.Fatalf("want indicator_state shown, got %v", st)
	}
	if s.shows.Load() != 1 {
		t.Fatalf("surface ShowIndicator calls = %d", s.shows.Load())
	}
	s.abort <- struct{}{}
	if ab := nextFrame(t, frames); ab["t"] != "abort" {
		t.Fatalf("want abort, got %v", ab)
	}
}

// Service mode: RunConn (no surface) keeps the backend's own indicator; it confirms the indicator without
// any surface involved.
func TestRunConnServiceModeKeepsOwnIndicator(t *testing.T) {
	svc, _ := runHelper(t, nil, false)
	frames := readFrames(svc, 1)
	if err := WriteJSON(svc, IndicatorShowMsg{T: "indicator_show", Operator: "Ann", Kind: "manual"}); err != nil {
		t.Fatal(err)
	}
	if st := nextFrame(t, frames); st["t"] != "indicator_state" || st["shown"] != true {
		t.Fatalf("service-mode indicator not confirmed: %v", st)
	}
}

// A nil surface is RunConn: the backend's own indicator, not a surface wrapper.
func TestRunConnWithNilSurfaceIsServiceMode(t *testing.T) {
	svc, _ := runHelper(t, nil, true)
	frames := readFrames(svc, 1)
	if err := WriteJSON(svc, IndicatorShowMsg{T: "indicator_show", Operator: "Ann", Kind: "ai"}); err != nil {
		t.Fatal(err)
	}
	if st := nextFrame(t, frames); st["t"] != "indicator_state" || st["shown"] != true {
		t.Fatalf("got %v", st)
	}
}

// The service's standalone indicator texts: English by default, Russian as a locale, the title carries the brand name.
func TestServiceIndicatorTexts(t *testing.T) {
	en, ru := TextsFor(LocaleEN), TextsFor(LocaleRU)
	if got, want := en.IndicatorWindowTitle(), brand.DisplayName; got != want || en.IndicatorAbortBtn != "Abort" {
		t.Fatalf("en indicator texts: %q / %q", got, en.IndicatorAbortBtn)
	}
	if got, want := ru.IndicatorWindowTitle(), brand.DisplayName; got != want || ru.IndicatorAbortBtn != "Прервать" {
		t.Fatalf("ru indicator texts: %q / %q", got, ru.IndicatorAbortBtn)
	}
	if got := en.IndicatorText("Andrew", "manual"); got != "Operator Andrew is connected" {
		t.Fatalf("en indicator text %q", got)
	}
	if got := ru.IndicatorText("Andrew", "manual"); got != "Подключён оператор Andrew" {
		t.Fatalf("ru indicator text %q", got)
	}
	_ = time.Second
}

// wantRunEnd wants the pipe to close with no further frame and the helper's run to return.
func wantRunEnd(t *testing.T, svc net.Conn, done <-chan error) {
	t.Helper()
	select {
	case m := <-readFrames(svc, 1):
		if m != nil {
			t.Fatalf("frame after indicator_state: %v", m)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("pipe not closed")
	}
	select {
	case <-done:
	case <-time.After(3 * time.Second):
		t.Fatal("run did not end")
	}
}

// A surface whose indicator cannot be shown: shown:false, no `abort`, the run ends.
func TestRunConnWithSurfaceShowFailureEndsRun(t *testing.T) {
	s := &spySurface{showErr: errors.New("not complete")}
	svc, done := runHelper(t, s, true)
	frames := readFrames(svc, 1)
	if err := WriteJSON(svc, IndicatorShowMsg{T: "indicator_show", Operator: "Ann", Kind: "manual"}); err != nil {
		t.Fatal(err)
	}
	if st := nextFrame(t, frames); st["t"] != "indicator_state" || st["shown"] != false || st["error"] != "not complete" {
		t.Fatalf("want indicator_state shown:false, got %v", st)
	}
	wantRunEnd(t, svc, done)
}

// The surface's report of a lost indicator reaches the pipe and ends the run.
func TestRunConnWithSurfaceLostReachesThePipe(t *testing.T) {
	s := &spySurface{lost: make(chan error, 1)}
	svc, done := runHelper(t, s, true)
	frames := readFrames(svc, 1)
	if err := WriteJSON(svc, IndicatorShowMsg{T: "indicator_show", Operator: "Ann", Kind: "manual"}); err != nil {
		t.Fatal(err)
	}
	if st := nextFrame(t, frames); st["t"] != "indicator_state" || st["shown"] != true {
		t.Fatalf("want indicator_state shown, got %v", st)
	}
	frames = readFrames(svc, 1)
	s.lost <- errors.New("window is gone")
	if st := nextFrame(t, frames); st["t"] != "indicator_state" || st["shown"] != false || st["error"] != "window is gone" {
		t.Fatalf("want indicator_state shown:false, got %v", st)
	}
	wantRunEnd(t, svc, done)
}

// With a surface the backend's own indicator is not the one shown, so its reports are not listened to.
func TestSurfaceBackendListensToTheSurfaceOnly(t *testing.T) {
	own := newGateBackend()
	own.lost = make(chan error)
	s := &spySurface{lost: make(chan error, 1)}
	b := &surfaceBackend{Backend: own, surface: s}
	if b.IndicatorLost() != (<-chan error)(s.lost) {
		t.Fatal("IndicatorLost is not the surface's")
	}
	r, _, ctx, _ := newTestRunner(t, b)
	go r.watchIndicator(ctx)
	select {
	case own.lost <- errors.New("other window"):
		t.Fatal("the inner backend's channel is listened to")
	case <-time.After(100 * time.Millisecond):
	}
}
