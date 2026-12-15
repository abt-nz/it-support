// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package svchost

import (
	"context"
	"errors"
	"fmt"
	"os"
	"sync"
	"syscall"
	"time"
	"unsafe"

	"github.com/abt-nz/it-support/daemon/core/crashlog"
	"github.com/abt-nz/it-support/daemon/core/ipc"
	"github.com/abt-nz/it-support/daemon/core/ops"
	"github.com/abt-nz/it-support/daemon/core/session"
	"github.com/abt-nz/it-support/daemon/core/winusers"
	"golang.org/x/sys/windows"
)

const createNoWindow = 0x08000000

// Launcher starts `<exe> --helper --pipe <name>` in the target user's Windows session (the console session if
// active, else the first active one, when nobody is named) with a duplicate of the service's own SYSTEM token whose
// TokenSessionId is set to that session (works with nobody logged
// on, follows the UAC/lock desktops, input reaches elevated windows), on
// winsta0\default so its windows (consent dialog, indicator) are visible on
// the user's screen.
type Launcher struct {
	exe  string
	logf func(string, ...any)
	// crashLog is the helper's crash trace file (--crash-log); "" = none (no state dir).
	crashLog string
}

// NewLauncher returns the platform launcher.
func NewLauncher(logf func(string, ...any)) session.Launcher { return NewLauncherIn(logf, "") }

// NewLauncherIn is NewLauncher with the state directory, where the helper's crash log goes ("" = no crash log).
func NewLauncherIn(logf func(string, ...any), stateDir string) session.Launcher {
	exe, _ := os.Executable()
	return &Launcher{exe: exe, logf: logf, crashLog: crashlog.Path(stateDir)}
}

// UserPresent reports a user logged on to the active session.
func (l *Launcher) UserPresent() bool {
	sid, ok := ops.ActiveSessionID()
	return ok && ops.UserLoggedOn(sid)
}

var _ session.TargetLauncher = (*Launcher)(nil)

// Users implements session.TargetLauncher: the Windows sessions with a user (active or disconnected).
func (l *Launcher) Users() []winusers.User { return winusers.List() }

// DefaultSession implements session.TargetLauncher: the console session if active, else the first active one.
func (l *Launcher) DefaultSession() (uint32, bool) { return ops.ActiveSessionID() }

var _ session.ConsoleLauncher = (*Launcher)(nil)

// ConsoleSession implements session.ConsoleLauncher: the physical console's Windows session (what shows the logon
// screen when nobody is signed in). ok is false while Windows reports none (0xFFFFFFFF in a logoff / switch-user
// transition, or 0) or the session is not there yet.
func (l *Launcher) ConsoleSession() (uint32, bool) {
	id := windows.WTSGetActiveConsoleSessionId()
	if id == 0 || id == 0xFFFFFFFF || !sessionExists(id) {
		return 0, false
	}
	return id, true
}

// Launch implements session.Launcher: LaunchIn the default (console, else first active) session.
func (l *Launcher) Launch(ctx context.Context, sessionID string) (session.Helper, error) {
	winSession, ok := ops.ActiveSessionID()
	if !ok {
		return nil, session.ErrNoUser
	}
	return l.LaunchIn(ctx, sessionID, winSession)
}

// sessionExists reports whether Windows session id is still there (a logged-off session's id disappears or is
// being torn down).
func sessionExists(id uint32) bool {
	var infos *windows.WTS_SESSION_INFO
	var n uint32
	if err := windows.WTSEnumerateSessions(0, 0, 1, &infos, &n); err != nil {
		return true // cannot tell: let the launch decide
	}
	defer windows.WTSFreeMemory(uintptr(unsafe.Pointer(infos)))
	for _, s := range unsafe.Slice(infos, n) {
		if s.SessionID == id {
			switch s.State {
			case windows.WTSReset, windows.WTSDown, windows.WTSInit, windows.WTSListen:
				return false
			}
			return true
		}
	}
	return false
}

