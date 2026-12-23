// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import "github.com/abt-nz/it-support/daemon/core/winusers"

// checkSessionUser decides whether an upload may go on with what was found in the Windows session. pinned is the Windows
// session the support session is pinned to (0 = none) and targetSID the user it was pinned to; foundSID is the user
// signed in there now ("" = nobody); queryErr is why that could not be told.
func checkSessionUser(pinned uint32, targetSID, foundSID string, queryErr error) error {
	if queryErr != nil {
		return errf("no_user", "cannot tell who is signed in to the target session")
	}
	if pinned != 0 && winusers.CheckPin(targetSID, foundSID) != nil {
		return errf("no_user", "the target session now belongs to another user; nothing was written")
	}
	return nil
}
