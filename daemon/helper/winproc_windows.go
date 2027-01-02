// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"fmt"
	"io"
	"os"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"unsafe"

	"github.com/lxn/win"
	"golang.org/x/sys/windows"
)

// The process that shows the windows of a helper of the service: how it is started, how it is ended and what the
// helper reads of its windows from outside. None of the looks sends a window message. winhost.go is the helper's end
// of the channel, winserve.go the process's.

const (
	// PROC_THREAD_ATTRIBUTE_JOB_LIST: ProcThreadAttributeJobList (13) with PROC_THREAD_ATTRIBUTE_INPUT; x/sys has no
	// constant for it. Windows 10 and later.
	procThreadAttributeJobList = 0x0002000D
	startfForceOffFeedback     = 0x00000080 // STARTF_FORCEOFFFEEDBACK: no busy pointer while it starts
	windowKilledExit           = 1          // the exit code of a window process that the helper ended
)

var (
	procIsHungAppWindow = modUser32.NewProc("IsHungAppWindow")
	// Not windows.SetInformationJobObject: it takes the buffer as uintptr without //go:uintptrescapes, so a stack
	// move during the call would leave Windows reading the old address. LazyProc.Call keeps the buffer in place.
	procSetInformationJobObject = windows.NewLazySystemDLL("kernel32.dll").NewProc("SetInformationJobObject")

	// windowArgs are what the process is started with, before its language; tests set their own.
	windowArgs = []string{"--session-windows"}
	// windowPID is the window process of this helper, 0 without one and once it has ended.
	windowPID atomic.Uint32
)

// ourProcess reports whether pid is the helper or the process that shows its windows.
func ourProcess(pid uint32) bool {
	return pid != 0 && (pid == windows.GetCurrentProcessId() || pid == windowPID.Load())
}

// serviceBackend is the Backend of a helper of the service: its windows are in a process of their own. It has no
// windowsBackend and no window thread, so there is nothing to fall back to when that process fails.
type serviceBackend struct {
	desktopBackend
	*windowHost
}

// The runner finds the optional interfaces by type assertion: a missing one would be lost without a word.
var (
	_ Backend         = (*serviceBackend)(nil)
	_ DesktopFollower = (*serviceBackend)(nil)
	_ ActionShower    = (*serviceBackend)(nil)
	_ IndicatorMover  = (*serviceBackend)(nil)
	_ Paster          = (*serviceBackend)(nil)
	_ WindowsEnder    = (*serviceBackend)(nil)
)

// newServiceBackend starts the window process and waits for it. When it cannot be started the backend refuses every
// request for a window.
func newServiceBackend() Backend {
	p, err := startWindowProc()
	if err != nil {
		return &serviceBackend{windowHost: failedWindowHost(err)}
	}
	return &serviceBackend{windowHost: startWindowHost(p, defaultHostTimes())}
}

// RunWindows is the process that shows the windows of a helper, over the two ends of the channel (serveWindows).
func RunWindows(in io.Reader, out io.Writer) error {
	return serveWindows(in, out, newBackend().(windowSurface))
}

// windowStep names the step of the start that failed, with the Windows error number when there is one.
func windowStep(step string, err error) error {
	if errno := callErrno(err); errno != 0 {
		return fmt.Errorf("%s: win32 error %d", step, errno)
	}
	return fmt.Errorf("%s: %w", step, err)
}

// windowPipe is an anonymous pipe of which the window process inherits one end: the read end (childReads) or the
// write end. The helper's end is never inheritable.
func windowPipe(childReads bool) (ours, theirs windows.Handle, err error) {
	var r, w windows.Handle
	if err := windows.CreatePipe(&r, &w, nil, 0); err != nil {
		return 0, 0, windowStep("CreatePipe", err)
	}
	ours, theirs = r, w
	if childReads {
		ours, theirs = w, r
	}
	if err := windows.SetHandleInformation(theirs, windows.HANDLE_FLAG_INHERIT, windows.HANDLE_FLAG_INHERIT); err != nil {
		_ = windows.CloseHandle(r)
		_ = windows.CloseHandle(w)
		return 0, 0, windowStep("SetHandleInformation", err)
	}
	return ours, theirs, nil
}

// windowEnvironment is the environment of the window process, made from what Windows says and not from the helper's
// own. The names are in the order Windows keeps them.
func windowEnvironment() ([]uint16, error) {
	system32, err := windows.GetSystemDirectory()
	if err != nil {
		return nil, windowStep("GetSystemDirectory", err)
	}
	windir, err := windows.GetSystemWindowsDirectory()
	if err != nil {
		return nil, windowStep("GetSystemWindowsDirectory", err)
	}
	var block []uint16
	for _, v := range []string{"PATH=" + system32 + ";" + windir, "SystemRoot=" + windir, "windir=" + windir} {
		u, err := windows.UTF16FromString(v) // ends with its NUL
		if err != nil {
			return nil, windowStep("environment", err)
		}
		block = append(block, u...)
	}
	return append(block, 0), nil
}

