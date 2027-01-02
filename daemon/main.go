// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

// The remote-support daemon for Windows PCs. Names (service, exe, state dir,
// environment prefix) come from package brand.
//
// One binary, six modes:
//
//	(no flags, started by the SCM)  the branded Windows service
//	--helper --pipe <name> [--ui-lang <tag>] [--crash-log <file>]  the per-session helper in the user's session
//	--session-windows [--ui-lang <tag>] [--crash-log <file>]  the windows of a helper, started by it
//	--tray --pipe <name> [--ui-lang <tag>]    the resident tray host (icon, chat window; user token), started by the service
//	--install-service | --uninstall-service | --version   CLI (MSI fallback)
//	(no flags, not the SCM, a quick trailer appended to the exe)  quick support: core/quick
//
// The mode order is fixed: CLI flags, then "started by the SCM" (the service ALWAYS wins, so an installed
// exe can never become quick), then the quick trailer, then the plain foreground run.
//
// Off Windows (headless dev build) the default mode runs the service
// logic in the foreground, configured by <prefix>ENROLL_URL,
// <prefix>INSTALL_KEY and <prefix>STATE_DIR (IT_SUPPORT_ by default; and --allow-insecure for
// a plain ws:// dev relay).
//
// TLS uses the Windows certificate store only: without the setting below Go 1.27 lets SSL_CERT_FILE and
// SSL_CERT_DIR replace it, and a variable set on a PC for other software would cut the PC off the relay.
//
//go:debug x509sslcertoverrideplatform=0
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"os"
	"os/signal"
	"strings"
	"syscall"

	"github.com/abt-nz/it-support/daemon/brand"
	"github.com/abt-nz/it-support/daemon/core"
	"github.com/abt-nz/it-support/daemon/core/crashlog"
	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/quick"
	"github.com/abt-nz/it-support/daemon/core/svchost"
	"github.com/abt-nz/it-support/daemon/core/update"
	"github.com/abt-nz/it-support/daemon/helper"
)

func main() {
	os.Exit(run(os.Args[1:]))
}

func run(args []string) int {
	fs := flag.NewFlagSet(brand.ProductName, flag.ContinueOnError)
	var (
		helperMode    = fs.Bool("helper", false, "run the per-session helper (started by the service)")
		trayMode      = fs.Bool("tray", false, "run the resident tray host (started by the service)")
		windowsMode   = fs.Bool("session-windows", false, "show the session windows of a helper (started by the helper)")
		pipe          = fs.String("pipe", "", "helper / tray: the service's pipe name")
		uiLang        = fs.String("ui-lang", "", "helper / tray / session windows: the PC user's UI language, resolved by the service (e.g. ru-RU)")
		install       = fs.Bool("install-service", false, "register and start the "+brand.ServiceName+" service; a running one is not restarted (the exe must lie in a folder of its own below Program Files)")
		uninstall     = fs.Bool("uninstall-service", false, "stop and remove the "+brand.ServiceName+" service")
		version       = fs.Bool("version", false, "print the version")
		crashLog      = fs.String("crash-log", "", "helper / session windows: file that receives the Go runtime's crash trace (set by the service)")
		stateDir      = fs.String("state-dir", "", "state directory (default: the platform one)")
		allowInsecure = fs.Bool("allow-insecure", false, "allow ws:// / http:// to a non-loopback relay (dev/test only)")
	)
	if err := fs.Parse(args); err != nil {
		return 2
	}
	switch {
	case *version:
		fmt.Println(core.Version)
		return 0
	case *helperMode:
		if *pipe == "" {
			fmt.Fprintln(os.Stderr, "--helper needs --pipe")
			return 2
		}
		if *uiLang != "" {
			helper.SetUILanguage(*uiLang)
		}
		if *crashLog != "" {
			// Best-effort: the helper has no stdio, so this file is the only trace of a Go fatal error.
			if err := crashlog.Install(*crashLog); err != nil {
				fmt.Fprintln(os.Stderr, "helper: crash log:", err)
			}
			helper.SetCrashLog(*crashLog)
		}
		ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
		defer stop()
		if err := helper.Run(ctx, *pipe); err != nil && !errors.Is(err, context.Canceled) {
			fmt.Fprintln(os.Stderr, "helper:", err)
			// A failure of the windows' process has no other way to the service's log. A normal end of the pipe
			// is an error too, and stays silent.
			var windowsErr *helper.WindowsError
			if *crashLog != "" && errors.As(err, &windowsErr) {
				if err := crashlog.Note(*crashLog, windowsErr.Error()); err != nil {
					fmt.Fprintln(os.Stderr, "helper: crash log:", err)
				}
			}
			return 1
		}
		return 0
	case *windowsMode:
		if *uiLang != "" {
			helper.SetUILanguage(*uiLang)
		}
		if *crashLog != "" {
			if err := crashlog.Join(*crashLog); err != nil {
				fmt.Fprintln(os.Stderr, "session windows: crash log:", err)
			}
		}
		// The standard streams are the channel to the helper: no stray print may reach it.
		in, out := os.Stdin, os.Stdout
		os.Stdout = os.Stderr
		if err := helper.RunWindows(in, out); err != nil {
			fmt.Fprintln(os.Stderr, "session windows:", err)
			return 4
		}
		return 0
	case *trayMode:
		if *pipe == "" {
			fmt.Fprintln(os.Stderr, "--tray needs --pipe")
			return 2
		}
		if *uiLang != "" {
			helper.SetUILanguage(*uiLang)
		}
		ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
		defer stop()
		if err := helper.RunTray(ctx, *pipe); err != nil && !errors.Is(err, context.Canceled) {
			fmt.Fprintln(os.Stderr, "tray:", err)
			return 1
		}
		return 0
	case *install:
		res, err := svchost.InstallService()
		if err != nil {
			fmt.Fprintln(os.Stderr, "install-service:", err)
			return 1
		}
		fmt.Println(res.Text())
		return 0
	case *uninstall:
		if err := svchost.UninstallService(); err != nil {
			fmt.Fprintln(os.Stderr, "uninstall-service:", err)
			return 1
		}
		fmt.Println(brand.ServiceName + " service removed")
		return 0
	}
	return runMode(*stateDir, *allowInsecure, svchost.IsService, quick.ReadTrailer, quick.Run, runDaemon)
}

