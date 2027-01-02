// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
	"unsafe"

	"github.com/lxn/win"
	"golang.org/x/sys/windows"
)

// The windows of a helper of the service in a process of their own. The process is this test binary, started by the
// product's own code (TestMain, texts_test.go), so the start, the job, the fixed environment and the looks from
// outside are the product's.
//
// TestWindowsWindowProcessStart needs no manifest: its child processes are stand-ins. TestWindowProcess shows the
// real windows and needs the common controls v6 manifest and injected input, so CI runs it in the same step as
// TestRemoteInputLeavesOurWindows (docs/ci.md). Neither may skip a part. The CI user is an elevated administrator,
// not SYSTEM: nothing here shows how the process starts under SYSTEM.

func init() { fakeWindowProcess = wpFake }

const (
	wpMarker = "written-through-an-inherited-handle"
	// wpSettled is how long a window and its buttons stay where they are before a test reads places and clicks.
	wpSettled = 300 * time.Millisecond
)

var (
	wpGetConsoleCP  = windows.NewLazySystemDLL("kernel32.dll").NewProc("GetConsoleCP")
	wpSuspendThread = windows.NewLazySystemDLL("kernel32.dll").NewProc("SuspendThread")
	wpMsg           win.MSG // of wpPlainWindow's loop; a process makes one such window at a time
)

// wpReported is what a child says about how it was started.
type wpReported struct {
	Args     []string
	Env      []string
	Dir      string
	Console  uintptr // its code page, 0 without a console
	StdError uintptr
}

// wpPlainWindow makes a visible topmost window of this process, served by a thread of its own.
func wpPlainWindow() (win.HWND, error) {
	made := make(chan win.HWND, 1)
	go func() {
		runtime.LockOSThread()
		class, _ := windows.UTF16PtrFromString("STATIC")
		title, _ := windows.UTF16PtrFromString("window process test")
		h := win.CreateWindowEx(win.WS_EX_TOPMOST|win.WS_EX_TOOLWINDOW|win.WS_EX_NOACTIVATE, class, title,
			win.WS_POPUP|win.WS_VISIBLE, 40, 40, 240, 120, 0, 0, 0, nil)
		made <- h
		for h != 0 && win.GetMessage(&wpMsg, 0, 0, 0) > 0 {
			win.TranslateMessage(&wpMsg)
			win.DispatchMessage(&wpMsg)
		}
	}()
	select {
	case h := <-made:
		if h != 0 {
			return h, nil
		}
	case <-time.After(10 * time.Second):
	}
	return 0, errors.New("no window")
}

// wpFake is a child that stands in for the window process.
func wpFake(mode string, args []string) int {
	send := func(msg any) {
		if frame, err := encodeWindowMsg(msg, maxFromWindows); err == nil {
			_, _ = os.Stdout.Write(frame)
		}
	}
	ready := func() { send(&winReady{T: "ready"}) }
	stay := func() int {
		_, _ = io.Copy(io.Discard, os.Stdin)
		return 0
	}
	switch mode {
	case "good":
		ready()
		return stay()
	case "exit":
		return 7
	case "hang":
		return stay()
	case "hooks":
		send(&winReady{T: "ready", Error: "input hook: refused"})
		return stay()
	case "garbage":
		_, _ = os.Stdout.Write([]byte("this is not a frame"))
		return stay()
	case "stubborn": // does not end when its channel does: only the job can end it
		ready()
		time.Sleep(time.Hour)
		return 0
	case "report": // args: the file for the report, a handle of the parent
		return wpReport(args[0], args[1])
	case "parent": // a helper of its own
		return wpParent()
	case "claim": // args[0]: the handle it claims for its windows, "own": that of a window it makes
		var window uint64
		if args[0] == "own" {
			h, err := wpPlainWindow()
			if err != nil {
				return 8
			}
			window = uint64(uint32(h))
		} else {
			var err error
			if window, err = strconv.ParseUint(args[0], 10, 32); err != nil {
				return 9
			}
		}
		ready()
		for {
			msg, err := readWindowMsg(os.Stdin, maxToWindows, toWindows)
			if err != nil {
				return 0
			}
			switch m := msg.(type) {
			case *winIndicatorShow:
				send(&winIndicatorShown{T: "indicator_shown", N: m.N, Window: uint32(window)})
			case *winPromptOpen:
				send(&winPromptShown{T: "prompt_shown", N: m.N, Window: uint32(window)})
				send(&winPromptAnswer{T: "prompt_answer", N: m.N, Allow: true})
			case *winPromptClose:
				send(&winPromptClosed{T: "prompt_closed", N: m.N})
			case *winPing:
				send(&winPong{T: "pong", N: m.N})
				send(&winBeat{T: "beat", N: m.N})
			}
		}
	}
	return 6
}

func wpReport(path, handle string) int {
	r := wpReported{Args: os.Args, Env: os.Environ()}
	r.Dir, _ = os.Getwd()
	r.Console, _, _ = wpGetConsoleCP.Call()
	stderr, _ := windows.GetStdHandle(windows.STD_ERROR_HANDLE)
	r.StdError = uintptr(stderr)
	if h, err := strconv.ParseUint(handle, 10, 64); err == nil {
		var n uint32
		_ = windows.WriteFile(windows.Handle(h), []byte(wpMarker), &n, nil) // fails when it was not inherited
	}
	data, err := json.Marshal(r)
	if err != nil || os.WriteFile(path, data, 0o600) != nil {
		return 10
	}
	return 0
}

// wpParent starts a child of its own that does not end by itself, says its pid and stays until it is killed.
func wpParent() int {
	windowArgs = []string{"--session-windows-fake=stubborn"}
	p, err := startWindowProc()
	if err != nil {
		fmt.Println("failed", err)
		return 1
	}
	if err := readReady(p.in); err != nil {
		fmt.Println("failed", err)
		return 1
	}
	fmt.Println("pid", windowPID.Load())
	_, _ = io.Copy(io.Discard, os.Stdin)
	return 0
}

// wpArgs sets what the window process is started with, for one test.
func wpArgs(t *testing.T, args ...string) {
	t.Helper()
	was := windowArgs
	windowArgs = args
	t.Cleanup(func() { windowArgs = was })
}

func wpExited(t *testing.T, p windowProc, d time.Duration) {
	t.Helper()
	select {
	case <-p.done:
	case <-time.After(d):
		t.Errorf("DEFECT: the window process is still there after %v", d)
	}
}

