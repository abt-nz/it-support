// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"bufio"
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
	"unicode/utf16"
	"unsafe"

	"github.com/lxn/win"
	"golang.org/x/sys/windows"
)

// Entering text by paste on a real clipboard (PROTOCOL.md "Entering text by paste"): the real runner over a pipe, real
// boxes and real injected input. The programs, child processes of the test: `boxes` has the fields that are pasted
// into (`beside` is a second program with them), `chromium` has a window and fields that imitate a Chromium-based
// program (its window class, reads of the clipboard without a window), `hook` rewrites typed text the way a program
// that switches the keyboard layout does, `other` is any other program that sets, reads, locks or watches the
// clipboard. The indicator needs the common controls v6 manifest, so CI runs this in the same step as
// TestRemoteInputLeavesOurWindows (docs/ci.md). No part of it may be skipped with t.Skip, and without injected input
// it fails.

const (
	ptProgramEnv = "IT_SUPPORT_TEST_PASTE_PROGRAM" // set: this process is a program of the test

	ptTyped    = "typed-marker-42"
	ptMistyped = "typed-markexx42" // what the hook makes of typing it
	ptOld      = "kept: \u0441\u0442\u0430\u0440\u044b\u0439 \u0442\u0435\u043a\u0441\u0442 \U0001D11E"
	ptOther    = "set by another program"
	ptUnicode  = "\u043c\u0435\u0442\u043a\u0430 \U0001D11E 42"

	ptHookMark = 0x87654321 // the hook's own input

	ptCommand         = win.WM_APP + 111
	ptClipboardUpdate = 0x031D // WM_CLIPBOARDUPDATE
	ptCFText          = 1
	ptCFDIB           = 8
	ptCFUnicode       = 13
	ptCFHDrop         = 15
	ptLateRead        = 1500 // ms after ctrl+v
	// more than the 500 ms after which the clipboard is put back after a known reader, less than the 1500 ms
	ptChromiumLateRead = 1000

	ptChromiumTop      = "Chrome_WidgetWin_1" // the window class of the `chromium` program
	ptChromiumEmbedded = "Chrome_WidgetWin_0" // of the field that is a browser inside another program
)

// The names of the marks that keep a text out of the clipboard history and the cloud.
var ptMarkNames = []string{
	"ExcludeClipboardContentFromMonitorProcessing", "CanIncludeInClipboardHistory", "CanUploadToCloudClipboard",
}

var (
	procPTOpenClipboard    = modUser32.NewProc("OpenClipboard")
	procPTGetClipboardData = modUser32.NewProc("GetClipboardData")
	procPTSetClipboardData = modUser32.NewProc("SetClipboardData")
	procPTRegisterFormat   = modUser32.NewProc("RegisterClipboardFormatW")
	procPTCountFormats     = modUser32.NewProc("CountClipboardFormats")
	procPTSequenceNumber   = modUser32.NewProc("GetClipboardSequenceNumber")
	procPTRemoveListener   = modUser32.NewProc("RemoveClipboardFormatListener")
	procPTIsWindow         = modUser32.NewProc("IsWindow")
	procPTGlobalSize       = windows.NewLazySystemDLL("kernel32.dll").NewProc("GlobalSize")
)

// ---- the clipboard, for the test and its programs ----

// ptOpen opens the clipboard for owner; somebody else may hold it for a moment.
func ptOpen(owner win.HWND) bool {
	return waitFor(3*time.Second, func() bool {
		r, _, _ := procPTOpenClipboard.Call(uintptr(owner))
		return r != 0
	})
}

func ptFormat(name string) uintptr {
	id, _, _ := procPTRegisterFormat.Call(uintptr(unsafe.Pointer(syscall.StringToUTF16Ptr(name))))
	return id
}

// ptData is a copy of a format of the open clipboard; asking for a delayed one is what renders it.
func ptData(format uintptr) (data []byte, ok bool) {
	h, _, _ := procPTGetClipboardData.Call(format)
	if h == 0 {
		return nil, false
	}
	size, _, _ := procPTGlobalSize.Call(h)
	p := win.GlobalLock(win.HGLOBAL(h))
	if p == nil {
		return nil, false
	}
	defer win.GlobalUnlock(win.HGLOBAL(h))
	return slices.Clone(unsafe.Slice((*byte)(p), size)), true
}

func ptText(format uintptr) (string, bool) {
	b, ok := ptData(format)
	if !ok {
		return "", false
	}
	if format == ptCFText {
		s, _, _ := strings.Cut(string(b), "\x00")
		return s, true
	}
	var u []uint16
	for i := 0; i+1 < len(b); i += 2 {
		c := uint16(b[i]) | uint16(b[i+1])<<8
		if c == 0 {
			break
		}
		u = append(u, c)
	}
	return string(utf16.Decode(u)), true
}

// ptQuoted is ptText for a line of a program.
func ptQuoted(format uintptr) string {
	if s, ok := ptText(format); ok {
		return strconv.QuoteToASCII(s)
	}
	return "none"
}

func ptPut(format uintptr, data []byte) bool {
	mem := win.GlobalAlloc(win.GMEM_MOVEABLE, uintptr(len(data)))
	if mem == 0 {
		return false
	}
	p := win.GlobalLock(mem)
	if p == nil {
		return false
	}
	copy(unsafe.Slice((*byte)(p), len(data)), data)
	win.GlobalUnlock(mem)
	r, _, _ := procPTSetClipboardData.Call(format, uintptr(mem))
	return r != 0
}

func ptWide(s string) (b []byte) {
	for _, u := range utf16.Encode([]rune(s + "\x00")) {
		b = append(b, byte(u), byte(u>>8))
	}
	return b
}

func ptMarks() (n int) {
	for _, name := range ptMarkNames {
		if win.IsClipboardFormatAvailable(uint32(ptFormat(name))) {
			n++
		}
	}
	return n
}

// ---- the programs ----

// ptProgram is what a child process is: one window, its commands and, for boxes, its fields.
var ptProgram struct {
	cmds     chan string
	run      func(cmd, arg string)
	boxes    map[string]win.HWND
	names    map[win.HWND]string
	readText map[string]string // of the fields that are not edit controls
}

var ptMainProc = syscall.NewCallback(func(h, msg, wp, lp uintptr) uintptr {
	hwnd := win.HWND(h)
	switch uint32(msg) {
	case ptCommand:
		cmd, arg, _ := strings.Cut(<-ptProgram.cmds, " ")
		ptProgram.run(cmd, arg)
		focusSay("done %s", cmd)
		return 0
	case ptClipboardUpdate: // only `other` listens
		if ptOpen(hwnd) {
			marks := ptMarks()
			focusSay("watched %d %s", marks, ptQuoted(ptCFUnicode))
			win.CloseClipboard()
		}
		return 0
	case win.WM_CLOSE:
		win.DestroyWindow(hwnd)
		return 0
	case win.WM_DESTROY:
		win.PostQuitMessage(0)
		return 0
	}
	return win.DefWindowProc(hwnd, uint32(msg), wp, lp)
})

// ptReaderRead is a program of its own that reads the clipboard; owner 0 opens it without a window.
func ptReaderRead(name string, format uintptr, owner win.HWND) {
	if !ptOpen(owner) {
		focusSay("got %s locked", name)
		return
	}
	defer win.CloseClipboard()
	s, ok := ptText(format)
	if !ok {
		focusSay("got %s none", name)
		return
	}
	ptProgram.readText[name] += s
	focusSay("got %s %s", name, strconv.QuoteToASCII(s))
}

