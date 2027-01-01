// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"bufio"
	"bytes"
	"context"
	"fmt"
	"io"
	"os"
	"os/exec"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"
	"unsafe"

	"github.com/lxn/win"
	"golang.org/x/sys/windows"
)

// The indicator and the consent prompt of the installed service do not get the keyboard by a choice of Windows: not
// when the program in front ends, and not by a press on the indicator; a press on the prompt, and a request of the
// program in front, still reach them. One accepted limit: when one of them was the window in front right before the
// program that ends, Windows returns the keyboard to it in spite of its styles. Real windows and a real program that
// ends: a child process of the test. Like TestIndicatorPlaceOnWindows it needs the common controls v6 manifest, so CI
// runs it in the same step (docs/ci.md).
// No part of it may be skipped with t.Skip: the CI step fails on any skip.
//
// Every verdict in the log begins with one of these words:
//
//	DEFECT              our window got the keyboard, a style is missing, or a press or a key does not work
//	PRECONDITION        the scene could not be set: it says nothing about the defect, and fails all the same
//	UNEXPECTED          the keyboard is not where it has to be: the program before does not have it, or, where ours
//	                    was in front right before, it is neither back with ours nor left with the program before
//	KNOWN LIMIT         Windows returned the keyboard to our window, which was in front right before: not a failure
//	NOT REPRODUCED HERE the control window was not picked, so the same case of our windows proves nothing; a case
//	                    where Windows is known to pick it is a PRECONDITION instead
//	NOT CHECKED         no injected input
//	PROBE               an observation, never a failure
//	FOCUS EVIDENCE      the summary of the cases of a program that ends

const (
	focusProgramEnv = "IT_SUPPORT_TEST_FOCUS_PROGRAM" // set: this process is a program of the test
	focusPlaceEnv   = "IT_SUPPORT_TEST_FOCUS_AT"      // where its window goes: "x,y"
	focusTopmostEnv = "IT_SUPPORT_TEST_FOCUS_TOPMOST" // "1": its window is a topmost one

	// what the test tells its program, posted to the program's own window
	focusMsgFront    = win.WM_APP + 101
	focusMsgMinimize = win.WM_APP + 102
	focusMsgRestore  = win.WM_APP + 103
	focusMsgClose    = win.WM_APP + 104

	focusMANoActivate = 3 // MA_NOACTIVATE
	focusButtonID     = 101
	focusLimit        = 5 * time.Minute // after this no further part starts
	focusCloaked      = 14              // DWMWA_CLOAKED
)

var (
	procFocusWindowFromPoint     = modUser32.NewProc("WindowFromPoint")
	procFocusGetWindowTextW      = modUser32.NewProc("GetWindowTextW")
	procFocusSetForegroundWindow = modUser32.NewProc("SetForegroundWindow")
	procFocusShowWindowAsync     = modUser32.NewProc("ShowWindowAsync")
	procFocusDwmGetAttribute     = windows.NewLazySystemDLL("dwmapi.dll").NewProc("DwmGetWindowAttribute")
)

// ---- the program in a child process ----

func focusSay(format string, a ...any) { fmt.Fprintf(os.Stdout, format+"\n", a...) }

// focusLoopMsg is the message loop's MSG. A package variable: GetMessage gets its address as a uintptr and keeps it
// while it runs window procedures, and the runtime does not update a uintptr when a procedure grows the stack and moves
// what is on it. A message on the stack would be written to the old place and lost.
var focusLoopMsg win.MSG

// focusLoop pumps the messages of the child program's window until WM_QUIT or an error.
func focusLoop() {
	for win.GetMessage(&focusLoopMsg, 0, 0, 0) > 0 {
		win.TranslateMessage(&focusLoopMsg)
		win.DispatchMessage(&focusLoopMsg)
	}
}

var focusProgramProc = syscall.NewCallback(func(h, msg, wp, lp uintptr) uintptr {
	hwnd := win.HWND(h)
	switch uint32(msg) {
	case win.WM_KEYDOWN:
		focusSay("key %d", wp)
	case win.WM_LBUTTONDOWN:
		focusSay("button")
		win.SetCapture(hwnd) // as a button or a text field does: the release is its own wherever it comes
	case win.WM_LBUTTONUP:
		focusSay("up")
		win.ReleaseCapture()
	case win.WM_ACTIVATE:
		focusSay("active %d", min(1, int(win.LOWORD(uint32(wp)))))
	case focusMsgFront:
		ret, _, err := procFocusSetForegroundWindow.Call(wp)
		focusSay("front %#x %d %d", wp, ret, callErrno(err))
		return 0
	case focusMsgMinimize:
		win.ShowWindow(hwnd, win.SW_SHOWMINNOACTIVE)
		return 0
	case focusMsgRestore:
		win.ShowWindow(hwnd, win.SW_SHOWNOACTIVATE)
		return 0
	case focusMsgClose, win.WM_CLOSE:
		win.DestroyWindow(hwnd)
		return 0
	case win.WM_DESTROY:
		win.PostQuitMessage(0)
		return 0
	}
	return win.DefWindowProc(hwnd, uint32(msg), wp, lp)
})

func focusClass(name string, proc uintptr) (*uint16, error) {
	class := syscall.StringToUTF16Ptr(name)
	wc := win.WNDCLASSEX{
		LpfnWndProc:   proc,
		HInstance:     win.GetModuleHandle(nil),
		HCursor:       win.LoadCursor(0, win.MAKEINTRESOURCE(win.IDC_ARROW)),
		HbrBackground: win.HBRUSH(win.COLOR_WINDOW + 1),
		LpszClassName: class,
	}
	wc.CbSize = uint32(unsafe.Sizeof(wc))
	if win.RegisterClassEx(&wc) == 0 {
		return nil, fmt.Errorf("RegisterClassEx %s: error %d", name, win.GetLastError())
	}
	return class, nil
}

// runFocusProgram is an ordinary program with one window. It says on stdout what reaches it and does what stdin
// says; at the end of stdin it closes, so that a test that died leaves no program.
func runFocusProgram(t *testing.T, name string) {
	runtime.LockOSThread()
	var x, y int
	if _, err := fmt.Sscanf(os.Getenv(focusPlaceEnv), "%d,%d", &x, &y); err != nil {
		t.Fatalf("%s: %v", focusPlaceEnv, err)
	}
	class, err := focusClass("it-support-focus-program", focusProgramProc)
	if err != nil {
		t.Fatal(err)
	}
	var ex uint32
	if os.Getenv(focusTopmostEnv) == "1" {
		ex = win.WS_EX_TOPMOST
	}
	h := win.CreateWindowEx(ex, class, syscall.StringToUTF16Ptr("it-support test program "+name), win.WS_OVERLAPPEDWINDOW,
		int32(x), int32(y), 260, 200, 0, 0, win.GetModuleHandle(nil), nil)
	if h == 0 {
		t.Fatalf("CreateWindowEx: error %d", win.GetLastError())
	}
	win.ShowWindow(h, win.SW_SHOWNORMAL)
	focusSay("window %d", h)
	go func() {
		codes := map[string]uint32{"front": focusMsgFront, "minimize": focusMsgMinimize,
			"restore": focusMsgRestore, "close": focusMsgClose}
		s := bufio.NewScanner(os.Stdin)
		for s.Scan() {
			f := strings.Fields(s.Text())
			if len(f) == 0 {
				continue
			}
			var arg uint64
			if len(f) > 1 {
				arg, _ = strconv.ParseUint(f[1], 10, 64)
			}
			if code, ok := codes[f[0]]; ok {
				win.PostMessage(h, code, uintptr(arg), 0)
			}
		}
		win.PostMessage(h, focusMsgClose, 0, 0)
	}()
	focusLoop()
}

// focusProgram is a child process as the test sees it.
type focusProgram struct {
	name   string
	cmd    *exec.Cmd
	in     io.WriteCloser
	h      win.HWND
	exited chan struct{} // closed once Wait has returned
	stderr bytes.Buffer  // read only after exited

	mu    sync.Mutex
	lines []string
}

func (p *focusProgram) alive() bool {
	if p == nil {
		return false
	}
	return !p.gone(0)
}

func (p *focusProgram) gone(d time.Duration) bool {
	select {
	case <-p.exited:
		return true
	default:
	}
	select {
	case <-p.exited:
		return true
	case <-time.After(d):
		return false
	}
}

func (p *focusProgram) mark() int {
	p.mu.Lock()
	defer p.mu.Unlock()
	return len(p.lines)
}

// waitLine waits for a line that begins with prefix among those said since mark.
func (p *focusProgram) waitLine(mark int, prefix string, d time.Duration) (line string, ok bool) {
	ok = waitFor(d, func() bool {
		p.mu.Lock()
		defer p.mu.Unlock()
		for _, l := range p.lines[mark:] {
			if strings.HasPrefix(l, prefix) {
				line = l
				return true
			}
		}
		return false
	})
	return line, ok
}

func (p *focusProgram) send(t *testing.T, line string) {
	t.Helper()
	if _, err := fmt.Fprintln(p.in, line); err != nil {
		t.Logf("%s cannot be told %q: %v", p.name, line, err)
	}
}

// stop ends the program by its own handle and waits for it.
func (p *focusProgram) stop(t *testing.T) {
	t.Helper()
	if !p.alive() {
		return
	}
	_ = p.cmd.Process.Kill() // it may have ended just now
	if !p.gone(10 * time.Second) {
		t.Errorf("PRECONDITION: the program %s (pid %d) does not end", p.name, p.cmd.Process.Pid)
	}
}

