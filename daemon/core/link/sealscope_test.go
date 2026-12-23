// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"encoding/binary"
	"testing"
)

// dpapiHeader is the start of a DPAPI blob with these flags, laid out field by field.
func dpapiHeader(flags uint32) []byte {
	le := binary.LittleEndian
	b := le.AppendUint32(nil, 1) // version
	// df9d8cd0-1501-11d1-8c7a-00c04fc297eb
	b = append(b, 0xd0, 0x8c, 0x9d, 0xdf, 0x01, 0x15, 0xd1, 0x11, 0x8c, 0x7a, 0x00, 0xc0, 0x4f, 0xc2, 0x97, 0xeb)
	b = le.AppendUint32(b, 1)          // master key version
	b = append(b, make([]byte, 16)...) // master key
	return le.AppendUint32(b, flags)
}

func TestMachineScopeBlob(t *testing.T) {
	changed := func(at int) []byte {
		b := dpapiHeader(0x4)
		b[at] ^= 0xff
		return b
	}
	for _, tc := range []struct {
		name string
		blob []byte
		want bool
	}{
		{"machine scope", dpapiHeader(0x4), true},
		{"machine scope among other flags", dpapiHeader(0x5), true},
		{"machine scope, data after the header", append(dpapiHeader(0x4), make([]byte, 64)...), true},
		{"account scope", dpapiHeader(0), false},
		{"account scope with other flags", dpapiHeader(0x1), false},
		{"account scope, data after the header", append(dpapiHeader(0), 0xff, 0xff, 0xff, 0xff), false},
		{"nil", nil, false},
		{"short", dpapiHeader(0x4)[:43], false},
		{"version only", dpapiHeader(0x4)[:4], false},
		{"other version", changed(0), false},
		{"other provider", changed(4), false},
		{"other provider, last byte", changed(19), false},
	} {
		if got := machineScopeBlob(tc.blob); got != tc.want {
			t.Errorf("%s: %v, want %v", tc.name, got, tc.want)
		}
	}
}
