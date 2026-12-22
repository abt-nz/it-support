// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package ops

// systemOEMDecode: there is no OEM code page off Windows, the bytes pass as
// they are.
func systemOEMDecode(p []byte, _ bool) ([]byte, bool) { return p, true }
