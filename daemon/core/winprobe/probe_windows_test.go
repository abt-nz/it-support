// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package winprobe

import (
	"context"
	"os"
	"runtime"
	"strings"
	"testing"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"
)

// These tests run only on a Windows box (the CI is linux-only and just compiles them): they create a real window with a
// child button in this process, then probe it the way the stall report does.

var (
	procCreateWindowExW   = modUser32.NewProc("CreateWindowExW")
	procDestroyWindow     = modUser32.NewProc("DestroyWindow")
	procGetMessageW       = modUser32.NewProc("GetMessageW")
	procDispatchMessageW  = modUser32.NewProc("DispatchMessageW")
	procPostThreadMessage = modUser32.NewProc("PostThreadMessageW")
)

const (
	wsPopup   = 0x80000000
	wsVisible = 0x10000000
	wsBorder  = 0x00800000
	wsChild   = 0x40000000
	wmQuit    = 0x0012
)

type testWindow struct {
	hwnd   uintptr
	tid    uint32
	done   chan struct{}
	failed error
}

// openTestWindow creates a visible top-level window titled title with a Button child "Continue" on its own thread, which
// pumps messages (a cross-thread WM_GETTEXT needs the owner to answer).
func openTestWindow(t *testing.T, title string) *testWindow {
	tw := &testWindow{done: make(chan struct{})}
	ready := make(chan struct{})
	go func() {
		defer close(tw.done)
		runtime.LockOSThread()
		tw.tid = windows.GetCurrentThreadId()
		static, _ := windows.UTF16PtrFromString("STATIC")
		button, _ := windows.UTF16PtrFromString("BUTTON")
		ttl, _ := windows.UTF16PtrFromString(title)
		cont, _ := windows.UTF16PtrFromString("Continue")
		hwnd, _, err := procCreateWindowExW.Call(0, uintptr(unsafe.Pointer(static)), uintptr(unsafe.Pointer(ttl)), wsPopup|wsVisible|wsBorder,
			100, 100, 320, 200, 0, 0, 0, 0)
		if hwnd == 0 {
			tw.failed = err
			close(ready)
			return
		}
		tw.hwnd = hwnd
		_, _, _ = procCreateWindowExW.Call(0, uintptr(unsafe.Pointer(button)), uintptr(unsafe.Pointer(cont)), wsChild|wsVisible,
			10, 10, 100, 30, hwnd, 1001, 0, 0)
		close(ready)
		var msg [64]byte
		for {
			r, _, _ := procGetMessageW.Call(uintptr(unsafe.Pointer(&msg[0])), 0, 0, 0)
			if int32(r) <= 0 {
				break
			}
			_, _, _ = procDispatchMessageW.Call(uintptr(unsafe.Pointer(&msg[0])))
		}
		_, _, _ = procDestroyWindow.Call(hwnd)
	}()
	<-ready
	if tw.failed != nil {
		t.Skipf("cannot create a window here: %v", tw.failed)
	}
	t.Cleanup(func() {
		_, _, _ = procPostThreadMessage.Call(uintptr(tw.tid), wmQuit, 0, 0)
		<-tw.done
	})
	return tw
}

func TestProbeFindsOwnWindowAndItsButton(t *testing.T) {
	openTestWindow(t, "Stall Probe Test")
	ctx, cancel := context.WithTimeout(context.Background(), Budget)
	defer cancel()
	res, err := Probe(ctx, []int{os.Getpid()})
	if err != nil {
		t.Fatalf("probe: %v (desktops %+v)", err, res.Desktops)
	}
	var found *Window
	for i := range res.Windows {
		if res.Windows[i].Title == "Stall Probe Test" {
			found = &res.Windows[i]
		}
	}
	if found == nil {
		t.Fatalf("window not found in %+v (desktops %+v)", res.Windows, res.Desktops)
	}
	if !found.Visible || found.PID != os.Getpid() || found.Rect[2] != 320 || found.Rect[3] != 200 || found.Station == "" || found.Desktop == "" {
		t.Fatalf("window = %+v", found)
	}
	var btn bool
	for _, c := range found.Controls {
		if strings.EqualFold(c.Class, "Button") && c.Text == "Continue" && c.ID == 1001 {
			btn = true
		}
	}
	if !btn {
		t.Fatalf("button not read: %+v", found.Controls)
	}
}

func TestProbeIgnoresOtherPids(t *testing.T) {
	openTestWindow(t, "Not Mine")
	res, err := Probe(context.Background(), []int{4}) // System: owns no window
	if err != nil {
		t.Fatal(err)
	}
	for _, w := range res.Windows {
		if w.Title == "Not Mine" {
			t.Fatal("a window of another pid was returned")
		}
	}
}

func TestCaptureDrawsOwnWindow(t *testing.T) {
	openTestWindow(t, "Stall Capture Test")
	ctx, cancel := context.WithTimeout(context.Background(), Budget)
	defer cancel()
	imgs, err := Capture(ctx, []int{os.Getpid()})
	if err != nil {
		t.Skipf("PrintWindow gave no picture here (the known risk for non-interactive stations): %v", err)
	}
	if len(imgs) == 0 || imgs[0].Img.Bounds().Dx() < 300 || Blank(imgs[0].Img) {
		t.Fatalf("picture = %+v", imgs)
	}
}

func TestProbeHonoursAnExpiredBudget(t *testing.T) {
	openTestWindow(t, "Budget")
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	start := time.Now()
	_, _ = Probe(ctx, []int{os.Getpid()})
	if time.Since(start) > 5*time.Second {
		t.Fatal("an expired context must end the probe quickly")
	}
}
