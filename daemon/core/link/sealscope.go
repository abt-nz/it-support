// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"bytes"
	"encoding/binary"
)

// A DPAPI blob begins with: version (4 bytes), provider GUID (16), master key version (4), master key GUID (16), flags (4).
const (
	dpapiVersion          = 1
	dpapiFlagsOffset      = 40
	dpapiFlagLocalMachine = 0x4 // CRYPTPROTECT_LOCAL_MACHINE
)

// dpapiProvider is df9d8cd0-1501-11d1-8c7a-00c04fc297eb as it lies in a blob.
var dpapiProvider = []byte{0xd0, 0x8c, 0x9d, 0xdf, 0x01, 0x15, 0xd1, 0x11, 0x8c, 0x7a, 0x00, 0xc0, 0x4f, 0xc2, 0x97, 0xeb}

// machineScopeBlob reports a DPAPI blob sealed for the whole machine instead of one account. A blob whose layout is not
// recognised is not reported: it is left to DPAPI, so that a healthy key is never lost.
func machineScopeBlob(b []byte) bool {
	if len(b) < dpapiFlagsOffset+4 || binary.LittleEndian.Uint32(b) != dpapiVersion || !bytes.Equal(b[4:20], dpapiProvider) {
		return false
	}
	return binary.LittleEndian.Uint32(b[dpapiFlagsOffset:])&dpapiFlagLocalMachine != 0
}