// ptReaderProc is a field of the test's own: on ctrl+v it reads as its name says.
var ptReaderProc = syscall.NewCallback(func(h, msg, wp, lp uintptr) uintptr {
	hwnd := win.HWND(h)
	name := ptProgram.names[hwnd]
	switch uint32(msg) {
	case win.WM_LBUTTONDOWN:
		win.SetFocus(hwnd)
		return 0
	case win.WM_KEYDOWN:
		if wp == 'V' && win.GetKeyState(win.VK_CONTROL) < 0 {
			focusSay("v %s", name)
			switch name {
			case "late":
				win.SetTimer(hwnd, 1, ptLateRead, 0)
			case "cftext":
				ptReaderRead(name, ptCFText, hwnd)
			case "nowindow", "cfront", "embedded":
				ptReaderRead(name, ptCFUnicode, 0)
			case "clate":
				win.SetTimer(hwnd, 1, ptChromiumLateRead, 0)
			}
		}
		return 0
	case win.WM_TIMER:
		win.KillTimer(hwnd, 1)
		owner := hwnd
		if name == "clate" { // as the browser does it
			owner = 0
		}
		ptReaderRead(name, ptCFUnicode, owner)
		return 0
	}
	return win.DefWindowProc(hwnd, uint32(msg), wp, lp)
})

var ptOwnFields = []string{"late", "never", "cftext", "nowindow"}

// The fields of the `chromium` program: ordinary ones in a window with a Chromium class.
var ptChromiumFields = []string{"cfront", "clate", "cnever"}

// ptIsEdit: the other fields are the test's own, which say what they have read.
func ptIsEdit(name string) bool { return name == "plain" || name == "password" || name == "rich" }

func ptMakeBoxes(t *testing.T, main win.HWND, kind string) {
	if err := windows.NewLazySystemDLL("Msftedit.dll").Load(); err != nil {
		t.Fatal(err)
	}
	reader, err := focusClass("it-support-paste-reader", ptReaderProc)
	if err != nil {
		t.Fatal(err)
	}
	ptProgram.boxes, ptProgram.names = map[string]win.HWND{}, map[win.HWND]string{}
	ptProgram.readText = map[string]string{}
	add := func(name string, class *uint16, style uint32) {
		y := int32(12 + 44*len(ptProgram.boxes))
		h := win.CreateWindowEx(0, class, nil, win.WS_CHILD|win.WS_VISIBLE|win.WS_BORDER|style, 12, y, 380, 30, main, 0,
			win.GetModuleHandle(nil), nil)
		if h == 0 {
			t.Fatalf("%s: CreateWindowEx: error %d", name, win.GetLastError())
		}
		ptProgram.boxes[name], ptProgram.names[h] = h, name
		focusSay("box %s %d", name, h)
	}
	if kind == "chromium" {
		for _, name := range ptChromiumFields {
			add(name, reader, 0)
		}
		return
	}
	edit := syscall.StringToUTF16Ptr("EDIT")
	add("plain", edit, win.ES_AUTOHSCROLL)
	add("password", edit, win.ES_AUTOHSCROLL|win.ES_PASSWORD)
	add("rich", syscall.StringToUTF16Ptr("RICHEDIT50W"), win.ES_AUTOHSCROLL)
	for _, name := range ptOwnFields {
		add(name, reader, 0)
	}
	embedded, err := focusClass(ptChromiumEmbedded, ptReaderProc)
	if err != nil {
		t.Fatal(err)
	}
	add("embedded", embedded, 0)
}

var ptReadBuffer [512]uint16 // not on a stack that may move

func ptBoxesRun(cmd, arg string) {
	switch cmd {
	case "front": // the program in front may ask for another window, the test's process may not
		h, _ := strconv.ParseUint(arg, 10, 64)
		procFocusSetForegroundWindow.Call(uintptr(h))
	case "stall": // the thread stands still: what is sent to it meanwhile waits
		ms, _ := strconv.Atoi(arg)
		focusSay("stalling")
		time.Sleep(time.Duration(ms) * time.Millisecond)
	case "clear":
		for name, h := range ptProgram.boxes {
			if !ptIsEdit(name) {
				ptProgram.readText[name] = ""
			} else {
				win.SendMessage(h, win.WM_SETTEXT, 0, uintptr(unsafe.Pointer(syscall.StringToUTF16Ptr(""))))
			}
		}
	case "read":
		s := ptProgram.readText[arg]
		if ptIsEdit(arg) {
			// the box is ours: only its own process reads a password box
			win.SendMessage(ptProgram.boxes[arg], win.WM_GETTEXT, uintptr(len(ptReadBuffer)),
				uintptr(unsafe.Pointer(&ptReadBuffer[0])))
			s = windows.UTF16ToString(ptReadBuffer[:])
		}
		focusSay("read %s %s", arg, strconv.QuoteToASCII(s))
	}
}

func ptOtherRun(h win.HWND) func(cmd, arg string) {
	replace := func(fill func()) {
		if !ptOpen(h) {
			focusSay("failed to open the clipboard")
			return
		}
		defer win.CloseClipboard()
		win.EmptyClipboard()
		fill()
	}
	put := func(format uintptr, data []byte) {
		if !ptPut(format, data) {
			focusSay("failed to set format %d", format)
		}
	}
	return func(cmd, arg string) {
		text, _ := strconv.Unquote(arg)
		switch cmd {
		case "take": // one read without a window; "take window": through our window, as a known reader
			owner := win.HWND(0)
			if arg == "window" {
				owner = h
			}
			ptReaderRead("take", ptCFUnicode, owner)
		case "set":
			replace(func() { put(ptCFUnicode, ptWide(text)) })
		case "empty":
			replace(func() {})
		case "html": // a text with formatting
			replace(func() {
				put(ptCFUnicode, ptWide(text))
				put(ptFormat("HTML Format"), []byte("Version:0.9\r\n<b>"+text+"</b>\x00"))
			})
		case "files":
			// DROPFILES: the offset of the names, a point, fNC, fWide
			drop := make([]byte, 20)
			drop[0], drop[16] = 20, 1
			replace(func() { put(ptCFHDrop, append(drop, ptWide("C:\\invented.txt\x00")...)) })
		case "picture":
			dib := make([]byte, 44) // BITMAPINFOHEADER and one pixel
			dib[0], dib[4], dib[8], dib[12], dib[14] = 40, 1, 1, 1, 32
			replace(func() { put(ptCFDIB, dib) })
		case "lock":
			if ptOpen(h) {
				focusSay("locked %s", ptQuoted(ptCFUnicode))
			}
		case "unlock":
			win.CloseClipboard()
		case "watch":
			if !win.AddClipboardFormatListener(h) {
				focusSay("failed to listen")
			}
		case "unwatch":
			procPTRemoveListener.Call(uintptr(h))
		}
	}
}

// ---- the hook of the `hook` program ----

type ptKeyboard struct {
	vk, scan, flags, time uint32
	extra                 uintptr
}

var ptHooked struct {
	armed, swallowing     bool
	hyphens, packets, vee int
}

