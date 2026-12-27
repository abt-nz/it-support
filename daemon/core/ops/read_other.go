// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package ops

// checkRead limits listing and download to the PC's own drives on Windows (read_windows.go); elsewhere there are no drive
// letters and any absolute path is read.
func checkRead(string) error { return nil }
