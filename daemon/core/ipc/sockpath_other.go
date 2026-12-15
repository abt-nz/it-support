// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows && !linux

package ipc

// maxSockPath is the longest usable unix socket path: sun_path is 104 bytes on darwin/BSD, one is the NUL.
// Other unixes get this conservative value too.
const maxSockPath = 103