// ---- plain windows of the test on the window thread of the service ----

// focusAsk is one WM_MOUSEACTIVATE as a plain window got and answered it.
type focusAsk struct {
	mouse  uint16 // the message of the press, HIWORD(lParam)
	answer uintptr
}

type focusPlain struct {
	h, static, button win.HWND

	mu           sync.Mutex
	frontOnPress bool // WM_MOUSEACTIVATE calls SetForegroundWindow
	moveOnPress  bool // a press on the title bar goes straight to the move command, not through DefWindowProc
	asked        []focusAsk
	clicks       int // BN_CLICKED of the button
}

func (w *focusPlain) reset() {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.asked, w.clicks = nil, 0
}

func (w *focusPlain) got() (asked []focusAsk, clicks int) {
	w.mu.Lock()
	defer w.mu.Unlock()
	return slices.Clone(w.asked), w.clicks
}

var focusPlains sync.Map // win.HWND -> *focusPlain

// focusPlainProc never posts a quit message: the thread it runs on is the service's.
var focusPlainProc = syscall.NewCallback(func(h, msg, wp, lp uintptr) uintptr {
	hwnd := win.HWND(h)
	v, ok := focusPlains.Load(hwnd)
	if !ok {
		return win.DefWindowProc(hwnd, uint32(msg), wp, lp)
	}
	w := v.(*focusPlain)
	switch uint32(msg) {
	case win.WM_MOUSEACTIVATE:
		w.mu.Lock()
		front := w.frontOnPress
		w.mu.Unlock()
		var answer uintptr
		if front && win.SetForegroundWindow(hwnd) {
			answer = focusMANoActivate
		} else {
			answer = win.DefWindowProc(hwnd, uint32(msg), wp, lp)
		}
		w.mu.Lock()
		w.asked = append(w.asked, focusAsk{win.HIWORD(uint32(lp)), answer})
		w.mu.Unlock()
		return answer
	case win.WM_NCLBUTTONDOWN:
		w.mu.Lock()
		move := w.moveOnPress
		w.mu.Unlock()
		if move && wp == win.HTCAPTION {
			return win.SendMessage(hwnd, win.WM_SYSCOMMAND, win.SC_MOVE|win.HTCAPTION, lp)
		}
	case win.WM_COMMAND:
		if win.LOWORD(uint32(wp)) == focusButtonID && win.HIWORD(uint32(wp)) == win.BN_CLICKED {
			w.mu.Lock()
			w.clicks++
			w.mu.Unlock()
		}
	}
	return win.DefWindowProc(hwnd, uint32(msg), wp, lp)
})

var focusPlainClass = sync.OnceValues(func() (*uint16, error) {
	return focusClass("it-support-focus-plain", focusPlainProc)
})

// ---- what the test reads ----

// focusWindowAt is the window at a point of the screen. win.WindowFromPoint loses the Y coordinate on amd64: a
// POINT is one argument.
func focusWindowAt(x, y int) win.HWND {
	h, _, _ := procFocusWindowFromPoint.Call(uintptr(uint64(uint32(int32(x))) | uint64(uint32(int32(y)))<<32))
	return win.HWND(h)
}

func focusRootAt(x, y int) win.HWND { return win.GetAncestor(focusWindowAt(x, y), win.GA_ROOT) }

func focusClientMiddle(h win.HWND) (int, int) {
	var r win.RECT
	win.GetClientRect(h, &r)
	var origin win.POINT
	win.ClientToScreen(h, &origin)
	return int(origin.X) + int(r.Right)/2, int(origin.Y) + int(r.Bottom)/2
}

// marginOf is a point of the client area of a window at the top left, beside everything that is in it.
func marginOf(h win.HWND) (int, int) {
	var origin win.POINT
	win.ClientToScreen(h, &origin)
	dpi := int(win.GetDpiForWindow(h))
	return int(origin.X) + 3*dpi/96, int(origin.Y) + 2*dpi/96
}

// holdsFront reports whether h is in front for 300 ms in a row, within d.
func holdsFront(h win.HWND, d time.Duration) bool {
	var since time.Time
	return waitFor(d, func() bool {
		if win.GetForegroundWindow() != h {
			since = time.Time{}
			return false
		}
		if since.IsZero() {
			since = time.Now()
		}
		return time.Since(since) >= 300*time.Millisecond
	})
}

// focusOf is the active and the focused window of the thread of h.
func focusOf(t *testing.T, h win.HWND) guiThreadInfo {
	t.Helper()
	info := guiThreadInfo{size: uint32(unsafe.Sizeof(guiThreadInfo{}))}
	tid := win.GetWindowThreadProcessId(h, nil)
	if ok, _, err := procGetGUIThreadInfo.Call(uintptr(tid), uintptr(unsafe.Pointer(&info))); ok == 0 {
		t.Fatalf("PRECONDITION: GetGUIThreadInfo of %#x: %v", h, err)
	}
	return info
}

// focusDescendants are the child windows of h, at any depth, of the class.
func focusDescendants(h win.HWND, class string) []win.HWND {
	var out []win.HWND
	for c := win.GetWindow(h, win.GW_CHILD); c != 0; c = win.GetWindow(c, win.GW_HWNDNEXT) {
		var name [64]uint16
		win.GetClassName(c, &name[0], len(name))
		if strings.EqualFold(windows.UTF16ToString(name[:]), class) {
			out = append(out, c)
		}
		out = append(out, focusDescendants(c, class)...)
	}
	return out
}

// ---- the rig ----

// focusCell is one way a program ends.
type focusCell struct {
	name      string
	killed    bool
	minimized bool // the program before is minimized: no ordinary window is left to pick
	topmost   bool // the program that ends has a topmost window, as ours are: ours is the next one below it
	history   bool // ours was in front right before the program that ends
	clicked   bool // ours was clicked right before the program that ends began
	picked    bool // Windows is known to pick the control window here: one that is not picked fails the case
}

var focusCells = [...]focusCell{
	{name: "killed, the program before is open", killed: true},
	{name: "closed, the program before is open"},
	{name: "killed, the program before is minimized", killed: true, minimized: true, picked: true},
	{name: "closed, the program before is minimized", minimized: true, picked: true},
	{name: "topmost, killed, the program before is open", killed: true, topmost: true},
	{name: "topmost, closed, the program before is open", topmost: true},
	{name: "closed, ours was in front before it", history: true},
	{name: "topmost, killed, ours was in front before it", killed: true, topmost: true, history: true, picked: true},
	{name: "topmost, closed, ours was in front before it", topmost: true, history: true, picked: true},
	{name: "topmost, killed, ours was clicked before it", killed: true, topmost: true, clicked: true, picked: true},
}

var focusSubjects = []string{"control", "new styles", "indicator", "prompt"}

type focusRig struct {
	placeRig
	started  time.Time
	injected bool // the runner takes injected input

	before             *focusProgram
	programs           []*focusProgram
	beforeAt, activeAt pxRect

	names    map[win.HWND]string
	aside    []win.HWND          // windows of other programs that the test minimized
	clicked  win.POINT           // where the last press of click was
	evidence map[string][]string // of each subject, by cell: taken, left, no scene
}

func (r *focusRig) describe(h win.HWND) string {
	if h == 0 {
		return "no window"
	}
	if name, ok := r.names[h]; ok {
		return fmt.Sprintf("%s (%#x)", name, h)
	}
	var pid uint32
	win.GetWindowThreadProcessId(h, &pid)
	var class, title [128]uint16
	win.GetClassName(h, &class[0], len(class))
	// Of our own process it would send a message to the window thread.
	if pid != uint32(os.Getpid()) {
		procFocusGetWindowTextW.Call(uintptr(h), uintptr(unsafe.Pointer(&title[0])), uintptr(len(title)))
	}
	return fmt.Sprintf("%#x class %q title %q pid %d (ours %d)", h, windows.UTF16ToString(class[:]),
		windows.UTF16ToString(title[:]), pid, os.Getpid())
}

func (r *focusRig) inFront() string { return r.describe(win.GetForegroundWindow()) }

// onDesk are the windows on screen from the top down: visible, not minimized, not cloaked, not empty.
func onDesk() (out []win.HWND) {
	h := win.GetWindow(win.GetDesktopWindow(), win.GW_CHILD)
	for i := 0; h != 0 && i < 5000; i++ {
		var cloaked uint32
		procFocusDwmGetAttribute.Call(uintptr(h), focusCloaked, uintptr(unsafe.Pointer(&cloaked)), unsafe.Sizeof(cloaked))
		if r := rectOfWindow(h); win.IsWindowVisible(h) && !win.IsIconic(h) && cloaked == 0 && r.R > r.L && r.B > r.T {
			out = append(out, h)
		}
		h = win.GetWindow(h, win.GW_HWNDNEXT)
	}
	return out
}

// clearDesk minimizes the ordinary windows of other programs, such as the runner's console: Windows would pick them
// when a program ends, and they cover the programs of the test. The shell's own windows stay, and so does a window
// with an owner on screen: it goes with its owner. The end of the test restores them.
func (r *focusRig) clearDesk(t *testing.T) {
	t.Helper()
	for _, h := range onDesk() {
		var pid uint32
		win.GetWindowThreadProcessId(h, &pid)
		var name [64]uint16
		win.GetClassName(h, &name[0], len(name))
		class, ex := windows.UTF16ToString(name[:]), uint32(win.GetWindowLong(h, win.GWL_EXSTYLE))
		if _, ours := r.names[h]; ours || pid == uint32(os.Getpid()) || win.IsWindowVisible(win.GetWindow(h, win.GW_OWNER)) ||
			ex&(win.WS_EX_TOOLWINDOW|win.WS_EX_NOACTIVATE) != 0 ||
			slices.Contains([]string{"Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Progman", "WorkerW"}, class) {
			continue
		}
		procFocusShowWindowAsync.Call(uintptr(h), win.SW_SHOWMINNOACTIVE)
		gone := waitFor(3*time.Second, func() bool { return win.IsIconic(h) || !win.IsWindowVisible(h) })
		t.Logf("a window of another program is put aside: %s; minimized: %v", r.describe(h), gone)
		if !slices.Contains(r.aside, h) {
			r.aside = append(r.aside, h)
		}
	}
}

