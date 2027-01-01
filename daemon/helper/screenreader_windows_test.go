// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"testing"
	"unsafe"

	"golang.org/x/sys/windows"
)

// The two signs of a screen reader, each read anew: the system flag and the mutex of a running Narrator.

func TestWindowsScreenReaderIsReadAnew(t *testing.T) {
	const spiGetScreenReader, spiSetScreenReader = 0x0046, 0x0047
	spi := windows.NewLazySystemDLL("user32.dll").NewProc("SystemParametersInfoW")
	name := windows.StringToUTF16Ptr("NarratorRunning")
	if h, err := windows.OpenMutex(windows.SYNCHRONIZE, false, name); err == nil || err == windows.ERROR_ACCESS_DENIED {
		if err == nil {
			_ = windows.CloseHandle(h)
		}
		t.Fatal("a real Narrator runs in this Windows session: the test cannot switch it off")
	}
	set := func(on uintptr) {
		t.Helper()
		if ok, _, err := spi.Call(spiSetScreenReader, on, 0, 0); ok == 0 { // fWinIni 0: the profile is not written
			t.Fatalf("SPI_SETSCREENREADER: %v", err)
		}
	}
	var was int32
	if ok, _, err := spi.Call(spiGetScreenReader, 0, uintptr(unsafe.Pointer(&was)), 0); ok == 0 {
		t.Fatalf("SPI_GETSCREENREADER: %v", err)
	}
	t.Cleanup(func() {
		on := uintptr(0)
		if was != 0 {
			on = 1
		}
		set(on)
	})
	want := func(on bool, when string) {
		t.Helper()
		if got := screenReaderOn(); got != on {
			t.Fatalf("%s: screenReaderOn() = %v", when, got)
		}
	}
	set(0)
	want(false, "flag off, no mutex")
	set(1)
	want(true, "flag on")
	set(0)
	want(false, "flag off again")
	h, err := windows.CreateMutex(nil, false, name)
	if err != nil {
		t.Fatalf("CreateMutex: %v", err)
	}
	want(true, "mutex NarratorRunning")
	if err := windows.CloseHandle(h); err != nil {
		t.Fatal(err)
	}
	want(false, "mutex closed")
}
