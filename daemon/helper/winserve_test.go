// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"errors"
	"fmt"
	"io"
	"reflect"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// The loop of the window process, against a surface without windows.

// wsSurface records what is called and does what the test says.
type wsSurface struct {
	calls     chan string
	threadErr error
	shownAs   uint32                  // the handle a prompt is reported on the screen with, 0: none
	answer    func(*ConsentCountdown) // what ShowConsentDialog does with the countdown, as a click would
	showGate  chan struct{}           // nil: a show returns at once; else it waits for the channel
	thread    chan func()             // what is queued for the window thread; nil: it runs at once
	held      atomic.Bool
	abort     chan struct{}
	lost      chan error

	mu      sync.Mutex
	onShown func(uint32)
}

func newWsSurface() *wsSurface {
	return &wsSurface{calls: make(chan string, 64), abort: make(chan struct{}, 1), lost: make(chan error, 1)}
}

func (s *wsSurface) call(format string, args ...any) { s.calls <- fmt.Sprintf(format, args...) }

func (s *wsSurface) ShowConsentDialog(req ConsentRequestMsg, countdown *ConsentCountdown) {
	s.mu.Lock()
	shown := s.onShown
	s.mu.Unlock()
	if s.shownAs != 0 && shown != nil {
		shown(s.shownAs)
	}
	if s.answer != nil {
		s.answer(countdown)
	}
	s.call("prompt %s", req.Operator)
}

func (s *wsSurface) CloseConsentDialog() <-chan struct{} {
	s.call("close prompt")
	return noPrompt
}

func (s *wsSurface) ShowIndicator(ops []IndicatorOperator) error {
	s.call("show %v", ops)
	if s.showGate != nil {
		<-s.showGate
	}
	return nil
}

func (s *wsSurface) HideIndicator()                    { s.call("hide") }
func (s *wsSurface) ReserveActions(on bool)            { s.call("reserve %t", on) }
func (s *wsSurface) ShowActions(m IndicatorActionsMsg) { s.call("actions %d", len(m.Past)) }
func (s *wsSurface) AbortChan() <-chan struct{}        { return s.abort }
func (s *wsSurface) IndicatorLost() <-chan error       { return s.lost }
func (s *wsSurface) ThreadError() error                { return s.threadErr }
func (s *wsSurface) IndicatorWindow() uint32           { return 77 }
func (s *wsSurface) Held() bool                        { return s.held.Load() }

func (s *wsSurface) PlaceIndicator(corner string, waitS int, until time.Time) (string, string) {
	s.call("place %s %d %d", corner, waitS, until.UnixMilli())
	return "moved", ""
}

func (s *wsSurface) OnPromptShown(f func(uint32)) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.onShown = f
}

func (s *wsSurface) OnWindowThread(f func()) {
	if s.thread != nil {
		s.thread <- f
		return
	}
	f()
}

func (s *wsSurface) expect(t *testing.T, want string) {
	t.Helper()
	select {
	case got := <-s.calls:
		if got != want {
			t.Fatalf("called %q, want %q", got, want)
		}
	case <-time.After(3 * time.Second):
		t.Fatalf("%q was not called", want)
	}
}

// wsPeer is the helper's end of a running serveWindows.
type wsPeer struct {
	t    *testing.T
	in   *io.PipeWriter
	got  chan any
	done chan struct{}
	err  error // of serveWindows, after done
}

func wsStart(t *testing.T, s *wsSurface) *wsPeer {
	inR, inW := io.Pipe()
	outR, outW := io.Pipe()
	p := &wsPeer{t: t, in: inW, got: make(chan any, 256), done: make(chan struct{})}
	go func() {
		p.err = serveWindows(inR, outW, s)
		_ = outW.Close()
		close(p.done)
	}()
	go func() {
		for {
			msg, err := readWindowMsg(outR, maxFromWindows, fromWindows)
			if err != nil {
				return
			}
			p.got <- msg
		}
	}()
	t.Cleanup(func() {
		_ = inW.Close()
		_ = outR.Close()
		p.wait()
	})
	return p
}

func (p *wsPeer) wait() error {
	select {
	case <-p.done:
	case <-time.After(3 * time.Second):
		p.t.Error("serveWindows did not return")
		return nil
	}
	return p.err
}