func (r *focusRig) restoreDesk(t *testing.T) {
	t.Helper()
	for _, h := range r.aside {
		procFocusShowWindowAsync.Call(uintptr(h), win.SW_SHOWNOACTIVATE)
		back := waitFor(3*time.Second, func() bool { return !win.IsIconic(h) })
		t.Logf("a window of another program is put back: %s; restored: %v", r.describe(h), back)
	}
	r.aside = nil
}

// logDesk says what is on screen, from the top down.
func (r *focusRig) logDesk(t *testing.T) {
	t.Helper()
	var said []string
	for _, h := range onDesk() {
		top := ""
		if uint32(win.GetWindowLong(h, win.GWL_EXSTYLE))&win.WS_EX_TOPMOST != 0 {
			top = "topmost "
		}
		said = append(said, top+r.describe(h))
	}
	t.Logf("on screen, from the top down: %s", strings.Join(said, " | "))
}

// uncover puts the window of a program above the other ordinary windows, without activating it.
func (r *focusRig) uncover(h win.HWND) {
	for _, after := range []win.HWND{win.HWND_TOPMOST, win.HWND_NOTOPMOST} {
		win.SetWindowPos(h, after, 0, 0, 0, 0, win.SWP_NOMOVE|win.SWP_NOSIZE|win.SWP_NOACTIVATE)
	}
}

// start runs a program and waits for its window.
func (r *focusRig) start(t *testing.T, name string, at pxRect, topmost bool) *focusProgram {
	t.Helper()
	exe, err := os.Executable()
	if err != nil {
		t.Fatalf("PRECONDITION: %v", err)
	}
	p := &focusProgram{name: name, exited: make(chan struct{})}
	p.cmd = exec.Command(exe, "-test.run=^TestHelperWindowsLeaveTheKeyboard$", "-test.timeout=7m")
	p.cmd.Env = append(os.Environ(), focusProgramEnv+"="+name, fmt.Sprintf("%s=%d,%d", focusPlaceEnv, at.L, at.T))
	if topmost {
		p.cmd.Env = append(p.cmd.Env, focusTopmostEnv+"=1")
	}
	p.cmd.Stderr = &p.stderr // not os.Stderr: an inherited handle keeps go test waiting
	p.cmd.WaitDelay = 5 * time.Second
	if p.in, err = p.cmd.StdinPipe(); err != nil {
		t.Fatalf("PRECONDITION: %v", err)
	}
	out, err := p.cmd.StdoutPipe()
	if err != nil {
		t.Fatalf("PRECONDITION: %v", err)
	}
	if err := p.cmd.Start(); err != nil {
		t.Fatalf("PRECONDITION: the program %s does not start: %v", name, err)
	}
	r.programs = append(r.programs, p) // ended when the test ends, whatever happens
	go func() {
		s := bufio.NewScanner(out)
		for s.Scan() {
			p.mu.Lock()
			p.lines = append(p.lines, s.Text())
			p.mu.Unlock()
		}
		_, _ = io.Copy(io.Discard, out)
		_ = p.cmd.Wait() // only here; the pipe is read to its end first
		close(p.exited)
	}()
	line, ok := p.waitLine(0, "window ", 15*time.Second)
	var h uint64
	if ok {
		h, err = strconv.ParseUint(strings.TrimPrefix(line, "window "), 10, 64)
	}
	if !ok || err != nil {
		p.stop(t)
		var said string
		if p.gone(0) {
			said = p.stderr.String()
		}
		p.mu.Lock()
		defer p.mu.Unlock()
		t.Fatalf("PRECONDITION: the program %s shows no window (%q, %v): %q %q", name, line, err, p.lines, said)
	}
	p.h = win.HWND(h)
	r.names[p.h] = "program " + name
	return p
}

// canInject reports whether an injected move reaches the cursor.
func (r *focusRig) canInject(t *testing.T) bool {
	t.Helper()
	r.cursorHome()
	home := cursorNow()
	x, y := int(home.X)+17, int(home.Y)+11
	r.cursorTo(t, x, y)
	return waitFor(time.Second, func() bool {
		c := cursorNow()
		return max(int(c.X)-x, x-int(c.X)) <= 1 && max(int(c.Y)-y, y-int(c.Y)) <= 1
	})
}

// pressAt puts the left button down at x,y, where want has to be under the pointer.
func (r *focusRig) pressAt(t *testing.T, x, y int, want win.HWND) {
	t.Helper()
	// a second press at the same place inside the double click time would be a double click
	if max(x-int(r.clicked.X), int(r.clicked.X)-x) <= 8 && max(y-int(r.clicked.Y), int(r.clicked.Y)-y) <= 8 {
		ms, _, _ := procGetDoubleClickTime.Call()
		time.Sleep(time.Until(r.released.Add(time.Duration(ms+100) * time.Millisecond)))
	}
	r.cursorTo(t, x, y)
	time.Sleep(50 * time.Millisecond)
	if got := focusRootAt(x, y); got != want {
		t.Fatalf("PRECONDITION: under the pointer at %d,%d is %s, not %s", x, y, r.describe(got), r.describe(want))
	}
	r.clicked = win.POINT{X: int32(x), Y: int32(y)}
	r.down = true
	if err := r.mouseButton("left", true); err != nil {
		t.Fatalf("PRECONDITION: injected press: %v (error %d)", err, win.GetLastError())
	}
}

func (r *focusRig) click(t *testing.T, x, y int, want win.HWND) {
	t.Helper()
	r.pressAt(t, x, y, want)
	time.Sleep(50 * time.Millisecond)
	r.release(t)
}

// rightClick presses and releases the right button at x,y, where want has to be under the pointer.
func (r *focusRig) rightClick(t *testing.T, x, y int, want win.HWND) {
	t.Helper()
	r.clickButton(t, "right", x, y, want)
}

// clickButton presses and releases a button at x,y, where want has to be under the pointer.
func (r *focusRig) clickButton(t *testing.T, button string, x, y int, want win.HWND) {
	t.Helper()
	r.cursorTo(t, x, y)
	time.Sleep(50 * time.Millisecond)
	if got := focusRootAt(x, y); got != want {
		t.Fatalf("PRECONDITION: under the pointer at %d,%d is %s, not %s", x, y, r.describe(got), r.describe(want))
	}
	for _, down := range []bool{true, false} {
		if err := r.mouseButton(button, down); err != nil {
			t.Fatalf("PRECONDITION: injected %s button down=%v: %v", button, down, err)
		}
		time.Sleep(50 * time.Millisecond)
	}
}

// front brings a program to the front as a person does, by a click; else by its own request after a press of Alt.
func (r *focusRig) front(t *testing.T, p *focusProgram) {
	t.Helper()
	if win.GetForegroundWindow() == p.h && holdsFront(p.h, 500*time.Millisecond) {
		return
	}
	if r.injected {
		x, y := focusClientMiddle(p.h)
		under := focusRootAt(x, y)
		if under != p.h {
			t.Logf("%s is covered at %d,%d by %s: it is put above", r.describe(p.h), x, y, r.describe(under))
			r.uncover(p.h)
			waitFor(time.Second, func() bool { under = focusRootAt(x, y); return under == p.h })
		}
		if under == p.h {
			r.click(t, x, y, p.h)
			if holdsFront(p.h, time.Second) {
				t.Logf("%s is in front by a click", r.describe(p.h))
				return
			}
			t.Logf("a click leaves in front: %s", r.inFront())
		} else {
			t.Logf("%s cannot be clicked: at %d,%d is %s", r.describe(p.h), x, y, r.describe(under))
		}
		for _, down := range []bool{true, false} {
			if err := r.vkey(win.VK_MENU, down); err != nil {
				t.Log(err)
			}
		}
	}
	mark := p.mark()
	p.send(t, fmt.Sprintf("front %d", p.h))
	line, _ := p.waitLine(mark, "front ", 3*time.Second)
	if holdsFront(p.h, time.Second) {
		t.Logf("%s is in front by its own request (%q)", r.describe(p.h), line)
		return
	}
	t.Fatalf("PRECONDITION: cannot bring %s to the front (%q); in front: %s", r.describe(p.h), line, r.inFront())
}

// handOver lets the program in front ask for h with SetForegroundWindow; true: h has the keyboard then.
func (r *focusRig) handOver(t *testing.T, h win.HWND) bool {
	t.Helper()
	if win.GetForegroundWindow() != r.before.h {
		t.Fatalf("PRECONDITION: the program before is to ask, and in front is %s", r.inFront())
	}
	mark := r.before.mark()
	r.before.send(t, fmt.Sprintf("front %d", h))
	line, ok := r.before.waitLine(mark, "front ", 3*time.Second)
	if !ok {
		t.Fatalf("PRECONDITION: the program before does not say that it asked for %s", r.describe(h))
	}
	got := holdsFront(h, 2*time.Second)
	t.Logf("the program before asked for %s: %q (window, result, error); in front: %s", r.describe(h), line, r.inFront())
	return got
}

