// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package winprobe

import (
	"context"
	"errors"
	"fmt"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"unsafe"

	"golang.org/x/sys/windows"
)

// Supported is true on Windows.
const Supported = true

var (
	modUser32 = windows.NewLazySystemDLL("user32.dll")
	modGDI32  = windows.NewLazySystemDLL("gdi32.dll")

	procGetProcessWindowStation   = modUser32.NewProc("GetProcessWindowStation")
	procGetUserObjectInformationW = modUser32.NewProc("GetUserObjectInformationW")
	procEnumDesktopsW             = modUser32.NewProc("EnumDesktopsW")
	procOpenDesktopW              = modUser32.NewProc("OpenDesktopW")
	procCloseDesktop              = modUser32.NewProc("CloseDesktop")
	procSetThreadDesktop          = modUser32.NewProc("SetThreadDesktop")
	procGetThreadDesktop          = modUser32.NewProc("GetThreadDesktop")
	procGetDesktopWindow          = modUser32.NewProc("GetDesktopWindow")
	procEnumWindows               = modUser32.NewProc("EnumWindows")
	procEnumChildWindows          = modUser32.NewProc("EnumChildWindows")
	procGetWindowThreadProcessID  = modUser32.NewProc("GetWindowThreadProcessId")
	procIsWindowVisible           = modUser32.NewProc("IsWindowVisible")
	procGetWindowTextW            = modUser32.NewProc("GetWindowTextW")
	procGetClassNameW             = modUser32.NewProc("GetClassNameW")
	procGetWindowRect             = modUser32.NewProc("GetWindowRect")
	procGetDlgCtrlID              = modUser32.NewProc("GetDlgCtrlID")
	procGetWindowLongPtrW         = modUser32.NewProc("GetWindowLongPtrW")
	procSendMessageTimeoutW       = modUser32.NewProc("SendMessageTimeoutW")
	procPrintWindow               = modUser32.NewProc("PrintWindow")

	procCreateCompatibleDC = modGDI32.NewProc("CreateCompatibleDC")
	procCreateDIBSection   = modGDI32.NewProc("CreateDIBSection")
	procSelectObject       = modGDI32.NewProc("SelectObject")
	procDeleteObject       = modGDI32.NewProc("DeleteObject")
	procDeleteDC           = modGDI32.NewProc("DeleteDC")
)

const (
	uoiName = 2 // UOI_NAME

	// DESKTOP_READOBJECTS | DESKTOP_WRITEOBJECTS | DESKTOP_ENUMERATE: enough for SetThreadDesktop. DESKTOP_SWITCHDESKTOP
	// is not asked for: a service's own desktop does not grant it to LocalSystem and the whole open would be denied.
	desktopAccess = 0x0001 | 0x0080 | 0x0040

	wmNull         = 0x0000
	wmGetText      = 0x000D
	smtoAbortHung  = 0x0002
	esPassword     = 0x0020
	gwlStyle       = -16
	pwRenderFull   = 0x00000002 // PW_RENDERFULLCONTENT
	biRGB          = 0
	dibRGBColors   = 0
	textBufChars   = MaxText + 1
	maxTitleChars  = 1024
	maxClassChars  = 256
	enumContinue   = 1
	enumStop       = 0
	maxDesktopName = 128
)

// walk is one enumeration in flight. The callbacks are created once (syscall.NewCallback slots are never freed), so the
// state they need is found through the LPARAM token.
type walk struct {
	ctx     context.Context
	col     *Collector
	station string
	desktop string
	// deskVisible is IsWindowVisible of the desktop's own desktop window, read on the thread attached to it
	deskVisible bool

	// shots (Capture): the visible top-level windows of the job, in z-order of enumeration
	want func(pid int) bool
	wins []capWin
}

type capWin struct {
	hwnd uintptr
	rect [4]int
}

