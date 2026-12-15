// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package svchost

// newPlatformTray: the headless build has no tray hosts (no user sessions to put an icon into); tests inject
// a trayPlatform through Options.
func newPlatformTray(_ func(string, ...any)) trayPlatform { return nil }