// ptHookProc: the second "-" typed since `arm` is swallowed and Backspace, x, x are typed in its place.
var ptHookProc = syscall.NewCallback(func(code, wp, lp uintptr) uintptr {
	const injected, packet = 0x10, 0xE7
	if int32(code) == 0 {
		k := *(**ptKeyboard)(unsafe.Pointer(&lp))
		if k.flags&injected != 0 && k.extra != ptHookMark {
			down := wp == win.WM_KEYDOWN || wp == win.WM_SYSKEYDOWN
			switch {
			case k.vk == packet:
				if down {
					ptHooked.packets++
				}
				if k.scan != '-' { // the character, in a packet
					break
				}
				if down && ptHooked.armed {
					if ptHooked.hyphens++; ptHooked.hyphens == 2 {
						ptHooked.armed, ptHooked.swallowing = false, true
						ptRewrite()
						return 1
					}
				} else if !down && ptHooked.swallowing {
					ptHooked.swallowing = false
					return 1
				}
			case k.vk == 'V' && down:
				ptHooked.vee++
			}
		}
	}
	r, _, _ := procCallNextHookEx.Call(0, code, wp, lp)
	return r
})

func ptRewrite() {
	var in []win.KEYBD_INPUT
	key := func(vk, scan uint16) {
		for _, flags := range []uint32{0, win.KEYEVENTF_KEYUP} {
			in = append(in, win.KEYBD_INPUT{Type: win.INPUT_KEYBOARD,
				Ki: win.KEYBDINPUT{WVk: vk, WScan: scan, DwFlags: flags, DwExtraInfo: ptHookMark}})
		}
	}
	key(win.VK_BACK, 0x0E)
	key('X', 0x2D)
	key('X', 0x2D)
	win.SendInput(uint32(len(in)), unsafe.Pointer(&in[0]), int32(unsafe.Sizeof(in[0])))
}

// runPasteProgram is one of the programs. It does what stdin says, says on stdout what happens, and ends with
// stdin, so that a test that died leaves no program.
func runPasteProgram(t *testing.T, kind string) {
	runtime.LockOSThread()
	win.OleInitialize() // as a program with a rich edit does
	className := "it-support-paste-" + kind
	if kind == "chromium" {
		className = ptChromiumTop
	}
	class, err := focusClass(className, ptMainProc)
	if err != nil {
		t.Fatal(err)
	}
	var style, ex uint32 = win.WS_OVERLAPPEDWINDOW, 0
	work, _ := trayWorkArea()
	x, y, height := int32(work.L+40), int32(work.T+60), int32(410)
	switch kind {
	case "boxes":
		ex = win.WS_EX_TOPMOST
	case "beside": // the same boxes in a second program, to the right of the first
		ex, x = win.WS_EX_TOPMOST, x+440
	case "chromium": // below the first, on a screen of 1024 by 768
		ex, y, height = win.WS_EX_TOPMOST, int32(work.T+490), 180
	}
	h := win.CreateWindowEx(ex, class, syscall.StringToUTF16Ptr("it-support paste test "+kind), style,
		x, y, 420, height, 0, 0, win.GetModuleHandle(nil), nil)
	if h == 0 {
		t.Fatalf("CreateWindowEx: error %d", win.GetLastError())
	}
	ptProgram.cmds = make(chan string, 16)
	switch kind {
	case "boxes", "beside", "chromium":
		ptMakeBoxes(t, h, kind)
		ptProgram.run = ptBoxesRun
		win.ShowWindow(h, win.SW_SHOWNORMAL)
	case "other":
		ptProgram.readText = map[string]string{}
		ptProgram.run = ptOtherRun(h)
	case "hook":
		const lowLevelKeyboard = 13
		if r, _, err := procSetWindowsHookEx.Call(lowLevelKeyboard, ptHookProc, uintptr(win.GetModuleHandle(nil)), 0); r == 0 {
			t.Fatalf("SetWindowsHookEx: %v", err)
		}
		ptProgram.run = func(cmd, _ string) {
			switch cmd {
			case "arm":
				ptHooked.armed, ptHooked.swallowing = true, false
				ptHooked.hyphens, ptHooked.packets, ptHooked.vee = 0, 0, 0
			case "seen":
				focusSay("seen %d %d", ptHooked.packets, ptHooked.vee)
			}
		}
	}
	focusSay("window %d", h)
	go func() {
		s := bufio.NewScanner(os.Stdin)
		for s.Scan() {
			ptProgram.cmds <- s.Text()
			win.PostMessage(h, ptCommand, 0, 0)
		}
		win.PostMessage(h, win.WM_CLOSE, 0, 0)
	}()
	var m win.MSG
	for win.GetMessage(&m, 0, 0, 0) > 0 {
		win.TranslateMessage(&m)
		win.DispatchMessage(&m)
	}
}

// ---- the test's side ----

func startPasteProgram(t *testing.T, kind string) *focusProgram {
	t.Helper()
	exe, err := os.Executable()
	if err != nil {
		t.Fatalf("PRECONDITION: %v", err)
	}
	p := &focusProgram{name: kind, exited: make(chan struct{})}
	p.cmd = exec.Command(exe, "-test.run=^TestPasteOnWindows$", "-test.timeout=12m")
	p.cmd.Env = append(os.Environ(), ptProgramEnv+"="+kind)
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
		t.Fatalf("PRECONDITION: the program %s does not start: %v", kind, err)
	}
	t.Cleanup(func() { p.stop(t) })
	go func() {
		s := bufio.NewScanner(out)
		for s.Scan() {
			p.mu.Lock()
			p.lines = append(p.lines, s.Text())
			p.mu.Unlock()
		}
		_, _ = io.Copy(io.Discard, out)
		_ = p.cmd.Wait()
		close(p.exited)
	}()
	line, ok := p.waitLine(0, "window ", 20*time.Second)
	h, err := strconv.ParseUint(strings.TrimPrefix(line, "window "), 10, 64)
	if !ok || err != nil {
		t.Fatalf("PRECONDITION: the program %s shows no window (%q): %v", kind, line, said(p, 0))
	}
	p.h = win.HWND(h)
	return p
}

type ptScene struct {
	hook, boxes, other *focusProgram
	box                map[string]win.HWND
	ui                 *uiThread
	pipe               *ownPipe
	stop               func() // ends the runner and waits for it
	n                  int
}

// want waits for a line of a program.
func (s *ptScene) want(t *testing.T, p *focusProgram, mark int, prefix string) string {
	t.Helper()
	line, ok := p.waitLine(mark, prefix, 10*time.Second)
	if !ok {
		t.Fatalf("PRECONDITION: %s does not say %q: %v", p.name, prefix, said(p, mark))
	}
	return line
}

// tell gives a program a command and waits until it is done; mark is where its answer begins.
func (s *ptScene) tell(t *testing.T, p *focusProgram, cmd string, arg ...string) (mark int) {
	t.Helper()
	mark = p.mark()
	p.send(t, strings.Join(append([]string{cmd}, arg...), " "))
	s.want(t, p, mark, "done "+cmd)
	for _, line := range said(p, mark) {
		if strings.HasPrefix(line, "failed") {
			t.Fatalf("PRECONDITION: %s %s: %s", p.name, cmd, line)
		}
	}
	return mark
}

func (s *ptScene) setText(t *testing.T, cmd, text string) {
	t.Helper()
	s.tell(t, s.other, cmd, strconv.QuoteToASCII(text))
}

