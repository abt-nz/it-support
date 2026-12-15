// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package svchost

import (
	"fmt"
	"os"
	"sync"
	"unsafe"

	"golang.org/x/sys/windows"

	"github.com/abt-nz/it-support/daemon/core/ops"
	"github.com/abt-nz/it-support/daemon/core/requests"
	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// winTray is the Windows tray platform: sessions and users from WTS, tray hosts started under the user's own token.
type winTray struct {
	exe  string
	logf func(string, ...any)
}

func newPlatformTray(logf func(string, ...any)) trayPlatform {
	exe, _ := os.Executable()
	return &winTray{exe: exe, logf: logf}
}

// Sessions lists the sessions with a logged-on user in state WTSActive or WTSConnected (never session 0).
func (w *winTray) Sessions() []uint32 {
	var infos *windows.WTS_SESSION_INFO
	var n uint32
	if err := windows.WTSEnumerateSessions(0, 0, 1, &infos, &n); err != nil {
		w.logf("svchost: enumerate sessions: %v", err)
		return nil
	}
	defer windows.WTSFreeMemory(uintptr(unsafe.Pointer(infos)))
	var out []uint32
	for _, s := range unsafe.Slice(infos, n) {
		if s.SessionID == 0 || (s.State != windows.WTSActive && s.State != windows.WTSConnected) {
			continue
		}
		if ops.UserLoggedOn(s.SessionID) {
			out = append(out, s.SessionID)
		}
	}
	return out
}

func (w *winTray) LoggedOn(wts uint32) bool { return ops.UserLoggedOn(wts) }

// Identity resolves the SID (WTSQueryUserToken + token user) and DOMAIN\user (WTSQuerySessionInformation) of
// the session's user. This is the only source of a request's identity.
func (w *winTray) Identity(wts uint32) (requests.Identity, error) {
	sid, login, err := winusers.Identity(wts)
	if err != nil {
		return requests.Identity{}, err
	}
	return requests.Identity{SID: sid, Login: login, WTS: wts}, nil
}

// Spawn starts `<exe> --tray --pipe <pipe> [--ui-lang <tag>]` under the logged-on user's OWN token: the filtered
// token WTSQueryUserToken returns (never its linked elevated token), duplicated as a primary token, with the
// user's environment block, on winsta0\default. It is NOT the helper's SYSTEM recipe. The returned process keeps
// its handle open until the process exits, so the PID the pipe check compares cannot be reused.
func (w *winTray) Spawn(wts uint32, pipe string) (trayProc, error) {
	var utok windows.Token
	if err := windows.WTSQueryUserToken(wts, &utok); err != nil {
		return nil, fmt.Errorf("svchost: WTSQueryUserToken(%d): %w", wts, err)
	}
	defer utok.Close()
	var dup windows.Token
	if err := windows.DuplicateTokenEx(utok, windows.MAXIMUM_ALLOWED, nil, windows.SecurityImpersonation, windows.TokenPrimary, &dup); err != nil {
		return nil, fmt.Errorf("svchost: duplicate the user token: %w", err)
	}
	defer dup.Close()
	var env *uint16
	if err := windows.CreateEnvironmentBlock(&env, dup, false); err != nil {
		return nil, fmt.Errorf("svchost: user environment: %w", err)
	}
	defer windows.DestroyEnvironmentBlock(env)
	dir := ""
	if d, err := dup.GetUserProfileDirectory(); err == nil {
		dir = d
	}

	cmd := windows.EscapeArg(w.exe) + " --tray --pipe " + windows.EscapeArg(pipe)
	// The service resolves the user's UI language (the same lookup as for the helper).
	if lang := userUILanguage(wts); lang != "" {
		cmd += " --ui-lang " + windows.EscapeArg(lang)
	}
	cmdPtr, err := windows.UTF16PtrFromString(cmd)
	if err != nil {
		return nil, err
	}
	exePtr, err := windows.UTF16PtrFromString(w.exe)
	if err != nil {
		return nil, err
	}
	var dirPtr *uint16
	if dir != "" {
		if dirPtr, err = windows.UTF16PtrFromString(dir); err != nil {
			return nil, err
		}
	}
	desktop, _ := windows.UTF16PtrFromString(`winsta0\default`)
	si := windows.StartupInfo{Desktop: desktop}
	si.Cb = uint32(unsafe.Sizeof(si))
	var pi windows.ProcessInformation
	flags := uint32(windows.CREATE_UNICODE_ENVIRONMENT | createNoWindow)
	if err := windows.CreateProcessAsUser(dup, exePtr, cmdPtr, nil, nil, false, flags, env, dirPtr, &si, &pi); err != nil {
		w.logf("svchost: tray host CreateProcessAsUser failed: %v (win32 error %d)", err, errnoOf(err))
		return nil, fmt.Errorf("svchost: start tray host: %w", err)
	}
	_ = windows.CloseHandle(pi.Thread)
	w.logf("svchost: tray host pid %d started in session %d", pi.ProcessId, wts)
	p := &winTrayProc{pid: int(pi.ProcessId), proc: pi.Process, done: make(chan struct{})}
	go p.watch()
	return p, nil
}

// winTrayProc owns the process handle: only watch closes it, after the wait returned.
type winTrayProc struct {
	pid  int
	done chan struct{}
	mu   sync.Mutex
	proc windows.Handle // 0 once watch closed it
}

func (p *winTrayProc) PID() int              { return p.pid }
func (p *winTrayProc) Done() <-chan struct{} { return p.done }

func (p *winTrayProc) watch() {
	_, _ = windows.WaitForSingleObject(p.proc, windows.INFINITE)
	p.mu.Lock()
	_ = windows.CloseHandle(p.proc)
	p.proc = 0
	p.mu.Unlock()
	close(p.done)
}

func (p *winTrayProc) Kill() {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.proc != 0 {
		_ = windows.TerminateProcess(p.proc, 1)
	}
}