// LaunchIn implements session.TargetLauncher: Launch pinned to Windows session winSession (the target user's).
// A session that is gone is ErrNoUser.
func (l *Launcher) LaunchIn(ctx context.Context, sessionID string, winSession uint32) (session.Helper, error) {
	if winSession == 0 || winSession == 0xFFFFFFFF || !sessionExists(winSession) {
		return nil, session.ErrNoUser
	}
	if pinSID, pinned := session.PinFrom(ctx); pinned {
		// A pinned session (start, and every respawn): the Windows session must still hold the target user (or
		// nobody, for a session pinned at the login screen). An id can be reused by the next user to log on.
		got, err := winusers.SessionSID(winSession)
		if err == nil {
			err = winusers.CheckPin(pinSID, got)
		}
		if err != nil {
			l.logf("svchost: not launching in session %d: %v", winSession, err)
			return nil, fmt.Errorf("svchost: pinned session %d: %w", winSession, err)
		}
	}
	srv, err := ipc.Listen(sessionID)
	if err != nil {
		return nil, err
	}
	defer srv.Close() // the accepted connection outlives the listener

	proc, pid, crashBefore, err := l.spawn(winSession, srv.Name())
	if err != nil {
		return nil, err
	}
	// Race Accept against the helper's exit: the pipe server does not watch the
	// process, so a helper killed at startup (antivirus) would otherwise cost
	// the whole hello timeout. The poller exits as soon as Accept returns.
	acceptCtx, cancel := context.WithCancel(ctx)
	defer cancel()
	exited := make(chan struct{})
	stop := make(chan struct{})
	pollDone := make(chan struct{})
	go func() {
		defer close(pollDone)
		for {
			ev, _ := windows.WaitForSingleObject(proc, 100)
			if ev == windows.WAIT_OBJECT_0 {
				close(exited)
				cancel()
				return
			}
			select {
			case <-stop:
				return
			default:
			}
		}
	}()
	conn, err := srv.Accept(acceptCtx, int(pid))
	close(stop)
	<-pollDone // the proc handle is not waited on by us any more
	if err != nil {
		select {
		case <-exited:
			var code uint32
			_ = windows.GetExitCodeProcess(proc, &code)
			_ = windows.CloseHandle(proc)
			l.logf("svchost: helper pid %d exited before pipe connect, exit code %#x%s", pid, code, l.crashNote(code, pid, crashBefore))
			return nil, fmt.Errorf("svchost: helper exited before pipe connect, exit code %#x", code)
		default:
		}
		_ = windows.TerminateProcess(proc, 1)
		_ = windows.CloseHandle(proc)
		return nil, fmt.Errorf("svchost: helper pipe: %w", err)
	}
	h := newWinHelper(conn, proc, winSession, l.logf)
	h.crashLog, h.crashBefore = l.crashLog, crashBefore
	go h.watch()
	return h, nil
}

// crashNote is the crash-log part of a non-zero helper exit line.
func (l *Launcher) crashNote(code uint32, pid uint32, before crashlog.Snapshot) string {
	if code == 0 {
		return ""
	}
	return crashlog.Describe(l.crashLog, int(pid), before)
}

func (l *Launcher) spawn(winSession uint32, pipe string) (windows.Handle, uint32, crashlog.Snapshot, error) {
	var self windows.Token
	if err := windows.OpenProcessToken(windows.CurrentProcess(),
		windows.TOKEN_DUPLICATE|windows.TOKEN_QUERY|windows.TOKEN_ASSIGN_PRIMARY|windows.TOKEN_ADJUST_DEFAULT|windows.TOKEN_ADJUST_SESSIONID,
		&self); err != nil {
		return 0, 0, crashlog.Snapshot{}, fmt.Errorf("svchost: open own token: %w", err)
	}
	defer self.Close()
	var dup windows.Token
	if err := windows.DuplicateTokenEx(self, windows.MAXIMUM_ALLOWED, nil, windows.SecurityImpersonation, windows.TokenPrimary, &dup); err != nil {
		return 0, 0, crashlog.Snapshot{}, fmt.Errorf("svchost: duplicate token: %w", err)
	}
	defer dup.Close()
	sid := winSession
	if err := windows.SetTokenInformation(dup, windows.TokenSessionId, (*byte)(unsafe.Pointer(&sid)), uint32(unsafe.Sizeof(sid))); err != nil {
		return 0, 0, crashlog.Snapshot{}, fmt.Errorf("svchost: set token session: %w", err)
	}
	cmd := windows.EscapeArg(l.exe) + " --helper --pipe " + windows.EscapeArg(pipe)
	// The helper runs under the service's SYSTEM token, so its own OS lookup would give SYSTEM's UI language:
	// resolve the console user's and pass it on (helper.SetUILanguage).
	if lang := userUILanguage(winSession); lang != "" {
		cmd += " --ui-lang " + windows.EscapeArg(lang)
	}
	var crashBefore crashlog.Snapshot
	if l.crashLog != "" {
		cmd += " --crash-log " + windows.EscapeArg(l.crashLog)
		crashBefore = crashlog.Stat(l.crashLog)
	}
	cmdPtr, err := windows.UTF16PtrFromString(cmd)
	if err != nil {
		return 0, 0, crashlog.Snapshot{}, err
	}
	exePtr, err := windows.UTF16PtrFromString(l.exe)
	if err != nil {
		return 0, 0, crashlog.Snapshot{}, err
	}
	desktop, _ := windows.UTF16PtrFromString(`winsta0\default`)
	si := windows.StartupInfo{Desktop: desktop}
	si.Cb = uint32(unsafe.Sizeof(si))
	var pi windows.ProcessInformation
	if err := windows.CreateProcessAsUser(dup, exePtr, cmdPtr, nil, nil, false, createNoWindow, nil, nil, &si, &pi); err != nil {
		l.logf("svchost: CreateProcessAsUser failed: %v (win32 error %d)", err, errnoOf(err))
		if session.IsBlockedSpawnErrno(err) {
			// Policy / antivirus refused the process: only this step may say so.
			return 0, 0, crashlog.Snapshot{}, fmt.Errorf("svchost: start helper: %w: %w", session.ErrHelperBlocked, err)
		}
		return 0, 0, crashlog.Snapshot{}, fmt.Errorf("svchost: start helper: %w", err)
	}
	_ = windows.CloseHandle(pi.Thread)
	l.logf("svchost: helper pid %d started in session %d", pi.ProcessId, winSession)
	return pi.Process, pi.ProcessId, crashBefore, nil
}

