// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"errors"
	"unsafe"

	"github.com/lxn/win"
	"golang.org/x/sys/windows"
)

const spiGetScreenReader = 0x0046 // SPI_GETSCREENREADER

// screenReaderOn reports a screen reader in this Windows session: the system's flag (NVDA, JAWS), or Narrator's
// mutex, whose name without a prefix is looked up in the caller's own session.
func screenReaderOn() bool {
	var on int32 // BOOL
	if win.SystemParametersInfo(spiGetScreenReader, 0, unsafe.Pointer(&on), 0) && on != 0 {
		return true
	}
	name, err := windows.UTF16PtrFromString("NarratorRunning")
	if err != nil {
		return false
	}
	h, err := windows.OpenMutex(windows.SYNCHRONIZE, false, name)
	if err == nil {
		_ = windows.CloseHandle(h)
		return true
	}
	// An administrator's Narrator runs at a higher integrity: the mutex is there but closed to us.
	return errors.Is(err, windows.ERROR_ACCESS_DENIED)
}
