// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"errors"
	"syscall"
)

// ErrHelperBlocked marks a launch the OS or an antivirus refused. Only the
// spawn step (CreateProcessAsUser) may wrap it: the same errno from a pipe or
// token step is an ordinary helper_failed.
var ErrHelperBlocked = errors.New("helper_blocked")

// Win32 codes that mean "policy/AV refused this process". Numeric so the
// package compiles off Windows.
var blockedErrnos = map[syscall.Errno]bool{
	5:    true, // ERROR_ACCESS_DENIED
	225:  true, // ERROR_VIRUS_INFECTED
	226:  true, // ERROR_VIRUS_DELETED
	786:  true, // ERROR_ACCESS_DISABLED_NO_SAFER_UI_BY_POLICY
	1260: true, // ERROR_ACCESS_DISABLED_BY_POLICY
	4551: true, // ERROR_SYSTEM_INTEGRITY_POLICY_VIOLATION
}

// IsBlockedSpawnErrno reports whether err is (or wraps) a Win32 code meaning
// "policy/AV refused this process". For the spawn step only.
func IsBlockedSpawnErrno(err error) bool {
	var en syscall.Errno
	return errors.As(err, &en) && blockedErrnos[en]
}

// ClassifyLaunchError maps a helper launch error to the session_start error
// code: helper_blocked (only via ErrHelperBlocked) or helper_failed ("" for nil).
func ClassifyLaunchError(err error) string {
	if err == nil {
		return ""
	}
	if errors.Is(err, ErrHelperBlocked) {
		return "helper_blocked"
	}
	return "helper_failed"
}