func (s *ptScene) read(t *testing.T, name string) string {
	t.Helper()
	mark := s.tell(t, s.boxes, "read", name)
	text, err := strconv.Unquote(strings.TrimPrefix(s.want(t, s.boxes, mark, "read "+name+" "), "read "+name+" "))
	if err != nil {
		t.Fatalf("PRECONDITION: %v", err)
	}
	return text
}

func (s *ptScene) wantBox(t *testing.T, name, want string) {
	t.Helper()
	got := ""
	if !waitFor(3*time.Second, func() bool { got = s.read(t, name); return got == want }) {
		t.Errorf("DEFECT: the %s box holds %+q, want %+q", name, got, want)
	}
}

// reset: empty boxes and the user's own text on the clipboard.
func (s *ptScene) reset(t *testing.T) {
	t.Helper()
	s.tell(t, s.boxes, "clear")
	s.setText(t, "set", ptOld)
}

// ptPersonKey injects a key that carries no mark, as the person's does.
func ptPersonKey(t *testing.T, vk uint16, down bool) {
	t.Helper()
	var flags uint32
	if !down {
		flags = win.KEYEVENTF_KEYUP
	}
	in := win.KEYBD_INPUT{Type: win.INPUT_KEYBOARD, Ki: win.KEYBDINPUT{WVk: vk, DwFlags: flags}}
	if win.SendInput(1, unsafe.Pointer(&in), int32(unsafe.Sizeof(in))) != 1 {
		t.Fatalf("no injected input (error %d): nothing here can be proved", win.GetLastError())
	}
}

func ptMouse(t *testing.T, dx, dy int32, flags uint32) {
	t.Helper()
	in := win.MOUSE_INPUT{Type: win.INPUT_MOUSE, Mi: win.MOUSEINPUT{Dx: dx, Dy: dy, DwFlags: flags}}
	if win.SendInput(1, unsafe.Pointer(&in), int32(unsafe.Sizeof(in))) != 1 {
		t.Fatalf("no injected input (error %d): nothing here can be proved", win.GetLastError())
	}
}

// ptBoxesOf are the fields a program with boxes has said it made.
func ptBoxesOf(t *testing.T, p *focusProgram) map[string]win.HWND {
	t.Helper()
	boxes := map[string]win.HWND{}
	for _, line := range said(p, 0) {
		var name string
		var h uint64
		if _, err := fmt.Sscanf(line, "box %s %d", &name, &h); err == nil {
			boxes[name] = win.HWND(h)
		}
	}
	want := 3 + len(ptOwnFields) + 1 // the edit controls, the test's own fields and `embedded`
	if p.name == "chromium" {
		want = len(ptChromiumFields)
	}
	if len(boxes) != want {
		t.Fatalf("PRECONDITION: the boxes of %s: %v", p.name, boxes)
	}
	return boxes
}

// pointAt moves the cursor to the middle of a box.
func (s *ptScene) pointAt(t *testing.T, name string) {
	t.Helper()
	h := s.box[name]
	x, y := middle(rectOfWindow(h))
	win.SetCursorPos(int32(x), int32(y))
	if under := focusWindowAt(x, y); under != h {
		t.Fatalf("PRECONDITION: at the middle of the %s box is %#x, not the box %#x", name, under, h)
	}
}

func ptClick(t *testing.T) {
	t.Helper()
	ptMouse(t, 0, 0, win.MOUSEEVENTF_LEFTDOWN)
	ptMouse(t, 0, 0, win.MOUSEEVENTF_LEFTUP)
}

// clickStalled clicks into a box of a program whose thread stands still for d, so that the program handles the click,
// and comes to the front, only then. It does not wait.
func (s *ptScene) clickStalled(t *testing.T, name string, d time.Duration) {
	t.Helper()
	s.pointAt(t, name) // before the stall: the look for what is there asks the window's thread
	mark := s.boxes.mark()
	s.boxes.send(t, fmt.Sprintf("stall %d", d.Milliseconds()))
	s.want(t, s.boxes, mark, "stalling")
	ptClick(t)
}

// focus clicks into a box as the person and wants the keyboard there.
func (s *ptScene) focus(t *testing.T, name string) {
	t.Helper()
	h := s.box[name]
	s.pointAt(t, name)
	ptClick(t)
	if !waitFor(5*time.Second, func() bool {
		return win.GetForegroundWindow() == s.boxes.h && focusOf(t, s.boxes.h).focus == h
	}) {
		t.Fatalf("PRECONDITION: the %s box does not get the keyboard", name)
	}
}

func (s *ptScene) connect(t *testing.T) {
	t.Helper()
	service, helper := net.Pipe()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		defer close(done)
		t.Logf("the runner ended: %v", RunConn(ctx, helper, "paste"))
	}()
	s.pipe = &ownPipe{conn: service}
	p := s.pipe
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
	s.stop = func() {
		cancel()
		service.Close()
		select {
		case <-done:
		case <-time.After(10 * time.Second):
			t.Error("DEFECT: the runner does not end")
		}
	}
	t.Cleanup(func() { s.stop() })
	p.await(t, 0, "hello", 10*time.Second)
	p.send(t, IndicatorShowMsg{T: "indicator_show", Operator: "Dana", Kind: "ai"})
	if m := p.await(t, 0, "indicator_state", 10*time.Second); m["shown"] != true {
		t.Fatalf("PRECONDITION: no indicator: %v", m)
	}
}

func (s *ptScene) send(t *testing.T, text string) (req string, mark int) {
	t.Helper()
	s.n++
	req, mark = fmt.Sprintf("p%d", s.n), s.pipe.mark()
	s.pipe.send(t, PasteMsg{T: "paste", Req: req, Text: text, Expires: time.Now().Add(5 * time.Second).UnixMilli()})
	return req, mark
}

// result waits for the paste_result and wants this outcome ("" code: success; "" clipboard: not changed).
func (s *ptScene) result(t *testing.T, req string, mark int, code, clipboard string) map[string]any {
	t.Helper()
	m := s.pipe.await(t, mark, "paste_result", 20*time.Second)
	gotCode, _ := m["error"].(string)
	gotClip, _ := m["clipboard"].(string)
	if m["req"] != req || gotCode != code || gotClip != clipboard {
		t.Errorf("DEFECT: paste_result %v, want req %s, error %q, clipboard %q", m, req, code, clipboard)
	}
	// The paste is over: its window goes with it, and the texts it holds.
	if states := ptPasteWindowStates(); states != "" {
		t.Logf("%s: a paste window is there after the result: %s", req, states)
		if !waitFor(2*time.Second, func() bool { return ptPasteWindowStates() == "" }) {
			t.Errorf("DEFECT: %s: a paste window stays: %s\n%s", req, ptPasteWindowStates(), ptPasteStacks())
		}
	}
	return m
}

// ptPasteWindowStates says how each paste window of this process stands, "" when there is none.
func ptPasteWindowStates() string {
	var states []string
	pasteWindows.Range(func(k, v any) bool {
		p := v.(*winPaste)
		exists, _, _ := procPTIsWindow.Call(uintptr(k.(win.HWND)))
		states = append(states, fmt.Sprintf("hwnd=%#x isWindow=%d ended=%v done=%v read=%v lost=%v sending=%v unverified=%v",
			k, exists, signalled(p.end), signalled(p.done), signalled(p.read), signalled(p.lost),
			p.sending.Load(), p.unverified.Load()))
		return true
	})
	return strings.Join(states, "; ")
}