// startWindowProc starts this exe as the window process of this helper, with the helper's token. It inherits its end
// of the two pipes and nothing else, and is from its start in a job that ends it when the last handle to the job is
// closed; only the helper holds one, so it does not outlive a helper that dies.
func startWindowProc() (windowProc, error) {
	var none windowProc
	exe, err := os.Executable()
	if err != nil {
		return none, windowStep("executable", err)
	}
	args := append([]string{exe}, windowArgs...)
	args = append(args, "--ui-lang", string(Current().Locale))
	if crashLogPath != "" {
		args = append(args, "--crash-log", crashLogPath)
	}
	for i := range args {
		args[i] = windows.EscapeArg(args[i])
	}
	env, err := windowEnvironment()
	if err != nil {
		return none, err
	}
	system32, err := windows.GetSystemDirectory()
	if err != nil {
		return none, windowStep("GetSystemDirectory", err)
	}
	var exePtr, linePtr, dirPtr, desktopPtr *uint16
	for _, s := range []struct {
		to   **uint16
		text string
	}{{&exePtr, exe}, {&linePtr, strings.Join(args, " ")}, {&dirPtr, system32}, {&desktopPtr, `winsta0\default`}} {
		if *s.to, err = windows.UTF16PtrFromString(s.text); err != nil {
			return none, windowStep("command line", err)
		}
	}

	// The process's ends are closed here in every case: with a copy of its write end left open in the helper, no end
	// of the channel would ever be read.
	toChild, childIn, err := windowPipe(true)
	if err != nil {
		return none, err
	}
	defer windows.CloseHandle(childIn)
	fromChild, childOut, err := windowPipe(false)
	if err != nil {
		_ = windows.CloseHandle(toChild)
		return none, err
	}
	defer windows.CloseHandle(childOut)
	var job windows.Handle
	started := false
	defer func() {
		if started {
			return
		}
		_ = windows.CloseHandle(toChild)
		_ = windows.CloseHandle(fromChild)
		if job != 0 {
			_ = windows.CloseHandle(job)
		}
	}()

	if job, err = windows.CreateJobObject(nil, nil); err != nil {
		return none, windowStep("CreateJobObject", err)
	}
	limits := windows.JOBOBJECT_EXTENDED_LIMIT_INFORMATION{
		BasicLimitInformation: windows.JOBOBJECT_BASIC_LIMIT_INFORMATION{LimitFlags: windows.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE},
	}
	if r, _, err := procSetInformationJobObject.Call(uintptr(job), uintptr(windows.JobObjectExtendedLimitInformation),
		uintptr(unsafe.Pointer(&limits)), unsafe.Sizeof(limits)); r == 0 {
		return none, windowStep("SetInformationJobObject", err)
	}

	attrs, err := windows.NewProcThreadAttributeList(2)
	if err != nil {
		return none, windowStep("InitializeProcThreadAttributeList", err)
	}
	defer attrs.Delete()
	inherit := []windows.Handle{childIn, childOut}
	if err := attrs.Update(windows.PROC_THREAD_ATTRIBUTE_HANDLE_LIST, unsafe.Pointer(&inherit[0]),
		uintptr(len(inherit))*unsafe.Sizeof(inherit[0])); err != nil {
		return none, windowStep("UpdateProcThreadAttribute(handle list)", err)
	}
	jobs := []windows.Handle{job}
	if err := attrs.Update(procThreadAttributeJobList, unsafe.Pointer(&jobs[0]), unsafe.Sizeof(jobs[0])); err != nil {
		return none, windowStep("UpdateProcThreadAttribute(job list)", err)
	}

	si := windows.StartupInfoEx{ProcThreadAttributeList: attrs.List()}
	si.Cb = uint32(unsafe.Sizeof(si))
	si.Desktop = desktopPtr
	si.Flags = windows.STARTF_USESTDHANDLES | startfForceOffFeedback
	si.StdInput, si.StdOutput = childIn, childOut // no standard error: there is nothing to read it
	// Detached, not CREATE_NO_WINDOW: the exe is a console program, which would get a hidden console and its host.
	flags := uint32(windows.DETACHED_PROCESS | windows.EXTENDED_STARTUPINFO_PRESENT | windows.CREATE_UNICODE_ENVIRONMENT)
	var pi windows.ProcessInformation
	if err := windows.CreateProcess(exePtr, linePtr, nil, nil, true, flags, &env[0], dirPtr, &si.StartupInfo, &pi); err != nil {
		return none, windowStep("CreateProcess", err)
	}
	started = true
	_ = windows.CloseHandle(pi.Thread)

	c := &windowChild{pid: pi.ProcessId, proc: pi.Process, job: job, done: make(chan struct{})}
	windowPID.Store(c.pid)
	go c.wait()
	return windowProc{
		in:   os.NewFile(uintptr(fromChild), "from the window process"),
		out:  os.NewFile(uintptr(toChild), "to the window process"),
		kill: c.kill, done: c.done, exit: func() uint32 { return c.code },
		look: c.look, othersVisible: c.othersVisible, hung: c.hung,
	}, nil
}

