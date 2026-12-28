// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

// Package ops runs the daemon-side work of one support session that does not
// need the helper: exec (PowerShell or cmd, as SYSTEM or as the logged-on
// user, with a timeout and an output cap) and file transfer (list, put, get
// in 256 KiB §B CHUNKs, 100 MiB cap).
//
// Nothing here checks whether a session is active: the session manager
// (core/session) gates every call on an active session whose on-screen
// indicator the helper has confirmed, and journals nothing (the relay owns
// the journal and the recording).
package ops

import (
	"errors"
	"syscall"
)

// Error is a coded failure. Its text is the `error` field of the §A `res`,
// in the relay's "<code>: <detail>" form (e.g. "exists: file exists").
type Error struct {
	Code string
	Msg  string
	// RealPath goes with path_redirected: where the named folder really is ("" = it could not be told). It is text from
	// the PC, so it is never part of Msg.
	RealPath string
	// Errno is the operating system's error number behind a failed file call (0 = not known). It is for daemon.log
	// and never part of Msg.
	Errno syscall.Errno
}

func (e *Error) Error() string {
	if e.Msg == "" {
		return e.Code
	}
	return e.Code + ": " + e.Msg
}

func errf(code, msg string) error { return &Error{Code: code, Msg: msg} }

// osErrf is errf for a failure the operating system reported: it keeps cause's error number.
func osErrf(cause error, code, msg string) error {
	var errno syscall.Errno
	errors.As(cause, &errno) // stays 0 when cause carries none
	return &Error{Code: code, Msg: msg, Errno: errno}
}

// Code returns the error code of err ("" for nil, "internal" for an uncoded error).
func Code(err error) string {
	if err == nil {
		return ""
	}
	var e *Error
	if errors.As(err, &e) {
		return e.Code
	}
	return "internal"
}

// Limits from the contract (§A, §B).
const (
	MaxTransferBytes = 100 << 20 // 100 MiB per file transfer
	ChunkSize        = 262144    // §B CHUNK payload
	MaxOutputBytes   = 1 << 20   // exec stdout/stderr cap, each
	MaxExecTimeoutS  = 600
	MaxJobTimeoutS   = 7200   // background job (job_start)
	MaxJobReadBytes  = 262144 // one job_output page
	MaxListEntries   = 5000
)
