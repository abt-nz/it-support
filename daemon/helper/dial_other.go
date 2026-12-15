// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package helper

import (
	"context"
	"net"
)

// dialPipe on non-Windows dials a Unix domain socket at the given path.
// PROTOCOL.md §E names a Windows named pipe; this is the stub transport for
// the non-Windows build (the linux headless build for dev and CI
// end-to-end runs) — a design choice. The service's
// non-Windows IPC listener must accept at this same path for the two to
// interoperate; the helper only owns the client side.
func dialPipe(ctx context.Context, pipe string) (net.Conn, error) {
	d := net.Dialer{}
	return d.DialContext(ctx, "unix", pipe)
}

// dialTrayPipe on non-Windows is a plain dial: the unix socket sits in the service's private 0700 directory.
func dialTrayPipe(ctx context.Context, pipe string) (net.Conn, error) {
	return dialWithRetry(ctx, pipe)
}

// ownSession: there are no Windows sessions here (the service accepts any value off Windows).
func ownSession() uint32 { return 0 }