// stillBefore wants the program before to have the keyboard.
func (r *focusRig) stillBefore(t *testing.T, when string) {
	t.Helper()
	if !holdsFront(r.before.h, time.Second) {
		t.Errorf("DEFECT: %s: the keyboard went from the program before to %s", when, r.inFront())
	}
}

// key sends one key, only while want is in front.
func (r *focusRig) key(t *testing.T, want win.HWND, vk uint16) {
	t.Helper()
	if win.GetForegroundWindow() != want {
		t.Fatalf("PRECONDITION: no key is sent: in front is %s, not %s", r.inFront(), r.describe(want))
	}
	for _, down := range []bool{true, false} {
		if err := r.vkey(vk, down); err != nil {
			t.Fatalf("PRECONDITION: injected key %d: %v", vk, err)
		}
	}
}

// trail records every change of the foreground window until stop, which waits until it has been steady for 400 ms
// (at most 3 s) and gives the windows that were in front, the first and the last one included.
func (r *focusRig) trail(t *testing.T) (stop func() []win.HWND) {
	type step struct {
		at time.Duration
		h  win.HWND
	}
	ask, out := make(chan struct{}), make(chan []step, 1)
	start := time.Now()
	steps := []step{{0, win.GetForegroundWindow()}}
	go func() {
		tick := time.NewTicker(2 * time.Millisecond)
		defer tick.Stop()
		changed := start
		var asked time.Time
		stopping := ask
		for {
			select {
			case <-stopping:
				asked, stopping = time.Now(), nil
			case <-tick.C:
			}
			h := win.GetForegroundWindow()
			if h != steps[len(steps)-1].h {
				changed = time.Now()
				steps = append(steps, step{changed.Sub(start), h})
			}
			if asked.IsZero() {
				continue
			}
			since := asked
			if changed.After(since) {
				since = changed
			}
			if (h != 0 && time.Since(since) >= 400*time.Millisecond) || time.Since(asked) >= 3*time.Second {
				out <- steps
				return
			}
		}
	}()
	once := sync.OnceValue(func() []win.HWND {
		close(ask)
		var seen []win.HWND
		var said []string
		for _, s := range <-out {
			seen = append(seen, s.h)
			said = append(said, fmt.Sprintf("%d ms %s", s.at.Milliseconds(), r.describe(s.h)))
		}
		t.Logf("foreground: %s", strings.Join(said, " -> "))
		return seen
	})
	t.Cleanup(func() { once() })
	return once
}

// passedOver wants subject never to have been in front, and the program before to be there at the end.
func (r *focusRig) passedOver(t *testing.T, what string, subject win.HWND, seen []win.HWND) {
	t.Helper()
	switch last := seen[len(seen)-1]; {
	case slices.Contains(seen, subject):
		t.Errorf("DEFECT: %s: %s got the keyboard", what, r.describe(subject))
	case last != r.before.h:
		t.Errorf("UNEXPECTED: %s: in front is %s, not the program before", what, r.describe(last))
	}
}

func (r *focusRig) restoreBefore(t *testing.T) {
	t.Helper()
	if !r.before.alive() || !win.IsIconic(r.before.h) {
		return
	}
	r.before.send(t, "restore")
	if !waitFor(3*time.Second, func() bool { return !win.IsIconic(r.before.h) }) {
		r.before.stop(t) // the next part starts another one
	}
}

// frontBefore reads a trail. prior is the window that was in front right before h came there for the first time; 0:
// there is no such reading. back says that ours was in front at any moment after that arrival.
func frontBefore(seen []win.HWND, h, ours win.HWND) (prior win.HWND, back bool) {
	arrived := slices.Index(seen, h)
	if arrived < 0 {
		return 0, false
	}
	for _, w := range seen[:arrived] {
		if w != 0 { // 0: between two windows
			prior = w
		}
	}
	return prior, slices.Contains(seen[arrived:], ours)
}

// putsInFront says that the case puts the window of subject in front on purpose, right before the program that ends.
// A click does that to the prompt, not to the indicator.
func (c focusCell) putsInFront(subject string) bool {
	return c.history || (c.clicked && subject == "prompt")
}

// afterLast splits a trail at the last reading of h; found is false when h is not in it.
func afterLast(seen []win.HWND, h win.HWND) (before, after []win.HWND, found bool) {
	for i := len(seen) - 1; i >= 0; i-- {
		if seen[i] == h {
			return seen[:i], seen[i+1:], true
		}
	}
	return nil, nil, false
}

// ends shows the window of subject, h, and lets the active program end while it is up. taken says that h was in front
// at any moment after the active program was there for the last time, prior is the window that was in front right
// before the active program came, last what is in front at the end. The foreground is read from before h is shown. A
// window of the service, the indicator or the prompt, fails the case when it is in front before the test puts it
// there, or while the active program is up; so it does when the scene fails after that.
func (r *focusRig) ends(t *testing.T, subject string, c focusCell, show func() win.HWND) (h win.HWND, taken bool, prior, last win.HWND) {
	t.Helper()
	ours := func(when string) {
		t.Helper()
		if subject == "indicator" || subject == "prompt" {
			t.Errorf("DEFECT: the %s got the keyboard %s (%s)", subject, when, c.name)
		} else {
			t.Logf("the %s window got the keyboard %s (%s)", subject, when, c.name)
		}
	}
	lead := r.trail(t)
	h = show()
	var activeH win.HWND // 0: not started yet
	put := false         // the test put h in front during lead
	// judgeLead gives the verdict on lead, once: at its place below, or when a failed precondition ends the case.
	judgeLead := sync.OnceValue(func() []win.HWND {
		t.Helper()
		seen := lead()
		back := false
		if activeH != 0 {
			prior, back = frontBefore(seen, activeH, h)
		}
		switch {
		case back:
			ours("while the active program was up")
		case h != 0 && !put && slices.Contains(seen, h): // 0: show failed
			ours("before the active program was in front")
		}
		return seen
	})
	defer func() { judgeLead() }()
	r.front(t, r.before)
	if c.putsInFront(subject) {
		early := lead
		lead = r.trail(t) // before the first trail stops: no gap between the two, each polls every 2 ms
		if slices.Contains(early(), h) {
			ours("before the test put it in front")
		}
		put = true
	}
	if c.history && !r.handOver(t, h) {
		t.Fatalf("PRECONDITION: %s cannot be made active; in front: %s", r.describe(h), r.inFront())
	}
	if c.clicked {
		x, y := marginOf(h)
		r.click(t, x, y, h)
		time.Sleep(300 * time.Millisecond)
		t.Logf("after a click on %s in front is %s", r.describe(h), r.inFront())
	}
	// the active program may take the front as soon as it shows its window
	active := r.start(t, "active", r.activeAt, c.topmost)
	activeH = active.h
	defer func() {
		judgeLead() // while the active program is still up
		active.stop(t)
	}()
	s, a, b := rectOfWindow(h), rectOfWindow(active.h), rectOfWindow(r.before.h)
	if s.overlaps(a) || s.overlaps(b) || a.overlaps(b) {
		t.Fatalf("PRECONDITION: the windows overlap: ours %v, active %v, before %v", s, a, b)
	}
	r.front(t, active)
	if c.minimized {
		r.before.send(t, "minimize")
		defer r.restoreBefore(t)
		if !waitFor(3*time.Second, func() bool { return win.IsIconic(r.before.h) }) {
			t.Fatal("PRECONDITION: the program before does not minimize")
		}
	}
	held, holder := holdsFront(active.h, time.Second), r.inFront()
	if top := uint32(win.GetWindowLong(active.h, win.GWL_EXSTYLE))&win.WS_EX_TOPMOST != 0; top != c.topmost {
		t.Fatalf("PRECONDITION: the active program has a topmost window: %v, want %v", top, c.topmost)
	}
	r.logDesk(t)
	stop := r.trail(t) // before the lead trail stops: no gap between the two, each polls every 2 ms
	seen := judgeLead()
	if !held {
		t.Fatalf("PRECONDITION: the active program is not in front before its end, but %s", holder)
	}
	if now := seen[len(seen)-1]; now != active.h {
		t.Fatalf("PRECONDITION: the active program is not in front right before its end, but %s", r.describe(now))
	}
	if c.killed {
		if err := active.cmd.Process.Kill(); err != nil {
			t.Fatalf("PRECONDITION: the active program cannot be killed: %v", err)
		}
	} else {
		active.send(t, "close")
	}
	ended := active.gone(5 * time.Second)
	seen = stop()
	up, after, found := afterLast(seen, active.h)
	switch {
	case slices.Contains(up, h):
		ours("while the active program was up, right before its end")
	case !found && !put && slices.Contains(seen, h):
		ours("around the end of the active program")
	}
	switch {
	case !ended:
		t.Fatal("PRECONDITION: the active program does not end")
	case !found:
		t.Fatal("PRECONDITION: no reading of the active program in front right before its end")
	case len(after) == 0:
		t.Fatal("PRECONDITION: no reading of the window in front after the end of the active program")
	}
	return h, slices.Contains(after, h), prior, after[len(after)-1]
}

func (r *focusRig) record(subject string, cell int, taken bool) {
	r.evidence[subject][cell] = map[bool]string{true: "taken", false: "left"}[taken]
}