var (
	walks     sync.Map // token -> *walk
	nextToken atomic.Uintptr

	enumWindowsCB      = syscall.NewCallback(func(hwnd, token uintptr) uintptr { return onTopLevel(hwnd, token) })
	enumChildWindowsCB = syscall.NewCallback(func(hwnd, token uintptr) uintptr { return onChild(hwnd, token) })
	enumDesktopsCB     = syscall.NewCallback(func(name *uint16, token uintptr) uintptr { return onDesktopName(name, token) })
	enumCaptureCB      = syscall.NewCallback(func(hwnd, token uintptr) uintptr { return onCaptureWin(hwnd, token) })
)

func register(w *walk) uintptr {
	t := nextToken.Add(1)
	walks.Store(t, w)
	return t
}

func lookup(token uintptr) *walk {
	v, ok := walks.Load(token)
	if !ok {
		return nil
	}
	return v.(*walk)
}

type desktopNames struct{ names []string }

var deskWalks sync.Map

func onDesktopName(name *uint16, token uintptr) uintptr {
	v, ok := deskWalks.Load(token)
	if !ok || name == nil {
		return enumStop
	}
	d := v.(*desktopNames)
	if len(d.names) < 16 {
		d.names = append(d.names, windows.UTF16PtrToString(name))
	}
	return enumContinue
}

// stationName is the name of this process's window station (e.g. WinSta0, Service-0x0-3e7$).
func stationName() (uintptr, string, error) {
	h, _, e := procGetProcessWindowStation.Call()
	if h == 0 {
		return 0, "", fmt.Errorf("GetProcessWindowStation: %v", e)
	}
	name, err := objectName(h)
	return h, name, err
}

// objectName is the name of a window station or desktop handle.
func objectName(h uintptr) (string, error) {
	var buf [maxDesktopName]uint16
	var needed uint32
	r, _, e := procGetUserObjectInformationW.Call(h, uoiName, uintptr(unsafe.Pointer(&buf[0])), uintptr(len(buf)*2), uintptr(unsafe.Pointer(&needed)))
	if r == 0 {
		return "", fmt.Errorf("GetUserObjectInformation: %v", e)
	}
	return windows.UTF16ToString(buf[:]), nil
}

// threadDesktopName is the name of the calling thread's desktop, "" when it cannot be read. The thread is locked so that
// the thread id and the call that takes it are of the same thread.
func threadDesktopName() string {
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	h, _, _ := procGetThreadDesktop.Call(uintptr(windows.GetCurrentThreadId()))
	if h == 0 {
		return ""
	}
	name, _ := objectName(h) // the handle is not ours to close
	return name
}

func desktopsOf(hwinsta uintptr) ([]string, error) {
	d := &desktopNames{}
	token := nextToken.Add(1)
	deskWalks.Store(token, d)
	defer deskWalks.Delete(token)
	r, _, e := procEnumDesktopsW.Call(hwinsta, enumDesktopsCB, token)
	var err error
	if r == 0 {
		err = fmt.Errorf("EnumDesktops: %v", e)
	}
	return DesktopNames(d.names, err, errors.Is(e, windows.ERROR_ACCESS_DENIED), threadDesktopName())
}

// onDesktop runs fn with a thread attached to the named desktop of this window station. Windows only lets a thread
// send messages to (and read the text of) windows of its own desktop, so each desktop gets a goroutine locked to an OS
// thread that is never unlocked: the thread ends with the goroutine and the desktop attachment goes with it.
func onDesktop(name string, fn func()) error {
	done := make(chan error, 1)
	go func() {
		runtime.LockOSThread()
		n16, err := windows.UTF16PtrFromString(name)
		if err != nil {
			done <- err
			return
		}
		h, _, e := procOpenDesktopW.Call(uintptr(unsafe.Pointer(n16)), 0, 0, desktopAccess)
		if h == 0 {
			done <- fmt.Errorf("OpenDesktop: %v", e)
			return
		}
		orig, _, _ := procGetThreadDesktop.Call(uintptr(windows.GetCurrentThreadId()))
		if r, _, e := procSetThreadDesktop.Call(h); r == 0 {
			_, _, _ = procCloseDesktop.Call(h)
			done <- fmt.Errorf("SetThreadDesktop: %v", e)
			return
		}
		fn()
		// Back to the original desktop so the handle can be closed (CloseDesktop fails while a thread uses it). If that
		// fails the handle is left open: bounded and harmless next to a thread that is about to exit.
		if r, _, _ := procSetThreadDesktop.Call(orig); r != 0 {
			_, _, _ = procCloseDesktop.Call(h)
		}
		done <- nil
	}()
	return <-done
}

