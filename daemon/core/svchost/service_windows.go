// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package svchost

import (
	"context"
	"errors"
	"fmt"
	"time"
	"unsafe"

	"github.com/abt-nz/it-support/daemon/core/session"
	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/svc"
	"golang.org/x/sys/windows/svc/mgr"
)

// IsService reports whether the process was started by the SCM.
func IsService() bool {
	ok, err := svc.IsWindowsService()
	return err == nil && ok
}

// Runner is what the service host drives.
type Runner interface {
	Run(ctx context.Context) error
	SessionEvent(ev session.OSEvent, osSession uint32)
}

// RunService runs r under the SCM until Stop/Shutdown (exit 0) or until r
// returns ErrRestart (non-zero exit: the recovery actions restart the
// service on the swapped binary).
//
// The Ctrl+Alt+Del policy is set here and restored at every orderly end.
func RunService(r Runner, logf func(string, ...any)) error {
	ensureRecovery(logf)
	ensureSASPolicy(registrySASStore{}, logf)
	h := &handler{r: r, logf: logf}
	if err := svc.Run(ServiceName, h); err != nil {
		restoreSASPolicy(registrySASStore{}, logf)
		return err
	}
	if h.restart {
		return ErrRestart
	}
	return nil
}

type handler struct {
	r       Runner
	logf    func(string, ...any)
	restart bool
}

func (h *handler) Execute(_ []string, req <-chan svc.ChangeRequest, st chan<- svc.Status) (bool, uint32) {
	// Restored before Execute returns: the SCM then reports Stopped, and the MSI goes on to delete values and files.
	restoreSAS := func() { restoreSASPolicy(registrySASStore{}, h.logf) }
	defer restoreSAS()
	st <- svc.Status{State: svc.StartPending}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- h.r.Run(ctx) }()
	st <- svc.Status{State: svc.Running, Accepts: svc.AcceptStop | svc.AcceptShutdown | svc.AcceptSessionChange}
	for {
		select {
		case err := <-done:
			st <- svc.Status{State: svc.StopPending}
			if errors.Is(err, ErrRestart) {
				h.restart = true
				return true, 1 // service-specific error: SCM recovery (non-crash failures on) restarts us
			}
			if err != nil {
				h.logf("svchost: agent stopped: %v", err)
				return true, 2
			}
			return false, 0
		case c := <-req:
			switch c.Cmd {
			case svc.Interrogate:
				st <- c.CurrentStatus
			case svc.Stop, svc.Shutdown:
				// Logged so a stop by an administrator (sc stop, services.msc, Task Manager "End task" on a group
				// that holds the service) is told apart from a crash: a clean stop exits 0, no recovery restart.
				if c.Cmd == svc.Shutdown {
					h.logf("svchost: system shutdown: stopping")
				} else {
					h.logf("svchost: stop requested through the SCM: stopping")
				}
				st <- svc.Status{State: svc.StopPending}
				cancel()
				restoreSAS() // before the wait: at shutdown Windows may kill the process during it
				select {
				case <-done:
				case <-time.After(20 * time.Second):
				}
				return false, 0
			case svc.SessionChange:
				h.sessionChange(c)
			}
		}
	}
}

func (h *handler) sessionChange(c svc.ChangeRequest) {
	if c.EventData == 0 {
		return
	}
	// EventData is a WTSSESSION_NOTIFICATION* owned by the SCM for the
	// duration of the call (read through &EventData so vet sees no
	// uintptr->pointer conversion).
	n := *(**windows.WTSSESSION_NOTIFICATION)(unsafe.Pointer(&c.EventData))
	var ev session.OSEvent
	switch c.EventType {
	case windows.WTS_SESSION_LOGOFF:
		ev = session.EvLogoff
	case windows.WTS_CONSOLE_DISCONNECT, windows.WTS_REMOTE_DISCONNECT:
		ev = session.EvDisconnect
	case windows.WTS_SESSION_LOCK:
		ev = session.EvLock
	case windows.WTS_SESSION_UNLOCK:
		ev = session.EvUnlock
	case windows.WTS_SESSION_LOGON:
		ev = session.EvLogon
	case windows.WTS_CONSOLE_CONNECT, windows.WTS_REMOTE_CONNECT:
		ev = session.EvConnect
	default:
		return
	}
	h.r.SessionEvent(ev, n.SessionID)
}

