// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows && !linux

package ipc

import (
	"fmt"
	"net"
)

// peerPID has no implementation here, so every peer is refused (fail closed).
func peerPID(net.Conn) (int, error) {
	return 0, fmt.Errorf("ipc: peer pid check unsupported on this OS")
}