func TestWindowsWindowProcessStart(t *testing.T) {
	useLocale(t, LocaleEN)
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}

	t.Run("call", func(t *testing.T) {
		var r, w windows.Handle
		sa := windows.SecurityAttributes{Length: uint32(unsafe.Sizeof(windows.SecurityAttributes{})), InheritHandle: 1}
		if err := windows.CreatePipe(&r, &w, &sa, 0); err != nil {
			t.Fatal(err)
		}
		read := os.NewFile(uintptr(r), "marks")
		defer read.Close()
		handle := strconv.FormatUint(uint64(w), 10)
		report := t.TempDir() + `\report.json`
		crash := t.TempDir() + `\crash.log`
		was := crashLogPath
		SetCrashLog(crash)
		t.Cleanup(func() { SetCrashLog(was) })
		args := []string{"--session-windows-fake=report", report, handle}

		// The control: a child that is given the handle writes the mark.
		given := exec.Command(exe, args...)
		given.SysProcAttr = &syscall.SysProcAttr{AdditionalInheritedHandles: []syscall.Handle{syscall.Handle(w)}}
		if out, err := given.CombinedOutput(); err != nil {
			t.Fatalf("PRECONDITION: %v: %s", err, out)
		}

		wpArgs(t, args...)
		p, err := startWindowProc()
		if err != nil {
			t.Fatal(err)
		}
		defer p.kill()
		ended := make(chan struct{})
		go func() {
			defer close(ended)
			_, _ = io.Copy(io.Discard, p.in) // the end of it comes only when the helper kept no copy of the child's end
		}()
		wpExited(t, p, 20*time.Second)
		select {
		case <-ended:
		case <-time.After(5 * time.Second):
			t.Fatal("DEFECT: the channel of a process that ended does not end")
		}
		_ = p.in.Close()
		_ = p.out.Close()
		_ = windows.CloseHandle(w)
		marks, err := io.ReadAll(read)
		if err != nil {
			t.Fatal(err)
		}
		if n := strings.Count(string(marks), wpMarker); n != 1 {
			t.Errorf("DEFECT: %d marks, want the one of the control: a handle of the helper is in the child", n)
		}

		data, err := os.ReadFile(report)
		if err != nil {
			t.Fatal(err)
		}
		var got wpReported
		if err := json.Unmarshal(data, &got); err != nil {
			t.Fatal(err)
		}
		want := append([]string{exe}, args...)
		want = append(want, "--ui-lang", "en", "--crash-log", crash)
		if !slices.Equal(got.Args, want) {
			t.Errorf("arguments %q, want %q", got.Args, want)
		}
		system32, err := windows.GetSystemDirectory()
		if err != nil {
			t.Fatal(err)
		}
		windir, err := windows.GetSystemWindowsDirectory()
		if err != nil {
			t.Fatal(err)
		}
		env := map[string]string{}
		for _, v := range got.Env {
			if name, value, ok := strings.Cut(v, "="); ok && name != "" { // "=C:" and the like are not variables
				env[name] = value
			}
		}
		wantEnv := map[string]string{"PATH": system32 + ";" + windir, "SystemRoot": windir, "windir": windir}
		if fmt.Sprint(env) != fmt.Sprint(wantEnv) {
			t.Errorf("environment %v, want %v", env, wantEnv)
		}
		if !strings.EqualFold(got.Dir, system32) {
			t.Errorf("directory %q, want %q", got.Dir, system32)
		}
		if got.Console != 0 {
			t.Errorf("DEFECT: the child has a console (code page %d)", got.Console)
		}
		if got.StdError != 0 {
			t.Errorf("standard error %#x, want none", got.StdError)
		}
	})

	t.Run("failures", func(t *testing.T) {
		for _, c := range []struct{ mode, why string }{
			{"exit", "exit code 0x7"},
			{"hang", "not ready in time"},
			{"hooks", "input hook: refused"},
			{"garbage", ""},
		} {
			t.Run(c.mode, func(t *testing.T) {
				wpArgs(t, "--session-windows-fake="+c.mode)
				began := time.Now()
				b := newServiceBackend().(*serviceBackend)
				defer b.Close()
				took := time.Since(began)
				err := b.Err()
				if err == nil {
					t.Fatal("DEFECT: the start counts as good")
				}
				if !strings.Contains(err.Error(), c.why) || c.mode != "hang" && strings.Contains(err.Error(), "not ready in time") {
					t.Errorf("why = %v, want %q", err, c.why)
				}
				if took > 8*time.Second {
					t.Errorf("the start took %v", took)
				}
				wpExited(t, b.p, 5*time.Second)
				if !waitFor(5*time.Second, func() bool { return windowPID.Load() == 0 }) {
					t.Error("the pid of a window process that ended is still held")
				}
			})
		}
		t.Run("control: a good start", func(t *testing.T) {
			wpArgs(t, "--session-windows-fake=good")
			b := newServiceBackend().(*serviceBackend)
			defer b.Close()
			if err := b.Err(); err != nil {
				t.Fatal(err)
			}
			if windowPID.Load() == 0 {
				t.Error("no pid of the window process")
			}
			b.Close()
			wpExited(t, b.p, 5*time.Second)
		})
	})

	t.Run("foreign window", func(t *testing.T) {
		foreign, err := wpPlainWindow()
		if err != nil {
			t.Fatalf("PRECONDITION: %v", err)
		}
		t.Cleanup(func() { win.PostMessage(foreign, win.WM_CLOSE, 0, 0) })
		// The control claims a window of its own of the same kind: the only difference is whose it is.
		for _, c := range []struct {
			name, claims string
			own          bool
		}{
			{"control: a window of its own", "own", true},
			{"a window of another process", strconv.FormatUint(uint64(uint32(foreign)), 10), false},
		} {
			t.Run(c.name, func(t *testing.T) {
				wpArgs(t, "--session-windows-fake=claim", c.claims)
				p, err := startWindowProc()
				if err != nil {
					t.Fatal(err)
				}
				times := defaultHostTimes()
				times.show = 3 * time.Second
				h := startWindowHost(p, times)
				defer h.Close()
				if err := h.Err(); err != nil {
					t.Fatal(err)
				}
				err = h.ShowIndicator([]IndicatorOperator{{Name: "Ann", Kind: "manual"}})
				if (err == nil) != c.own {
					t.Errorf("DEFECT: ShowIndicator = %v", err)
				}
				countdown := NewConsentCountdown()
				h.ShowConsentDialog(ConsentRequestMsg{T: "consent_request", Operator: "Bob", Mode: "ask", Kind: "manual",
					TimeoutS: 30}, countdown)
				want := ConsentDenied
				if c.own {
					want = ConsentGranted
				}
				if got := countdown.Wait(context.Background(), 10*time.Second); got != want {
					t.Errorf("DEFECT: the Allow gives %q, want %q", got, want)
				}
				h.CloseConsentDialog()
			})
		}
	})

	t.Run("popups", func(t *testing.T) {
		runtime.LockOSThread() // a window is destroyed by the thread that made it
		defer runtime.UnlockOSThread()
		icc := win.INITCOMMONCONTROLSEX{DwICC: win.ICC_BAR_CLASSES} // the tooltip class among them
		icc.DwSize = uint32(unsafe.Sizeof(icc))
		win.InitCommonControlsEx(&icc)
		for class, popup := range map[string]bool{"STATIC": false, "tooltips_class32": true} {
			name, err := windows.UTF16PtrFromString(class)
			if err != nil {
				t.Fatal(err)
			}
			h := win.CreateWindowEx(win.WS_EX_TOOLWINDOW, name, nil, win.WS_POPUP, 40, 40, 100, 40, 0, 0, 0, nil)
			if h == 0 {
				t.Fatalf("PRECONDITION: no window of class %s", class)
			}
			if got := isPopup(h); got != popup {
				t.Errorf("DEFECT: a window of class %s is a popup: %t", class, got)
			}
			win.DestroyWindow(h)
		}
	})

	t.Run("parent killed", func(t *testing.T) {
		cmd := exec.Command(exe, "--session-windows-fake=parent")
		in, err := cmd.StdinPipe()
		if err != nil {
			t.Fatal(err)
		}
		defer in.Close()
		out, err := cmd.StdoutPipe()
		if err != nil {
			t.Fatal(err)
		}
		if err := cmd.Start(); err != nil {
			t.Fatal(err)
		}
		defer func() { _ = cmd.Process.Kill(); _ = cmd.Wait() }()
		line := make(chan string, 1)
		go func() {
			var word string
			var pid uint32
			_, _ = fmt.Fscan(out, &word, &pid)
			line <- fmt.Sprintf("%s %d", word, pid)
		}()
		var pid uint32
		select {
		case s := <-line:
			if _, err := fmt.Sscanf(s, "pid %d", &pid); err != nil || pid == 0 {
				t.Fatalf("PRECONDITION: the parent says %q", s)
			}
		case <-time.After(20 * time.Second):
			t.Fatal("PRECONDITION: the parent says nothing")
		}
		child, err := windows.OpenProcess(windows.SYNCHRONIZE|windows.PROCESS_TERMINATE, false, pid)
		if err != nil {
			t.Fatalf("PRECONDITION: %v", err)
		}
		defer windows.CloseHandle(child)
		defer func() { _ = windows.TerminateProcess(child, 1) }() // fails for one that has ended
		if wpSignalled(child, 0) {
			t.Fatal("PRECONDITION: the grandchild does not run")
		}
		if err := cmd.Process.Kill(); err != nil {
			t.Fatal(err)
		}
		_ = cmd.Wait()
		if !wpSignalled(child, 5*time.Second) {
			t.Error("DEFECT: the window process outlives the helper that started it")
		}
	})
}