// recovery: restart after 5 s, 10 s, 30 s; the failure count resets daily.
// Non-crash failures count too, so a non-zero exit after an update swap
// restarts the service on the new binary.
var recovery = []mgr.RecoveryAction{
	{Type: mgr.ServiceRestart, Delay: 5 * time.Second},
	{Type: mgr.ServiceRestart, Delay: 10 * time.Second},
	{Type: mgr.ServiceRestart, Delay: 30 * time.Second},
}

func setRecovery(s *mgr.Service) error {
	if err := s.SetRecoveryActions(recovery, 86400); err != nil {
		return err
	}
	return s.SetRecoveryActionsOnNonCrashFailures(true)
}

// ensureRecovery sets the recovery actions on every start (the MSI's
// ServiceInstall cannot express them through wixl).
func ensureRecovery(logf func(string, ...any)) {
	m, err := mgr.Connect()
	if err != nil {
		logf("svchost: scm connect: %v", err)
		return
	}
	defer m.Disconnect()
	s, err := m.OpenService(ServiceName)
	if err != nil {
		logf("svchost: open service: %v", err)
		return
	}
	defer s.Close()
	if err := setRecovery(s); err != nil {
		logf("svchost: recovery actions: %v", err)
	}
}

// InstallService registers (or re-points) the branded service (brand.ServiceName) at the
// running executable and starts it; a service that is already running is not restarted. MSI fallback; the MSI is the
// normal path.
// The place of the executable is checked first (place_windows.go): when it is refused, nothing is changed. The service
// is registered with the real path of the executable.
func InstallService() (InstallResult, error) {
	var none InstallResult
	exe, err := servicePath()
	if err != nil {
		return none, err
	}
	m, err := mgr.Connect()
	if err != nil {
		return none, fmt.Errorf("connect to the service manager (run as administrator): %w", err)
	}
	defer m.Disconnect()
	cfg := mgr.Config{DisplayName: DisplayName, Description: Description, StartType: mgr.StartAutomatic, ErrorControl: mgr.ErrorNormal}
	s, err := m.OpenService(ServiceName)
	if err == nil {
		cur, cerr := s.Config()
		if cerr == nil {
			cur.BinaryPathName = windows.EscapeArg(exe)
			cur.DisplayName, cur.Description, cur.StartType = cfg.DisplayName, cfg.Description, cfg.StartType
			err = s.UpdateConfig(cur)
		} else {
			err = cerr
		}
		if err != nil {
			s.Close()
			return none, fmt.Errorf("update service: %w", err)
		}
	} else {
		s, err = m.CreateService(ServiceName, exe, cfg)
		if err != nil {
			return none, fmt.Errorf("create service: %w", err)
		}
	}
	defer s.Close()
	if err := setRecovery(s); err != nil {
		return none, fmt.Errorf("recovery actions: %w", err)
	}
	if st, err := s.Query(); err == nil && st.State == svc.Running {
		return InstallResult{Exe: exe, WasRunning: true}, nil
	}
	if err := s.Start(); err != nil {
		return none, fmt.Errorf("start service: %w", err)
	}
	return InstallResult{Exe: exe}, nil
}

// UninstallService stops and deletes the service. MSI fallback.
func UninstallService() error {
	m, err := mgr.Connect()
	if err != nil {
		return fmt.Errorf("connect to the service manager (run as administrator): %w", err)
	}
	defer m.Disconnect()
	s, err := m.OpenService(ServiceName)
	if err != nil {
		return fmt.Errorf("service %s is not installed", ServiceName)
	}
	defer s.Close()
	if st, err := s.Control(svc.Stop); err == nil {
		deadline := time.Now().Add(20 * time.Second)
		for st.State != svc.Stopped && time.Now().Before(deadline) {
			time.Sleep(300 * time.Millisecond)
			if st, err = s.Query(); err != nil {
				break
			}
		}
	}
	if err := s.Delete(); err != nil {
		return fmt.Errorf("delete service: %w", err)
	}
	return nil
}