func sessionOf(pid uint32) int {
	var sid uint32
	if windows.ProcessIdToSessionId(pid, &sid) != nil {
		return -1
	}
	return int(sid)
}

// Probe lists the windows of pids on every desktop of this process's window station.
func Probe(ctx context.Context, pids []int) (Result, error) {
	var res Result
	if len(pids) == 0 {
		return res, nil
	}
	hwinsta, station, err := stationName()
	if err != nil {
		return res, err
	}
	names, err := desktopsOf(hwinsta)
	if err != nil {
		return res, err
	}
	sid := sessionOf(windows.GetCurrentProcessId())
	col := NewCollector(pids)
	failed := 0
	for _, name := range names {
		d := Desktop{Station: station, Desktop: name, SessionID: sid}
		if ctx.Err() != nil {
			d.Error = "probe budget used up"
			failed++
			res.Desktops = append(res.Desktops, d)
			continue
		}
		w := &walk{ctx: ctx, col: col, station: station, desktop: name}
		token := register(w)
		err := onDesktop(name, func() {
			w.deskVisible = desktopWindowVisible()
			_, _, _ = procEnumWindows.Call(enumWindowsCB, token)
		})
		walks.Delete(token)
		if err != nil {
			d.Error = err.Error()
			failed++
		}
		res.Desktops = append(res.Desktops, d)
	}
	res.Windows = col.Windows()
	if failed == len(names) && len(names) > 0 {
		return res, errors.New("no desktop could be enumerated: " + res.Desktops[0].Error)
	}
	return res, nil
}

func onTopLevel(hwnd, token uintptr) uintptr {
	w := lookup(token)
	if w == nil || w.ctx.Err() != nil || w.col.Full() {
		return enumStop
	}
	var pid uint32
	_, _, _ = procGetWindowThreadProcessID.Call(hwnd, uintptr(unsafe.Pointer(&pid)))
	if !w.col.Wants(int(pid)) {
		return enumContinue
	}
	win := Window{PID: int(pid), Station: w.station, Desktop: w.desktop, Title: windowText(hwnd, maxTitleChars), Class: className(hwnd),
		Rect: rectOf(hwnd), Visible: topVisible(w, hwnd), Controls: []Control{}}
	idx := w.col.Add(win)
	if idx < 0 {
		return enumStop
	}
	// children are added after the window so the cap on controls is shared by all windows, first come first served
	kept := w.col.Windows()[idx]
	cw := &walk{ctx: w.ctx, col: w.col, station: w.station, desktop: w.desktop}
	ct := register(cw)
	childTarget.Store(ct, &childTargetRec{win: &kept})
	if w.col.ControlRoom() > 0 {
		_, _, _ = procEnumChildWindows.Call(hwnd, enumChildWindowsCB, ct)
	}
	w.col.Set(idx, kept)
	childTarget.Delete(ct)
	walks.Delete(ct)
	return enumContinue
}

type childTargetRec struct{ win *Window }

var childTarget sync.Map

