// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"context"
	"fmt"
	"net"
	"unsafe"

	"github.com/Microsoft/go-winio"
	"golang.org/x/sys/windows"
)

// dialPipe connects to the service's §E named pipe as a client (the service
// owns the pipe server).
func dialPipe(ctx context.Context, pipe string) (net.Conn, error) {
	return winio.DialPipeContext(ctx, pipe)
}

var procGetNamedPipeServerSessionId = windows.NewLazySystemDLL("kernel32.dll").NewProc("GetNamedPipeServerSessionId")

// dialTrayPipe dials the tray pipe and checks that the server end lives in session 0 (the service's own), so a
// look-alike pipe made by another process of the user is refused before anything is sent (PROTOCOL.md "Pipe
// security").
func dialTrayPipe(ctx context.Context, pipe string) (net.Conn, error) {
	conn, err := dialWithRetry(ctx, pipe)
	if err != nil {
		return nil, err
	}
	f, ok := conn.(interface{ Fd() uintptr })
	if !ok {
		_ = conn.Close()
		return nil, fmt.Errorf("helper: tray pipe handle unavailable")
	}
	var sid uint32
	r, _, e := procGetNamedPipeServerSessionId.Call(f.Fd(), uintptr(unsafe.Pointer(&sid)))
	if r == 0 {
		_ = conn.Close()
		return nil, fmt.Errorf("helper: GetNamedPipeServerSessionId: %w", e)
	}
	if sid != 0 {
		_ = conn.Close()
		return nil, fmt.Errorf("helper: the tray pipe's server is in session %d, not the service's", sid)
	}
	return conn, nil
}

// ownSession is this process's Windows session (never taken from the pipe name).
func ownSession() uint32 {
	var sid uint32
	if err := windows.ProcessIdToSessionId(windows.GetCurrentProcessId(), &sid); err != nil {
		return 0
	}
	return sid
}
