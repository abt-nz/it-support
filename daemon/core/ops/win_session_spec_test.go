// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package ops

import (
	"context"
	"strings"
	"testing"
)

// ExecRequest.WinSession (run_as=user: the Windows session whose user runs the command; 0 = today's pick) is
// meaningful on Windows only; the headless build ignores it.
func TestExecWinSessionIsIgnoredOffWindows(t *testing.T) {
	for _, win := range []uint32{0, 18} {
		res, err := Exec(context.Background(), ExecRequest{Command: "echo hi", RunAs: "user", WinSession: win, TimeoutS: 10})
		if err != nil {
			t.Fatalf("WinSession %d: %v", win, err)
		}
		if (res.ExitCode == nil || *res.ExitCode != 0) || !strings.Contains(res.Stdout, "hi") {
			t.Fatalf("WinSession %d: %+v", win, res)
		}
	}
}