// wpSignalled reports whether the process has ended within d.
func wpSignalled(process windows.Handle, d time.Duration) bool {
	event, err := windows.WaitForSingleObject(process, uint32(d.Milliseconds()))
	return err == nil && event == windows.WAIT_OBJECT_0
}

// ---- the real windows ----

// wpRig is the service's side of a helper with the backend of the service.
type wpRig struct {
	pipe   *ownPipe
	b      *serviceBackend
	pid    uint32 // of the window process
	proc   windows.Handle
	closed chan struct{} // the helper closed the pipe
	done   chan struct{} // the run returned
	err    error         // of the run, read after done
}

// wpStart runs a helper of the service, as Run does, over a pipe.
func wpStart(t *testing.T) *wpRig {
	t.Helper()
	b := newServiceBackend().(*serviceBackend)
	if err := b.Err(); err != nil {
		t.Fatalf("PRECONDITION: no window process: %v", err)
	}
	r := &wpRig{b: b, pid: windowPID.Load(), closed: make(chan struct{}), done: make(chan struct{})}
	var err error
	r.proc, err = windows.OpenProcess(windows.SYNCHRONIZE|windows.PROCESS_TERMINATE|windows.PROCESS_SUSPEND_RESUME,
		false, r.pid)
	if err != nil {
		b.Close()
		t.Fatalf("PRECONDITION: the window process %d: %v", r.pid, err)
	}
	service, helper := net.Pipe()
	ctx, cancel := context.WithCancel(context.Background())
	r.pipe = &ownPipe{conn: service}
	go func() {
		defer close(r.done)
		r.err = runService(ctx, helper, "window-process", b)
		t.Logf("the runner ended: %v", r.err)
	}()
	go func() {
		defer close(r.closed)
		p := r.pipe
		for {
			kind, payload, err := ReadFrame(service)
			if err != nil {
				return
			}
			m := map[string]any{"t": "binary"}
			if kind == frameKindJSON {
				m = nil
				if json.Unmarshal(payload, &m) != nil {
					continue
				}
			}
			p.mu.Lock()
			p.got = append(p.got, m)
			p.mu.Unlock()
		}
	}()
	t.Cleanup(func() {
		cancel()
		service.Close()
		select {
		case <-r.done:
		case <-time.After(10 * time.Second):
			t.Error("DEFECT: the runner does not end")
		}
		if !wpSignalled(r.proc, 5*time.Second) {
			t.Error("DEFECT: the window process outlives the run")
			_ = windows.TerminateProcess(r.proc, 1)
		}
		_ = windows.CloseHandle(r.proc)
	})
	if hello := r.pipe.await(t, 0, "hello", 10*time.Second); hello["pid"] != float64(os.Getpid()) {
		t.Errorf("DEFECT: hello.pid = %v, want the helper's %d", hello["pid"], os.Getpid())
	}
	return r
}

// frames are the messages of the type since mark.
func (r *wpRig) frames(mark int, typ string) (out []map[string]any) {
	r.pipe.mu.Lock()
	defer r.pipe.mu.Unlock()
	for _, m := range r.pipe.got[mark:] {
		if m["t"] == typ {
			out = append(out, m)
		}
	}
	return out
}

func (r *wpRig) show(t *testing.T, ai bool, names ...string) {
	t.Helper()
	msg := IndicatorShowMsg{T: "indicator_show", Operator: names[0], Kind: "manual", AIActions: ai}
	for _, n := range names {
		msg.Operators = append(msg.Operators, IndicatorOperator{Name: n, Kind: "manual"})
	}
	mark := r.pipe.mark()
	r.pipe.send(t, msg)
	if m := r.pipe.await(t, mark, "indicator_state", 15*time.Second); m["shown"] != true {
		t.Fatalf("DEFECT: no indicator: %v", m)
	}
}

func (r *wpRig) ask(t *testing.T) (mark int, prompt win.HWND) {
	t.Helper()
	// a prompt that an earlier part left up would be taken for the one asked for here
	if !waitFor(5*time.Second, func() bool { return len(wpVisible(r.pid, Current().ConsentWindowTitle())) == 0 }) {
		t.Fatal("PRECONDITION: a prompt is up before the request")
	}
	mark = r.pipe.mark()
	r.pipe.send(t, ConsentRequestMsg{T: "consent_request", Operator: "Bob", Mode: "ask", Kind: "manual", TimeoutS: 60,
		Join: true})
	prompt = r.window(t, Current().ConsentWindowTitle(), 2)
	t.Logf("the prompt: %s", wpState(prompt))
	return mark, prompt
}

