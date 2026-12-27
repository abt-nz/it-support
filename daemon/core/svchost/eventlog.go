// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package svchost

// Event ids in the Windows Application log. They are stable: administrators may filter on them.
const (
	EventStateDirMoved  uint32 = 1 // warning: the state directory was renamed, an empty one is used
	EventStateDirFailed uint32 = 2 // error: the state directory cannot be used, the service did not start
	// error: the update was rolled back, the state directory failed the check
	EventUpdateRolledBack uint32 = 3
)
