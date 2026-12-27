// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package update

import "os"

// The part of a trial that needs no updater: it is used before the state directory is accepted, so nothing here reads
// update_state.json.

// PreviousBinary reports whether the executable that ran before this one still lies next to exe, as a regular file that
// is not empty. It does from a swap until the trial ends. Any error reads as no.
func PreviousBinary(exe string) bool {
	st, err := os.Lstat(oldPath(exe))
	return err == nil && st.Mode().IsRegular() && st.Size() > 0
}

// RollbackTrial puts the previous executable back, for a trial that ends before New can read its state. It touches only
// the folder of exe.
func RollbackTrial(exe string) error { return rollbackExecutable(exe) }
