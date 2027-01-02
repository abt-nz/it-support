// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"context"
	"errors"
	"io"
	"sync/atomic"
	"time"
)

// The loop of a process that shows session windows for a helper (winmsg.go). It decides nothing: it does what the
// helper asks and says what happens on its windows. The reader waits for no window thread and for no lock of a
// window, so that it answers a ping at any time: what may wait runs on goroutines of its own.

// windowSurface is what serveWindows drives: the window methods of a Backend of this process, and what the helper
// has to know of its windows.
type windowSurface interface {
	ShowConsentDialog(req ConsentRequestMsg, countdown *ConsentCountdown)
	CloseConsentDialog() <-chan struct{}
	ShowIndicator(operators []IndicatorOperator) error
	HideIndicator()
	ReserveActions(on bool)
	ShowActions(msg IndicatorActionsMsg)
	PlaceIndicator(corner string, waitS int, until time.Time) (result, reason string)
	AbortChan() <-chan struct{}
	IndicatorLost() <-chan error

	// ThreadError is why no window can be shown; nil when they can.
	ThreadError() error
	// OnPromptShown sets what the next ShowConsentDialog calls once its prompt is on the screen, with the window's
	// handle.
	OnPromptShown(f func(window uint32))
	// IndicatorWindow is the handle of the indicator window, 0 without one.
	IndicatorWindow() uint32
	// OnWindowThread runs f on the window thread, later. It does not wait.
	OnWindowThread(f func())
	// Held reports whether the person holds a window. It does not wait.
	Held() bool
}

// windowRefusalsEvery is how often what the hooks counted goes to the helper, which keeps its own clock.
const windowRefusalsEvery = 250 * time.Millisecond

// windowServer is the window process's end of the channel.
type windowServer struct {
	surface    windowSurface
	queue      chan []byte   // frames to write
	prompts    chan any      // prompt_open and prompt_close, in order
	indicators chan any      // indicator_show and indicator_hide, in order
	ended      chan error    // why the process has to end; nil: the channel from the helper ended
	quit       chan struct{} // closed when serveWindows returns
	lastShow   atomic.Uint32 // the number of the latest indicator_show
	beatAsked  atomic.Bool   // a beat waits for the window thread
}

// serveWindows is the window process: it does on surface what in asks and writes to out what happens there. It
// returns nil when in ends, and else why the process has to end. The caller then exits: the windows go with the
// process, and goroutines may still be reading in or waiting for a window.
func serveWindows(in io.Reader, out io.Writer, surface windowSurface) error {
	if err := surface.ThreadError(); err != nil {
		if frame, e := encodeWindowMsg(winReady{T: "ready", Error: cleanWindowError(err.Error())}, maxFromWindows); e == nil {
			_, _ = out.Write(frame)
		}
		return err
	}
	s := &windowServer{
		surface:    surface,
		queue:      make(chan []byte, windowQueue),
		prompts:    make(chan any, windowQueue),
		indicators: make(chan any, windowQueue),
		ended:      make(chan error, 1),
		quit:       make(chan struct{}),
	}
	defer close(s.quit)
	s.send(winReady{T: "ready"}) // queued before anything else can be: it is the first frame

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	refused := newRefusals(func(m InputRefusedMsg) {
		s.send(winRefused{T: "refused", Window: m.Window, By: m.By, Count: m.Count})
	})
	refused.every = windowRefusalsEvery
	go refused.run(ctx)
	hookRefusals.Store(refused)
	defer hookRefusals.CompareAndSwap(refused, nil)

	go s.write(out)
	go s.watch()
	go s.servePrompts()
	go s.serveIndicator()
	go func() { s.end(s.read(in)) }()
	return <-s.ended
}

// end ends the serving with err; the first call counts.
func (s *windowServer) end(err error) {
	select {
	case s.ended <- err:
	default:
	}
}

// send queues msg for the helper. It never waits: the window thread calls it.
func (s *windowServer) send(msg any) {
	frame, err := encodeWindowMsg(msg, maxFromWindows)
	if err == nil {
		select {
		case s.queue <- frame:
			return
		default:
			err = errors.New("helper: the channel to the helper is full")
		}
	}
	s.end(err)
}

func (s *windowServer) write(out io.Writer) {
	for {
		select {
		case <-s.quit:
			return
		case frame := <-s.queue:
			if _, err := out.Write(frame); err != nil {
				s.end(err)
				return
			}
		}
	}
}

// read takes the helper's messages until the channel ends (nil) or breaks.
func (s *windowServer) read(in io.Reader) error {
	for {
		msg, err := readWindowMsg(in, maxToWindows, toWindows)
		if errors.Is(err, io.EOF) {
			return nil
		}
		if err == nil {
			err = s.take(msg)
		}
		if err != nil {
			return err
		}
	}
}