// judge is the verdict of one cell for h, a window of the service; prior was in front right before the program that
// ended.
func (r *focusRig) judge(t *testing.T, subject string, h win.HWND, cell int, taken bool, prior, last win.HWND) {
	t.Helper()
	r.record(subject, cell, taken)
	c := focusCells[cell]
	if c.putsInFront(subject) {
		r.judgeReturn(t, subject, h, c, taken, prior, last)
		return
	}
	var pid uint32
	if last != 0 {
		win.GetWindowThreadProcessId(last, &pid)
	}
	switch {
	case taken:
		t.Errorf("DEFECT: the %s got the keyboard when the program ended (%s)", subject, c.name)
	case !c.minimized && last != r.before.h:
		t.Errorf("UNEXPECTED: in front is %s, not the program before", r.describe(last))
	case pid == uint32(os.Getpid()):
		t.Errorf("UNEXPECTED: in front is %s, a window of the test's own process", r.describe(last))
	default:
		t.Logf("the %s was passed over (%s); in front: %s", subject, c.name, r.describe(last))
		if r.evidence["control"][cell] != "taken" {
			t.Logf("NOT REPRODUCED HERE: the control window was not picked in this case (%s), so it proves nothing about the %s",
				c.name, subject)
		}
	}
}

// judgeReturn is the verdict where h was to be in front right before the program that ended. Windows then returns
// the keyboard to it in spite of the styles: the accepted limit. It may get the keyboard only if it was there, and
// otherwise the program before keeps it. None of these cases minimizes the program before.
func (r *focusRig) judgeReturn(t *testing.T, subject string, h win.HWND, c focusCell, taken bool, prior, last win.HWND) {
	t.Helper()
	switch {
	case prior == 0:
		t.Errorf("PRECONDITION: no reading of the window in front right before the program that ended (%s)", c.name)
	case prior != h && taken:
		t.Errorf("DEFECT: the %s got the keyboard when the program ended (%s), and in front right before that program was %s",
			subject, c.name, r.describe(prior))
	case prior != h:
		t.Errorf("PRECONDITION: the %s was not in front right before the program that ended (%s), but %s",
			subject, c.name, r.describe(prior))
	case last == h:
		t.Logf("KNOWN LIMIT: Windows returned the keyboard to the %s, which was in front right before the program that ended (%s); in front: %s",
			subject, c.name, r.describe(last))
	case !taken && last == r.before.h:
		t.Logf("the %s was in front right before the program that ended (%s) and did not get the keyboard back; in front: %s",
			subject, c.name, r.describe(last))
	default:
		t.Errorf("UNEXPECTED: the %s was in front right before the program that ended (%s); it got the keyboard back: %v; in front at the end: %s",
			subject, c.name, taken, r.describe(last))
	}
}

// indicator shows a new indicator.
func (r *focusRig) indicator(t *testing.T) win.HWND {
	t.Helper()
	r.show(t, r.one)
	r.names[r.h] = "indicator"
	return r.h
}

// unshow ends the indicator, if there is one.
func (r *focusRig) unshow(t *testing.T) {
	t.Helper()
	h := r.h
	if h == 0 {
		return
	}
	r.hide(t)
	r.mw = r.b.ui.root
	if !waitFor(3*time.Second, func() bool { return !win.IsWindowVisible(h) }) {
		t.Errorf("PRECONDITION: the indicator %#x does not go", h)
	}
}

func focusRequest() ConsentRequestMsg {
	return ConsentRequestMsg{T: "consent_request", Operator: "Dana", Mode: "ask", Kind: "ai", Purpose: "Check the disks",
		TimeoutS: 60}
}

// openPrompt asks for a prompt and waits until it is on screen and no longer moves.
func (r *focusRig) openPrompt(t *testing.T, req ConsentRequestMsg) (*ConsentCountdown, win.HWND) {
	t.Helper()
	countdown := NewConsentCountdown()
	go r.b.ShowConsentDialog(req, countdown)
	return countdown, r.shownPrompt(t)
}

// shownPrompt waits until the prompt of the service that was asked for is on screen and no longer moves.
func (r *focusRig) shownPrompt(t *testing.T) win.HWND {
	t.Helper()
	var last promptNow
	var since time.Time
	if !waitFor(10*time.Second, func() bool {
		now, ok := r.prompt(time.Second)
		if !ok || !now.open || now != last {
			last, since = now, time.Now()
			return false
		}
		return time.Since(since) >= 300*time.Millisecond
	}) {
		t.Fatalf("PRECONDITION: no prompt on screen (last %+v)", last)
	}
	var h win.HWND
	r.onUI(t, func() {
		if mw := helperWins.consent; mw != nil {
			h = mw.Handle()
		}
	})
	if h == 0 {
		t.Fatal("PRECONDITION: the prompt is gone")
	}
	r.names[h] = "prompt"
	t.Logf("prompt %#x at %v", h, last.r)
	return h
}

// promptButton is the button of the prompt with this text.
func (r *focusRig) promptButton(t *testing.T, h win.HWND, text string) win.HWND {
	t.Helper()
	for _, b := range focusDescendants(h, "Button") {
		if readText(b) == text {
			return b
		}
	}
	t.Fatalf("PRECONDITION: the prompt has no button %q", text)
	return 0
}

func (r *focusRig) drain(t *testing.T) {
	t.Helper()
	select {
	case err := <-r.b.IndicatorLost():
		t.Errorf("UNEXPECTED: the indicator was lost: %v", err)
	default:
	}
	select {
	case <-r.b.AbortChan():
		t.Error("DEFECT: Abort was pressed by something that was not to press it")
	default:
	}
}

// ready is the start of every part: no hold, no prompt, no indicator, the program before alive and in front.
func (r *focusRig) ready(t *testing.T) {
	t.Helper()
	r.letGo(t)
	if !notHeld() {
		t.Fatalf("PRECONDITION: a hold of an earlier part has not ended (%#x)", drag.held.Load())
	}
	r.closePrompt(t)
	r.unshow(t)
	r.cursorHome()
	if !r.before.alive() {
		r.before = r.start(t, "before", r.beforeAt, false)
	}
	r.clearDesk(t)
	r.restoreBefore(t)
	r.front(t, r.before)
}

func (r *focusRig) clean(t *testing.T) {
	t.Helper()
	r.letGo(t)
	r.drain(t)
	r.closePrompt(t)
	r.unshow(t)
	r.drain(t)
}

func (r *focusRig) part(t *testing.T, name string, f func(t *testing.T)) {
	t.Helper()
	t.Run(name, func(t *testing.T) {
		if time.Since(r.started) > focusLimit {
			t.Fatalf("PRECONDITION: out of time (%v)", time.Since(r.started))
		}
		t.Cleanup(func() { r.clean(t) })
		r.ready(t)
		f(t)
	})
}

// cells runs f once for every way a program ends.
func (r *focusRig) cells(t *testing.T, f func(t *testing.T, i int, c focusCell)) {
	t.Helper()
	for i, c := range focusCells {
		r.part(t, c.name, func(t *testing.T) {
			if c.clicked && !r.injected {
				t.Log("NOT CHECKED: no injected input")
				return
			}
			f(t, i, c)
		})
	}
}

// indicatorStyles are the styles and the place of a real indicator, without the two that keep Windows from it.
func (r *focusRig) indicatorStyles(t *testing.T) (style, ex uint32, at pxRect) {
	t.Helper()
	h := r.indicator(t)
	style = uint32(win.GetWindowLong(h, win.GWL_STYLE))
	ex = uint32(win.GetWindowLong(h, win.GWL_EXSTYLE))
	at = rectOfWindow(h)
	t.Logf("the indicator: style %#08x, ex style %#08x, at %v", style, ex, at)
	r.unshow(t)
	return style, ex &^ (win.WS_EX_NOACTIVATE | win.WS_EX_APPWINDOW), at
}

// plain makes a topmost window of the test on the window thread of the service, without activating it. With
// children it has a static text at the top left and a button at the bottom right. It goes when t ends.
func (r *focusRig) plain(t *testing.T, name string, style, ex uint32, at pxRect, children bool) *focusPlain {
	t.Helper()
	class, err := focusPlainClass()
	if err != nil {
		t.Fatalf("PRECONDITION: %v", err)
	}
	at.T = min(at.T, at.B-180) // room for both children and a point beside them
	w := &focusPlain{}
	t.Cleanup(func() {
		r.letGo(t)
		if w.h == 0 {
			return
		}
		win.PostMessage(w.h, win.WM_CANCELMODE, 0, 0) // a move loop that did not end
		if !r.tryUI(func() { win.DestroyWindow(w.h) }, 5*time.Second) {
			t.Errorf("PRECONDITION: the window thread does not destroy the %s window", name)
		}
		focusPlains.Delete(w.h)
	})
	r.onUI(t, func() {
		instance := win.GetModuleHandle(nil)
		w.h = win.CreateWindowEx(ex, class, syscall.StringToUTF16Ptr("it-support test "+name), style&^win.WS_VISIBLE,
			int32(at.L), int32(at.T), int32(at.R-at.L), int32(at.B-at.T), 0, 0, instance, nil)
		if w.h == 0 {
			return
		}
		focusPlains.Store(w.h, w)
		if children {
			var c win.RECT
			win.GetClientRect(w.h, &c)
			w.static = win.CreateWindowEx(0, syscall.StringToUTF16Ptr("STATIC"), syscall.StringToUTF16Ptr("a static text"),
				win.WS_CHILD|win.WS_VISIBLE|win.SS_NOTIFY, 8, 8, 120, 24, w.h, 0, instance, nil)
			w.button = win.CreateWindowEx(0, syscall.StringToUTF16Ptr("BUTTON"), syscall.StringToUTF16Ptr("Press"),
				win.WS_CHILD|win.WS_VISIBLE, c.Right-100, c.Bottom-32, 92, 24, w.h, win.HMENU(focusButtonID), instance, nil)
		}
		win.SetWindowPos(w.h, win.HWND_TOPMOST, 0, 0, 0, 0, win.SWP_NOMOVE|win.SWP_NOSIZE|win.SWP_NOACTIVATE)
		win.ShowWindow(w.h, win.SW_SHOWNA)
	})
	if w.h == 0 || (children && (w.static == 0 || w.button == 0)) {
		t.Fatalf("PRECONDITION: the %s window is not made (%#x, %#x, %#x)", name, w.h, w.static, w.button)
	}
	r.names[w.h] = name + " window"
	return w
}

