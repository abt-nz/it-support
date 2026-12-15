// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build linux

package ipc

// maxSockPath is the longest usable unix socket path: sun_path is 108 bytes on linux, one is the NUL.
const maxSockPath = 107