func (r *wpRig) answered(t *testing.T, mark int, want ConsentResult) {
	t.Helper()
	defer func() { // also when the wait for the result ends the test
		if !t.Failed() {
			return
		}
		all := wpVisible(r.pid, Current().ConsentWindowTitle())
		t.Logf("prompts up: %d, cursor %v, in front %#x", len(all), cursorNow(), win.GetForegroundWindow())
		for _, h := range all {
			t.Logf("prompt up: %s", wpState(h))
		}
	}()
	if m := r.pipe.await(t, mark, "consent_result", 10*time.Second); m["result"] != string(want) {
		t.Errorf("DEFECT: consent_result %v, want %s", m, want)
	}
	if !waitFor(5*time.Second, func() bool { return len(wpVisible(r.pid, Current().ConsentWindowTitle())) == 0 }) {
		t.Fatal("PRECONDITION: the prompt stays")
	}
}

// wpText is the title of a window of another process, or the text of a control of one.
func wpText(h win.HWND) string {
	var buf [512]uint16
	procFocusGetWindowTextW.Call(uintptr(h), uintptr(unsafe.Pointer(&buf[0])), uintptr(len(buf)))
	return windows.UTF16ToString(buf[:])
}

// wpVisible are the visible top-level windows of the process pid with this title.
func wpVisible(pid uint32, title string) (out []win.HWND) {
	all, _ := topWindows()
	for _, h := range all {
		var p uint32
		win.GetWindowThreadProcessId(h, &p)
		if p == pid && win.IsWindowVisible(h) && wpText(h) == title {
			out = append(out, h)
		}
	}
	return out
}

// wpState is what a log needs to explain a wait or a click: the window and its buttons.
func wpState(h win.HWND) string {
	var buttons []string
	for _, b := range focusDescendants(h, "Button") {
		buttons = append(buttons, fmt.Sprintf("%#x %q %v visible=%t", b, wpText(b), rectOfWindow(b), win.IsWindowVisible(b)))
	}
	return fmt.Sprintf("window %#x %v ex %#x, buttons %s", h, rectOfWindow(h),
		uint32(win.GetWindowLong(h, win.GWL_EXSTYLE)), strings.Join(buttons, "; "))
}

// wpReady says where h and its buttons are, "" while the window cannot be finished: it is to be topmost, which the
// program makes it after it has styled it, its thread is to take a sent message, and at least buttons buttons are to be
// in its client area, none over another.
func wpReady(h win.HWND, buttons int) string {
	if uint32(win.GetWindowLong(h, win.GWL_EXSTYLE))&win.WS_EX_TOPMOST == 0 {
		return ""
	}
	var answer uintptr
	if ok, _, _ := procPasteSendMessageTimeout.Call(uintptr(h), win.WM_NULL, 0, 0, 2, // SMTO_ABORTIFHUNG
		1000, uintptr(unsafe.Pointer(&answer))); ok == 0 {
		return ""
	}
	var client win.RECT
	var origin win.POINT
	win.GetClientRect(h, &client)
	win.ClientToScreen(h, &origin)
	area := pxRect{int(origin.X), int(origin.Y), int(origin.X + client.Right), int(origin.Y + client.Bottom)}
	var found []pxRect
	for _, b := range focusDescendants(h, "Button") {
		if !win.IsWindowVisible(b) {
			continue
		}
		at := rectOfWindow(b)
		if at.L >= at.R || at.T >= at.B || at.L < area.L || at.T < area.T || at.R > area.R || at.B > area.B {
			return ""
		}
		for _, o := range found {
			if at.L < o.R && o.L < at.R && at.T < o.B && o.T < at.B {
				return ""
			}
		}
		found = append(found, at)
	}
	if len(found) < buttons {
		return ""
	}
	return fmt.Sprint(rectOfWindow(h), found)
}

// window waits for the window with this title to be ready, not only visible: walk shows a window as soon as it is
// made, before the program has styled and placed it, and lays it out later. A read from another process waits for
// none of that, so a place read or a click made then misses.
func (r *wpRig) window(t *testing.T, title string, buttons int) (h win.HWND) {
	t.Helper()
	var last string
	var since time.Time
	if !waitFor(10*time.Second, func() bool {
		all := wpVisible(r.pid, title)
		if len(all) != 1 {
			last = ""
			return false
		}
		at := wpReady(all[0], buttons)
		if at == "" || at != last || all[0] != h {
			h, last, since = all[0], at, time.Now()
			return false
		}
		return time.Since(since) >= wpSettled
	}) {
		var seen []string
		for _, w := range wpVisible(r.pid, title) {
			seen = append(seen, wpState(w))
		}
		t.Fatalf("DEFECT: the window process %d shows no ready window %q: %q", r.pid, title, seen)
	}
	return h
}

func (r *wpRig) indicator(t *testing.T) win.HWND {
	t.Helper()
	return r.window(t, Current().IndicatorWindowTitle(), 1)
}

// wpShows reports whether a control of the window holds part in its text.
func wpShows(h win.HWND, part string) bool {
	for c := win.GetWindow(h, win.GW_CHILD); c != 0; c = win.GetWindow(c, win.GW_HWNDNEXT) {
		if win.IsWindowVisible(c) && strings.Contains(wpText(c), part) || wpShows(c, part) {
			return true
		}
	}
	return false
}

func wpButton(t *testing.T, h win.HWND, label string) (button win.HWND) {
	t.Helper()
	if !waitFor(5*time.Second, func() bool {
		for _, b := range focusDescendants(h, "Button") {
			if strings.ReplaceAll(wpText(b), "&", "") == label && win.IsWindowVisible(b) {
				button = b
				return true
			}
		}
		return false
	}) {
		t.Fatalf("DEFECT: the window has no button %q", label)
	}
	return button
}

// wpPoint puts the cursor on x,y and wants the window h there: a click elsewhere would prove nothing.
func wpPoint(t *testing.T, h win.HWND, x, y int) {
	t.Helper()
	win.SetCursorPos(int32(x), int32(y))
	root := win.GetAncestor(h, win.GA_ROOT)
	there := waitFor(3*time.Second, func() bool { return focusRootAt(x, y) == root })
	t.Logf("point %d,%d for %#x: there is %#x, in front %#x, %s", x, y, h, focusWindowAt(x, y), win.GetForegroundWindow(),
		wpState(root))
	if !there {
		t.Fatalf("PRECONDITION: at %d,%d is %#x, not the window %#x", x, y, focusRootAt(x, y), root)
	}
}

// wpClick is the person's click in the middle of h.
func wpClick(t *testing.T, h win.HWND) {
	t.Helper()
	x, y := middle(rectOfWindow(h))
	wpPoint(t, h, x, y)
	ptClick(t)
}

func wpPersonPress(t *testing.T, vk uint16) {
	t.Helper()
	ptPersonKey(t, vk, true)
	ptPersonKey(t, vk, false)
}