// wantStyles wants h to be a window that Windows passes over and that stays on the taskbar.
func (r *focusRig) wantStyles(t *testing.T, what string, h win.HWND) {
	t.Helper()
	style, ex := uint32(win.GetWindowLong(h, win.GWL_STYLE)), uint32(win.GetWindowLong(h, win.GWL_EXSTYLE))
	t.Logf("%s: style %#08x, ex style %#08x, owner %#x", what, style, ex, win.GetWindow(h, win.GW_OWNER))
	for _, c := range []struct {
		bit  uint32
		name string
		set  bool
	}{
		{win.WS_EX_NOACTIVATE, "WS_EX_NOACTIVATE", true},
		{win.WS_EX_APPWINDOW, "WS_EX_APPWINDOW", true},
		{win.WS_EX_TOOLWINDOW, "WS_EX_TOOLWINDOW", false},
		{win.WS_EX_TOPMOST, "WS_EX_TOPMOST", true},
	} {
		if (ex&c.bit != 0) != c.set {
			t.Errorf("DEFECT: %s: %s is %s", what, c.name, map[bool]string{true: "missing", false: "set"}[c.set])
		}
	}
}

// probePresses logs what a press on a plain window with the new styles does; fresh makes one for every press.
func (r *focusRig) probePresses(t *testing.T, fresh func(t *testing.T) *focusPlain) {
	t.Helper()
	body := func(t *testing.T, w *focusPlain) (int, int) {
		x, y := focusClientMiddle(w.h)
		if got := focusWindowAt(x, y); got != w.h {
			t.Fatalf("PRECONDITION: the middle of the probe window is %s", r.describe(got))
		}
		return x, y
	}
	for _, spot := range []struct {
		name string
		at   func(t *testing.T, w *focusPlain) (int, int)
	}{
		{"the body", body},
		{"a static text", func(_ *testing.T, w *focusPlain) (int, int) { return middle(rectOfWindow(w.static)) }},
		{"the title bar", func(t *testing.T, w *focusPlain) (int, int) { return hitPointOf(t, w.h, win.HTCAPTION) }},
	} {
		r.part(t, "press on "+spot.name, func(t *testing.T) {
			w := fresh(t)
			x, y := spot.at(t, w)
			w.reset()
			stop := r.trail(t)
			r.pressAt(t, x, y, w.h)
			time.Sleep(400 * time.Millisecond)
			held := r.inFront()
			r.release(t)
			seen := stop()
			asked, _ := w.got()
			t.Logf("PROBE press on %s: the foreground went to the probe window: %v; in front with the button down %s, after it %s; WM_MOUSEACTIVATE (mouse message, answer): %#v",
				spot.name, slices.Contains(seen, w.h), held, r.inFront(), asked)
		})
	}
}

func (r *focusRig) probeButton(t *testing.T, w *focusPlain, what string) {
	t.Helper()
	w.reset()
	x, y := middle(rectOfWindow(w.button))
	stop := r.trail(t)
	r.click(t, x, y, w.h)
	time.Sleep(500 * time.Millisecond)
	seen := stop()
	asked, clicks := w.got()
	info := focusOf(t, w.h)
	t.Logf("PROBE %s: one click on a button: %d BN_CLICKED; the foreground went to the probe window: %v; in front %s; active %s, focus %#x (button %#x); WM_MOUSEACTIVATE %#v",
		what, clicks, slices.Contains(seen, w.h), r.inFront(), r.describe(info.active), info.focus, w.button, asked)
}

func (r *focusRig) probeDrag(t *testing.T, w *focusPlain, what string) {
	t.Helper()
	x, y := hitPointOf(t, w.h, win.HTCAPTION)
	start := rectOfWindow(w.h)
	stop := r.trail(t)
	r.pressAt(t, x, y, w.h)
	for i := 1; i <= 10; i++ {
		r.cursorTo(t, x-10*i, y-6*i)
		time.Sleep(30 * time.Millisecond)
	}
	time.Sleep(300 * time.Millisecond)
	held, front := rectOfWindow(w.h), r.inFront()
	r.release(t)
	time.Sleep(500 * time.Millisecond)
	seen := stop()
	want := pxRect{start.L - 100, start.T - 60, start.R - 100, start.B - 60}
	t.Logf("PROBE %s: the foreground went to the probe window: %v; follows the mouse before the release: %v (%v, from %v); after it %v; in front with the button down %s, after it %s",
		what, slices.Contains(seen, w.h), closeTo(held, want, 8), held, start, rectOfWindow(w.h), front, r.inFront())
}

