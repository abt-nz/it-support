// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package svchost

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"sync"
	"time"

	"github.com/abt-nz/it-support/daemon/brand"
	"github.com/abt-nz/it-support/daemon/core/ipc"
	"github.com/abt-nz/it-support/daemon/core/session"
)

// Launcher (non-Windows) runs the helper stub as a child process: the same
// binary with --helper --pipe <unix socket>. It exists so the whole session
// flow runs headless against the relay (integration run).
type Launcher struct {
	exe  string
	logf func(string, ...any)
}

// NewLauncher returns the platform launcher. $<brand env prefix>HELPER_CMD (IT_SUPPORT_HELPER_CMD) (this
// headless build only) runs another helper program with the same
// `--helper --pipe <path>` arguments, for integration tests of the service
// side; the PID check applies to it like to the built-in stub.
func NewLauncher(logf func(string, ...any)) session.Launcher { return NewLauncherIn(logf, "") }

// NewLauncherIn is NewLauncher; the stub has no crash log, the state directory is ignored.
func NewLauncherIn(logf func(string, ...any), _ string) session.Launcher {
	exe, _ := os.Executable()
	if alt := brand.Getenv("HELPER_CMD"); alt != "" {
		exe = alt
	}
	return &Launcher{exe: exe, logf: logf}
}

// UserPresent is always true for the stub.
func (l *Launcher) UserPresent() bool { return true }

// Launch implements session.Launcher.
func (l *Launcher) Launch(ctx context.Context, sessionID string) (session.Helper, error) {
	srv, err := ipc.Listen(sessionID)
	if err != nil {
		return nil, err
	}
	defer srv.Close()
	c := exec.Command(l.exe, "--helper", "--pipe", srv.Name())
	c.Stdout, c.Stderr = os.Stderr, os.Stderr
	if err := c.Start(); err != nil {
		return nil, fmt.Errorf("svchost: start helper: %w", err)
	}
	conn, err := srv.Accept(ctx, c.Process.Pid)
	if err != nil {
		_ = c.Process.Kill()
		_ = c.Wait()
		return nil, fmt.Errorf("svchost: helper pipe: %w", err)
	}
	l.logf("svchost: helper pid %d started", c.Process.Pid)
	h := &procHelper{conn: conn, cmd: c, exited: make(chan struct{})}
	go func() {
		_ = c.Wait()
		close(h.exited)
		_ = conn.Close()
	}()
	return h, nil
}

type procHelper struct {
	conn   *ipc.Conn
	cmd    *exec.Cmd
	exited chan struct{}
	once   sync.Once
}

func (h *procHelper) PID() int                 { return h.conn.PID() }
func (h *procHelper) OSSession() uint32        { return 1 }
func (h *procHelper) Send(v any) error         { return h.conn.Send(v) }
func (h *procHelper) Recv() (ipc.Frame, error) { return h.conn.Recv() }

func (h *procHelper) Close() error {
	h.once.Do(func() {
		_ = h.conn.Close()
		select {
		case <-h.exited:
		case <-time.After(2 * time.Second):
			_ = h.cmd.Process.Kill()
			<-h.exited
		}
	})
	return nil
}
