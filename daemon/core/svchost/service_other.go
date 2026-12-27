// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package svchost

import (
	"context"
	"errors"

	"github.com/abt-nz/it-support/daemon/core/session"
)

// IsService is false off Windows (the headless build runs in the foreground).
func IsService() bool { return false }

// Runner is what the service host drives.
type Runner interface {
	Run(ctx context.Context) error
	SessionEvent(ev session.OSEvent, osSession uint32)
}

// RunService is Windows-only.
func RunService(Runner, func(string, ...any)) error {
	return errors.New("svchost: not a Windows service host")
}

// InstallService is Windows-only.
func InstallService() (InstallResult, error) {
	return InstallResult{}, errors.New("--install-service is Windows-only")
}

// UninstallService is Windows-only.
func UninstallService() error { return errors.New("--uninstall-service is Windows-only") }