// winHelper is a running helper process plus its PID-verified pipe.
//
// The process handle is owned by watch(): it is the only goroutine that
// closes it, and only after its wait returned. Close never closes a handle
// another thread is waiting on (undefined behaviour, and the value can be
// reused); it terminates the process under mu while the handle is still
// open, and waits for watch to finish.
type winHelper struct {
	conn      *ipc.Conn
	logf      func(string, ...any)
	osSession uint32
	once      sync.Once
	exited    chan struct{} // closed by watch after the process ended and its handle was closed

	mu   sync.Mutex
	proc windows.Handle // 0 once watch closed it

	crashLog    string // the helper's crash trace file ("" = none) and its state at spawn
	crashBefore crashlog.Snapshot
}

func newWinHelper(conn *ipc.Conn, proc windows.Handle, osSession uint32, logf func(string, ...any)) *winHelper {
	return &winHelper{conn: conn, proc: proc, osSession: osSession, logf: logf, exited: make(chan struct{})}
}

// ReportsDesktop implements session.DesktopReporter: the helper is this very executable, so it follows the input
// desktop itself (H→S `desktop`) and a lock or unlock needs no respawn.
func (h *winHelper) ReportsDesktop() bool { return true }

func (h *winHelper) PID() int                 { return h.conn.PID() }
func (h *winHelper) OSSession() uint32        { return h.osSession }
func (h *winHelper) Send(v any) error         { return h.conn.Send(v) }
func (h *winHelper) Recv() (ipc.Frame, error) { return h.conn.Recv() }

// watch closes the pipe when the process exits, so a crash is seen at once,
// then closes the process handle (it owns it).
func (h *winHelper) watch() {
	_, _ = windows.WaitForSingleObject(h.proc, windows.INFINITE)
	var code uint32
	if err := windows.GetExitCodeProcess(h.proc, &code); err == nil && h.logf != nil {
		line := ""
		if code != 0 {
			line = crashlog.Describe(h.crashLog, h.conn.PID(), h.crashBefore)
		}
		h.logf("svchost: helper pid %d exited, exit code %#x%s", h.conn.PID(), code, line)
	}
	_ = h.conn.Close()
	h.mu.Lock()
	_ = windows.CloseHandle(h.proc)
	h.proc = 0
	h.mu.Unlock()
	close(h.exited)
}

// terminate kills the process if watch has not closed its handle yet.
func (h *winHelper) terminate() {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.proc != 0 {
		_ = windows.TerminateProcess(h.proc, 1)
	}
}

// Close closes the pipe (the helper exits on EOF and tears its windows
// down) and terminates the process if it is still there after 2 s.
func (h *winHelper) Close() error {
	h.once.Do(func() {
		_ = h.conn.Close()
		select {
		case <-h.exited:
			return
		case <-time.After(2 * time.Second):
		}
		h.terminate()
		select {
		case <-h.exited:
		case <-time.After(2 * time.Second):
		}
	})
	return nil
}

// errnoOf extracts the Win32 code of err (0 when it is not an errno).
func errnoOf(err error) uintptr {
	var en syscall.Errno
	if errors.As(err, &en) {
		return uintptr(en)
	}
	return 0
}
