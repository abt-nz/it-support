// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package ops

// ActiveSessionID on non-Windows (headless stub) reports one always-active
// session so the session flow can run in a dev setup.
func ActiveSessionID() (uint32, bool) { return 1, true }

// UserLoggedOn on non-Windows is always true (stub).
func UserLoggedOn(uint32) bool { return true }