// wpRefused waits until the reports since mark count want of what was refused on the window from that sender.
func (r *wpRig) wpRefused(t *testing.T, mark int, window, by string, want int) {
	t.Helper()
	got := 0
	if !waitFor(10*time.Second, func() bool { // one round per 5 s
		got = 0
		for _, m := range r.frames(mark, "input_refused") {
			if m["window"] == window && m["by"] == by {
				n, _ := m["count"].(float64)
				got += int(n)
			}
		}
		return got >= want
	}) || got != want {
		t.Errorf("DEFECT: %d refused on the %s from the %s, want %d: %v", got, window, by, want,
			r.frames(mark, "input_refused"))
	}
}

// remoteClick is the operator's click in the middle of h, sent over the pipe.
func (r *wpRig) remoteClick(t *testing.T, viewer bool, h win.HWND) {
	t.Helper()
	x, y := middle(rectOfWindow(h))
	r.pipe.input(t, viewer, inMove(x, y), inDown, inUp)
}

// remoteDrag is the operator's drag from x,y by dx,dy.
func (r *wpRig) remoteDrag(t *testing.T, viewer bool, x, y, dx, dy int) {
	t.Helper()
	r.pipe.input(t, viewer, inMove(x, y), inDown)
	for i := 1; i <= 10; i++ {
		time.Sleep(30 * time.Millisecond) // the pace of a hand
		r.pipe.input(t, viewer, inMove(x+dx*i/10, y+dy*i/10))
	}
	r.pipe.input(t, viewer, inUp)
}

// follows reports whether remote input moves the cursor now.
func (r *wpRig) follows(t *testing.T) bool {
	t.Helper()
	at := cursorNow()
	x := 300
	if at.X == 300 {
		x = 360
	}
	r.pipe.input(t, false, inMove(x, 300))
	return waitFor(2*time.Second, func() bool { return cursorNow() == win.POINT{X: int32(x), Y: 300} })
}

// flood sends moves to alternating places until the pipe takes no more or stop is closed, so that input is queued in
// the helper at whatever moment the window process ends.
func (r *wpRig) flood() (stop func()) {
	quit, done := make(chan struct{}), make(chan struct{})
	go func() {
		defer close(done)
		for i := 0; ; i++ {
			select {
			case <-quit:
				return
			case <-time.After(5 * time.Millisecond):
			}
			_ = r.pipe.conn.SetWriteDeadline(time.Now().Add(time.Second))
			if WriteJSON(r.pipe.conn, InputMsg{T: "input", Ev: []InputEvent{inMove(300+100*(i%2), 300)}}) != nil {
				return
			}
		}
	}()
	var once bool
	return func() {
		if !once {
			once = true
			close(quit)
			<-done
		}
	}
}

// running wants the run and the window process still there, and no report of the indicator since mark.
func (r *wpRig) running(t *testing.T, mark int, when string) bool {
	t.Helper()
	select {
	case <-r.closed:
		t.Errorf("DEFECT: %s: the helper closed the pipe", when)
		return false
	default:
	}
	if st := r.frames(mark, "indicator_state"); len(st) != 0 || wpSignalled(r.proc, 0) {
		t.Errorf("DEFECT: %s: indicator_state %v, the window process has ended: %t", when, st, wpSignalled(r.proc, 0))
		return false
	}
	return true
}

// hold keeps what is held for d and looks meanwhile: nothing ends, and Windows does not take the window for hung.
func (r *wpRig) hold(t *testing.T, mark int, h win.HWND, d time.Duration, what string) {
	t.Helper()
	for end := time.Now().Add(d); time.Now().Before(end); time.Sleep(200 * time.Millisecond) {
		if !r.running(t, mark, what) {
			return
		}
		if hung, _, _ := procIsHungAppWindow.Call(uintptr(h)); hung != 0 {
			t.Errorf("DEFECT: %s: IsHungAppWindow says that the window hangs", what)
			return
		}
	}
}