func (p *wsPeer) send(msg any) {
	p.t.Helper()
	frame, err := encodeWindowMsg(msg, maxToWindows)
	if err == nil {
		_, err = p.in.Write(frame)
	}
	if err != nil {
		p.t.Fatal(err)
	}
}

func (p *wsPeer) expect(want any) {
	p.t.Helper()
	select {
	case got := <-p.got:
		if !reflect.DeepEqual(got, want) {
			p.t.Fatalf("got %#v, want %#v", got, want)
		}
	case <-time.After(3 * time.Second):
		p.t.Fatalf("no %#v", want)
	}
}

var wsRequest = ConsentRequestMsg{T: "consent_request", Operator: "Ann", Mode: "ask", Kind: "manual", TimeoutS: 5}

func wsShow(n uint32, ai bool) winIndicatorShow {
	return winIndicatorShow{T: "indicator_show", N: n, AIActions: ai,
		Operators: []IndicatorOperator{{Name: "Ann", Kind: "ai"}}}
}

func wsPlace(n uint32) winIndicatorPlace {
	return winIndicatorPlace{T: "indicator_place", N: n, Corner: "top_left", WaitS: 5, Expires: 1234}
}

func wsActions() IndicatorActionsMsg {
	return IndicatorActionsMsg{T: "indicator_actions", Past: []PastAction{}}
}

func TestServeWindowsCallsTheSurface(t *testing.T) {
	s := newWsSurface()
	p := wsStart(t, s)
	p.expect(&winReady{T: "ready"})

	p.send(winPromptOpen{T: "prompt_open", N: 1, Request: wsRequest})
	s.expect(t, "prompt Ann")
	p.send(winPromptClose{T: "prompt_close", N: 1})
	s.expect(t, "close prompt")
	p.expect(&winPromptClosed{T: "prompt_closed", N: 1})

	p.send(wsShow(2, true))
	s.expect(t, "reserve true")
	s.expect(t, "show [{Ann ai}]")
	p.expect(&winIndicatorShown{T: "indicator_shown", N: 2, Window: 77})
	p.send(wsActions())
	s.expect(t, "actions 0")
	p.send(wsPlace(3))
	s.expect(t, "place top_left 5 1234")
	p.expect(&winPlaceResult{T: "place_result", N: 3, Result: "moved"})

	s.abort <- struct{}{}
	p.expect(&winAbort{T: "abort", N: 2})
	s.lost <- errors.New("gone")
	p.expect(&winIndicatorLost{T: "indicator_lost", N: 2, Error: "gone"})
	hookRefusals.Load().note(link.RefusedWindowPrompt, true, 2)
	p.expect(&winRefused{T: "refused", Window: "prompt", By: "viewer", Count: 2})

	p.send(IndicatorHideMsg{T: "indicator_hide"})
	s.expect(t, "hide")
}

func TestServeWindowsReady(t *testing.T) {
	s := newWsSurface()
	s.threadErr = errors.New("helper: input guard: é")
	p := wsStart(t, s)
	p.expect(&winReady{T: "ready", Error: "helper: input guard: ?"})
	if err := p.wait(); !errors.Is(err, s.threadErr) {
		t.Fatalf("serveWindows: %v", err)
	}
}

func TestServeWindowsShownBeforeTheAnswer(t *testing.T) {
	for allow, click := range map[bool]func(*ConsentCountdown){true: (*ConsentCountdown).Grant, false: (*ConsentCountdown).Deny} {
		s := newWsSurface()
		s.shownAs, s.answer = 55, click
		p := wsStart(t, s)
		p.expect(&winReady{T: "ready"})
		p.send(winPromptOpen{T: "prompt_open", N: 1, Request: wsRequest})
		p.expect(&winPromptShown{T: "prompt_shown", N: 1, Window: 55})
		p.expect(&winPromptAnswer{T: "prompt_answer", N: 1, Allow: allow})
	}
}

