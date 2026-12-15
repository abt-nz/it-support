// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package quick

import "golang.org/x/sys/windows"

// freeConsole detaches from the console the exe was started with, so the client sees no black window (the
// binary is the one console-subsystem build the service uses; a second windowless artifact was rejected).
func freeConsole() {
	_, _, _ = windows.NewLazySystemDLL("kernel32.dll").NewProc("FreeConsole").Call()
}
