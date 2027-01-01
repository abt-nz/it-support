// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

// Package svchost hosts the daemon: the Windows service (SCM, recovery
// actions, session-change notifications, --install-service /
// --uninstall-service), the helper launcher, and the agent that wires the
// relay link, the session manager and the signed self-updater together.
//
// What the PC user can rely on (legitimate, operator-run remote
// support): the service is a normal, visible Windows service named
// <ServiceName> (<DisplayName>, see package brand) installed and removed by the MSI; it keeps no
// other persistence, hides nothing, and every support session runs the
// consent / indicator / Abort rules of core/session.
package svchost

import (
	"context"
	"errors"
	"fmt"
	"os"
	"sync"
	"time"

	"github.com/abt-nz/it-support/daemon/brand"
	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/requests"
	"github.com/abt-nz/it-support/daemon/core/session"
	"github.com/abt-nz/it-support/daemon/core/update"
	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// ServiceName and DisplayName match the MSI (§F); both come from package brand.
var (
	ServiceName = brand.ServiceName
	DisplayName = brand.DisplayName
	Description = brand.DisplayName + " remote support: lets your IT operator help you after you allow it. " +
		"Every session shows the operator's name and an Abort button on screen and is recorded."
)

// ErrRestart is returned by Agent.Run when the updater swapped (or rolled
// back) the executable: the process must exit non-zero so the SCM recovery
// action starts the binary now in place.
var ErrRestart = errors.New("svchost: restart requested by the updater")

// Options configure the agent.
type Options struct {
	Version       string
	StateDir      string // link.DefaultStateDir() when empty
	EnrollURL     string // MSI registry value; "" = the persisted one
	InstallKey    func() string
	AllowInsecure bool // ws:// to a non-loopback relay (dev/test only)
	Installed     bool // started by the service manager: link.Config.Installed
	Logf          func(string, ...any)
	// Launcher overrides the platform helper launcher (tests; quick mode: the in-process one).
	Launcher session.Launcher

	// Quick-support mode (core/quick). The exe runs without admin rights and installs nothing: the agent
	// writes nothing to disk, enrolls with the one-time QuickTicket, never starts the updater, accepts one
	// session and runs exec with the user's own rights. Store is then the in-memory link store and
	// StateDir is unused.
	Quick       bool
	QuickTicket string
	Store       link.StateStore
	// NoUpdate skips the signed self-updater entirely (Agent.Updater stays nil).
	NoUpdate bool
	// OnSessionEnded (quick mode) is called each time the session ends, with the end reason.
	OnSessionEnded func(by string)

	// tray injects the tray platform (tests; the service on Windows builds its own, the headless build and
	// quick mode have none).
	tray trayPlatform
	// consent injects the PC's consent policy (tests; the Windows service builds its own, the headless build has
	// none, quick mode reads none). consentPoll is how often it is re-read (tests; 0 = session.DefaultConsentPoll).
	consent     *session.ConsentPolicy
	consentPoll time.Duration
}

// Agent is one running daemon.
type Agent struct {
	opt     Options
	Link    *link.Link
	Session *session.Manager
	Updater *update.Updater
	// Requests routes the PC user <-> support request channel (nil in quick mode).
	Requests *requests.Router
	tray     *trayMgr
	// users reports the PC's Windows users to the relay (nil unless the launcher is a session.TargetLauncher).
	users *winusers.Reporter

	restartOnce sync.Once
	restart     chan string
}

// NewAgent builds the link, the session manager and the updater.
func NewAgent(opt Options) (*Agent, error) {
	if opt.Logf == nil {
		opt.Logf = func(string, ...any) {}
	}
	if opt.Store == nil {
		if opt.StateDir == "" {
			opt.StateDir = link.DefaultStateDir()
		}
		if err := link.EnsureStateDir(opt.StateDir); err != nil {
			return nil, err
		}
	}
	a := &Agent{opt: opt, restart: make(chan string, 1)}
	var clearFailure string // the one in the log already; the link never runs two calls at once
	cfg := link.Config{
		StateDir:   opt.StateDir,
		EnrollURL:  opt.EnrollURL,
		InstallKey: opt.InstallKey,
		OnInstallKeySealed: func() {
			failure := ""
			if err := link.ClearMSIInstallKey(); err != nil {
				failure = err.Error()
			}
			if failure != "" && failure != clearFailure {
				opt.Logf("svchost: clear the MSI install key: %s", failure)
			}
			clearFailure = failure
		},
		Version:       opt.Version,
		Hello:         helloInfo,
		AllowInsecure: opt.AllowInsecure,
		Installed:     opt.Installed && !opt.Quick,
		Logf:          opt.Logf,
	}
	if opt.Quick {
		// No install key, no registry, no state dir: the ticket and the in-memory store only.
		cfg.InstallKey, cfg.OnInstallKeySealed = nil, nil
		cfg.Hello = quickHelloInfo
		cfg.Store = opt.Store
		cfg.QuickTicket = opt.QuickTicket
	} else {
		// Installed service only: the support-request channel, the AI actions and the indicator's place. The quick hello
		// never lists them.
		cfg.ExtraFeatures = []string{link.FeatureSupportRequests, link.FeatureAIActions, link.FeatureIndicatorPlace}
	}
	// The launcher is resolved before the link: the hello lists "target_user" (and the PC's Windows users) only
	// when it can start the helper in a chosen Windows session. The quick EXE and the headless build never can.
	launcher := opt.Launcher
	if launcher == nil {
		launcher = NewLauncherIn(opt.Logf, opt.StateDir)
	}
	var tl session.TargetLauncher
	if !opt.Quick {
		if t, ok := launcher.(session.TargetLauncher); ok {
			tl = t
			cfg.ExtraFeatures = append(cfg.ExtraFeatures, link.FeatureTargetUser, link.FeatureMultiSession)
			if _, ok := launcher.(session.ConsoleLauncher); ok {
				cfg.ExtraFeatures = append(cfg.ExtraFeatures, link.FeatureLogonScreen)
			}
			cfg.Hello = func() link.HelloInfo {
				h := helloInfo()
				h.WinUsers = winusers.Canonical(tl.Users())
				return h
			}
		}
	}
	var consent *session.ConsentPolicy
	if !opt.Quick { // launching the quick EXE is the consent: it never reads the policy
		if consent = opt.consent; consent == nil {
			consent = platformConsentPolicy()
		}
	}
	if consent != nil {
		hello, extra := cfg.Hello, cfg.ExtraFeatures
		cfg.Hello = func() link.HelloInfo {
			h := hello()
			if a.Session.CheckConsentPolicy() { // a.Session is set before Run dials
				features := append([]string(nil), link.DefaultFeatures...)
				h.Features = append(append(features, extra...), link.FeatureConsentRequired)
			}
			return h
		}
	}
	l, err := link.New(cfg)
	if err != nil {
		return nil, fmt.Errorf("svchost: link: %w", err)
	}
	a.Link = l
	if tl != nil {
		a.users = &winusers.Reporter{List: tl.Users, Send: l.Send, Logf: opt.Logf}
	}
	if !opt.Quick {
		pcName, _ := os.Hostname()
		a.Requests = requests.New(requests.Config{Up: l, PCName: pcName, Logf: opt.Logf})
		pf := opt.tray
		if pf == nil {
			pf = newPlatformTray(opt.Logf)
		}
		if pf != nil {
			a.tray = newTrayMgr(pf, a.Requests, opt.Logf)
		}
	}
	a.Session = session.New(l, launcher, session.DefaultTimeouts, opt.Logf)
	if a.tray != nil {
		a.Session.SetAccess(a.tray.access.on) // the tray host of the session's user is told who asks and who is in
	}
	if _, ok := launcher.(session.ConsoleLauncher); ok && !opt.Quick {
		if send := platformSAS(); send != nil {
			a.Session.SetSAS(send)
		}
	}
	if opt.Quick {
		a.Session.SetQuick(opt.OnSessionEnded)
	}
	if consent != nil {
		a.Session.SetConsentPolicy(*consent)
	}
	if opt.NoUpdate {
		return a, nil
	}
	u, err := update.New(update.Config{
		StateDir: opt.StateDir,
		BaseURL:  l.EnrollURL,
		Version:  opt.Version, // the anti-rollback floor (core.Version when empty)
		Gate:     a.Session,
		Restart:  a.requestRestart,
		Logf:     opt.Logf,
	})
	if err != nil {
		a.Session.Close()
		return nil, fmt.Errorf("svchost: updater: %w", err)
	}
	a.Updater = u
	return a, nil
}

func (a *Agent) requestRestart(reason string) {
	a.restartOnce.Do(func() {
		a.opt.Logf("svchost: restart requested: %s", reason)
		a.restart <- reason
	})
}

// Boot runs the updater's start-up check. ErrRestart means a failed update
// was rolled back and the process must exit non-zero now.
func (a *Agent) Boot() error {
	if a.Updater == nil {
		return nil // NoUpdate (quick mode): nothing to confirm or roll back
	}
	res, err := a.Updater.Boot()
	if err != nil {
		a.opt.Logf("svchost: update boot: %v", err)
	}
	if res == update.BootRolledBack {
		return ErrRestart
	}
	return nil
}

// Run serves until ctx ends (nil error) or the updater asks for a restart
// (ErrRestart). The session, if any, ends as service_stop.
func (a *Agent) Run(ctx context.Context) error {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	h := link.HandlerFuncs{
		Connected: func(w link.Welcome) {
			if a.Updater != nil {
				a.Updater.Confirm() // a binary on trial reached welcome
				if w.Update != nil {
					a.Updater.Hint() // unsigned trigger only; the signed manifest decides
				}
			}
			if a.Requests != nil {
				a.Requests.OnConnected(w)
			}
			a.Session.OnConnected(w)
			if a.users != nil {
				a.users.Connected() // the relay's list is replaced by this full snapshot after every welcome
			}
		},
		Msg: func(m link.Message) {
			// request_* frames belong to the request channel, not to a support session.
			if a.Requests != nil && a.Requests.HandleRelay(m) {
				return
			}
			a.Session.OnMessage(m)
		},
		Binary: a.Session.OnBinary,
		Disconnected: func(err error) {
			if a.Requests != nil {
				a.Requests.OnDisconnected()
			}
			a.Session.OnDisconnected(err)
		},
	}
	var wg sync.WaitGroup
	var linkDone chan error // quick mode only: the link gave up (ticket refused, PC revoked)
	if a.opt.Quick {
		linkDone = make(chan error, 1)
	}
	wg.Add(1)
	go func() {
		defer wg.Done()
		if lerr := a.Link.Run(ctx, h); linkDone != nil && ctx.Err() == nil {
			linkDone <- lerr
		}
	}()
	if a.Updater != nil {
		wg.Add(1)
		go func() { defer wg.Done(); _ = a.Updater.Run(ctx) }()
	}
	if a.users != nil {
		wg.Add(1)
		go func() { defer wg.Done(); a.users.Run(ctx) }()
	}
	if !a.opt.Quick {
		wg.Add(1)
		go func() { defer wg.Done(); a.Session.WatchConsentPolicy(ctx, a.opt.consentPoll) }()
	}
	if a.tray != nil {
		a.tray.Start(ctx)
	}
	var err error
	select {
	case <-ctx.Done():
	case r := <-a.restart:
		err = fmt.Errorf("%w: %s", ErrRestart, r)
	case lerr := <-linkDone: // nil channel (service) never fires
		err = lerr
	}
	a.Session.Shutdown("service_stop")
	cancel()
	if a.tray != nil {
		a.tray.Stop() // terminates every tray host
	}
	wg.Wait()
	a.Session.Close()
	return err
}

// SessionEvent forwards an OS session change (Windows service host).
func (a *Agent) SessionEvent(ev session.OSEvent, osSession uint32) {
	if a.users != nil {
		switch ev {
		case session.EvLogon, session.EvLogoff, session.EvConnect, session.EvDisconnect, session.EvLock, session.EvUnlock:
			a.users.Kick() // lock and unlock too: WinUser.locked is in the list (feature logon_screen)
		}
	}
	if a.tray != nil {
		a.tray.Event(ev, osSession)
	}
	a.Session.SessionEvent(ev, osSession)
}