// windowChild is a window process that was started.
type windowChild struct {
	pid  uint32
	done chan struct{} // closed once the process was seen to have ended
	code uint32        // its exit code, read after done

	// mu guards the handles, 0 once the process has ended. While proc is open its pid is no other process's, so a look
	// holds mu for reading.
	mu        sync.RWMutex
	proc, job windows.Handle
}

// wait sees the end of the process and closes its handles.
func (c *windowChild) wait() {
	if event, err := windows.WaitForSingleObject(c.proc, windows.INFINITE); err != nil || event != windows.WAIT_OBJECT_0 {
		return // not seen to have ended: what waits for that goes on waiting
	}
	_ = windows.GetExitCodeProcess(c.proc, &c.code)
	windowPID.CompareAndSwap(c.pid, 0)
	c.mu.Lock()
	_ = windows.CloseHandle(c.proc)
	_ = windows.CloseHandle(c.job)
	c.proc, c.job = 0, 0
	c.mu.Unlock()
	close(c.done)
}

// kill ends the job of the process. It does not wait, and may be called again.
func (c *windowChild) kill() {
	c.mu.RLock()
	defer c.mu.RUnlock()
	if c.job != 0 {
		_ = windows.TerminateJobObject(c.job, windowKilledExit)
	}
}

// window is the window with the handle h; false when there is none that belongs to the process. c.mu is held.
func (c *windowChild) window(h uint32) (win.HWND, bool) {
	hwnd := win.HWND(uintptr(int32(h))) // a window handle has 32 significant bits and is sign-extended
	var pid uint32
	return hwnd, c.proc != 0 && win.GetWindowThreadProcessId(hwnd, &pid) != 0 && pid == c.pid
}

// look reads a window of the process and the screens.
func (c *windowChild) look(h uint32) (standing, displays, bool) {
	c.mu.RLock()
	defer c.mu.RUnlock()
	hwnd, ok := c.window(h)
	if !ok {
		return standing{}, displays{}, false
	}
	return readStanding(hwnd), readDisplays(int(win.GetDpiForWindow(hwnd))), true
}

// hung reports whether Windows holds the thread of a window of the process for hung: it does not wait for input and
// has not looked for a message for 5 s.
func (c *windowChild) hung(h uint32) bool {
	c.mu.RLock()
	defer c.mu.RUnlock()
	hwnd, ok := c.window(h)
	if !ok {
		return false
	}
	r, _, _ := procIsHungAppWindow.Call(uintptr(hwnd))
	return r != 0
}

// popupClasses are what Windows puts up beside a window for a moment: a tooltip, as of a title bar button, and its
// shadow. Neither is a prompt, and how long one stays is the person's setting.
var popupClasses = []string{"tooltips_class32", "SysShadow"}

// isPopup reports whether h is of one of popupClasses.
func isPopup(h win.HWND) bool {
	var name [32]uint16
	n, err := win.GetClassName(h, &name[0], len(name))
	return err == nil && slices.Contains(popupClasses, windows.UTF16ToString(name[:n]))
}

// othersVisible reports whether a top-level window of the process other than except is visible, popups aside. When the
// windows cannot be listed it says yes: a prompt that may be there keeps remote input off.
func (c *windowChild) othersVisible(except uint32) bool {
	c.mu.RLock()
	defer c.mu.RUnlock()
	if c.proc == 0 {
		return false
	}
	all, err := topWindows()
	if err != nil {
		return true
	}
	return slices.ContainsFunc(all, func(hwnd win.HWND) bool {
		var pid uint32
		return uint32(hwnd) != except && win.GetWindowThreadProcessId(hwnd, &pid) != 0 && pid == c.pid &&
			win.IsWindowVisible(hwnd) && !isPopup(hwnd)
	})
}

var (
	topMu   sync.Mutex
	topList []win.HWND // filled by topCallback while topMu is held
	// topCallback is made once: syscall.NewCallback slots are never freed.
	topCallback = syscall.NewCallback(func(hwnd, _ uintptr) uintptr {
		topList = append(topList, win.HWND(hwnd))
		return 1
	})
)

// topWindows lists the top-level windows of the desktop of the calling thread.
func topWindows() ([]win.HWND, error) {
	topMu.Lock()
	defer topMu.Unlock()
	topList = topList[:0]
	err := windows.EnumWindows(topCallback, nil)
	return slices.Clone(topList), err
}