func TestHelperWindowsLeaveTheKeyboard(t *testing.T) {
	if name := os.Getenv(focusProgramEnv); name != "" {
		runFocusProgram(t, name)
		return
	}
	useLocale(t, LocaleEN)
	b, ok := newBackend().(*windowsBackend)
	if !ok || b.uiErr != nil {
		t.Fatalf("PRECONDITION: no window thread: %v", b.uiErr)
	}
	holdSpy.Lock()
	holdSpy.old, holdSpy.log, holdSpy.start = map[win.HWND]uintptr{}, nil, time.Now()
	holdSpy.Unlock()

	work, _ := trayWorkArea()
	at := func(x, y int) pxRect { return pxRect{work.L + x, work.T + y, work.L + x + 260, work.T + y + 200} }
	r := &focusRig{
		placeRig: placeRig{b: b, mw: b.ui.root,
			one:   []IndicatorOperator{{Name: "Alice Admin", Kind: "ai"}},
			three: []IndicatorOperator{{Name: "Alice Admin", Kind: "ai"}, {Name: "Борис", Kind: "manual"}, {Name: "Carol", Kind: "ai"}},
		},
		started: time.Now(), beforeAt: at(40, 60), activeAt: at(360, 60),
		names: map[win.HWND]string{}, evidence: map[string][]string{},
	}
	for _, s := range focusSubjects {
		r.evidence[s] = slices.Repeat([]string{"no scene"}, len(focusCells))
	}
	// Cleanups run in the reverse order: the programs end, the windows go, drag and cursor come back, the summary.
	t.Cleanup(func() {
		for _, s := range focusSubjects {
			var cells []string
			for i, c := range focusCells {
				cells = append(cells, fmt.Sprintf("[%s] %s", c.name, r.evidence[s][i]))
			}
			t.Logf("FOCUS EVIDENCE %s: %s", s, strings.Join(cells, "; "))
		}
		t.Logf("FOCUS EVIDENCE injected input: %v", r.injected)
	})
	cursor := cursorNow()
	t.Cleanup(func() { win.SetCursorPos(cursor.X, cursor.Y) })
	t.Cleanup(func() { r.restoreDesk(t) })
	// A drag has to move the window itself; the runner drags only an outline.
	wasFull, err := fullDrag()
	if err != nil {
		t.Fatalf("PRECONDITION: %v", err)
	}
	t.Cleanup(func() {
		if err := setFullDrag(wasFull); err != nil {
			t.Error(err)
		}
	})
	if err := setFullDrag(true); err != nil {
		t.Fatalf("PRECONDITION: %v", err)
	}
	t.Cleanup(func() {
		r.letGo(t)
		r.unshow(t)
		b.Close()
	})
	t.Cleanup(func() {
		for _, p := range r.programs {
			p.stop(t)
		}
	})
	r.injected = r.canInject(t)
	t.Logf("work area %v, desktop %q, injected input %v, in front %s", work, currentDesktopName(), r.injected, r.inFront())
	if !r.injected {
		t.Log("NOT CHECKED: the runner takes no injected input: no press, click, drag or key is checked")
	}
	// needsInput ends a part that is nothing without injected input.
	needsInput := func(t *testing.T) bool {
		if !r.injected {
			t.Log("NOT CHECKED: no injected input")
		}
		return r.injected
	}
	var controlStyle, controlEx uint32
	r.logDesk(t)
	r.clearDesk(t)

	r.part(t, "the control window with the old styles", func(t *testing.T) {
		style, ex, spot := r.indicatorStyles(t)
		controlStyle, controlEx = style, ex
		r.cells(t, func(t *testing.T, i int, c focusCell) {
			// A new one for every case: a window that was active before is not what is on screen in a session.
			_, taken, _, last := r.ends(t, "control", c, func() win.HWND {
				return r.plain(t, "control", style, ex, spot, false).h
			})
			r.record("control", i, taken)
			switch {
			case taken:
				t.Logf("REPRODUCED: the control window got the keyboard when the program ended (%s)", c.name)
			case c.picked:
				t.Errorf("PRECONDITION: the control window was not picked where Windows is known to pick it (%s), so this case proves nothing; in front: %s",
					c.name, r.describe(last))
			default:
				t.Logf("NOT REPRODUCED HERE: the control window was not picked (%s); in front: %s", c.name, r.describe(last))
			}
		})
	})

	r.part(t, "probe: a window with the new styles", func(t *testing.T) {
		style, ex, spot := r.indicatorStyles(t)
		probe := func(t *testing.T) *focusPlain {
			t.Helper()
			return r.plain(t, "probe", style, ex|win.WS_EX_NOACTIVATE|win.WS_EX_APPWINDOW, spot, true)
		}
		r.cells(t, func(t *testing.T, i int, c focusCell) {
			_, taken, _, last := r.ends(t, "new styles", c, func() win.HWND { return probe(t).h })
			r.record("new styles", i, taken)
			t.Logf("PROBE a program ends (%s): the probe window was taken: %v; in front: %s", c.name, taken, r.describe(last))
		})
		if !needsInput(t) {
			return
		}
		r.probePresses(t, probe)
		r.part(t, "a button", func(t *testing.T) { r.probeButton(t, probe(t), "a button") })
		r.part(t, "a drag", func(t *testing.T) { r.probeDrag(t, probe(t), "drag by the title bar") })
		r.part(t, "a drag without DefWindowProc", func(t *testing.T) {
			w := probe(t)
			w.mu.Lock()
			w.moveOnPress = true
			w.mu.Unlock()
			r.probeDrag(t, w, "drag by the title bar, the press goes straight to the move command")
		})
		// onPress is a new window that calls SetForegroundWindow in its WM_MOUSEACTIVATE.
		onPress := func(t *testing.T) *focusPlain {
			t.Helper()
			w := probe(t)
			w.mu.Lock()
			w.frontOnPress = true
			w.mu.Unlock()
			return w
		}
		r.part(t, "SetForegroundWindow on a press on the body", func(t *testing.T) {
			w := onPress(t)
			x, y := focusClientMiddle(w.h)
			r.click(t, x, y, w.h)
			time.Sleep(500 * time.Millisecond)
			asked, _ := w.got()
			t.Logf("PROBE SetForegroundWindow in WM_MOUSEACTIVATE, a press on the body: in front %s; %#v", r.inFront(), asked)
		})
		r.part(t, "SetForegroundWindow on a press on a button", func(t *testing.T) {
			r.probeButton(t, onPress(t), "SetForegroundWindow in WM_MOUSEACTIVATE")
		})
	})

	r.part(t, "the indicator when the active program ends", func(t *testing.T) {
		r.cells(t, func(t *testing.T, i int, c focusCell) {
			h, taken, prior, last := r.ends(t, "indicator", c, func() win.HWND {
				ind := r.indicator(t)
				r.stillBefore(t, "the indicator was shown")
				return ind
			})
			r.judge(t, "indicator", h, i, taken, prior, last)
		})
	})

	r.part(t, "the prompt when the active program ends", func(t *testing.T) {
		r.cells(t, func(t *testing.T, i int, c focusCell) {
			h, taken, prior, last := r.ends(t, "prompt", c, func() win.HWND {
				_, prompt := r.openPrompt(t, focusRequest())
				r.stillBefore(t, "the prompt was shown")
				return prompt
			})
			r.judge(t, "prompt", h, i, taken, prior, last)
		})
	})

	r.part(t, "the styles", func(t *testing.T) {
		r.part(t, "the indicator", func(t *testing.T) {
			h := r.indicator(t)
			r.wantStyles(t, "the new indicator", h)
			r.show(t, r.three)
			r.wantStyles(t, "the indicator after a relabel", h)
			r.onUI(t, func() { win.ShowWindow(h, win.SW_HIDE) })
			r.reach(t, "the guard shows the indicator again", func() error {
				if !win.IsWindowVisible(h) {
					return fmt.Errorf("it is hidden")
				}
				return nil
			})
			r.wantStyles(t, "the indicator after the guard showed it again", h)
			if !needsInput(t) {
				return
			}
			r.front(t, r.before)
			g, held := r.grab(t)
			if !held {
				t.Fatal("DEFECT: no move loop began: the indicator cannot be dragged")
			}
			r.travel(t, g.x-100, g.y-60)
			r.drop(t)
			r.wantStyles(t, "the indicator after a drag", h)
		})
		r.part(t, "the prompt", func(t *testing.T) {
			_, h := r.openPrompt(t, focusRequest())
			t.Logf("the control window has style %#08x, ex style %#08x and no owner", controlStyle, controlEx)
			r.wantStyles(t, "the prompt", h)
		})
	})

	r.part(t, "the prompt is active and is closed, the indicator stays", func(t *testing.T) {
		ind := r.indicator(t)
		_, prompt := r.openPrompt(t, joinPrompt())
		r.stillBefore(t, "the prompt was shown")
		r.front(t, r.before)
		if !r.handOver(t, prompt) {
			t.Fatalf("PRECONDITION: the prompt cannot be made active; in front: %s", r.inFront())
		}
		stop := r.trail(t)
		r.closePrompt(t)
		r.passedOver(t, "the active prompt was closed", ind, stop())
	})

	r.part(t, "the indicator was activated and is hidden", func(t *testing.T) {
		r.part(t, "alone", func(t *testing.T) {
			ind := r.indicator(t)
			if !r.handOver(t, ind) {
				t.Fatalf("PRECONDITION: the indicator cannot be made active; in front: %s", r.inFront())
			}
			stop := r.trail(t)
			r.unshow(t)
			seen := stop()
			if last := seen[len(seen)-1]; last != r.before.h {
				t.Errorf("UNEXPECTED: the active indicator was hidden: in front is %s, not the program before", r.describe(last))
			}
		})
		r.part(t, "with a join prompt up", func(t *testing.T) {
			ind := r.indicator(t)
			_, prompt := r.openPrompt(t, joinPrompt())
			r.front(t, r.before)
			if !r.handOver(t, ind) {
				t.Fatalf("PRECONDITION: the indicator cannot be made active; in front: %s", r.inFront())
			}
			stop := r.trail(t)
			r.unshow(t)
			r.passedOver(t, "the active indicator was hidden", prompt, stop())
		})
	})

	r.part(t, "one click on Abort", func(t *testing.T) {
		if !needsInput(t) {
			return
		}
		ind := r.indicator(t)
		r.stillBefore(t, "the indicator was shown")
		r.front(t, r.before)
		var abort win.HWND
		r.onUI(t, func() { abort = r.look.abort.Handle() })
		x, y := middle(rectOfWindow(abort))
		stop := r.trail(t)
		r.click(t, x, y, ind)
		select {
		case <-b.AbortChan():
		case <-time.After(2 * time.Second):
			t.Error("DEFECT: one click on Abort does not press it")
		}
		r.passedOver(t, "one click on Abort", ind, stop())
	})

	r.part(t, "presses beside Abort on the indicator", func(t *testing.T) {
		if !needsInput(t) {
			return
		}
		ind := r.indicator(t)
		r.stillBefore(t, "the indicator was shown")
		var label, badge win.HWND
		r.onUI(t, func() {
			label = r.look.labels[0].Handle()
			if r.look.badge != nil {
				badge = r.look.badge.Handle()
			}
		})
		titleBar := func(t *testing.T) (int, int) { return r.hitPoint(t, win.HTCAPTION) }
		for _, spot := range []struct {
			name  string
			click func(t *testing.T, x, y int, want win.HWND)
			at    func(t *testing.T) (int, int)
		}{
			{"the margin", r.click, func(*testing.T) (int, int) { return marginOf(ind) }},
			{"the operator's name", r.click, func(*testing.T) (int, int) { return middle(rectOfWindow(label)) }},
			{"the badge", r.click, func(t *testing.T) (int, int) {
				if badge == 0 {
					t.Fatal("PRECONDITION: the indicator has no badge")
				}
				return middle(rectOfWindow(badge))
			}},
			{"the title bar", r.click, titleBar},
			{"the title bar, right button", r.rightClick, titleBar},
			{"the frame", r.click, func(t *testing.T) (int, int) { return r.hitPoint(t, win.HTLEFT) }},
		} {
			t.Run(spot.name, func(t *testing.T) {
				r.front(t, r.before)
				x, y := spot.at(t)
				stop := r.trail(t)
				spot.click(t, x, y, ind)
				r.passedOver(t, "a press on "+spot.name, ind, stop())
				if !waitFor(3*time.Second, notHeld) {
					t.Errorf("DEFECT: the hold of a press on %s does not end with the button up", spot.name)
				}
			})
		}
	})

	r.part(t, "a press on the prompt activates it", func(t *testing.T) {
		if !needsInput(t) {
			return
		}
		// activated wants the press to have given the keyboard to the prompt itself, to no button.
		activated := func(t *testing.T, h win.HWND, what string) {
			t.Helper()
			if !waitFor(2*time.Second, func() bool { return win.GetForegroundWindow() == h }) {
				t.Errorf("DEFECT: %s does not activate the prompt; in front: %s", what, r.inFront())
				return
			}
			var focus win.HWND
			if !waitFor(time.Second, func() bool { focus = focusOf(t, h).focus; return focus == h }) {
				t.Errorf("DEFECT: after %s the focus is on %#x (%q), not on the prompt %#x itself", what, focus, readText(focus), h)
			}
		}
		for _, spot := range []struct {
			name string
			at   func(t *testing.T, h win.HWND) (int, int)
		}{
			{"the headline", func(t *testing.T, h win.HWND) (int, int) {
				var top win.HWND
				for _, s := range statics(h) {
					if win.IsWindowVisible(s) && readText(s) != "" && (top == 0 || rectOfWindow(s).T < rectOfWindow(top).T) {
						top = s
					}
				}
				if top == 0 {
					t.Fatal("PRECONDITION: the prompt has no headline")
				}
				return middle(rectOfWindow(top))
			}},
			{"the margin", func(_ *testing.T, h win.HWND) (int, int) { return marginOf(h) }},
			{"the title bar", func(t *testing.T, h win.HWND) (int, int) { return hitPointOf(t, h, win.HTCAPTION) }},
		} {
			r.part(t, spot.name, func(t *testing.T) {
				_, h := r.openPrompt(t, focusRequest())
				r.stillBefore(t, "the prompt was shown")
				r.front(t, r.before)
				x, y := spot.at(t, h)
				r.click(t, x, y, h)
				activated(t, h, "a press on "+spot.name)
			})
		}
		r.part(t, "the title bar, right button", func(t *testing.T) {
			_, h := r.openPrompt(t, focusRequest())
			r.stillBefore(t, "the prompt was shown")
			r.front(t, r.before)
			x, y := hitPointOf(t, h, win.HTCAPTION)
			r.rightClick(t, x, y, h)
			if !waitFor(2*time.Second, func() bool { return drag.held.Load() == uintptr(h) }) {
				t.Error("DEFECT: a right press on the title bar opens no menu")
			}
			win.PostMessage(h, win.WM_CANCELMODE, 0, 0)
			if !waitFor(3*time.Second, notHeld) {
				t.Fatal("PRECONDITION: the menu does not close")
			}
			activated(t, h, "a right press on the title bar")
		})
	})

	r.part(t, "one click on Allow, one on Deny", func(t *testing.T) {
		if !needsInput(t) {
			return
		}
		for _, c := range []struct {
			name, text string
			want       ConsentResult
		}{
			{"Allow", Current().ConsentAllowLabel, ConsentGranted},
			{"Deny", Current().ConsentDenyLabel, ConsentDenied},
		} {
			r.part(t, c.name, func(t *testing.T) {
				countdown, h := r.openPrompt(t, focusRequest())
				r.stillBefore(t, "the prompt was shown")
				r.front(t, r.before)
				x, y := middle(rectOfWindow(r.promptButton(t, h, c.text)))
				r.click(t, x, y, h)
				if got := countdown.Wait(context.Background(), 3*time.Second); got != c.want {
					t.Errorf("DEFECT: one click on %s gives %v, want %v", c.name, got, c.want)
				}
				r.closePrompt(t)
				if !waitFor(3*time.Second, func() bool { return win.GetForegroundWindow() == r.before.h }) {
					t.Errorf("UNEXPECTED: after %s and the close in front is %s, not the program before", c.name, r.inFront())
				}
			})
		}
	})

	r.part(t, "asked for by the program in front: the indicator", func(t *testing.T) {
		ind := r.indicator(t)
		r.stillBefore(t, "the indicator was shown")
		r.front(t, r.before)
		if !r.handOver(t, ind) {
			t.Fatalf("DEFECT: the program in front asked for the indicator and it did not get the keyboard; in front: %s", r.inFront())
		}
		var abort win.HWND
		r.onUI(t, func() { abort = r.look.abort.Handle() })
		if focus := focusOf(t, ind).focus; focus != ind {
			t.Errorf("DEFECT: the active indicator has the focus on %#x, not on itself %#x (Abort %#x)", focus, ind, abort)
		}
		if !needsInput(t) {
			return
		}
		r.key(t, ind, win.VK_SPACE)
		select {
		case <-b.AbortChan():
			t.Fatal("DEFECT: Space alone presses Abort")
		case <-time.After(500 * time.Millisecond):
		}
		r.key(t, ind, win.VK_TAB)
		if !waitFor(2*time.Second, func() bool { return focusOf(t, ind).focus == abort }) {
			t.Fatalf("DEFECT: Tab does not move to Abort (focus %#x)", focusOf(t, ind).focus)
		}
		r.key(t, ind, win.VK_SPACE)
		select {
		case <-b.AbortChan():
		case <-time.After(2 * time.Second):
			t.Error("DEFECT: Tab and Space do not press Abort")
		}
	})

	r.part(t, "asked for by the program in front: the prompt", func(t *testing.T) {
		if !needsInput(t) {
			return
		}
		allow, deny := Current().ConsentAllowLabel, Current().ConsentDenyLabel
		for _, c := range []struct {
			name string
			tabs []string // the button that has the focus after each Tab
			key  uint16
			want ConsentResult
		}{
			{"Tab Space allows", []string{allow}, win.VK_SPACE, ConsentGranted},
			{"Tab Tab Space denies", []string{allow, deny}, win.VK_SPACE, ConsentDenied},
			{"Esc denies", nil, win.VK_ESCAPE, ConsentDenied},
		} {
			r.part(t, c.name, func(t *testing.T) {
				countdown, h := r.openPrompt(t, focusRequest())
				r.stillBefore(t, "the prompt was shown")
				r.front(t, r.before)
				if !r.handOver(t, h) {
					t.Fatalf("DEFECT: the program in front asked for the prompt and it did not get the keyboard; in front: %s", r.inFront())
				}
				if focus := focusOf(t, h).focus; focus != h {
					t.Errorf("DEFECT: the active prompt has the focus on %#x (%q), not on itself %#x", focus, readText(focus), h)
				}
				for _, text := range c.tabs {
					button := r.promptButton(t, h, text)
					r.key(t, h, win.VK_TAB)
					if !waitFor(2*time.Second, func() bool { return focusOf(t, h).focus == button }) {
						t.Fatalf("DEFECT: Tab does not move to %q (focus %#x)", text, focusOf(t, h).focus)
					}
				}
				r.key(t, h, c.key)
				if got := countdown.Wait(context.Background(), 2*time.Second); got != c.want {
					t.Errorf("DEFECT: %s: the answer is %v, want %v", c.name, got, c.want)
				}
			})
		}
	})

	r.part(t, "asked for again after a visit to another program", func(t *testing.T) {
		twice := func(t *testing.T, h win.HWND) {
			t.Helper()
			for i := 1; i <= 2; i++ {
				r.front(t, r.before)
				time.Sleep(300 * time.Millisecond)
				r.stillBefore(t, "the program before was brought to the front")
				if !r.handOver(t, h) {
					t.Fatalf("DEFECT: request %d for %s: it did not get the keyboard; in front: %s", i, r.describe(h), r.inFront())
				}
				if focus := focusOf(t, h).focus; focus != h {
					t.Errorf("DEFECT: request %d: the focus is on %#x, not on the window %#x itself", i, focus, h)
				}
			}
		}
		r.part(t, "the indicator", func(t *testing.T) { twice(t, r.indicator(t)) })
		r.part(t, "the prompt", func(t *testing.T) {
			_, h := r.openPrompt(t, focusRequest())
			twice(t, h)
		})
		r.part(t, "from the prompt to the indicator", func(t *testing.T) {
			ind := r.indicator(t)
			_, h := r.openPrompt(t, joinPrompt())
			if !r.handOver(t, h) {
				t.Fatalf("PRECONDITION: the prompt cannot be made active; in front: %s", r.inFront())
			}
			// Both are of one thread: the window that is left must not take the keyboard from the other one.
			r.onUI(t, func() { win.SetForegroundWindow(ind) })
			if !holdsFront(ind, 2*time.Second) {
				t.Errorf("DEFECT: the indicator does not keep the keyboard after the prompt; in front: %s", r.inFront())
			}
			if focus := focusOf(t, ind).focus; focus != ind {
				t.Errorf("DEFECT: the focus is on %#x, not on the indicator %#x itself", focus, ind)
			}
		})
	})

	r.part(t, "Esc during a drag goes to the program in front", func(t *testing.T) {
		if !needsInput(t) {
			return
		}
		ind := r.indicator(t)
		r.stillBefore(t, "the indicator was shown")
		r.front(t, r.before)
		g, held := r.grab(t)
		if !held {
			t.Fatal("DEFECT: no move loop began: the indicator cannot be dragged")
		}
		x, y := r.travel(t, g.x-150, g.y-100)
		want := pxRect{g.start.L + x - g.x, g.start.T + y - g.y, g.start.R + x - g.x, g.start.B + y - g.y}
		if got := r.rect(); !closeTo(got, want, 8) {
			t.Errorf("DEFECT: the window does not follow the mouse during a drag: at %v, want %v (from %v)", got, want, g.start)
		}
		front := win.GetForegroundWindow()
		switch front {
		case r.before.h:
		case ind: // the key then goes to our own window, and nobody else's
			t.Error("DEFECT: the drag gave the indicator the keyboard: Esc goes to it, not to the program in front")
		default:
			t.Fatalf("PRECONDITION: no key is sent: in front is %s", r.describe(front))
		}
		mark := r.before.mark()
		r.key(t, front, win.VK_ESCAPE)
		if _, got := r.before.waitLine(mark, fmt.Sprintf("key %d", win.VK_ESCAPE), 2*time.Second); !got {
			t.Error("DEFECT: the program in front does not get Esc during a drag")
		}
		time.Sleep(700 * time.Millisecond)
		if drag.held.Load() != uintptr(ind) {
			t.Fatalf("DEFECT: Esc ended the drag (held %#x, window %v)", drag.held.Load(), r.rect())
		}
		r.drop(t)
		if got, place := r.rect(), r.place(t); place.kind != placePerson || place.at != got || !closeTo(got, want, 8) {
			t.Errorf("DEFECT: the drop: the window is at %v, want %v, the place %+v", got, want, place)
		}
		r.stillBefore(t, "after the drag")
	})
}
