// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package svchost

import (
	"testing"

	"github.com/abt-nz/it-support/daemon/brand"
)

// What --install-service prints, without the final newline that printing adds.
func TestInstallResultText(t *testing.T) {
	exe := `C:\Program Files\Remote Help\bin\remote help.exe`
	for _, c := range []struct {
		name   string
		result InstallResult
		want   string
	}{
		{"started", InstallResult{Exe: exe}, brand.ServiceName + " service installed and started"},
		{"was running", InstallResult{Exe: exe, WasRunning: true},
			brand.ServiceName + ` service registered with "` + exe + `"` + "\n" +
				"The service was already running and was not restarted: a changed exe is used only after a restart.\n" +
				`To restart it (this ends running support sessions): powershell -Command "Restart-Service ` + brand.ServiceName + `"`},
	} {
		t.Run(c.name, func(t *testing.T) {
			if got := c.result.Text(); got != c.want {
				t.Errorf("Text() = %q, want %q", got, c.want)
			}
		})
	}
}
