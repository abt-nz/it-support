// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package ops

import (
	"unsafe"

	"golang.org/x/sys/windows"
)

// ActiveSessionID returns the Windows session the support session targets:
// the session in the WTSActive state, preferring the physical console when it
// is active (RDP versus console: choose the WTSActive
// session). ok is false when no session is active (nobody at the PC and no
// console session attached).
func ActiveSessionID() (uint32, bool) {
	console := windows.WTSGetActiveConsoleSessionId()
	var infos *windows.WTS_SESSION_INFO
	var n uint32
	if err := windows.WTSEnumerateSessions(0, 0, 1, &infos, &n); err == nil {
		defer windows.WTSFreeMemory(uintptr(unsafe.Pointer(infos)))
		list := unsafe.Slice(infos, n)
		var first uint32
		found := false
		for _, s := range list {
			if s.State != windows.WTSActive || s.SessionID == 0 {
				continue
			}
			if s.SessionID == console {
				return console, true
			}
			if !found {
				first, found = s.SessionID, true
			}
		}
		if found {
			return first, true
		}
	}
	if console != 0xFFFFFFFF && console != 0 {
		return console, true
	}
	return 0, false
}

// UserLoggedOn reports whether a user is logged on to session id.
func UserLoggedOn(id uint32) bool {
	var tok windows.Token
	if err := windows.WTSQueryUserToken(id, &tok); err != nil {
		return false
	}
	_ = tok.Close()
	return true
}
