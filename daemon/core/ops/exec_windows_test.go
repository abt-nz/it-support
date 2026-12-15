// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package ops

import (
	"strings"
	"testing"
)

func TestCommandLinePowerShellEncodesDollarAndQuotes(t *testing.T) {
	cmd := `$u='https://x'; Write-Output "v=$u"`
	app, line := commandLine(ExecRequest{Shell: "powershell", Command: cmd})
	if !strings.HasSuffix(strings.ToLower(app), "powershell.exe") {
		t.Fatalf("app = %q", app)
	}
	if strings.Contains(line, "$") || strings.Contains(line, `"v=`) {
		t.Fatalf("command line carries raw command text: %q", line)
	}
	if !strings.Contains(line, "-OutputFormat Text ") {
		t.Fatalf("no -OutputFormat Text in %q", line)
	}
	i := strings.LastIndex(line, "-EncodedCommand ")
	if i < 0 {
		t.Fatalf("no -EncodedCommand in %q", line)
	}
	if got := decodePS(t, strings.TrimSpace(line[i+len("-EncodedCommand "):])); got != psWrap(cmd) {
		t.Fatalf("decoded payload = %q, want %q", got, psWrap(cmd))
	}
}
