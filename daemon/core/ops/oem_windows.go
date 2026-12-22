// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package ops

import (
	"unicode/utf16"

	"golang.org/x/sys/windows"
)

const (
	cpOEM             = 1 // CP_OEMCP
	mbErrInvalidChars = 8 // MB_ERR_INVALID_CHARS
)

// systemOEMDecode converts from the system's OEM code page, the one the hidden
// console of a command starts with (see oemDecode).
func systemOEMDecode(p []byte, strict bool) ([]byte, bool) {
	if len(p) == 0 {
		return nil, true
	}
	var flags uint32
	if strict {
		flags = mbErrInvalidChars
	}
	n, err := windows.MultiByteToWideChar(cpOEM, flags, &p[0], int32(len(p)), nil, 0)
	if err == nil && n > 0 {
		u := make([]uint16, n)
		if n, err = windows.MultiByteToWideChar(cpOEM, flags, &p[0], int32(len(p)), &u[0], n); err == nil {
			return []byte(string(utf16.Decode(u[:n]))), true
		}
	}
	if strict {
		return nil, false
	}
	return p, true // better the bytes as they are than nothing
}
