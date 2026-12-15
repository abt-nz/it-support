// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"runtime"
	"strings"
	"sync"
	"testing"
	"unsafe"

	"golang.org/x/sys/windows"
)

// Before the fix every call made a new syscall.NewCallback slot; the runtime throws (fatal, uncatchable) past 2000.
func TestEnumMonitorsManyCalls(t *testing.T) {
	for i := 0; i < 3000; i++ {
		_, err := enumMonitors()
		if err != nil && i == 0 && strings.Contains(err.Error(), "no monitors enumerated") {
			t.Skip("no monitors (headless session 0)")
		}
		if err != nil {
			t.Fatalf("call %d: %v", i, err)
		}
	}
}

func TestEnumMonitorsConcurrent(t *testing.T) {
	var wg sync.WaitGroup
	for g := 0; g < 8; g++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := 0; i < 200; i++ {
				if _, err := enumMonitors(); err != nil {
					t.Error(err)
					return
				}
			}
		}()
	}
	wg.Wait()
}

func handleCount(t *testing.T) uint32 {
	t.Helper()
	var n uint32
	r, _, err := procGetProcessHandleCount.Call(uintptr(windows.CurrentProcess()), uintptr(unsafe.Pointer(&n)))
	if r == 0 {
		t.Fatalf("GetProcessHandleCount: %v", err)
	}
	return n
}

var procGetProcessHandleCount = windows.NewLazySystemDLL("kernel32.dll").NewProc("GetProcessHandleCount")

// attachInputDesktop used to open a desktop handle per call and never close it.
func TestAttachInputDesktopRepeated(t *testing.T) {
	h, _, _ := procOpenInputDesktop.Call(0, 0, desktopGenericAll)
	if h == 0 {
		t.Skip("OpenInputDesktop fails: no interactive desktop")
	}
	procCloseDesktop.Call(h)
	runtime.LockOSThread() // SetThreadDesktop applies to this OS thread
	defer runtime.UnlockOSThread()
	_ = attachInputDesktop() // the first call may hold one handle
	before := handleCount(t)
	for i := 0; i < 3000; i++ {
		_ = attachInputDesktop()
	}
	if after := handleCount(t); after > before+5 {
		t.Fatalf("handle leak: %d -> %d over 3000 calls", before, after)
	}
}

// The worker attaches before EVERY job (3000 here): the held desktop handle is reused, no handle per job.
func TestDeskWorkerNoHandleLeak(t *testing.T) {
	h, _, _ := procOpenInputDesktop.Call(0, 0, desktopGenericAll)
	if h == 0 {
		t.Skip("OpenInputDesktop fails: no interactive desktop")
	}
	procCloseDesktop.Call(h)
	w := newDeskWorker(&windowsBackend{}, "default", func(string) {}, 0)
	defer w.Stop()
	w.Do(func() {})
	before := handleCount(t)
	for i := 0; i < 3000; i++ {
		if !w.Do(func() {}) {
			t.Fatal("worker stopped")
		}
	}
	if after := handleCount(t); after > before+5 {
		t.Fatalf("handle leak: %d -> %d over 3000 worker jobs", before, after)
	}
}

func TestAttachInputDesktopKind(t *testing.T) {
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	kind, err := attachInputDesktopKind()
	if err != nil {
		t.Skipf("no attachable input desktop: %v", err)
	}
	if kind != "default" && kind != "winlogon" {
		t.Fatalf("kind %q", kind)
	}
}
