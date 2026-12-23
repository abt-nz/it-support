// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package winusers

import "encoding/binary"

// Head of WTSINFOEXW as WTSQuerySessionInformationW(WTSSessionInfoEx) returns it. The union after Level holds
// LARGE_INTEGERs, so it is 8-byte aligned: 4 bytes of padding follow Level and WTSINFOEX_LEVEL1_W starts at offset 8.
const (
	infoExLevelOff = 0  // DWORD Level
	infoExFlagsOff = 16 // LONG SessionFlags, after SessionId (8) and SessionState (12)
	infoExHeadLen  = 20 // all that is read of it
)

// WTSINFOEX_LEVEL1 SessionFlags (0xFFFFFFFF: unknown).
const (
	wtsSessionStateLock   = 0x0
	wtsSessionStateUnlock = 0x1
)

// lockedFromInfoEx reads the lock flag from the head of a WTSINFOEXW; false when it cannot be told. inverted: the
// Windows build reports the two flag values the other way round.
func lockedFromInfoEx(head []byte, inverted bool) bool {
	if len(head) < infoExHeadLen || binary.LittleEndian.Uint32(head[infoExLevelOff:]) != 1 {
		return false
	}
	flags := binary.LittleEndian.Uint32(head[infoExFlagsOff:])
	if inverted {
		return flags == wtsSessionStateUnlock
	}
	return flags == wtsSessionStateLock
}
