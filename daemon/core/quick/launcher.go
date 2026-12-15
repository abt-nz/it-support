// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package quick

import (
	"context"
	"net"
	"os"
	"sync"
	"time"

	"github.com/abt-nz/it-support/daemon/core/ipc"
	"github.com/abt-nz/it-support/daemon/core/session"
	"github.com/abt-nz/it-support/daemon/helper"
)

// Launcher runs the helper IN this process: the exe has no service to spawn a SYSTEM helper into the
// user's session, it already runs there. The §E pipe is a net.Pipe, so the session manager talks to the
// helper through the same frame protocol (and the same fail-closed indicator gate) as with the service.
//
// With a surface (NewLauncherWithSurface) the helper draws the session indicator on it, not in a window
// of its own: the quick exe has ONE window, and that window is the indicator.
type Launcher struct {
	logf    func(string, ...any)
	surface helper.IndicatorSurface
}

// NewLauncher returns the in-process launcher.
func NewLauncher(logf func(string, ...any)) *Launcher {
	if logf == nil {
		logf = func(string, ...any) {}
	}
	return &Launcher{logf: logf}
}

// NewLauncherWithSurface is NewLauncher whose helper shows the indicator on surface (nil: its own window).
func NewLauncherWithSurface(logf func(string, ...any), surface helper.IndicatorSurface) *Launcher {
	l := NewLauncher(logf)
	l.surface = surface
	return l
}

var _ session.Launcher = (*Launcher)(nil)

// UserPresent is true: the exe was started by the user at the PC.
func (l *Launcher) UserPresent() bool { return true }

// Launch starts one helper goroutine. ctx only bounds the launch: the helper lives until Close.
func (l *Launcher) Launch(_ context.Context, sessionID string) (session.Helper, error) {
	if !ipc.ValidSessionID(sessionID) {
		return nil, os.ErrInvalid
	}
	svc, hlp := net.Pipe()
	ctx, cancel := context.WithCancel(context.Background())
	h := &inProcHelper{conn: ipc.NewConn(svc, os.Getpid()), cancel: cancel, done: make(chan struct{})}
	go func() {
		defer close(h.done)
		if err := helper.RunConnWith(ctx, hlp, sessionID, l.surface); err != nil && ctx.Err() == nil {
			l.logf("quick: helper ended: %v", err)
		}
	}()
	return h, nil
}

type inProcHelper struct {
	conn   *ipc.Conn
	cancel context.CancelFunc
	done   chan struct{}
	once   sync.Once
}

func (h *inProcHelper) PID() int                 { return h.conn.PID() }
func (h *inProcHelper) OSSession() uint32        { return 0 }
func (h *inProcHelper) Send(v any) error         { return h.conn.Send(v) }
func (h *inProcHelper) Recv() (ipc.Frame, error) { return h.conn.Recv() }

// Close stops the helper (its indicator window goes with it) and waits for it, bounded.
func (h *inProcHelper) Close() error {
	h.once.Do(func() {
		h.cancel()
		_ = h.conn.Close()
		select {
		case <-h.done:
		case <-time.After(2 * time.Second):
		}
	})
	return nil
}