func onChild(hwnd, token uintptr) uintptr {
	w := lookup(token)
	v, ok := childTarget.Load(token)
	if w == nil || !ok || w.ctx.Err() != nil || w.col.ControlRoom() <= 0 {
		return enumStop
	}
	t := v.(*childTargetRec)
	class := className(hwnd)
	text := ""
	if !isPasswordEdit(hwnd, class) {
		text = sendGetText(hwnd)
	}
	if text == "" && !interactive(class) {
		return enumContinue
	}
	id, _, _ := procGetDlgCtrlID.Call(hwnd)
	w.col.AddControl(t.win, Control{Class: class, Text: text, ID: int(int32(id))})
	return enumContinue
}

// interactive classes are kept even with no text (an empty field says something).
func interactive(class string) bool {
	c := strings.ToLower(class)
	return strings.HasPrefix(c, "edit") || strings.HasPrefix(c, "button") || strings.HasPrefix(c, "combobox") || strings.HasPrefix(c, "richedit")
}

// isPasswordEdit: the text of a password field must never be read (WM_GETTEXT would hand it over).
func isPasswordEdit(hwnd uintptr, class string) bool {
	if !strings.Contains(strings.ToLower(class), "edit") {
		return false
	}
	return windowStyle(hwnd)&esPassword != 0
}

func windowStyle(hwnd uintptr) uint32 {
	style, _, _ := procGetWindowLongPtrW.Call(hwnd, uintptr(^uintptr(-gwlStyle-1)))
	return uint32(style)
}

func windowText(hwnd uintptr, max int) string {
	buf := make([]uint16, max+1)
	n, _, _ := procGetWindowTextW.Call(hwnd, uintptr(unsafe.Pointer(&buf[0])), uintptr(len(buf)))
	if n == 0 {
		return ""
	}
	return windows.UTF16ToString(buf[:n])
}

// sendGetText reads a control's text from another process with WM_GETTEXT, giving up on a hung window after MsgTimeout
// (SMTO_ABORTIFHUNG).
func sendGetText(hwnd uintptr) string {
	var buf [textBufChars]uint16
	var result uintptr
	r, _, _ := procSendMessageTimeoutW.Call(hwnd, wmGetText, uintptr(len(buf)), uintptr(unsafe.Pointer(&buf[0])),
		smtoAbortHung, uintptr(MsgTimeout.Milliseconds()), uintptr(unsafe.Pointer(&result)))
	if r == 0 {
		return ""
	}
	return windows.UTF16ToString(buf[:])
}

// answers reports whether the window's thread handles a message within MsgTimeout.
func answers(hwnd uintptr) bool {
	var result uintptr
	r, _, _ := procSendMessageTimeoutW.Call(hwnd, wmNull, 0, 0, smtoAbortHung, uintptr(MsgTimeout.Milliseconds()), uintptr(unsafe.Pointer(&result)))
	return r != 0
}

func className(hwnd uintptr) string {
	var buf [maxClassChars]uint16
	n, _, _ := procGetClassNameW.Call(hwnd, uintptr(unsafe.Pointer(&buf[0])), uintptr(len(buf)))
	if n == 0 {
		return ""
	}
	return windows.UTF16ToString(buf[:n])
}

func visible(hwnd uintptr) bool {
	r, _, _ := procIsWindowVisible.Call(hwnd)
	return r != 0
}

// desktopWindowVisible must run on a thread attached to the desktop in question.
func desktopWindowVisible() bool {
	h, _, _ := procGetDesktopWindow.Call()
	return visible(h)
}

// topVisible is the visibility of a top-level window of the walk, the same for the probe and the capture.
func topVisible(w *walk, hwnd uintptr) bool {
	return TopLevelVisible(visible(hwnd), w.station, w.deskVisible, windowStyle(hwnd))
}

func rectOf(hwnd uintptr) [4]int {
	var r windows.Rect
	if x, _, _ := procGetWindowRect.Call(hwnd, uintptr(unsafe.Pointer(&r))); x == 0 {
		return [4]int{}
	}
	return [4]int{int(r.Left), int(r.Top), int(r.Right - r.Left), int(r.Bottom - r.Top)}
}
