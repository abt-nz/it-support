// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"errors"
	"sync"
	"syscall"
	"unsafe"

	"github.com/lxn/win"
	"golang.org/x/sys/windows"
)

// Extra Win32 entry points needed here that github.com/lxn/win does not declare.
var (
	modUser32 = windows.NewLazySystemDLL("user32.dll")

	procEnumDisplayMonitors       = modUser32.NewProc("EnumDisplayMonitors")
	procOpenInputDesktop          = modUser32.NewProc("OpenInputDesktop")
	procSetThreadDesktop          = modUser32.NewProc("SetThreadDesktop")
	procCloseDesktop              = modUser32.NewProc("CloseDesktop")
	procGetUserObjectInformationW = modUser32.NewProc("GetUserObjectInformationW")
)

const (
	uoiName           = 2 // UOI_NAME
	desktopGenericAll = 0x10000000
)

// callErrno is the Windows error number in the third result of LazyProc.Call (0 = the call set none). Go clears the
// last error before each call, so it is of that very call.
func callErrno(err error) uint32 {
	var e syscall.Errno
	if errors.As(err, &e) {
		return uint32(e)
	}
	return 0
}

// monEnum is one EnumDisplayMonitors call in flight.
type monEnum struct{ out []Monitor }

var (
	monEnums tokenMap[monEnum]

	// enumMonitorsCB is created ONCE. syscall.NewCallback keys its slots by the funcval pointer and never frees
	// them: a fresh closure per call used up the runtime's 2000 slots in about two minutes of streaming (one call per
	// captured frame at 15 fps) and the runtime then threw "too many callback functions", killing the helper. The
	// per-call state travels in dwData as a token, looked up in monEnums, so concurrent calls do not mix.
	enumMonitorsCB = syscall.NewCallback(func(hMonitor, _, _, token uintptr) uintptr {
		e := monEnums.lookup(token)
		if e == nil {
			return 0 // stop: no such enumeration
		}
		mi := win.MONITORINFO{CbSize: uint32(unsafe.Sizeof(win.MONITORINFO{}))}
		if !win.GetMonitorInfo(win.HMONITOR(hMonitor), &mi) {
			return 1 // skip this one, keep enumerating
		}
		e.out = append(e.out, Monitor{
			I:       len(e.out),
			X:       int(mi.RcMonitor.Left),
			Y:       int(mi.RcMonitor.Top),
			W:       int(mi.RcMonitor.Right - mi.RcMonitor.Left),
			H:       int(mi.RcMonitor.Bottom - mi.RcMonitor.Top),
			Primary: mi.DwFlags&1 != 0, // MONITORINFOF_PRIMARY
		})
		return 1
	})
)

// enumMonitors lists every monitor via EnumDisplayMonitors + GetMonitorInfo,
// in PROTOCOL.md §A's `monitors:[{i,x,y,w,h,primary}]` shape. Index 0 is
// whichever monitor Windows enumerates first — not necessarily the primary
// one, matching the plain "primary" bool field §A already carries.
func enumMonitors() ([]Monitor, error) {
	e := &monEnum{}
	token := monEnums.register(e)
	defer monEnums.release(token)
	ret, _, err := procEnumDisplayMonitors.Call(0, 0, enumMonitorsCB, token)
	if ret == 0 {
		return nil, &ScreenError{Code: "monitors", Step: "enum", Errno: callErrno(err)}
	}
	if len(e.out) == 0 {
		return nil, &ScreenError{Code: "monitors", Step: "none"}
	}
	return MarkPrimary(e.out), nil
}

// currentDesktopName reports "winlogon" for the secure desktop (the lock
// screen / UAC prompt desktop), "default" otherwise. Edge case:
// "secure desktop: BitBlt may return black; flag it as desktop:\"winlogon\"".
func currentDesktopName() string {
	h, _, _ := procOpenInputDesktop.Call(0, 0, 0)
	if h == 0 {
		// Cannot even open the input desktop (no interactive session, or a
		// desktop switch in progress) — treat it like the secure desktop:
		// capture is expected to be degraded.
		return "winlogon"
	}
	defer procCloseDesktop.Call(h)

	name, _ := desktopObjectName(h)
	return desktopKind(name) // unnamed: "default"
}

// desktopObjectName is the UOI_NAME of a desktop handle.
func desktopObjectName(h uintptr) (string, bool) {
	var buf [64]uint16
	var needed uint32
	ok, _, _ := procGetUserObjectInformationW.Call(
		h, uoiName,
		uintptr(unsafe.Pointer(&buf[0])), uintptr(len(buf)*2),
		uintptr(unsafe.Pointer(&needed)),
	)
	if ok == 0 {
		return "", false
	}
	return windows.UTF16ToString(buf[:]), true
}

// attachInputDesktop switches this thread onto the CURRENT input desktop
// (OpenInputDesktop + SetThreadDesktop), so a desktop switch (lock, UAC)
// that happens while the helper is already running is followed rather than
// leaving BitBlt/SendInput pinned to a stale desktop handle. Best-effort:
// a failure here is reported by the caller, not fatal to the whole helper.
func attachInputDesktop() error {
	deskMu.Lock()
	defer deskMu.Unlock()

	h, _, err := procOpenInputDesktop.Call(0, 0, desktopGenericAll)
	if h == 0 {
		return &ScreenError{Code: "desktop", Step: "open", Errno: callErrno(err)}
	}
	name, named := desktopObjectName(h)
	if deskCur != 0 && (!named || name == deskCurName) {
		// (An unnamed handle is treated as the held desktop: never replace a good handle by one we cannot name.)
		// Same desktop as the one already held: drop the fresh handle (it was leaked on every frame before) and
		// re-apply the held one, because the caller's goroutine may now run on another OS thread.
		procCloseDesktop.Call(h)
		if ok, _, err := procSetThreadDesktop.Call(deskCur); ok == 0 {
			return &ScreenError{Code: "desktop", Step: "attach", Errno: callErrno(err)}
		}
		return nil
	}
	if ok, _, err := procSetThreadDesktop.Call(h); ok == 0 {
		procCloseDesktop.Call(h)
		return &ScreenError{Code: "desktop", Step: "attach", Errno: callErrno(err)}
	}
	// The thread desktop now refers to h: it must stay open while it is in use, so the PREVIOUS handle is closed
	// only now, after the switch. CloseDesktop refuses a handle some thread still uses (returns 0, harmless: that
	// costs one handle per real desktop switch, not one per frame).
	if deskCur != 0 {
		procCloseDesktop.Call(deskCur)
	}
	deskCur, deskCurName = h, name
	return nil
}

// attachInputDesktopKind is attachInputDesktop plus the kind ("default" | "winlogon") of the desktop the thread is
// now on. It is what deskWorker calls before every job, on its own locked thread.
func attachInputDesktopKind() (string, error) {
	if err := attachInputDesktop(); err != nil {
		return "", err
	}
	deskMu.Lock()
	defer deskMu.Unlock()
	return desktopKind(deskCurName), nil
}

var (
	deskMu      sync.Mutex
	deskCur     uintptr // the input desktop handle held open for SetThreadDesktop
	deskCurName string
)
