// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package svchost

import "fmt"

// InstallResult is what InstallService did.
type InstallResult struct {
	Exe        string // the registered real path
	WasRunning bool   // the service was already running and so was not started
}

// Text is what --install-service prints on success.
func (r InstallResult) Text() string {
	if !r.WasRunning {
		return ServiceName + " service installed and started"
	}
	// Not %q: it would double the backslashes of the path.
	return fmt.Sprintf("%[1]s service registered with \"%[2]s\"\n"+
		"The service was already running and was not restarted: a changed exe is used only after a restart.\n"+
		"To restart it (this ends running support sessions): powershell -Command \"Restart-Service %[1]s\"",
		ServiceName, r.Exe)
}
