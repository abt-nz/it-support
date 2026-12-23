// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package winusers

import (
	"encoding/binary"
	"testing"
)

func TestLockedFromInfoEx(t *testing.T) {
	const unknown = 0xFFFFFFFF
	// Level, padding, SessionId, SessionState (0 = WTSActive), SessionFlags.
	head := func(v ...uint32) []byte {
		var b []byte
		for _, x := range v {
			b = binary.LittleEndian.AppendUint32(b, x)
		}
		return b
	}
	cases := []struct {
		name     string
		head     []byte
		inverted bool
		want     bool
	}{
		{"active and unlocked, as read on Windows 11", head(1, 0, 1, 0, 1), false, false},
		{"active and locked", head(1, 0, 1, 0, 0), false, true},
		{"the padding is not read", head(1, 0xDEADBEEF, 1, 0, 0), false, true},
		{"a session id and state that look like flags do not matter", head(1, 0, 0, 1, 0), false, true},
		{"unknown flag", head(1, 0, 1, 0, unknown), false, false},
		{"Windows 7: unlocked is 0", head(1, 0, 1, 0, 0), true, false},
		{"Windows 7: locked is 1", head(1, 0, 1, 0, 1), true, true},
		{"Windows 7: unknown flag", head(1, 0, 1, 0, unknown), true, false},
		{"another level", head(2, 0, 1, 0, 0), false, false},
		{"too short", head(1, 0, 1, 0), false, false},
		{"empty", nil, false, false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := lockedFromInfoEx(tc.head, tc.inverted); got != tc.want {
				t.Fatalf("locked = %v, want %v", got, tc.want)
			}
		})
	}
}