func TestServeWindowsShowAndHideKeepTheirOrder(t *testing.T) {
	s := newWsSurface()
	s.showGate = make(chan struct{})
	p := wsStart(t, s)
	p.expect(&winReady{T: "ready"})
	p.send(wsShow(1, false))
	p.send(IndicatorHideMsg{T: "indicator_hide"})
	p.send(wsShow(2, false))
	s.expect(t, "reserve false")
	s.expect(t, "show [{Ann ai}]")
	select {
	case c := <-s.calls:
		t.Fatalf("%q during the first show", c)
	case <-time.After(50 * time.Millisecond):
	}
	close(s.showGate)
	p.expect(&winIndicatorShown{T: "indicator_shown", N: 1, Window: 77})
	s.expect(t, "hide")
	s.expect(t, "reserve false")
	s.expect(t, "show [{Ann ai}]")
	p.expect(&winIndicatorShown{T: "indicator_shown", N: 2, Window: 77})
}

func TestServeWindowsAnswersWhileAShowWaits(t *testing.T) {
	s := newWsSurface()
	s.showGate = make(chan struct{})
	p := wsStart(t, s)
	p.expect(&winReady{T: "ready"})
	p.send(wsShow(1, false))
	s.expect(t, "reserve false")
	s.expect(t, "show [{Ann ai}]")

	p.send(winPing{T: "ping", N: 2})
	p.expect(&winPong{T: "pong", N: 2})
	p.expect(&winBeat{T: "beat", N: 2})
	p.send(wsPlace(3))
	s.expect(t, "place top_left 5 1234")
	p.expect(&winPlaceResult{T: "place_result", N: 3, Result: "moved"})
	p.send(wsActions())
	s.expect(t, "actions 0")
	p.send(winPromptOpen{T: "prompt_open", N: 4, Request: wsRequest})
	s.expect(t, "prompt Ann")
	p.send(winPromptClose{T: "prompt_close", N: 4})
	s.expect(t, "close prompt")
	p.expect(&winPromptClosed{T: "prompt_closed", N: 4})

	close(s.showGate)
	p.expect(&winIndicatorShown{T: "indicator_shown", N: 1, Window: 77})
}

func TestServeWindowsBeatNeedsTheWindowThread(t *testing.T) {
	s := newWsSurface()
	s.thread = make(chan func(), 16)
	p := wsStart(t, s)
	p.expect(&winReady{T: "ready"})
	ping := func(n uint32, held bool) {
		t.Helper()
		p.send(winPing{T: "ping", N: n})
		p.expect(&winPong{T: "pong", N: n, Held: held})
	}
	// read is that the reader is done with all that was sent before.
	read := func() {
		t.Helper()
		p.send(wsActions())
		s.expect(t, "actions 0")
	}
	queued := func() func() {
		t.Helper()
		select {
		case f := <-s.thread:
			return f
		case <-time.After(3 * time.Second):
			t.Fatal("nothing was queued for the window thread")
		}
		return nil
	}
	for n := uint32(1); n <= 3; n++ {
		ping(n, false)
	}
	s.held.Store(true)
	ping(4, true)
	read()
	if len(s.thread) != 1 {
		t.Fatalf("%d closures wait for a stuck window thread", len(s.thread))
	}
	queued()()
	p.expect(&winBeat{T: "beat", N: 1})
	ping(5, true)
	queued()()
	p.expect(&winBeat{T: "beat", N: 5})
}

func TestServeWindowsEndsOnABadFrameAndOnEOF(t *testing.T) {
	start := func() *wsPeer {
		p := wsStart(t, newWsSurface())
		p.expect(&winReady{T: "ready"})
		return p
	}
	p := start()
	_, _ = p.in.Write(wmFrame(frameKindJSON, `{"t":"nope"}`))
	var bad frameError
	if err := p.wait(); !errors.As(err, &bad) {
		t.Errorf("bad frame: %v", err)
	}

	p = start()
	p.send(winPromptOpen{T: "prompt_open", N: 1, Request: wsRequest})
	p.send(winPromptOpen{T: "prompt_open", N: 2, Request: wsRequest})
	if err := p.wait(); err == nil {
		t.Error("a second prompt was taken")
	}

	p = start()
	_ = p.in.Close()
	if err := p.wait(); err != nil {
		t.Errorf("end of the channel: %v", err)
	}

	p = start()
	_, _ = p.in.Write([]byte{0, 0, 0, 9, frameKindJSON})
	_ = p.in.Close()
	if err := p.wait(); !errors.Is(err, io.ErrUnexpectedEOF) {
		t.Errorf("cut frame: %v", err)
	}
}
