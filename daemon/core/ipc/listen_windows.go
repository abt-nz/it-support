// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package ipc

import (
	"fmt"
	"net"

	"github.com/Microsoft/go-winio"
	"golang.org/x/sys/windows"

	"github.com/abt-nz/it-support/daemon/brand"
)

// pipeSDDL lets only LocalSystem open the pipe. The helper is launched with
// a duplicate of the service's SYSTEM token, so it passes; a
// process of the logged-on user cannot even open it. The PID check in Accept
// is the second layer.
const pipeSDDL = "D:P(A;;GA;;;SY)"

func listen(sessionID string) (*Server, error) { return listenSDDL(sessionID, pipeSDDL) }

// listenTray: no network logons, SYSTEM full, the session user read/write WITHOUT FILE_CREATE_PIPE_INSTANCE
// (0x0012019b = generic read/write minus 0x4).
func listenTray(leaf, userSID string) (*Server, error) {
	return listenSDDL(leaf, "D:P(D;;GA;;;NU)(A;;GA;;;SY)(A;;0x0012019b;;;"+userSID+")")
}

// sessionOfPID reports whether process pid runs in Windows session want.
func sessionOfPID(pid int, want uint32) bool {
	var sid uint32
	if err := windows.ProcessIdToSessionId(uint32(pid), &sid); err != nil {
		return false
	}
	return sid == want
}

func listenSDDL(leaf, sddl string) (*Server, error) {
	name := `\\.\pipe\` + brand.PipePrefix() + leaf
	ln, err := winio.ListenPipe(name, &winio.PipeConfig{
		SecurityDescriptor: sddl,
		InputBufferSize:    1 << 20,
		OutputBufferSize:   1 << 20,
	})
	if err != nil {
		return nil, fmt.Errorf("ipc: listen %s: %w", name, err)
	}
	return &Server{ln: ln, name: name}, nil
}

// peerPID asks the kernel which process is on the client end of the pipe.
func peerPID(c net.Conn) (int, error) {
	f, ok := c.(interface{ Fd() uintptr })
	if !ok {
		return 0, fmt.Errorf("ipc: pipe handle unavailable")
	}
	var pid uint32
	if err := windows.GetNamedPipeClientProcessId(windows.Handle(f.Fd()), &pid); err != nil {
		return 0, err
	}
	return int(pid), nil
}