// ptPasteStacks are the goroutines that are in the paste code.
func ptPasteStacks() string {
	buf := make([]byte, 1<<20)
	var found []string
	for _, g := range strings.Split(string(buf[:runtime.Stack(buf, true)]), "\n\n") {
		if strings.Contains(g, "helper.(*winPaste)") || strings.Contains(g, "helper.pasteWndProc") {
			found = append(found, g)
		}
	}
	return strings.Join(found, "\n\n")
}

func (s *ptScene) paste(t *testing.T, text, code, clipboard string) map[string]any {
	t.Helper()
	req, mark := s.send(t, text)
	return s.result(t, req, mark, code, clipboard)
}

// wantClipboard reads the clipboard itself: only after a paste_result, when nothing is delayed any more.
func wantClipboard(t *testing.T, what, want string, marked bool) {
	t.Helper()
	runtime.LockOSThread() // an open clipboard belongs to the thread that opened it
	defer runtime.UnlockOSThread()
	if !ptOpen(0) {
		t.Fatalf("PRECONDITION: %s: the clipboard cannot be opened", what)
	}
	defer win.CloseClipboard()
	got, ok := ptText(ptCFUnicode)
	if !ok || got != want {
		t.Errorf("DEFECT: %s: the clipboard holds %+q (text: %v), want %+q", what, got, ok, want)
	}
	if !marked {
		return
	}
	if n := ptMarks(); n != len(ptMarkNames) {
		t.Errorf("DEFECT: %s: %d of the marks that keep it out of history and cloud", what, n)
		return
	}
	for _, name := range ptMarkNames[1:] { // the presence of the first is enough, these say "no" by their value
		if b, ok := ptData(ptFormat(name)); !ok || len(b) < 4 || b[0]|b[1]|b[2]|b[3] != 0 {
			t.Errorf("DEFECT: %s: %s = %v, want a DWORD 0", what, name, b)
		}
	}
}

func (s *ptScene) promptShown(t *testing.T) (shown bool) {
	t.Helper()
	done := make(chan struct{})
	s.ui.root.Synchronize(func() {
		mw := helperWins.consent
		shown = mw != nil && win.IsWindowVisible(mw.Handle())
		close(done)
	})
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("the window thread does not answer")
	}
	return shown
}