// take handles one message on the reader: it never waits.
func (s *windowServer) take(msg any) error {
	queue := func(q chan any) error {
		select {
		case q <- msg:
			return nil
		default:
			return errors.New("helper: window message: too many wait for the windows")
		}
	}
	switch m := msg.(type) {
	case *winPing:
		s.send(winPong{T: "pong", N: m.N, Held: s.surface.Held()})
		s.askBeat(m.N)
	case *winPromptOpen, *winPromptClose:
		return queue(s.prompts)
	case *winIndicatorShow, *IndicatorHideMsg:
		return queue(s.indicators)
	case *IndicatorActionsMsg:
		s.surface.ShowActions(*m) // it does not wait
	case *winIndicatorPlace:
		go s.place(*m)
	}
	return nil
}

// askBeat has the window thread send a beat. One is asked for at a time, so that none pile up while the person holds
// a window.
func (s *windowServer) askBeat(n uint32) {
	if !s.beatAsked.CompareAndSwap(false, true) {
		return
	}
	s.surface.OnWindowThread(func() {
		s.beatAsked.Store(false)
		s.send(winBeat{T: "beat", N: n})
	})
}

func (s *windowServer) place(m winIndicatorPlace) {
	result, reason := s.surface.PlaceIndicator(m.Corner, m.WaitS, time.UnixMilli(m.Expires))
	s.send(winPlaceResult{T: "place_result", N: m.N, Result: result, Reason: reason})
}

// servePrompts opens and closes prompts. Both may wait for the window thread, so they have a goroutine.
func (s *windowServer) servePrompts() {
	var open uint32          // the number of the prompt that is up, 0: none
	var closed chan struct{} // closed with it
	for {
		var msg any
		select {
		case <-s.quit:
			return
		case msg = <-s.prompts:
		}
		switch m := msg.(type) {
		case *winPromptOpen:
			if open != 0 {
				s.end(errors.New("helper: window message: a second prompt"))
				return
			}
			open, closed = m.N, make(chan struct{})
			s.openPrompt(m, closed)
		case *winPromptClose:
			if m.N != open {
				continue
			}
			open = 0
			close(closed)
			gone := s.surface.CloseConsentDialog()
			go func() {
				select {
				case <-gone:
					s.send(winPromptClosed{T: "prompt_closed", N: m.N})
				case <-s.quit:
				}
			}()
		}
	}
}

// openPrompt shows the prompt of m and passes its answer on, until closed is closed.
func (s *windowServer) openPrompt(m *winPromptOpen, closed <-chan struct{}) {
	n := m.N
	countdown := NewConsentCountdown()
	// The window thread calls it before it can take a click, so prompt_shown is queued before the answer.
	s.surface.OnPromptShown(func(window uint32) {
		s.send(winPromptShown{T: "prompt_shown", N: n, Window: window})
	})
	s.surface.ShowConsentDialog(m.Request, countdown)
	go func() {
		// No timer here: how long the prompt waits is the helper's.
		select {
		case result := <-countdown.decision:
			s.send(winPromptAnswer{T: "prompt_answer", N: n, Allow: result == ConsentGranted})
		case <-closed:
		case <-s.quit:
		}
	}()
}

// serveIndicator shows and hides the indicator, one after the other: a show waits until the window stands, and a
// hide that overtook it would leave the window up.
func (s *windowServer) serveIndicator() {
	for {
		var msg any
		select {
		case <-s.quit:
			return
		case msg = <-s.indicators:
		}
		switch m := msg.(type) {
		case *winIndicatorShow:
			s.lastShow.Store(m.N) // before the show: a press of Abort or a loss is about this one
			s.surface.ReserveActions(m.AIActions)
			shown := winIndicatorShown{T: "indicator_shown", N: m.N}
			if err := s.surface.ShowIndicator(m.Operators); err != nil {
				shown.Error = cleanWindowError(err.Error())
				if shown.Error == "" {
					shown.Error = "helper: indicator not shown"
				}
			} else if shown.Window = s.surface.IndicatorWindow(); shown.Window == 0 {
				shown.Error = "helper: indicator window has no handle"
			}
			s.send(shown)
		case *IndicatorHideMsg:
			s.surface.HideIndicator()
		}
	}
}

// watch passes on Abort and the loss of the indicator.
func (s *windowServer) watch() {
	abort, lost := s.surface.AbortChan(), s.surface.IndicatorLost()
	for {
		select {
		case <-s.quit:
			return
		case <-abort:
			s.send(winAbort{T: "abort", N: s.lastShow.Load()})
		case err := <-lost:
			s.send(winIndicatorLost{T: "indicator_lost", N: s.lastShow.Load(), Error: cleanWindowError(err.Error())})
		}
	}
}
