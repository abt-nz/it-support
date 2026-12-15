// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package ipc

import (
	"fmt"
	"net"
	"os"
	"path/filepath"

	"github.com/abt-nz/it-support/daemon/brand"
)

// listen on non-Windows is the stub transport for the linux headless build:
// a unix socket in a fresh 0700 directory (only this uid can reach it). The
// helper stub dials the path it is given (see helper/dial_other.go).
func listen(sessionID string) (*Server, error) { return listenLeaf(sessionID) }

// listenTray: the SID is only checked by the caller; a unix socket in a 0700 directory admits this uid only.
func listenTray(leaf, _ string) (*Server, error) { return listenLeaf(leaf) }

// sessionOfPID: there are no Windows sessions here.
func sessionOfPID(int, uint32) bool { return true }

func listenLeaf(sessionID string) (*Server, error) {
	leaf := brand.PipePrefix() + sessionID + ".sock"
	// The socket path must fit sun_path. Try under os.TempDir() first; when the
	// result is too long (long $TMPDIR), retry under /tmp. The random part of the
	// MkdirTemp name is counted by measuring the directory actually created.
	var dir, name string
	for _, base := range []string{"", "/tmp"} {
		d, err := os.MkdirTemp(base, brand.PipePrefix()+"ipc-")
		if err != nil {
			if base == "" {
				continue // unusable TMPDIR: fall back to /tmp
			}
			return nil, fmt.Errorf("ipc: %w", err)
		}
		n := filepath.Join(d, leaf)
		if len(n) <= maxSockPath {
			dir, name = d, n
			break
		}
		_ = os.RemoveAll(d)
		if base != "" {
			return nil, fmt.Errorf("ipc: socket path too long: %d bytes, limit %d", len(n), maxSockPath)
		}
	}
	if dir == "" {
		return nil, fmt.Errorf("ipc: no usable temp directory")
	}
	if err := os.Chmod(dir, 0o700); err != nil {
		_ = os.RemoveAll(dir)
		return nil, fmt.Errorf("ipc: %w", err)
	}
	ln, err := net.Listen("unix", name)
	if err != nil {
		_ = os.RemoveAll(dir)
		return nil, fmt.Errorf("ipc: listen %s: %w", name, err)
	}
	return &Server{ln: ln, name: name, cleanup: func() { _ = os.RemoveAll(dir) }}, nil
}