func TestWindowProcess(t *testing.T) {
	useLocale(t, LocaleEN)
	cursor := cursorNow()
	t.Cleanup(func() { win.SetCursorPos(cursor.X, cursor.Y) })
	// without injected input there is no click, no key and no remote input
	win.SetCursorPos(10, 10)
	before := cursorNow()
	ptMouse(t, 25, 25, win.MOUSEEVENTF_MOVE)
	if !waitFor(2*time.Second, func() bool { return cursorNow() != before }) {
		t.Fatal("no injected input: nothing here can be proved")
	}
	// whatever a part did, no button stays down
	letGo := func() {
		in := win.MOUSE_INPUT{Type: win.INPUT_MOUSE, Mi: win.MOUSEINPUT{DwFlags: win.MOUSEEVENTF_LEFTUP}}
		win.SendInput(1, unsafe.Pointer(&in), int32(unsafe.Sizeof(in)))
	}

	t.Run("one process", func(t *testing.T) {
		r := wpStart(t)
		r.show(t, false, "Dana")
		ind := r.indicator(t)
		_, prompt := r.ask(t)
		var a, b uint32
		win.GetWindowThreadProcessId(ind, &a)
		win.GetWindowThreadProcessId(prompt, &b)
		if a != b || a != r.pid || a == uint32(os.Getpid()) {
			t.Errorf("DEFECT: the windows belong to %d and %d, the window process is %d, the helper %d", a, b, r.pid,
				os.Getpid())
		}
		for _, title := range []string{Current().IndicatorWindowTitle(), Current().ConsentWindowTitle()} {
			if own := wpVisible(uint32(os.Getpid()), title); len(own) != 0 {
				t.Errorf("DEFECT: the helper shows a window %q of its own", title)
			}
		}
	})

	t.Run("indicator", func(t *testing.T) {
		r := wpStart(t)
		r.show(t, false, "Dana")
		ind := r.indicator(t)
		wpButton(t, ind, Current().IndicatorAbortBtn)
		if !waitFor(5*time.Second, func() bool { return wpShows(ind, "Dana") }) {
			t.Error("DEFECT: the indicator does not name the operator")
		}
		r.show(t, true, "Dana", "Carol")
		ind = r.indicator(t)
		if !waitFor(5*time.Second, func() bool { return wpShows(ind, "Dana") && wpShows(ind, "Carol") }) {
			t.Error("DEFECT: the indicator does not name both operators")
		}
		r.pipe.send(t, IndicatorActionsMsg{T: "indicator_actions", Past: []PastAction{},
			Running: &RunningActions{Count: 1, Shell: "powershell", RunAs: "user", Note: "note-from-test"}})
		if !waitFor(5*time.Second, func() bool { return wpShows(ind, "note-from-test") }) {
			t.Error("DEFECT: the rows do not show what runs")
		}
		win.SetCursorPos(win.GetSystemMetrics(win.SM_CXSCREEN)/2, win.GetSystemMetrics(win.SM_CYSCREEN)/2)
		work, _ := trayWorkArea()
		place := func(req, corner string) {
			t.Helper()
			mark := r.pipe.mark()
			r.pipe.send(t, IndicatorPlaceMsg{T: "indicator_place", Req: req, Corner: corner,
				Expires: time.Now().Add(10 * time.Second).UnixMilli()})
			m := r.pipe.await(t, mark, "indicator_place_result", 15*time.Second)
			if m["req"] != req || m["result"] != "moved" {
				t.Errorf("DEFECT: %s: %v", corner, m)
			}
		}
		// nearer to the left and the top edge, or to the right and the bottom one
		at := func(topLeft bool) {
			t.Helper()
			if !waitFor(3*time.Second, func() bool {
				r := rectOfWindow(ind)
				return (r.L-work.L < work.R-r.R) == topLeft && (r.T-work.T < work.B-r.B) == topLeft
			}) {
				t.Errorf("DEFECT: the indicator is at %v of %v, top left: %t", rectOfWindow(ind), work, topLeft)
			}
		}
		at(false)
		place("c1", "top_left")
		at(true)
		place("c2", "bottom_right")
		at(false)
	})

	// A hidden indicator is shown again (PROTOCOL.md "Helper window placement"), so no loss is told.
	t.Run("hidden from outside", func(t *testing.T) {
		r := wpStart(t)
		r.show(t, false, "Dana")
		ind := r.indicator(t)
		mark := r.pipe.mark()
		win.ShowWindow(ind, win.SW_HIDE)
		if win.IsWindowVisible(ind) {
			t.Fatal("PRECONDITION: the indicator could not be hidden")
		}
		if !waitFor(lostAfter, func() bool { return win.IsWindowVisible(ind) }) {
			t.Fatal("DEFECT: the hidden indicator is not put back")
		}
		time.Sleep(lostAfter + 2*guardEvery) // a loss would have been told by then
		r.running(t, mark, "after the indicator was hidden")
		if now := r.indicator(t); now != ind {
			t.Errorf("DEFECT: the indicator is another window, %#x, was %#x", now, ind)
		}
	})

	t.Run("answers", func(t *testing.T) {
		r := wpStart(t)
		r.show(t, false, "Dana")
		for _, c := range []struct {
			name   string
			answer func(t *testing.T, prompt win.HWND)
			want   ConsentResult
		}{
			{"Allow", func(t *testing.T, p win.HWND) { wpClick(t, wpButton(t, p, Current().ConsentAllowLabel)) }, ConsentGranted},
			{"Deny", func(t *testing.T, p win.HWND) { wpClick(t, wpButton(t, p, Current().ConsentDenyLabel)) }, ConsentDenied},
			{"Esc", func(t *testing.T, p win.HWND) {
				x, y := marginOf(p)
				wpPoint(t, p, x, y)
				ptClick(t)
				if !waitFor(3*time.Second, func() bool { return win.GetForegroundWindow() == p }) {
					t.Fatal("PRECONDITION: the prompt does not get the keyboard from the person's click")
				}
				wpPersonPress(t, win.VK_ESCAPE)
			}, ConsentDenied},
			{"the close box", func(t *testing.T, p win.HWND) {
				x, y := captionButton(t, p, win.HTCLOSE)
				wpPoint(t, p, x, y)
				ptClick(t)
			}, ConsentDenied},
		} {
			t.Run(c.name, func(t *testing.T) {
				mark, prompt := r.ask(t)
				c.answer(t, prompt)
				r.answered(t, mark, c.want)
			})
		}
		mark := r.pipe.mark()
		wpClick(t, wpButton(t, r.indicator(t), Current().IndicatorAbortBtn))
		r.pipe.await(t, mark, "abort", 10*time.Second)
	})

	t.Run("remote input", func(t *testing.T) {
		r := wpStart(t)
		r.show(t, false, "Dana")
		ind := r.indicator(t)
		abort := wpButton(t, ind, Current().IndicatorAbortBtn)
		bys := map[bool]string{true: "viewer", false: "agent"}

		for viewer, by := range bys {
			mark := r.pipe.mark()
			r.remoteClick(t, viewer, abort)
			r.wpRefused(t, mark, "indicator", by, 1)
		}
		// keys: the person puts the keyboard on Abort, the operator's Space does not press it. The program that has the
		// keyboard may bring another window to the front.
		boxes := startPasteProgram(t, "boxes")
		s := &ptScene{boxes: boxes}
		s.box = ptBoxesOf(t, boxes)
		s.focus(t, "plain")
		s.tell(t, boxes, "front", strconv.FormatUint(uint64(ind), 10))
		if !waitFor(3*time.Second, func() bool { return win.GetForegroundWindow() == ind }) {
			t.Fatal("PRECONDITION: the indicator does not come to the front")
		}
		if focusOf(t, ind).focus != abort {
			wpPersonPress(t, win.VK_TAB)
		}
		if !waitFor(3*time.Second, func() bool { return focusOf(t, ind).focus == abort }) {
			t.Fatalf("PRECONDITION: Abort does not get the keyboard (focus %#x)", focusOf(t, ind).focus)
		}
		for viewer, by := range bys {
			mark := r.pipe.mark()
			r.pipe.input(t, viewer, inKey("Space", true), inKey("Space", false))
			r.wpRefused(t, mark, "indicator", by, 1)
		}
		if a := r.frames(0, "abort"); len(a) != 0 {
			t.Fatalf("DEFECT: remote input pressed Abort: %v", a)
		}

		asked, prompt := r.ask(t)
		allow := wpButton(t, prompt, Current().ConsentAllowLabel)
		for viewer, by := range bys {
			mark := r.pipe.mark()
			r.remoteClick(t, viewer, allow)
			r.wpRefused(t, mark, "prompt", by, 1)
		}
		if res := r.frames(asked, "consent_result"); len(res) != 0 {
			t.Fatalf("DEFECT: remote input answered the prompt: %v", res)
		}
		wpClick(t, wpButton(t, prompt, Current().ConsentDenyLabel)) // the control: it could be answered
		r.answered(t, asked, ConsentDenied)
		if !waitFor(5*time.Second, func() bool { return r.follows(t) }) {
			t.Fatal("PRECONDITION: remote input does not come back after the prompt")
		}

		ind = r.indicator(t)
		gx, gy := hitPointOf(t, ind, win.HTCAPTION)
		at := rectOfWindow(ind)
		mark := r.pipe.mark()
		r.remoteDrag(t, false, gx, gy, -150, -100)
		r.wpRefused(t, mark, "indicator", "agent", 1) // it has been through all of the drag
		if now := rectOfWindow(ind); now != at {
			t.Errorf("DEFECT: the agent's drag moved the indicator from %v to %v", at, now)
		}
		r.remoteDrag(t, true, gx, gy, -150, -100) // the control of the line above too
		if !waitFor(5*time.Second, func() bool { return rectOfWindow(ind) != at }) {
			t.Error("DEFECT: the viewer's drag does not move the indicator")
		}

		mark = r.pipe.mark()
		wpClick(t, wpButton(t, r.indicator(t), Current().IndicatorAbortBtn)) // the control of Abort
		r.pipe.await(t, mark, "abort", 10*time.Second)
	})

	t.Run("keyboard", func(t *testing.T) {
		boxes := startPasteProgram(t, "boxes")
		s := &ptScene{boxes: boxes}
		s.box = ptBoxesOf(t, boxes)
		r := wpStart(t)
		s.focus(t, "plain")
		kept := func(when string) {
			t.Helper()
			// observed for a while; the click below shows that a change would be seen
			for end := time.Now().Add(time.Second); time.Now().Before(end); time.Sleep(10 * time.Millisecond) {
				if fg := win.GetForegroundWindow(); fg != boxes.h || focusOf(t, boxes.h).focus != s.box["plain"] {
					t.Fatalf("DEFECT: %s: the keyboard left the program (in front %#x)", when, fg)
				}
			}
		}
		r.show(t, false, "Dana")
		r.indicator(t)
		kept("the indicator was shown")
		mark, prompt := r.ask(t)
		kept("the prompt was shown")
		x, y := marginOf(prompt)
		wpPoint(t, prompt, x, y)
		ptClick(t)
		if !waitFor(3*time.Second, func() bool { return win.GetForegroundWindow() == prompt }) {
			t.Error("PRECONDITION: the person's click does not bring the prompt to the front")
		}
		wpClick(t, wpButton(t, prompt, Current().ConsentDenyLabel))
		r.answered(t, mark, ConsentDenied)
	})

	t.Run("language", func(t *testing.T) {
		useLocale(t, LocaleRU)
		r := wpStart(t)
		r.show(t, false, "Dana")
		wpButton(t, r.indicator(t), TextsFor(LocaleRU).IndicatorAbortBtn)
		mark, prompt := r.ask(t) // found by the Russian title
		wpButton(t, prompt, TextsFor(LocaleRU).ConsentAllowLabel)
		wpClick(t, wpButton(t, prompt, TextsFor(LocaleRU).ConsentDenyLabel))
		r.answered(t, mark, ConsentDenied)
	})

	// ended waits for the helper to be done with a window process that went away by itself.
	ended := func(t *testing.T, r *wpRig, since time.Time) {
		t.Helper()
		select {
		case <-r.closed:
			if took := time.Since(since); took > time.Second {
				t.Errorf("DEFECT: the pipe was closed after %v", took)
			}
		case <-time.After(10 * time.Second):
			t.Fatal("DEFECT: the helper does not close the pipe")
		}
		select {
		case <-r.done:
		case <-time.After(10 * time.Second):
			t.Fatal("DEFECT: the run does not return")
		}
		var werr *WindowsError
		if !errors.As(r.err, &werr) {
			t.Errorf("DEFECT: the run returns %v, want a *WindowsError", r.err)
		}
		for _, m := range r.frames(0, "consent_result") {
			if m["result"] == string(ConsentGranted) {
				t.Errorf("DEFECT: consent_result %v", m)
			}
		}
	}
	again := func(t *testing.T) {
		t.Helper()
		r := wpStart(t)
		r.show(t, false, "Dana")
		r.indicator(t)
		mark, prompt := r.ask(t)
		wpClick(t, wpButton(t, prompt, Current().ConsentDenyLabel))
		r.answered(t, mark, ConsentDenied)
	}

	t.Run("ended", func(t *testing.T) {
		t.Run("during a session", func(t *testing.T) {
			r := wpStart(t)
			r.show(t, false, "Dana")
			r.pipe.send(t, StreamStartMsg{T: "stream_start", Monitor: 0, FPSMax: 5, Quality: 50})
			r.pipe.await(t, 0, "binary", 10*time.Second) // the control: pictures and input are served
			if !r.follows(t) {
				t.Fatal("PRECONDITION: remote input does not move the cursor")
			}
			stop := r.flood()
			defer stop()
			since := time.Now()
			if err := windows.TerminateProcess(r.proc, 1); err != nil {
				t.Fatalf("PRECONDITION: %v", err)
			}
			ended(t, r, since)
			stop()
			cursorStays(t, cursorNow(), "after the helper closed the pipe")
			if st := r.frames(0, "indicator_state"); len(st) != 1 {
				t.Errorf("DEFECT: indicator_state %v: nothing is to be said about the indicator", st)
			}
		})
		t.Run("during a prompt", func(t *testing.T) {
			r := wpStart(t)
			r.show(t, false, "Dana")
			mark, _ := r.ask(t)
			since := time.Now()
			if err := windows.TerminateProcess(r.proc, 1); err != nil {
				t.Fatalf("PRECONDITION: %v", err)
			}
			ended(t, r, since)
			if res := r.frames(mark, "consent_result"); len(res) != 0 {
				t.Errorf("DEFECT: consent_result %v", res)
			}
			if st := r.frames(0, "indicator_state"); len(st) != 1 {
				t.Errorf("DEFECT: indicator_state %v", st)
			}
		})
		t.Run("a second helper", again)
	})

	// suspendedFor waits for the message that a process which stopped running gets its helper to send.
	suspendedFor := func(t *testing.T, r *wpRig, mark int, typ string, since time.Time) map[string]any {
		t.Helper()
		m := r.pipe.await(t, mark, typ, 10*time.Second)
		if took := time.Since(since); took < 4*time.Second {
			t.Errorf("DEFECT: %s after %v", typ, took)
		}
		if !wpSignalled(r.proc, 0) { // the helper says it only once the process is gone
			t.Errorf("DEFECT: %s while the suspended process had not exited", typ)
		}
		return m
	}
	suspend := func(t *testing.T, r *wpRig) time.Time {
		t.Helper()
		since := time.Now()
		if status, _, _ := procPBSuspend.Call(uintptr(r.proc)); status != 0 {
			t.Fatalf("PRECONDITION: NtSuspendProcess: %#x", status)
		}
		return since
	}

	t.Run("suspended", func(t *testing.T) {
		t.Run("during a prompt", func(t *testing.T) {
			r := wpStart(t)
			mark, _ := r.ask(t)
			if m := suspendedFor(t, r, mark, "consent_result", suspend(t, r)); m["result"] != string(ConsentDenied) {
				t.Errorf("DEFECT: consent_result %v", m)
			}
		})
		t.Run("during a session", func(t *testing.T) {
			r := wpStart(t)
			r.show(t, false, "Dana")
			if !r.follows(t) {
				t.Fatal("PRECONDITION: remote input does not move the cursor")
			}
			mark := r.pipe.mark()
			since := suspend(t, r)
			if m := suspendedFor(t, r, mark, "indicator_state", since); m["shown"] != false {
				t.Errorf("DEFECT: indicator_state %v", m)
			}
			select {
			case <-r.closed:
			case <-time.After(10 * time.Second):
				t.Fatal("DEFECT: the session does not end")
			}
			if a := r.frames(0, "abort"); len(a) != 0 {
				t.Errorf("DEFECT: abort %v", a)
			}
		})
		t.Run("during a prompt of a session", func(t *testing.T) {
			r := wpStart(t)
			r.show(t, false, "Dana")
			if !r.follows(t) {
				t.Fatal("PRECONDITION: remote input does not move the cursor")
			}
			mark, _ := r.ask(t)
			win.SetCursorPos(200, 200) // a place that no move of the flood names
			at := cursorNow()
			suspend(t, r)
			stop := r.flood()
			defer stop()
			select {
			case <-r.closed:
			case <-time.After(15 * time.Second):
				t.Fatal("DEFECT: the session does not end")
			}
			stop()
			if cursorNow() != at {
				t.Errorf("DEFECT: remote input reached the PC while a prompt of a suspended process was up")
			}
			refused := false
			for _, m := range r.frames(mark, "consent_result") {
				if m["result"] != string(ConsentDenied) {
					t.Errorf("DEFECT: consent_result %v", m)
				}
				refused = true
			}
			for _, m := range r.frames(mark, "indicator_state") {
				refused = refused || m["shown"] == false
			}
			if !refused {
				t.Error("DEFECT: neither a refusal nor a lost indicator reached the service")
			}
		})
	})

	t.Run("no window process", func(t *testing.T) {
		// a command line that Windows does not take
		wpArgs(t, "--session-windows", strings.Repeat("x", 40000))
		b := newServiceBackend().(*serviceBackend)
		service, helper := net.Pipe()
		ctx, cancel := context.WithCancel(context.Background())
		done := make(chan error, 1)
		go func() { done <- runService(ctx, helper, "no-window-process", b) }()
		defer func() {
			cancel()
			service.Close()
		}()
		p := &ownPipe{conn: service}
		go func() {
			for {
				kind, payload, err := ReadFrame(service)
				if err != nil {
					return
				}
				var m map[string]any
				if kind == frameKindJSON && json.Unmarshal(payload, &m) == nil {
					p.mu.Lock()
					p.got = append(p.got, m)
					p.mu.Unlock()
				}
			}
		}()
		p.await(t, 0, "hello", 10*time.Second)
		p.send(t, ConsentRequestMsg{T: "consent_request", Operator: "Bob", Mode: "ask", Kind: "manual", TimeoutS: 30})
		if m := p.await(t, 0, "consent_result", 10*time.Second); m["result"] != string(ConsentDenied) {
			t.Errorf("DEFECT: consent_result %v", m)
		}
		p.send(t, IndicatorShowMsg{T: "indicator_show", Operator: "Dana", Kind: "ai"})
		m := p.await(t, 0, "indicator_state", 10*time.Second)
		if why, _ := m["error"].(string); m["shown"] != false || !strings.Contains(why, "CreateProcess: win32 error ") {
			t.Errorf("DEFECT: indicator_state %v", m)
		}
		for _, title := range []string{Current().IndicatorWindowTitle(), Current().ConsentWindowTitle()} {
			if own := wpVisible(uint32(os.Getpid()), title); len(own) != 0 {
				t.Errorf("DEFECT: the helper shows a window %q of its own", title)
			}
		}
		select {
		case err := <-done:
			if err == nil || !strings.Contains(err.Error(), "CreateProcess: win32 error ") {
				t.Errorf("DEFECT: the run returns %v", err)
			}
		case <-time.After(10 * time.Second):
			t.Error("DEFECT: the run does not end")
		}
	})

	t.Run("holding", func(t *testing.T) {
		t.Run("the indicator is dragged", func(t *testing.T) {
			defer letGo()
			r := wpStart(t)
			r.show(t, false, "Dana")
			ind := r.indicator(t)
			x, y := hitPointOf(t, ind, win.HTCAPTION)
			at := rectOfWindow(ind)
			mark := r.pipe.mark()
			wpPoint(t, ind, x, y)
			ptMouse(t, 0, 0, win.MOUSEEVENTF_LEFTDOWN)
			for i := 1; i <= 10; i++ {
				time.Sleep(30 * time.Millisecond) // the pace of a hand
				win.SetCursorPos(int32(x-12*i), int32(y-8*i))
				ptMouse(t, 0, 0, win.MOUSEEVENTF_MOVE)
			}
			r.hold(t, mark, ind, 8*time.Second, "a drag of 8 s")
			letGo()
			if !waitFor(3*time.Second, func() bool { return rectOfWindow(ind) != at }) {
				t.Error("PRECONDITION: the drag did not move the indicator: nothing was held")
			}
			r.running(t, mark, "after the drag")
		})
		t.Run("the close box of the prompt is held", func(t *testing.T) {
			defer letGo()
			r := wpStart(t)
			r.show(t, false, "Dana")
			mark := r.pipe.mark()
			asked, prompt := r.ask(t)
			x, y := captionButton(t, prompt, win.HTCLOSE)
			wpPoint(t, prompt, x, y)
			ptMouse(t, 0, 0, win.MOUSEEVENTF_LEFTDOWN)
			r.hold(t, mark, prompt, 18*time.Second, "the close box held for 18 s") // longer than the last resort of 16 s
			letGo()
			r.answered(t, asked, ConsentDenied) // it was the close box that was held
			r.running(t, mark, "after the close box")
		})
		t.Run("Abort is held down", func(t *testing.T) {
			defer letGo()
			r := wpStart(t)
			r.show(t, false, "Dana")
			ind := r.indicator(t)
			abort := wpButton(t, ind, Current().IndicatorAbortBtn)
			x, y := middle(rectOfWindow(abort))
			mark := r.pipe.mark()
			wpPoint(t, abort, x, y)
			ptMouse(t, 0, 0, win.MOUSEEVENTF_LEFTDOWN)
			r.hold(t, mark, ind, 8*time.Second, "Abort held for 8 s")
			if a := r.frames(mark, "abort"); len(a) != 0 {
				t.Fatalf("PRECONDITION: abort before the button was let go: %v", a)
			}
			letGo()
			r.pipe.await(t, mark, "abort", 10*time.Second) // it was Abort that was held
		})
	})

	t.Run("stuck window thread", func(t *testing.T) {
		r := wpStart(t)
		r.show(t, false, "Dana")
		tid := win.GetWindowThreadProcessId(r.indicator(t), nil)
		thread, err := windows.OpenThread(windows.THREAD_SUSPEND_RESUME, false, tid)
		if err != nil {
			t.Fatalf("PRECONDITION: the window thread: %v", err)
		}
		defer windows.CloseHandle(thread)
		mark := r.pipe.mark()
		since := time.Now()
		if n, _, err := wpSuspendThread.Call(uintptr(thread)); uint32(n) == 0xFFFFFFFF {
			t.Fatalf("PRECONDITION: SuspendThread: %v", err)
		}
		m := r.pipe.await(t, mark, "indicator_state", 20*time.Second)
		if took := time.Since(since); m["shown"] != false || took < 4*time.Second {
			t.Errorf("DEFECT: indicator_state %v after %v", m, took)
		}
		if !wpSignalled(r.proc, 0) {
			t.Error("DEFECT: the loss was told while the window process with a stuck thread had not exited")
		}
	})
}