func TestPasteOnWindows(t *testing.T) {
	if kind := os.Getenv(ptProgramEnv); kind != "" {
		runPasteProgram(t, kind)
		return
	}
	useLocale(t, LocaleEN)
	ui, err := getUIThread()
	if err != nil {
		t.Fatalf("PRECONDITION: no window thread: %v", err)
	}
	cursor := cursorNow()
	t.Cleanup(func() { win.SetCursorPos(cursor.X, cursor.Y) })
	// without injected input there is no click, no typing and no ctrl+v
	win.SetCursorPos(10, 10)
	before := cursorNow()
	ptMouse(t, 25, 25, win.MOUSEEVENTF_MOVE)
	if !waitFor(2*time.Second, func() bool { return cursorNow() != before }) {
		t.Fatal("no injected input: nothing here can be proved")
	}

	s := &ptScene{ui: ui}
	s.other = startPasteProgram(t, "other")
	s.hook = startPasteProgram(t, "hook")
	beside := &ptScene{boxes: startPasteProgram(t, "beside")} // the second program with boxes, for the test's side
	beside.box = ptBoxesOf(t, beside.boxes)
	s.boxes = startPasteProgram(t, "boxes")
	s.box = ptBoxesOf(t, s.boxes)
	chrome := &ptScene{boxes: startPasteProgram(t, "chromium")} // the Chromium-like program, for the test's side
	chrome.box = ptBoxesOf(t, chrome.boxes)
	s.connect(t)

	// The control: without it a box that holds the pasted text would prove nothing.
	t.Run("typed text comes out wrong", func(t *testing.T) {
		for _, box := range []string{"plain", "password"} {
			s.reset(t)
			s.focus(t, box)
			s.tell(t, s.hook, "arm")
			for _, c := range ptTyped { // one by one: what the hook types lands before the next one
				s.pipe.input(t, false, InputEvent{K: "text", S: string(c)})
				time.Sleep(30 * time.Millisecond)
			}
			s.wantBox(t, box, ptMistyped)
		}
	})

	t.Run("pasted text arrives exact", func(t *testing.T) {
		for _, box := range []string{"plain", "password", "rich"} {
			for range 3 {
				s.reset(t)
				s.focus(t, box)
				s.tell(t, s.hook, "arm")
				m := s.paste(t, ptTyped, "", "restored")
				if r, ok := m["reader"]; ok {
					t.Errorf("DEFECT: reader = %v for a reader with a window, want no such field", r)
				}
				s.wantBox(t, box, ptTyped)
				wantClipboard(t, "after a paste into "+box, ptOld, true)
				mark := s.tell(t, s.hook, "seen")
				if got := s.want(t, s.hook, mark, "seen "); got != "seen 0 1" {
					t.Errorf("DEFECT: the hook saw %q (typed packets, presses of V), want no packet and one V", got)
				}
			}
		}
		s.reset(t)
		s.focus(t, "plain")
		s.paste(t, ptUnicode, "", "restored")
		s.wantBox(t, "plain", ptUnicode)
	})

	t.Run("an empty clipboard stays empty", func(t *testing.T) {
		s.reset(t)
		s.tell(t, s.other, "empty")
		s.focus(t, "plain")
		s.paste(t, ptTyped, "", "restored")
		s.wantBox(t, "plain", ptTyped)
		if n, _, _ := procPTCountFormats.Call(); n != 0 {
			t.Errorf("DEFECT: %d formats left on a clipboard that was empty", n)
		}
	})

	for _, box := range []string{"late", "cftext"} {
		t.Run("a program that reads "+box, func(t *testing.T) {
			s.reset(t)
			s.focus(t, box)
			mark := s.boxes.mark()
			s.paste(t, ptTyped, "", "restored")
			if got := s.want(t, s.boxes, mark, "got "+box+" "); got != "got "+box+" "+strconv.QuoteToASCII(ptTyped) {
				t.Errorf("DEFECT: %s, want the pasted text, never the old one", got)
			}
			wantClipboard(t, "after it", ptOld, true)
		})
	}

	t.Run("a program that does not read", func(t *testing.T) {
		s.reset(t)
		s.focus(t, "never")
		began := time.Now()
		s.paste(t, ptTyped, "not_read", "restored")
		if d := time.Since(began); d < pasteReadWait {
			t.Errorf("DEFECT: not_read after %v", d)
		}
		s.wantBox(t, "never", "")
		wantClipboard(t, "not read", ptOld, true)
	})

	// The clicked program comes to the front only when it handles the click. Until then Windows names no window, or
	// still the one before: a paste sent at once must look again, and the program that ctrl+v reaches be given the text.
	// The stall is shorter than pasteFocusWait: with no window in front for longer the answer is no_focus.
	t.Run("a click into another program, then a paste at once", func(t *testing.T) {
		s.reset(t)
		s.tell(t, beside.boxes, "clear")
		s.focus(t, "plain")
		beside.clickStalled(t, "plain", 200*time.Millisecond)
		if front := win.GetForegroundWindow(); front != 0 && front != s.boxes.h {
			t.Fatalf("PRECONDITION: %#x is in front before the clicked program handled the click", front)
		}
		s.paste(t, ptTyped, "", "restored")
		beside.wantBox(t, "plain", ptTyped)
		s.wantBox(t, "plain", "")
		wantClipboard(t, "after it", ptOld, true)
	})

	// The documented limit: a reader without a window cannot be told from any other, and is given nothing.
	t.Run("a program that opens the clipboard without a window", func(t *testing.T) {
		s.reset(t)
		s.focus(t, "nowindow")
		mark := s.boxes.mark()
		m := s.paste(t, ptTyped, "not_read", "restored")
		if m["asked"] != "unknown" {
			t.Errorf("DEFECT: asked = %v, want unknown", m["asked"])
		}
		if got := s.want(t, s.boxes, mark, "got nowindow "); got != "got nowindow none" {
			t.Errorf("DEFECT: %s, want nothing", got)
		}
		s.wantBox(t, "nowindow", "")
		wantClipboard(t, "not read", ptOld, true)
	})

	// sawNothing: the watcher asked, with all the marks on our text, and was never given it.
	sawNothing := func(t *testing.T, mark int) {
		t.Helper()
		time.Sleep(300 * time.Millisecond)
		lines := said(s.other, mark)
		if !slices.Contains(lines, fmt.Sprintf("watched %d none", len(ptMarkNames))) {
			t.Errorf("DEFECT: the watcher never met our marked text unread: %v", lines)
		}
		for _, l := range lines {
			if strings.HasSuffix(l, strconv.QuoteToASCII(ptTyped)) {
				t.Errorf("DEFECT: the watcher was given the pasted text: %s", l)
			}
		}
	}

	t.Run("a program that watches the clipboard", func(t *testing.T) {
		s.reset(t)
		s.tell(t, s.other, "watch")
		t.Cleanup(func() { s.tell(t, s.other, "unwatch") })
		s.focus(t, "never")
		mark := s.other.mark()
		if m := s.paste(t, ptTyped, "not_read", "restored"); m["asked"] != "other" {
			t.Errorf("DEFECT: asked = %v, want other: a watcher's read is not the target's", m["asked"])
		}
		sawNothing(t, mark)

		// refused first, the target still gets the text: the format stays delayed
		s.reset(t)
		s.focus(t, "late")
		mark = s.other.mark()
		s.paste(t, ptTyped, "", "restored")
		s.wantBox(t, "late", ptTyped)
		sawNothing(t, mark)
	})

	for _, c := range []struct {
		cmd    string
		format func() uintptr
	}{
		{"html", func() uintptr { return ptFormat("HTML Format") }},
		{"files", func() uintptr { return ptCFHDrop }},
		{"picture", func() uintptr { return ptCFDIB }},
	} {
		t.Run("a clipboard with "+c.cmd+" is left alone", func(t *testing.T) {
			s.reset(t)
			if c.cmd == "html" {
				s.setText(t, c.cmd, ptOld)
			} else {
				s.tell(t, s.other, c.cmd)
			}
			s.focus(t, "plain")
			seq, _, _ := procPTSequenceNumber.Call()
			s.paste(t, ptTyped, "clipboard_not_text", "")
			if now, _, _ := procPTSequenceNumber.Call(); now != seq {
				t.Errorf("DEFECT: the clipboard was changed (sequence %d, now %d)", seq, now)
			}
			if !win.IsClipboardFormatAvailable(uint32(c.format())) {
				t.Errorf("DEFECT: the %s is gone", c.cmd)
			}
			s.wantBox(t, "plain", "")
		})
	}

	// lateWaits starts a paste into the box that reads late and returns once ctrl+v is there.
	lateWaits := func(t *testing.T) (req string, mark, boxMark int) {
		t.Helper()
		s.reset(t)
		s.focus(t, "late")
		boxMark = s.boxes.mark()
		req, mark = s.send(t, ptTyped)
		s.want(t, s.boxes, boxMark, "v late")
		return req, mark, boxMark
	}

	t.Run("another program sets the clipboard before the read", func(t *testing.T) {
		req, mark, boxMark := lateWaits(t)
		s.setText(t, "set", ptOther)
		s.result(t, req, mark, "not_read", "changed_by_other")
		wantClipboard(t, "their text stays", ptOther, false)
		s.want(t, s.boxes, boxMark, "got late ")

		// exactly our text: it must not stay behind
		req, mark, boxMark = lateWaits(t)
		s.setText(t, "set", ptTyped)
		s.result(t, req, mark, "not_read", "restored")
		wantClipboard(t, "our text set by another", ptOld, true)
		s.want(t, s.boxes, boxMark, "got late ")
	})

	t.Run("another program sets the clipboard after the read", func(t *testing.T) {
		req, mark, boxMark := lateWaits(t)
		s.want(t, s.boxes, boxMark, "got late ")
		s.setText(t, "set", ptOther) // within the settle time
		s.result(t, req, mark, "", "changed_by_other")
		s.wantBox(t, "late", ptTyped)
		wantClipboard(t, "their text stays", ptOther, false)
	})

	t.Run("the clipboard is locked at the start", func(t *testing.T) {
		s.reset(t)
		s.focus(t, "plain")
		s.tell(t, s.other, "lock")
		t.Cleanup(func() { s.tell(t, s.other, "unlock") })
		s.paste(t, ptTyped, "clipboard_busy", "")
		s.tell(t, s.other, "unlock")
		s.wantBox(t, "plain", "")
		wantClipboard(t, "locked", ptOld, false)
	})

	t.Run("the clipboard is locked when it is to be put back", func(t *testing.T) {
		req, mark, boxMark := lateWaits(t)
		s.want(t, s.boxes, boxMark, "got late ")
		lockMark := s.tell(t, s.other, "lock")
		t.Cleanup(func() { s.tell(t, s.other, "unlock") })
		if got := s.want(t, s.other, lockMark, "locked "); got != "locked "+strconv.QuoteToASCII(ptTyped) {
			t.Fatalf("PRECONDITION: the lock came too late: %s", got)
		}
		time.Sleep(time.Second)
		s.pipe.mu.Lock()
		for _, m := range s.pipe.got[mark:] {
			if m["t"] == "paste_result" {
				t.Errorf("DEFECT: answered while the clipboard could not be put back: %v", m)
			}
		}
		s.pipe.mu.Unlock()
		s.tell(t, s.other, "unlock")
		s.result(t, req, mark, "", "restored")
		wantClipboard(t, "after the lock", ptOld, true)
	})

	t.Run("a modifier key is held", func(t *testing.T) {
		s.reset(t)
		s.focus(t, "plain")
		ptPersonKey(t, win.VK_SHIFT, true)
		t.Cleanup(func() { ptPersonKey(t, win.VK_SHIFT, false) })
		if !waitFor(2*time.Second, func() bool { return keyIsDown(win.VK_SHIFT) }) {
			t.Fatal("no injected input: shift does not go down")
		}
		s.paste(t, ptTyped, "modifier_held", "")
		if !keyIsDown(win.VK_SHIFT) {
			t.Error("DEFECT: the person's shift was let go for them")
		}
		s.wantBox(t, "plain", "")
		wantClipboard(t, "shift held", ptOld, false)
	})

	t.Run("our own window has the keyboard", func(t *testing.T) {
		s.reset(t)
		s.focus(t, "plain") // the last input is ours, so we may bring a window of ours to the front
		var indicator win.HWND
		done := make(chan struct{})
		s.ui.root.Synchronize(func() {
			if mw := helperWins.ind; mw != nil {
				indicator = mw.Handle()
			}
			close(done)
		})
		<-done
		if indicator != 0 {
			s.tell(t, s.boxes, "front", strconv.FormatUint(uint64(indicator), 10))
		}
		if indicator == 0 || !waitFor(3*time.Second, func() bool { return win.GetForegroundWindow() == indicator }) {
			t.Fatalf("PRECONDITION: the indicator %#x does not come to the front", indicator)
		}
		s.paste(t, ptTyped, "own_window", "")
		wantClipboard(t, "own window", ptOld, false)

		// away from it with a click that is handled a moment later: the paste behind the click waits that moment
		s.tell(t, beside.boxes, "clear")
		beside.clickStalled(t, "plain", pasteFocusWait/2)
		s.paste(t, ptTyped, "", "restored")
		beside.wantBox(t, "plain", ptTyped)
	})

	t.Run("a consent prompt is up", func(t *testing.T) {
		s.reset(t)
		s.focus(t, "plain")
		mark := s.pipe.mark()
		s.pipe.send(t, ConsentRequestMsg{T: "consent_request", Operator: "Bob", Mode: "ask", Kind: "manual", TimeoutS: 8, Join: true})
		if !waitFor(5*time.Second, func() bool { return s.promptShown(t) }) {
			t.Fatal("PRECONDITION: no prompt")
		}
		s.paste(t, ptTyped, "prompt_open", "")
		wantClipboard(t, "prompt up", ptOld, false)
		s.pipe.await(t, mark, "consent_result", 20*time.Second)
		if !waitFor(5*time.Second, func() bool { return !s.promptShown(t) }) {
			t.Fatal("PRECONDITION: the prompt stays")
		}
		time.Sleep(200 * time.Millisecond) // the runner takes input again
		s.focus(t, "plain")
		s.paste(t, ptTyped, "", "restored")
		s.wantBox(t, "plain", ptTyped)
	})

	// A reader without a window is given the text while a Chromium window is in front (`cfront`) or has the focus
	// (`embedded`), and the answer says that who read it could not be told.
	t.Run("a Chromium window is read without a window", func(t *testing.T) {
		for _, c := range []struct {
			in   *ptScene
			name string
		}{{chrome, "cfront"}, {s, "embedded"}} {
			for range 3 {
				s.reset(t)
				s.tell(t, chrome.boxes, "clear")
				c.in.focus(t, c.name)
				m := s.paste(t, ptTyped, "", "restored")
				if m["reader"] != "unverified" {
					t.Errorf("DEFECT: %s: reader = %v, want unverified", c.name, m["reader"])
				}
				c.in.wantBox(t, c.name, ptTyped)
				wantClipboard(t, "after a paste into "+c.name, ptOld, true)
			}
		}
	})

	// `clate` reads a second after ctrl+v: what is in front is looked at then, not remembered from the send.
	t.Run("the focus leaves a Chromium window before the read", func(t *testing.T) {
		s.reset(t)
		s.tell(t, chrome.boxes, "clear")
		chrome.focus(t, "clate")
		keyed := chrome.boxes.mark()
		req, mark := s.send(t, ptTyped)
		s.want(t, chrome.boxes, keyed, "v clate")
		s.focus(t, "plain")
		if lines := said(chrome.boxes, keyed); slices.ContainsFunc(lines, func(l string) bool { return strings.HasPrefix(l, "got ") }) {
			t.Fatalf("PRECONDITION: clate read before the focus had left: %v", lines)
		}
		m := s.result(t, req, mark, "not_read", "restored")
		if m["asked"] != "unknown" {
			t.Errorf("DEFECT: asked = %v, want unknown", m["asked"])
		}
		if r, ok := m["reader"]; ok {
			t.Errorf("DEFECT: reader = %v on a paste that was not read", r)
		}
		if got := s.want(t, chrome.boxes, keyed, "got clate "); got != "got clate none" {
			t.Errorf("DEFECT: %s, want nothing", got)
		}
		chrome.wantBox(t, "clate", "")
		s.wantBox(t, "plain", "")
		wantClipboard(t, "not read", ptOld, true)
	})

	// Another program reads first. The target reads the same text a second later, which is why it stays longer.
	t.Run("a background reader without a window reads first", func(t *testing.T) {
		s.reset(t)
		s.tell(t, chrome.boxes, "clear")
		chrome.focus(t, "clate")
		keyed := chrome.boxes.mark()
		req, mark := s.send(t, ptTyped)
		s.want(t, chrome.boxes, keyed, "v clate")
		took := s.tell(t, s.other, "take")
		if lines := said(chrome.boxes, keyed); slices.ContainsFunc(lines, func(l string) bool { return strings.HasPrefix(l, "got ") }) {
			t.Fatalf("PRECONDITION: clate read before the other program: %v", lines)
		}
		if got := s.want(t, s.other, took, "got take "); got != "got take "+strconv.QuoteToASCII(ptTyped) {
			t.Errorf("DEFECT: %s, want the pasted text", got)
		}
		if got := s.want(t, chrome.boxes, keyed, "got clate "); got != "got clate "+strconv.QuoteToASCII(ptTyped) {
			t.Errorf("DEFECT: %s, want the pasted text, never the old one", got)
		}
		m := s.result(t, req, mark, "", "restored")
		if m["reader"] != "unverified" {
			t.Errorf("DEFECT: reader = %v, want unverified", m["reader"])
		}
		chrome.wantBox(t, "clate", ptTyped)
		wantClipboard(t, "after it", ptOld, true)
	})

	// Drives a paste directly, with the chord in the test's hand: a reader without a window is served from ctrl+v on,
	// not before, and not after a chord that was refused or failed.
	t.Run("a reader without a window is served from ctrl+v on", func(t *testing.T) {
		runtime.LockOSThread() // the clipboard of a paste is opened and closed by one thread
		defer runtime.UnlockOSThread()
		take := func(arg ...string) string {
			mark := s.tell(t, s.other, "take", arg...)
			return s.want(t, s.other, mark, "got take ")
		}
		wantTake := func(when, want string, arg ...string) {
			t.Helper()
			if got := take(arg...); got != "got take "+want {
				t.Errorf("DEFECT: %s: %s, want %s", when, got, want)
			}
		}
		live := func() *winPaste {
			t.Helper()
			var found []*winPaste
			pasteWindows.Range(func(_, v any) bool {
				found = append(found, v.(*winPaste))
				return true
			})
			if len(found) != 1 {
				t.Fatalf("PRECONDITION: %d paste windows: %s", len(found), ptPasteWindowStates())
			}
			return found[0]
		}
		begin := func(send func(chord func() error) (bool, error)) (PasteRun, string) {
			s.reset(t)
			s.tell(t, chrome.boxes, "clear")
			chrome.focus(t, "cnever")
			run, code := beginPasteWindows(utf16.Encode([]rune(ptTyped)), time.Now().Add(5*time.Second), send)
			if run == nil {
				t.Fatalf("PRECONDITION: the paste does not begin: %q", code)
			}
			return run, code
		}
		nothingGiven := func(when string, run PasteRun) {
			t.Helper()
			wantTake(when, "none")
			if r := run.Reader(); r != "" {
				t.Errorf("DEFECT: %s: Reader() = %q", when, r)
			}
			if signalled(run.Read()) {
				t.Errorf("DEFECT: %s: the text counts as read", when)
			}
		}
		end := func(run PasteRun) {
			t.Helper()
			if got := run.PutBack(); got != "restored" {
				t.Errorf("DEFECT: PutBack = %q, want restored", got)
			}
			run.End()
			if p := run.(*winPaste); p.serving.Load() || p.sending.Load() {
				t.Error("DEFECT: after End the window would still give its text")
			}
			wantClipboard(t, "after it", ptOld, true)
		}

		run, code := begin(func(func() error) (bool, error) { // a prompt is up: the chord is not run
			wantTake("before the chord", "none")
			if a := live().Asked(); a != "unknown" {
				t.Errorf("DEFECT: before the chord: Asked() = %q, want unknown", a)
			}
			return true, nil
		})
		if code != "prompt_open" {
			t.Errorf("DEFECT: code = %q, want prompt_open", code)
		}
		nothingGiven("after a chord that was refused", run)
		end(run)

		run, code = begin(func(chord func() error) (bool, error) {
			if err := chord(); err != nil {
				t.Errorf("PRECONDITION: ctrl+v is not sent: %v", err)
			}
			return false, errors.New("an invented failure of the keys")
		})
		if code != "keys_failed" {
			t.Errorf("DEFECT: code = %q, want keys_failed", code)
		}
		nothingGiven("after keys_failed", run)
		end(run)

		run, code = begin(func(chord func() error) (bool, error) {
			err := chord()
			if r := live().Reader(); r != "" {
				t.Errorf("DEFECT: Reader() = %q before anything was read", r)
			}
			wantTake("another program through its window", "none", "window")
			wantTake("after the chord", strconv.QuoteToASCII(ptTyped))
			return false, err
		})
		if code != "" {
			t.Errorf("DEFECT: code = %q, want success", code)
		}
		if r := run.Reader(); r != "unverified" {
			t.Errorf("DEFECT: Reader() = %q, want unverified", r)
		}
		if !signalled(run.Read()) {
			t.Error("DEFECT: the text does not count as read")
		}
		end(run)
	})

	// last: it ends the runner
	t.Run("the run ends while the read is waited for", func(t *testing.T) {
		s.reset(t)
		s.focus(t, "never")
		mark := s.boxes.mark()
		s.send(t, ptTyped)
		s.want(t, s.boxes, mark, "v never")
		began := time.Now()
		s.stop()
		s.stop = func() {}
		if d := time.Since(began); d >= pasteReadWait-time.Second {
			t.Errorf("DEFECT: the run took %v to end: it waited for the read", d)
		}
		wantClipboard(t, "after the run", ptOld, true)
		s.wantBox(t, "never", "")
	})
}

