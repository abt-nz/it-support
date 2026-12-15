// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package quick

import (
	"context"
	"errors"
	"os"
	"os/signal"
	"sync"
	"syscall"
	"time"

	"github.com/abt-nz/it-support/daemon/brand"
	"github.com/abt-nz/it-support/daemon/core"
	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/session"
	"github.com/abt-nz/it-support/daemon/core/svchost"
	"github.com/abt-nz/it-support/daemon/helper"
)

// Options tune a quick run; every zero value is the production default.
type Options struct {
	AllowInsecure bool // ws:// / http:// to a non-loopback relay (dev/test only; never set from the trailer)
	// NewWindow creates the status window (default helper.NewQuickWindow).
	NewWindow func(text string) (helper.QuickWindow, error)
	// Launcher overrides the in-process helper launcher (tests).
	Launcher session.Launcher
	// Log receives the log lines (default: a 512-line in-memory ring, nothing is written anywhere).
	Log *RingLog
	// Linger is how long an ERROR text (bad ticket, no relay, failed start: the client must ask for a new
	// link) stays up before the exe exits on its own (default 10 s).
	Linger time.Duration
	// EndLinger is the same for the normal end of a run (session over): the end text shows briefly and the
	// exe exits by itself (default 2 s).
	EndLinger time.Duration
	// EndGrace is how long, after the session ended, the run waits for the relay's revoke before it
	// closes the tunnel itself (default 3 s: lets the last replies and session_ended reach the relay).
	EndGrace time.Duration
}

func (o *Options) defaults() {
	if o.NewWindow == nil {
		o.NewWindow = helper.NewQuickWindow
	}
	if o.Log == nil {
		o.Log = NewRingLog(512)
	}
	if o.Linger <= 0 {
		o.Linger = 10 * time.Second
	}
	if o.EndLinger <= 0 {
		o.EndLinger = 2 * time.Second
	}
	if o.EndGrace <= 0 {
		o.EndGrace = 3 * time.Second
	}
}

// Run is the quick-support process: detach from the console, run until the run is over, return the exit
// code (0 = a normal end, 1 = the run could not happen).
func Run(t *Trailer, allowInsecure bool) int {
	freeConsole()
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	return RunContext(ctx, t, Options{AllowInsecure: allowInsecure})
}

// RunContext runs the quick mode until the run ends or ctx is cancelled (Ctrl+C: treated like closing the
// window, an Abort when a session is up).
func RunContext(ctx context.Context, t *Trailer, o Options) int {
	o.defaults()
	logf := o.Log.Logf
	// The window comes first and names the operator: launching the exe is the consent to exactly that
	// operator. No window, no run (fail closed). It is the ONLY window of the run: during the session it
	// becomes the indicator (the helper draws it there), so the operator names are on screen for as long
	// as a session exists, and a click on its button is an Abort.
	win, err := o.NewWindow(helper.QuickConnectingText(t.Operator))
	if err != nil {
		logf("quick: window: %v", err)
		return 1
	}
	defer win.Close()
	if err := link.ValidateEnrollURL(t.EnrollURL, o.AllowInsecure); err != nil {
		logf("quick: enroll URL refused: %v", err)
		return linger(ctx, win, o, helper.Current().QuickNoRelay, 1)
	}
	store, err := link.NewMemoryStore()
	if err != nil {
		logf("quick: %v", err)
		return linger(ctx, win, o, helper.Current().QuickFailedText, 1)
	}
	launcher := o.Launcher
	if launcher == nil {
		launcher = NewLauncherWithSurface(logf, win)
	}
	ended := make(chan string, 1)
	agent, err := svchost.NewAgent(svchost.Options{
		Version:       core.Version,
		EnrollURL:     t.EnrollURL,
		AllowInsecure: o.AllowInsecure,
		Logf:          logf,
		Launcher:      launcher,
		Quick:         true,
		QuickTicket:   t.Ticket,
		Store:         store,
		NoUpdate:      true,
		OnSessionEnded: func(by string) {
			select {
			case ended <- by:
			default:
			}
		},
	})
	if err != nil {
		logf("quick: %v", err)
		return linger(ctx, win, o, helper.Current().QuickFailedText, 1)
	}

	runCtx, cancel := context.WithCancel(context.Background()) // not ctx: an Abort must be sent BEFORE the link stops
	defer cancel()
	runErr := make(chan error, 1)
	go func() { runErr <- agent.Run(runCtx) }()
	logf("quick: %s %s, operator %q", brand.ProductName, core.Version, t.Operator)

	// stopRun ends the link and waits (bounded) for Agent.Run to return.
	var stopOnce sync.Once
	stopRun := func() {
		stopOnce.Do(func() {
			cancel()
			select {
			case <-runErr:
			case <-time.After(5 * time.Second):
			}
		})
	}
	abort := func() {
		agent.Session.Shutdown("client_abort") // no-op without a session; tells the relay otherwise
		stopRun()
	}

	for {
		select {
		case <-ctx.Done():
			abort()
			return 0
		case <-win.Closed():
			logf("quick: window closed")
			abort()
			return 0
		case err := <-runErr:
			// The link gave up: ticket refused or spent, or the relay revoked this PC (the normal end).
			text, code := finalFor(err)
			logf("quick: run over: %v", err)
			return linger(ctx, win, o, text, code)
		case by := <-ended:
			logf("quick: session ended (%q)", by)
			// A refused start (no helper, indicator not confirmed): no session happened, the client has to ask
			// for a new link, so that is the long error text, not "session over".
			text, code := helper.Current().QuickEndedText, 0
			if by == session.EndStartRefused {
				text, code = helper.Current().QuickFailedText, 1
			}
			win.SetText(text)
			select { // the relay revokes at once: wait for that, then close the tunnel ourselves
			case <-runErr:
			case <-time.After(o.EndGrace):
				stopRun()
			case <-ctx.Done():
				stopRun()
			}
			return linger(ctx, win, o, text, code)
		}
	}
}

// finalFor maps the reason the link stopped to the last text and the exit code.
func finalFor(err error) (string, int) {
	var rj *link.RejectError
	switch {
	case errors.Is(err, link.ErrBadTicket), errors.Is(err, link.ErrBadKey):
		return helper.Current().QuickBadTicket, 1
	case errors.Is(err, link.ErrQuickUnsupported), errors.Is(err, link.ErrNoEnrollURL):
		return helper.Current().QuickNoRelay, 1
	case errors.Is(err, link.ErrRevoked), errors.Is(err, link.ErrQuickEnded), errors.As(err, &rj):
		return helper.Current().QuickEndedText, 0 // revoked / rejected by the relay: the run is over
	}
	return helper.Current().QuickFailedText, 1
}

// linger shows the final text and returns code once the user closes the window, ctx is cancelled or the
// linger time has passed: briefly after a normal end (code 0), longer for an error text (the client has to
// read it and ask for a new link).
func linger(ctx context.Context, win helper.QuickWindow, o Options, text string, code int) int {
	win.SetText(text)
	d := o.Linger
	if code == 0 {
		d = o.EndLinger
	}
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-win.Closed():
	case <-ctx.Done():
	case <-t.C:
	}
	return code
}
