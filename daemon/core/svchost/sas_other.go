// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package svchost

// platformSAS is the hook that sends Ctrl+Alt+Del; there is none off Windows (the headless build has no console
// session to send it to).
func platformSAS() func() error { return nil }