// The next three need no input: they drive the clipboard side of a paste directly.

// ptClipboard replaces the clipboard with mem, or only empties it when mem is 0.
func ptClipboard(t *testing.T, mem win.HGLOBAL) {
	t.Helper()
	if !ptOpen(0) {
		t.Fatal("PRECONDITION: the clipboard does not open")
	}
	defer win.CloseClipboard()
	if !win.EmptyClipboard() || (mem != 0 && !pasteSet(pasteCFUnicodeText, mem)) {
		t.Fatal("PRECONDITION: the clipboard is not set")
	}
}

// The restore of a paste whose window the worker is refused (another desktop; here a window that is gone).
func TestWindowsPastePutBackWithoutItsWindow(t *testing.T) {
	runtime.LockOSThread() // the clipboard is opened and closed by one thread
	defer runtime.UnlockOSThread()
	gone := win.CreateWindowEx(0, syscall.StringToUTF16Ptr("STATIC"), nil, 0, 0, 0, 0, 0, win.HWND_MESSAGE, 0,
		win.GetModuleHandle(nil), nil)
	if gone == 0 || !win.DestroyWindow(gone) {
		t.Fatal("PRECONDITION: no window that is gone")
	}
	if r, _, _ := procPTOpenClipboard.Call(uintptr(gone)); r != 0 {
		win.CloseClipboard()
		t.Fatal("PRECONDITION: the clipboard opens for a window that is gone")
	}
	for _, c := range []struct {
		name, there, verdict, after string
		emptied, kept               bool
	}{
		{"our text", "typed-marker-42", "restored", "old text", false, false},
		{"another text", "their text", "changed_by_other", "their text", false, false},
		{"emptied by an earlier try", "", "restored", "old text", true, false},
		// a restore that waits has no text to compare with: only the owner tells
		{"kept, our text but another owner", "typed-marker-42", "changed_by_other", "typed-marker-42", false, true},
		{"kept, emptied by an earlier try", "", "restored", "old text", true, true},
	} {
		p := newWinPaste(nil, utf16.Encode([]rune("typed-marker-42")))
		p.hwnd, p.old, p.hadText, p.emptied = gone, utf16.Encode([]rune("old text")), true, c.emptied
		if c.there == "" {
			ptClipboard(t, 0)
		} else {
			ptClipboard(t, pasteUnicode(utf16.Encode([]rune(c.there))))
		}
		got := ""
		if c.kept {
			p.kept.Store(true) // as Keep leaves it
			p.text = nil
			got = ptPutBackKept(p)
		} else {
			got = p.PutBack()
		}
		if got != c.verdict {
			t.Errorf("%s: PutBack = %q, want %q", c.name, got, c.verdict)
		}
		if got, err := clipboardGetText(); err != nil || got != c.after {
			t.Errorf("%s: the clipboard holds %q (%v), want %q", c.name, got, err, c.after)
		}
		if c.verdict == "restored" && ptMarks() != len(ptMarkNames) {
			t.Errorf("%s: the restored text has %d marks", c.name, ptMarks())
		}
	}
}