// runMode picks between the service / foreground daemon and quick support. The service check comes first;
// only then is the exe's own tail read for a quick trailer. A trailer that carries the magic but is
// malformed is an error (exit 2), never a silent fall-through into the daemon, which would write a state
// dir. The collaborators are parameters so the order is testable.
func runMode(
	stateDir string, allowInsecure bool,
	isService func() bool,
	readTrailer func(path string) (*quick.Trailer, error),
	runQuick func(t *quick.Trailer, allowInsecure bool) int,
	daemon func(stateDir string, allowInsecure bool) int,
) int {
	if isService() {
		return daemon(stateDir, allowInsecure)
	}
	if exe, err := os.Executable(); err == nil {
		t, terr := readTrailer(exe)
		if terr != nil {
			fmt.Fprintln(os.Stderr, brand.ProductName+":", terr)
			return 2
		}
		if t != nil {
			return runQuick(t, allowInsecure)
		}
	}
	return daemon(stateDir, allowInsecure)
}

func runDaemon(stateDir string, allowInsecure bool) int {
	if stateDir == "" {
		stateDir = link.DefaultStateDir()
	}
	service := svchost.IsService()
	exe, err := os.Executable()
	if err != nil {
		exe = "" // no trial without the path
	}
	enrollURL, key, regErr := link.ReadMSIRegistry()
	// An update on trial has a previous version to go back to: it changes nothing in a directory that fails the check.
	// Everything else moves such a directory aside.
	trial := onTrial(service, exe, key, regErr)
	var dir link.StateDirResult
	if trial {
		if err := link.CheckStateDirOnTrial(stateDir); err != nil {
			return rollBackTrial(stateDir, exe, enrollURL, allowInsecure, err)
		}
	} else if dir, err = link.PrepareStateDir(stateDir); err != nil {
		// The log file lives in that directory, so this goes to the Windows event log.
		text := stateDirFailedText(stateDir, dir, err)
		fmt.Fprintln(os.Stderr, text)
		if service {
			svchost.ReportEvent(svchost.EventStateDirFailed, text)
		}
		return 1
	}
	logf := svchost.NewFileLog(stateDir).Logf
	if len(dir.MovedTo) > 0 {
		text := stateDirMovedText(stateDir, dir)
		logf("main: %s", text)
		if service {
			svchost.ReportEvent(svchost.EventStateDirMoved, text)
		}
	}
	if regErr != nil {
		logf("main: read the MSI settings: %v", regErr)
	}
	agent, err := svchost.NewAgent(svchost.Options{
		Version:   core.Version,
		StateDir:  stateDir,
		EnrollURL: enrollURL,
		InstallKey: func() string {
			_, key, _ := link.ReadMSIRegistry()
			return key
		},
		AllowInsecure: allowInsecure,
		Installed:     service,
		Logf:          logf,
	})
	if err != nil {
		if trial && errors.Is(err, link.ErrStateDir) {
			return rollBackTrial(stateDir, exe, enrollURL, allowInsecure, err)
		}
		logf("main: %v", err)
		return 1
	}
	logf("main: %s %s starting (state %s)", brand.ProductName, core.Version, stateDir)
	if err := agent.Boot(); errors.Is(err, svchost.ErrRestart) {
		logf("main: a failed update was rolled back; exiting for the SCM restart")
		return 1
	}
	if service {
		if err := svchost.RunService(agent, logf); err != nil {
			logf("main: service: %v", err)
			return 1 // non-zero: SCM recovery restarts the (swapped) binary
		}
		return 0
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := agent.Run(ctx); err != nil {
		logf("main: %v", err)
		return 1
	}
	return 0
}

// onTrial reports whether this start is the trial of a self-update: the service manager started it, the previous binary
// lies next to the exe, and the registry was read and holds no install key (an MSI installation writes one, and it stays
// there until a start has accepted the state directory and sealed the key into it).
func onTrial(service bool, exe, installKey string, regErr error) bool {
	return service && exe != "" && regErr == nil && strings.TrimSpace(installKey) == "" && update.PreviousBinary(exe)
}

// rollBackTrial ends a trial that cannot use the state directory. It never opens the log file, which lies there.
func rollBackTrial(stateDir, exe, enrollURL string, allowInsecure bool, cause error) int {
	r := &svchost.TrialRollback{
		Text:     trialRolledBackText(stateDir, core.Version, cause),
		Rollback: func() error { return update.RollbackTrial(exe) },
		Report: func(ctx context.Context) error {
			hostname, err := os.Hostname() // the name the hello sends
			if err != nil {
				return err
			}
			report := trialReport(hostname, core.Version, cause)
			return link.SendUpdateReport(ctx, nil, enrollURL, report, allowInsecure)
		},
		Event: svchost.ReportEvent,
	}
	stderrLogf := func(format string, args ...any) { fmt.Fprintf(os.Stderr, format+"\n", args...) }
	if err := svchost.RunService(r, stderrLogf); err != nil && !errors.Is(err, svchost.ErrRestart) {
		stderrLogf("main: service: %v", err)
	}
	return 1 // the SCM recovery starts the binary now in place
}

// trialReport is what the relay is told about a trial that was rolled back because of cause.
func trialReport(hostname, version string, cause error) link.UpdateReport {
	reason := link.ReasonStateDirUnchecked
	if errors.Is(cause, link.ErrStateDirUntrusted) {
		reason = link.ReasonStateDirUntrusted
	}
	return link.UpdateReport{Hostname: hostname, Version: version, Reason: reason}
}

func trialRolledBackText(dir, version string, err error) string {
	result := "failed or could not be checked"
	if errors.Is(err, link.ErrStateDirUntrusted) {
		result = "failed the check"
	}
	return fmt.Sprintf("The update to %s was rolled back: %v. The state directory %s %s and was not changed. The previous "+
		"version runs again: one from before this check does not have it; one that has it then applies the strict rule. The PC is as "+
		"vulnerable as before the update and counts as possibly compromised until somebody has examined it. Check who owns the "+
		"directory and who may change it. The update is tried again.",
		version, err, dir, result)
}

func stateDirMovedText(dir string, r link.StateDirResult) string {
	return fmt.Sprintf("The state directory %s was not trusted: %s. It was renamed to %s and nothing in it is used. The service starts "+
		"with an empty state directory. If the PC stays offline, uninstall the agent and install it with a current MSI from the relay.",
		dir, r.Reason, strings.Join(r.MovedTo, ", "))
}

func stateDirFailedText(dir string, r link.StateDirResult, err error) string {
	text := fmt.Sprintf("The agent did not start: %v. Nothing in %s is used. An administrator has to check the owner of that directory and of "+
		"everything in it (SYSTEM or Administrators), or remove the directory, and then start the service.", err, dir)
	if len(r.MovedTo) > 0 {
		text += " Renamed before: " + strings.Join(r.MovedTo, ", ") + "."
	}
	return text
}
