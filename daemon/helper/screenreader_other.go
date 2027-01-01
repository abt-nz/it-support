// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package helper

// screenReaderOn: there is no tray UI here, so nothing is announced.
func screenReaderOn() bool { return false }