func TestWindowsPasteLeavesAVeryLargeText(t *testing.T) {
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	ptClipboard(t, pasteUnicode(slices.Repeat([]uint16{'a'}, pasteMaxOld/2)))
	defer ptClipboard(t, 0)
	p := newWinPaste(nil, utf16.Encode([]rune("typed-marker-42")))
	if !p.show() {
		t.Fatal("no paste window")
	}
	defer p.End()
	before, _, _ := procPTSequenceNumber.Call()
	changed, code := p.put()
	if after, _, _ := procPTSequenceNumber.Call(); changed || code != "clipboard_not_text" || after != before {
		t.Errorf("put = %v, %q, sequence %d -> %d; want the clipboard left alone", changed, code, before, after)
	}
}

func TestWindowsPasteWindowEndsWhenAnotherClosesIt(t *testing.T) {
	p := newWinPaste(nil, nil)
	if !p.show() {
		t.Fatal("no paste window")
	}
	win.SendMessage(p.hwnd, win.WM_CLOSE, 0, 0)
	select {
	case <-p.lost:
	case <-time.After(2 * time.Second):
		t.Error("DEFECT: a destroyed window does not count as lost")
	}
	p.End()
	select {
	case <-p.done:
	case <-time.After(2 * time.Second):
		t.Error("DEFECT: the window thread stays after its window")
	}
}
