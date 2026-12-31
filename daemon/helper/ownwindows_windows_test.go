// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"net"
	"os"
	"slices"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"
	"unsafe"

	"github.com/lxn/walk"
	"github.com/lxn/win"
	"golang.org/x/sys/windows"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// Remote input does nothing in the helper's own windows (PROTOCOL.md "Remote input and the PC's own windows"): not on
// Abort, not on a consent prompt, not by keys; a viewer alone may drag by the title bar. Real windows and injected
// input: a viewer's and an agent's go the way the program sends them, the person's carries no mark. Every "does
// nothing" has the person's counterpart beside it, and the count of what was refused says that the input did arrive.
// Like TestIndicatorPlaceOnWindows it needs the common controls v6 manifest, so CI runs it in the same step
// (docs/ci.md). No part of it may be skipped with t.Skip, and without injected input it fails.
//
// DEFECT is a failure of the program, PRECONDITION one of the test's own scene, PROBE an observation.

var procOwnGetAsyncKeyState = modUser32.NewProc("GetAsyncKeyState")

var remoteSenders = []sender{senderViewer, senderAgent}

var errStillUp = errors.New("still visible")

func keyIsDown(vk int) bool {
	r, _, _ := procOwnGetAsyncKeyState.Call(uintptr(vk))
	return r&0x8000 != 0
}

type ownRig struct {
	*focusRig
	hooks *refusals // where the hooks count while no runner does
}

// ownPart is one part: the focus rig's clean start, and nothing counted yet.
func (o *ownRig) ownPart(t *testing.T, name string, f func(t *testing.T)) {
	t.Helper()
	o.part(t, name, func(t *testing.T) {
		hookRefusals.Store(o.hooks)
		o.hooks.take()
		f(t)
	})
}

// wantRefused wants the hooks to have counted exactly want, by "window by", since the last call.
func (o *ownRig) wantRefused(t *testing.T, what string, want map[string]int) {
	t.Helper()
	got := map[string]int{}
	add := func() {
		for _, m := range o.hooks.take() {
			got[m.Window+" "+m.By] += m.Count
		}
	}
	waitFor(2*time.Second, func() bool { add(); return maps.Equal(got, want) })
	time.Sleep(300 * time.Millisecond)
	add()
	if !maps.Equal(got, want) {
		t.Errorf("DEFECT: %s: refused %v, want %v", what, got, want)
	}
}

// untouched wants the program before in front at every reading of a trail.
func (o *ownRig) untouched(t *testing.T, what string, seen []win.HWND) {
	t.Helper()
	for _, h := range seen {
		if h != o.before.h {
			t.Errorf("DEFECT: %s: in front was %s, not only the program before", what, o.describe(h))
			return
		}
	}
}

// chord presses the keys in turn and lets them go in reverse.
func (o *ownRig) chord(t *testing.T, vks ...uint16) {
	t.Helper()
	send := func(vk uint16, down bool) {
		if err := o.vkey(vk, down); err != nil {
			t.Fatalf("PRECONDITION: injected key %d: %v", vk, err)
		}
	}
	for _, vk := range vks {
		send(vk, true)
	}
	for _, vk := range slices.Backward(vks) {
		send(vk, false)
	}
	time.Sleep(150 * time.Millisecond)
}

// remoteKeys sends, as a viewer and as an agent, the keys that would answer, press or close a window in front.
func (o *ownRig) remoteKeys(t *testing.T, h win.HWND, window string, check func(what string)) {
	t.Helper()
	focus := focusOf(t, h).focus
	for _, who := range remoteSenders {
		o.by(who, func() {
			for _, c := range [][]uint16{{win.VK_TAB}, {win.VK_SPACE}, {win.VK_RETURN}, {win.VK_ESCAPE},
				{win.VK_MENU, win.VK_F4}, {win.VK_MENU, win.VK_SPACE}} {
				o.chord(t, c...)
			}
			if err := o.emit(ResolvedInputEvent{Kind: "text", Text: "yЖ"}); err != nil {
				t.Fatalf("PRECONDITION: injected text: %v", err)
			}
		})
		// 6 keys, the Alt of two of them, 2 characters
		o.wantRefused(t, who.String()+" keys", map[string]int{window + " " + who.String(): 10})
		if now := focusOf(t, h).focus; now != focus {
			t.Errorf("DEFECT: %s keys moved the focus from %#x to %#x", who, focus, now)
		}
		if got := win.GetForegroundWindow(); got != h {
			t.Errorf("DEFECT: %s keys: in front is %s", who, o.describe(got))
		}
		if drag.held.Load() != 0 {
			t.Errorf("DEFECT: %s keys opened a menu or a move", who)
		}
		check(who.String() + " keys")
	}
}

// answered takes the answer of a prompt, if there is one.
func answered(c *ConsentCountdown) (ConsentResult, bool) {
	select {
	case v := <-c.decision:
		return v, true
	default:
		return "", false
	}
}

func wantAnswer(t *testing.T, c *ConsentCountdown, want ConsentResult, what string) {
	t.Helper()
	if got := c.Wait(context.Background(), 3*time.Second); got != want {
		t.Errorf("DEFECT: %s: the answer is %v, want %v", what, got, want)
	}
}

// captionButton is a point where Windows answers hit, one of the buttons at the right of the title bar, to a sent
// WM_NCHITTEST. Good for the close box only: for the minimize box see minimizeBox.
func captionButton(t *testing.T, h win.HWND, hit uintptr) (int, int) {
	t.Helper()
	_, y := hitPointOf(t, h, win.HTCAPTION)
	r := rectOfWindow(h)
	var found []int
	for x := r.R - 1; x > r.L; x -= 2 {
		if win.SendMessage(h, win.WM_NCHITTEST, 0, lparam(x, y)) == hit {
			found = append(found, x)
		}
	}
	if len(found) == 0 {
		t.Fatalf("PRECONDITION: no point of the title bar of %v answers hit %d", r, hit)
	}
	return found[len(found)/2], y
}

// minimizeBox is the middle of the minimize box of h, a window of this process, as the person's pointer meets it.
// WM_NCHITTEST sent by a program does not tell: on Windows Server 2025 it answers HTMINBUTTON at points where the
// real pointer is on the maximize box. From the left, up to the first point past the box.
func (o *ownRig) minimizeBox(t *testing.T, h win.HWND) (int, int) {
	t.Helper()
	_, y := hitPointOf(t, h, win.HTCAPTION)
	r := rectOfWindow(h)
	saw := o.spy(t, h)
	defer saw()
	var found []int
	var said []int32
	o.by(senderPerson, func() {
		for x := (r.L + r.R) / 2; x < r.R; x += 6 {
			o.cursorTo(t, x, y)
			hit := int32(win.HTNOWHERE)
			waitFor(300*time.Millisecond, func() bool {
				msgSpy.Lock()
				defer msgSpy.Unlock()
				if msgSpy.hwnd != h || msgSpy.at != cursorNow() {
					return false
				}
				hit = msgSpy.hit
				return true
			})
			said = append(said, hit)
			if hit == win.HTMINBUTTON {
				found = append(found, x)
			} else if len(found) > 0 {
				return
			}
		}
	})
	if len(found) == 0 {
		t.Fatalf("PRECONDITION: the pointer meets no minimize box on the title bar of %v: hits %v", r, said)
	}
	return found[len(found)/2], y
}

// refusedOnPrompt clicks as a viewer and as an agent on everything of a prompt: nothing is answered, moved or
// brought to the front.
func (o *ownRig) refusedOnPrompt(t *testing.T, h win.HWND, countdown *ConsentCountdown) {
	t.Helper()
	at := rectOfWindow(h)
	ax, ay := middle(rectOfWindow(o.promptButton(t, h, Current().ConsentAllowLabel)))
	dx, dy := middle(rectOfWindow(o.promptButton(t, h, Current().ConsentDenyLabel)))
	cx, cy := captionButton(t, h, win.HTCLOSE)
	tx, ty := hitPointOf(t, h, win.HTCAPTION)
	for _, who := range remoteSenders {
		stop := o.trail(t)
		o.by(who, func() {
			o.click(t, ax, ay, h)
			o.click(t, dx, dy, h)
			o.click(t, cx, cy, h)
			o.click(t, tx, ty, h)
			o.rightClick(t, tx, ty, h)
		})
		o.wantRefused(t, who.String()+" clicks on the prompt", map[string]int{"prompt " + who.String(): 5})
		o.untouched(t, who.String()+" clicks on the prompt", stop())
		if v, ok := answered(countdown); ok {
			t.Errorf("DEFECT: %s answered the prompt: %v", who, v)
		}
		if now := rectOfWindow(h); now != at || drag.held.Load() != 0 || !win.IsWindowVisible(h) {
			t.Errorf("DEFECT: %s: the prompt was at %v, now %v, held %#x", who, at, now, drag.held.Load())
		}
	}
}

// grabTitle presses on the title bar of h and moves past the drag threshold.
func (o *ownRig) grabTitle(t *testing.T, h win.HWND) (x, y int) {
	t.Helper()
	x, y = hitPointOf(t, h, win.HTCAPTION)
	o.press(t, x, y, win.HTCAPTION)
	for i := 1; i <= 4; i++ {
		o.cursorTo(t, x-3*i, y)
		time.Sleep(30 * time.Millisecond)
	}
	return x, y
}

// slide moves the pointer to x,y in steps and gives where h is once it stands still.
func (o *ownRig) slide(t *testing.T, h win.HWND, x, y int) pxRect {
	t.Helper()
	from := cursorNow()
	for i := 1; i <= 10; i++ {
		o.cursorTo(t, int(from.X)+(x-int(from.X))*i/10, int(from.Y)+(y-int(from.Y))*i/10)
		time.Sleep(20 * time.Millisecond)
	}
	last, since := rectOfWindow(h), time.Now()
	waitFor(3*time.Second, func() bool {
		if r := rectOfWindow(h); r != last {
			last, since = r, time.Now()
		}
		return time.Since(since) >= 200*time.Millisecond
	})
	return last
}

// ---- the quick exe's windows ----

// quickWindow makes the window of the quick exe at a place that leaves the program before free.
func (o *ownRig) quickWindow(t *testing.T) (*walkQuickWindow, win.HWND) {
	t.Helper()
	q, err := NewQuickWindow("Connecting")
	if err != nil {
		t.Fatalf("PRECONDITION: the quick window: %v", err)
	}
	w := q.(*walkQuickWindow)
	mw, _, _ := w.parts()
	h := mw.Handle()
	t.Cleanup(func() {
		o.letGo(t)
		w.Close()
		if !waitFor(3*time.Second, func() bool { return !win.IsWindowVisible(h) }) {
			t.Error("PRECONDITION: the quick window does not go")
		}
	})
	o.moveAside(t, h)
	o.names[h] = "quick window"
	return w, h
}

func (o *ownRig) moveAside(t *testing.T, h win.HWND) {
	t.Helper()
	work, _ := trayWorkArea()
	o.onUI(t, func() {
		win.SetWindowPos(h, win.HWND_TOPMOST, int32(work.L+420), int32(work.T+300), 0, 0,
			win.SWP_NOSIZE|win.SWP_NOACTIVATE)
	})
}

// styleBits are the styles of h that say how it gets the keyboard and whether it is on the taskbar.
func styleBits(h win.HWND) uint32 {
	return uint32(win.GetWindowLong(h, win.GWL_EXSTYLE)) &
		(win.WS_EX_NOACTIVATE | win.WS_EX_APPWINDOW | win.WS_EX_TOOLWINDOW)
}

func wantSessionStyles(t *testing.T, what string, h win.HWND) {
	t.Helper()
	if got, want := styleBits(h), uint32(win.WS_EX_NOACTIVATE|win.WS_EX_APPWINDOW); got != want {
		t.Errorf("DEFECT: %s: ex style bits %#x, want %#x (WS_EX_NOACTIVATE and WS_EX_APPWINDOW)", what, got, want)
	}
}

// minimizes wants the person's click on the minimize box to minimize h and to leave it so.
func (o *ownRig) minimizes(t *testing.T, h win.HWND, when string) {
	t.Helper()
	x, y := o.minimizeBox(t, h)
	before := o.sceneOf(t, h, x, y)
	saw := o.spy(t, h)
	o.click(t, x, y, h)
	if !waitFor(3*time.Second, func() bool { return win.IsIconic(h) }) {
		t.Errorf("DEFECT: %s: the quick window does not minimize\nbefore the click: %s\nafter it: %s\nmessages:\n%s",
			when, before, o.sceneOf(t, h, x, y), saw())
		t.FailNow()
	}
	saw()
	time.Sleep(1200 * time.Millisecond)
	if !win.IsIconic(h) {
		t.Errorf("DEFECT: %s: the quick window does not stay minimized", when)
	}
}

// restores does what a click on the taskbar button does.
func (o *ownRig) restores(t *testing.T, h win.HWND, when string) {
	t.Helper()
	procFocusShowWindowAsync.Call(uintptr(h), win.SW_RESTORE)
	if !waitFor(3*time.Second, func() bool { return !win.IsIconic(h) && win.IsWindowVisible(h) }) {
		t.Fatalf("DEFECT: %s: the quick window is not restored", when)
	}
}

func wantClosed(t *testing.T, w *walkQuickWindow, what string) {
	t.Helper()
	select {
	case <-w.Closed():
	case <-time.After(2 * time.Second):
		t.Errorf("DEFECT: %s does not close the quick window", what)
	}
}

func noAbort(t *testing.T, w *walkQuickWindow, what string) {
	t.Helper()
	select {
	case <-w.AbortChan():
		t.Errorf("DEFECT: %s pressed Abort", what)
	default:
	}
	select {
	case <-w.Closed():
		t.Errorf("DEFECT: %s closed the quick window", what)
	default:
	}
}

func wantAbort(t *testing.T, w *walkQuickWindow, what string) {
	t.Helper()
	select {
	case <-w.AbortChan():
	case <-time.After(2 * time.Second):
		t.Errorf("DEFECT: %s does not abort", what)
	}
}

// ownMenu is the popup menu of our own process that is on screen; 0: none.
func ownMenu() win.HWND {
	for _, h := range onDesk() {
		var pid uint32
		var class [16]uint16
		win.GetWindowThreadProcessId(h, &pid)
		win.GetClassName(h, &class[0], len(class))
		if pid == uint32(os.Getpid()) && syscall.UTF16ToString(class[:]) == "#32768" {
			return h
		}
	}
	return 0
}

// hideSession ends the session of the quick window and waits for its plain look.
func (o *ownRig) hideSession(t *testing.T, w *walkQuickWindow, h win.HWND) {
	t.Helper()
	w.HideIndicator()
	if !waitFor(3*time.Second, func() bool {
		return slices.ContainsFunc(focusDescendants(h, "Button"), func(b win.HWND) bool { return readText(b) == Current().QuickCloseBtn })
	}) {
		t.Fatal("DEFECT: after the session the quick window has no Close button")
	}
}

// ---- what a failure says ----

var procOwnUnhookWindowsHookEx = modUser32.NewProc("UnhookWindowsHookEx")

// msgSpy records, for the checks and the text of a failure, the mouse messages that the window thread takes from its
// queue and what is sent to one window. Its hook is put on after the program's, so it runs before it and sees also
// what that one drops.
var msgSpy struct {
	sync.Mutex
	start time.Time
	old   uintptr // the window's own procedure
	lines []string
	at    win.POINT // where the latest mouse message was, over which window and with which hit
	hwnd  win.HWND
	hit   int32
}

func spySay(format string, a ...any) {
	msgSpy.Lock()
	defer msgSpy.Unlock()
	msgSpy.lines = append(msgSpy.lines,
		fmt.Sprintf("+%dms ", time.Since(msgSpy.start).Milliseconds())+fmt.Sprintf(format, a...))
}

var msgSpyHook = syscall.NewCallback(func(code, wParam, lParam uintptr) uintptr {
	if int32(code) >= 0 {
		m := *(**mouseHookStruct)(unsafe.Pointer(&lParam))
		msgSpy.Lock()
		msgSpy.at, msgSpy.hwnd, msgSpy.hit = m.pt, m.hwnd, int32(m.hit)
		msgSpy.Unlock()
		spySay("queue %#x hwnd %#x at %d,%d hit %d extra %#x code %d",
			wParam, m.hwnd, m.pt.X, m.pt.Y, int32(m.hit), m.extra, int32(code))
	}
	r, _, _ := procCallNextHookEx.Call(0, code, wParam, lParam)
	return r
})

var msgSpyProc = syscall.NewCallback(func(h, msg, wp, lp uintptr) uintptr {
	switch uint32(msg) {
	case win.WM_MOUSEACTIVATE, win.WM_ACTIVATE, win.WM_NCLBUTTONDOWN, win.WM_NCLBUTTONUP, win.WM_LBUTTONDOWN,
		win.WM_LBUTTONUP, win.WM_CAPTURECHANGED, win.WM_SYSCOMMAND, win.WM_SIZE, win.WM_SHOWWINDOW,
		win.WM_ENTERSIZEMOVE, win.WM_EXITSIZEMOVE, win.WM_ENTERMENULOOP:
		spySay("sent %#x wp %#x lp %#x", msg, wp, lp)
	case win.WM_WINDOWPOSCHANGED: // walk answers it itself for a MainWindow, so no WM_SIZE follows
		spySay("pos changed, iconic %v", win.IsIconic(win.HWND(h)))
	}
	msgSpy.Lock()
	old := msgSpy.old
	msgSpy.Unlock()
	return win.CallWindowProc(old, win.HWND(h), uint32(msg), wp, lp)
})

// spy puts msgSpy on the window thread and on h, a window of this process. The function it gives takes it off and
// gives what it saw.
func (o *ownRig) spy(t *testing.T, h win.HWND) (saw func() string) {
	t.Helper()
	msgSpy.Lock()
	msgSpy.start, msgSpy.lines = time.Now(), nil
	msgSpy.at, msgSpy.hwnd, msgSpy.hit = win.POINT{}, 0, 0
	msgSpy.Unlock()
	var hook, old uintptr
	o.onUI(t, func() {
		hook, _, _ = procSetWindowsHookEx.Call(whMouse, msgSpyHook, 0, uintptr(windows.GetCurrentThreadId()))
		old = win.SetWindowLongPtr(h, win.GWLP_WNDPROC, msgSpyProc)
		msgSpy.Lock()
		msgSpy.old = old
		msgSpy.Unlock()
	})
	off := sync.OnceFunc(func() {
		if !o.tryUI(func() {
			win.SetWindowLongPtr(h, win.GWLP_WNDPROC, old)
			procOwnUnhookWindowsHookEx.Call(hook)
		}, 5*time.Second) {
			t.Log("PROBE the window thread does not answer: the spy stays on")
		}
	})
	t.Cleanup(off)
	return func() string {
		off()
		msgSpy.Lock()
		defer msgSpy.Unlock()
		return strings.Join(msgSpy.lines, "\n")
	}
}

// sceneOf is the state of h, of the point x,y and of h's thread.
func (o *ownRig) sceneOf(t *testing.T, h win.HWND, x, y int) string {
	t.Helper()
	g := focusOf(t, h)
	return fmt.Sprintf("style %#x, ex %#x, rect %v, iconic %v, visible %v, enabled %v; at %d,%d: sent hit %d, %s under it; "+
		"cursor %v, left button down %v, in front %s; thread: flags %#x, active %#x, focus %#x, capture %#x, "+
		"menu %#x, move/size %#x, held %#x",
		uint32(win.GetWindowLong(h, win.GWL_STYLE)), uint32(win.GetWindowLong(h, win.GWL_EXSTYLE)), rectOfWindow(h),
		win.IsIconic(h), win.IsWindowVisible(h), win.IsWindowEnabled(h), x, y,
		int32(win.SendMessage(h, win.WM_NCHITTEST, 0, lparam(x, y))), o.describe(focusRootAt(x, y)),
		cursorNow(), keyIsDown(win.VK_LBUTTON), o.inFront(),
		g.flags, g.active, g.focus, g.capture, g.menuOwner, g.moveSize, drag.held.Load())
}

// said is what a program has said since mark.
func said(p *focusProgram, mark int) []string {
	p.mu.Lock()
	defer p.mu.Unlock()
	return slices.Clone(p.lines[mark:])
}

// ---- the runner over a pipe ----

// ownPipe is the service's end of a runner with the real backend.
type ownPipe struct {
	conn net.Conn

	mu  sync.Mutex
	got []map[string]any
}

// connect runs a runner and shows its indicator; h is that window.
func (o *ownRig) connect(t *testing.T) (p *ownPipe, h win.HWND) {
	t.Helper()
	service, helper := net.Pipe()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		defer close(done)
		t.Logf("the runner ended: %v", RunConn(ctx, helper, "own-windows"))
	}()
	p = &ownPipe{conn: service}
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
	t.Cleanup(func() {
		o.letGo(t)
		cancel()
		service.Close()
		select {
		case <-done:
		case <-time.After(10 * time.Second):
			t.Error("PRECONDITION: the runner does not end")
		}
		o.reach(t, "the runner's windows are gone", func() error {
			for _, mw := range []*walk.MainWindow{helperWins.ind, helperWins.consent} {
				if mw != nil && win.IsWindowVisible(mw.Handle()) {
					return errStillUp
				}
			}
			return nil
		})
		hookRefusals.Store(o.hooks)
	})
	p.await(t, 0, "hello", 10*time.Second)
	p.send(t, IndicatorShowMsg{T: "indicator_show", Operator: "Dana", Kind: "ai"})
	p.await(t, 0, "indicator_state", 10*time.Second)
	o.onUI(t, func() {
		if mw := helperWins.ind; mw != nil {
			h = mw.Handle()
		}
	})
	if h == 0 {
		t.Fatal("PRECONDITION: the runner shows no indicator")
	}
	o.names[h] = "indicator"
	return p, h
}

func (p *ownPipe) send(t *testing.T, v any) {
	t.Helper()
	_ = p.conn.SetWriteDeadline(time.Now().Add(10 * time.Second))
	if err := WriteJSON(p.conn, v); err != nil {
		t.Fatalf("PRECONDITION: the runner does not read: %v", err)
	}
}

func (p *ownPipe) input(t *testing.T, viewer bool, evs ...InputEvent) {
	t.Helper()
	p.send(t, InputMsg{T: "input", Ev: evs, Viewer: viewer})
}

func (p *ownPipe) mark() int {
	p.mu.Lock()
	defer p.mu.Unlock()
	return len(p.got)
}

// await is the first message of the type since mark.
func (p *ownPipe) await(t *testing.T, mark int, typ string, d time.Duration) (m map[string]any) {
	t.Helper()
	if !waitFor(d, func() bool {
		p.mu.Lock()
		defer p.mu.Unlock()
		for _, got := range p.got[mark:] {
			if got["t"] == typ {
				m = got
				return true
			}
		}
		return false
	}) {
		t.Fatalf("DEFECT: the runner sends no %s", typ)
	}
	return m
}

func (p *ownPipe) wantReport(t *testing.T, mark int, window, by string, count int) {
	t.Helper()
	m := p.await(t, mark, "input_refused", 8*time.Second) // one round per 5 s
	if m["window"] != window || m["by"] != by || m["count"] != float64(count) {
		t.Errorf("DEFECT: input_refused %v, want window %s, by %s, count %d", m, window, by, count)
	}
}

func inMove(x, y int) InputEvent { return InputEvent{K: "move", X: x, Y: y} }

var (
	inDown = InputEvent{K: "down", B: "left"}
	inUp   = InputEvent{K: "up", B: "left"}
)

func inKey(code string, down bool) InputEvent { return InputEvent{K: "key", Code: code, Down: down} }

// promptOpen reports whether the prompt of the service is on screen.
func (o *ownRig) promptOpen() bool {
	now, ok := o.prompt(100 * time.Millisecond)
	return ok && now.open
}

func (o *ownRig) promptGone(t *testing.T) {
	t.Helper()
	o.reach(t, "the prompt is gone", func() error {
		if mw := helperWins.consent; mw != nil && win.IsWindowVisible(mw.Handle()) {
			return errStillUp
		}
		return nil
	})
	time.Sleep(200 * time.Millisecond) // the runner takes input again
}

// cursorStays wants the pointer to stay at at for a while.
func cursorStays(t *testing.T, at win.POINT, what string) {
	t.Helper()
	for end := time.Now().Add(700 * time.Millisecond); time.Now().Before(end); time.Sleep(2 * time.Millisecond) {
		if now := cursorNow(); now != at {
			t.Errorf("DEFECT: %s: the pointer moved from %v to %v", what, at, now)
			return
		}
	}
}

// ---- the test ----

func TestRemoteInputLeavesOurWindows(t *testing.T) {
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
	o := &ownRig{
		focusRig: &focusRig{
			placeRig: placeRig{b: b, mw: b.ui.root,
				one:   []IndicatorOperator{{Name: "Alice Admin", Kind: "ai"}},
				three: []IndicatorOperator{{Name: "Alice Admin", Kind: "ai"}, {Name: "Борис", Kind: "manual"}, {Name: "Carol", Kind: "ai"}},
			},
			started: time.Now(), beforeAt: at(40, 60), activeAt: at(360, 60),
			names: map[win.HWND]string{}, evidence: map[string][]string{},
		},
		hooks: newRefusals(nil), // never run: the parts take the counts themselves
	}
	t.Cleanup(func() { hookRefusals.Store(nil) })
	cursor := cursorNow()
	t.Cleanup(func() { win.SetCursorPos(cursor.X, cursor.Y) })
	t.Cleanup(func() { o.restoreDesk(t) })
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
		o.letGo(t)
		o.unshow(t)
		b.Close()
	})
	t.Cleanup(func() {
		for _, p := range o.programs {
			p.stop(t)
		}
	})
	o.injected = o.canInject(t)
	if !o.injected {
		t.Fatal("PRECONDITION: the runner takes no injected input")
	}
	o.clearDesk(t)

	o.ownPart(t, "Abort", func(t *testing.T) {
		ind := o.indicator(t)
		o.front(t, o.before)
		var abort win.HWND
		o.onUI(t, func() { abort = o.look.abort.Handle() })
		x, y := middle(rectOfWindow(abort))
		for _, who := range remoteSenders {
			stop := o.trail(t)
			o.by(who, func() {
				o.click(t, x, y, ind)
				o.clickButton(t, "middle", x, y, ind)
				o.rightClick(t, x, y, ind)
			})
			o.wantRefused(t, who.String()+" clicks on Abort", map[string]int{"indicator " + who.String(): 3})
			o.untouched(t, who.String()+" clicks on Abort", stop())
			o.drain(t)
		}
		o.click(t, x, y, ind)
		select {
		case <-b.AbortChan():
		case <-time.After(2 * time.Second):
			t.Error("DEFECT: the person's click does not press Abort")
		}
	})

	o.ownPart(t, "the prompt", func(t *testing.T) {
		for _, c := range []struct {
			label string
			want  ConsentResult
		}{
			{Current().ConsentAllowLabel, ConsentGranted},
			{Current().ConsentDenyLabel, ConsentDenied},
		} {
			o.ownPart(t, c.label, func(t *testing.T) {
				countdown, h := o.openPrompt(t, focusRequest())
				o.front(t, o.before)
				o.refusedOnPrompt(t, h, countdown)
				x, y := middle(rectOfWindow(o.promptButton(t, h, c.label)))
				o.click(t, x, y, h)
				wantAnswer(t, countdown, c.want, "the person's click on "+c.label)
			})
		}
	})

	o.ownPart(t, "keys with the prompt in front", func(t *testing.T) {
		countdown, h := o.openPrompt(t, focusRequest())
		o.front(t, o.before)
		if !o.handOver(t, h) {
			t.Fatalf("PRECONDITION: the prompt cannot be made active; in front: %s", o.inFront())
		}
		o.remoteKeys(t, h, link.RefusedWindowPrompt, func(what string) {
			if v, ok := answered(countdown); ok {
				t.Errorf("DEFECT: %s answered the prompt: %v", what, v)
			}
		})
		o.key(t, h, win.VK_ESCAPE)
		wantAnswer(t, countdown, ConsentDenied, "the person's Esc")
	})

	o.ownPart(t, "keys with the indicator in front", func(t *testing.T) {
		ind := o.indicator(t)
		o.front(t, o.before)
		if !o.handOver(t, ind) {
			t.Fatalf("PRECONDITION: the indicator cannot be made active; in front: %s", o.inFront())
		}
		o.remoteKeys(t, ind, link.RefusedWindowIndicator, func(string) { o.drain(t) })
		var abort win.HWND
		o.onUI(t, func() { abort = o.look.abort.Handle() })
		o.key(t, ind, win.VK_TAB)
		if !waitFor(2*time.Second, func() bool { return focusOf(t, ind).focus == abort }) {
			t.Fatalf("DEFECT: the person's Tab does not move to Abort (focus %#x)", focusOf(t, ind).focus)
		}
		o.key(t, ind, win.VK_SPACE)
		select {
		case <-b.AbortChan():
		case <-time.After(2 * time.Second):
			t.Error("DEFECT: the person's Tab and Space do not press Abort")
		}
	})

	o.ownPart(t, "a drag of the indicator", func(t *testing.T) {
		o.indicator(t)
		o.front(t, o.before)
		start := o.rect()
		// an agent's input, and a viewer's through a relay that does not mark it
		o.by(senderAgent, func() {
			x, y := o.hitPoint(t, win.HTCAPTION)
			o.press(t, x, y, win.HTCAPTION)
			o.travel(t, x-100, y-60)
			if !notHeld() {
				t.Errorf("DEFECT: an agent's press on the title bar holds the window (%#x)", drag.held.Load())
			}
			o.release(t)
		})
		o.wantRefused(t, "an agent's drag", map[string]int{"indicator agent": 1})
		if got, place := o.rect(), o.place(t); got != start || place != (placement{}) {
			t.Errorf("DEFECT: an agent's drag moved the window from %v to %v, place %+v", start, got, place)
		}
		stop := o.trail(t)
		var want pxRect
		o.by(senderViewer, func() { want = o.dragBy(t, -100, -60) })
		o.untouched(t, "a viewer's drag", stop())
		if got, place := o.rect(), o.place(t); !closeTo(got, want, 8) || closeTo(got, start, 8) ||
			place.kind != placePerson || place.at != got {
			t.Errorf("DEFECT: a viewer's drag: the window is at %v, want %v, place %+v", got, want, place)
		}
		o.wantRefused(t, "a viewer's drag", map[string]int{})
	})

	o.ownPart(t, "remote input in the person's drag", func(t *testing.T) {
		ind := o.indicator(t)
		o.front(t, o.before)
		// in front, so that the keys come to the move loop
		if !o.handOver(t, ind) {
			t.Fatalf("PRECONDITION: the indicator cannot be made active; in front: %s", o.inFront())
		}
		g := o.mustGrab(t)
		o.travel(t, g.x-100, g.y-60)
		held := o.rect()
		for _, who := range remoteSenders {
			o.by(who, func() {
				if err := o.mouseButton("left", false); err != nil {
					t.Fatalf("PRECONDITION: injected release: %v", err)
				}
				o.chord(t, win.VK_ESCAPE)
				o.travel(t, g.x-300, g.y-200)
			})
			o.wantRefused(t, who.String()+" in the person's drag", map[string]int{"indicator " + who.String(): 1})
			if now := o.rect(); drag.held.Load() != uintptr(ind) || now != held {
				t.Fatalf("DEFECT: %s: the person's drag: held %#x, window %v, was %v", who, drag.held.Load(), now, held)
			}
		}
		x, y := o.travel(t, g.x-150, g.y-100)
		want := pxRect{g.start.L + x - g.x, g.start.T + y - g.y, g.start.R + x - g.x, g.start.B + y - g.y}
		o.drop(t)
		if got, place := o.rect(), o.place(t); !closeTo(got, want, 8) || place.kind != placePerson || place.at != got {
			t.Errorf("DEFECT: the person's drop: the window is at %v, want %v, place %+v", got, want, place)
		}
	})

	o.ownPart(t, "an agent in a viewer's drag", func(t *testing.T) {
		ind := o.indicator(t)
		o.front(t, o.before)
		stop := o.trail(t)
		var g grabbed
		o.by(senderViewer, func() {
			g = o.mustGrab(t)
			o.travel(t, g.x-100, g.y-60)
		})
		at := o.rect()
		o.by(senderAgent, func() {
			o.travel(t, g.x-300, g.y-200)
			if err := o.mouseButton("left", false); err != nil {
				t.Fatalf("PRECONDITION: injected release: %v", err)
			}
		})
		time.Sleep(500 * time.Millisecond)
		if now := o.rect(); drag.held.Load() != uintptr(ind) || now != at {
			t.Fatalf("DEFECT: an agent ended or moved a viewer's drag: held %#x, window %v, was %v", drag.held.Load(), now, at)
		}
		o.by(senderViewer, func() {
			x, y := o.travel(t, g.x-150, g.y-100)
			want := pxRect{g.start.L + x - g.x, g.start.T + y - g.y, g.start.R + x - g.x, g.start.B + y - g.y}
			o.drop(t)
			if got, place := o.rect(), o.place(t); !closeTo(got, want, 8) || place.kind != placePerson {
				t.Errorf("DEFECT: the viewer's drop: the window is at %v, want %v, place %+v", got, want, place)
			}
		})
		o.untouched(t, "a viewer's drag", stop())
		o.wantRefused(t, "an agent in a viewer's drag", map[string]int{})
	})

	o.ownPart(t, "the person's open menu of the prompt", func(t *testing.T) {
		countdown, h := o.openPrompt(t, focusRequest())
		o.front(t, o.before)
		tx, ty := hitPointOf(t, h, win.HTCAPTION)
		// open opens the system menu as the person and gives its window.
		open := func() (menu win.HWND) {
			t.Helper()
			o.rightClick(t, tx, ty, h)
			if !waitFor(3*time.Second, func() bool {
				menu = ownMenu()
				return drag.held.Load() == uintptr(h) && menu != 0
			}) {
				t.Fatalf("PRECONDITION: no system menu of the prompt (held %#x)", drag.held.Load())
			}
			time.Sleep(500 * time.Millisecond)
			return menu
		}
		menu := open()
		t.Cleanup(func() { o.letGo(t) })
		// Close is the last item; the person's click below shows that the point is on it
		r := rectOfWindow(menu)
		x, y := (r.L+r.R)/2, r.B-12*int(win.GetDpiForWindow(h))/96
		for _, who := range remoteSenders {
			o.by(who, func() {
				for _, vk := range []uint16{win.VK_DOWN, win.VK_UP, win.VK_RETURN, win.VK_ESCAPE} {
					o.chord(t, vk)
				}
				o.click(t, x, y, menu)
				o.rightClick(t, x, y, menu)
			})
			o.wantRefused(t, who.String()+" in the menu", map[string]int{"prompt " + who.String(): 6})
			if drag.held.Load() != uintptr(h) || !win.IsWindowVisible(menu) {
				t.Fatalf("DEFECT: %s closed the person's menu (held %#x)", who, drag.held.Load())
			}
			if v, ok := answered(countdown); ok {
				t.Fatalf("DEFECT: %s answered the prompt in its menu: %v", who, v)
			}
		}
		o.key(t, h, win.VK_ESCAPE)
		if !waitFor(3*time.Second, notHeld) {
			t.Fatal("DEFECT: the person's Esc does not close the menu")
		}
		if v, ok := answered(countdown); ok {
			t.Fatalf("DEFECT: closing the menu answered the prompt: %v", v)
		}
		menu = open()
		o.click(t, x, y, menu)
		wantAnswer(t, countdown, ConsentDenied, "the person's click on Close in the menu")
	})

	o.ownPart(t, "another program's window", func(t *testing.T) {
		ind := o.indicator(t)
		o.front(t, o.before)
		says := func(mark int, what, line string) {
			t.Helper()
			if _, ok := o.before.waitLine(mark, line, 3*time.Second); !ok {
				t.Errorf("DEFECT: %s: the other program does not get %q", what, line)
			}
		}
		for _, who := range remoteSenders {
			mark := o.before.mark()
			o.by(who, func() {
				x, y := focusClientMiddle(o.before.h)
				o.click(t, x, y, o.before.h)
				o.key(t, o.before.h, 'A')
				if err := o.emit(ResolvedInputEvent{Kind: "text", Text: "y"}); err != nil {
					t.Fatalf("PRECONDITION: injected text: %v", err)
				}
			})
			says(mark, who.String()+" click", "button")
			says(mark, who.String()+" release", "up")
			says(mark, who.String()+" key", "key 65")
			says(mark, who.String()+" text", "key 231") // VK_PACKET
			o.wantRefused(t, who.String()+" elsewhere", map[string]int{})
		}

		// Pressed on our window, released over the other program. That program got no press, and Windows gives it no
		// release either, whoever pressed: the person is the control. What has to hold: no button stays down, the
		// program gets no half of a click, and the next click there is whole.
		for _, who := range []sender{senderPerson, senderViewer, senderAgent} {
			o.front(t, o.before)
			mark := o.before.mark()
			saw := o.spy(t, ind)
			x, y := focusClientMiddle(o.before.h)
			o.by(who, func() {
				mx, my := marginOf(ind)
				o.pressAt(t, mx, my, ind)
				o.cursorTo(t, x, y)
				time.Sleep(100 * time.Millisecond)
				o.release(t)
			})
			buttonUp := waitFor(2*time.Second, func() bool { return !keyIsDown(win.VK_LBUTTON) })
			time.Sleep(300 * time.Millisecond)
			lines, trace := said(o.before, mark), saw()
			t.Logf("PROBE %s release after a press on the indicator: the other program said %q", who, lines)
			if !buttonUp {
				t.Errorf("DEFECT: %s release after a press on the indicator: the left button stays down\n"+
					"messages of our thread:\n%s", who, trace)
			}
			if slices.Contains(lines, "button") {
				t.Errorf("DEFECT: %s press on the indicator reached the other program: %q\nmessages of our thread:\n%s",
					who, lines, trace)
			}
			want := map[string]int{}
			if who != senderPerson {
				want["indicator "+who.String()] = 1
				if strings.Contains(trace, fmt.Sprintf("queue %#x ", win.WM_LBUTTONUP)) {
					t.Errorf("DEFECT: %s release outside our window came to our thread, which drops it:\n%s", who, trace)
				}
			}
			o.wantRefused(t, who.String()+" press on the margin", want)

			mark = o.before.mark()
			o.by(who, func() { o.click(t, x, y, o.before.h) })
			says(mark, who.String()+" next click", "button")
			says(mark, who.String()+" next release", "up")
		}

		// The other way round: a program that takes the capture on its press, as the focus program does, gets the
		// release also over our window.
		for _, who := range remoteSenders {
			mark := o.before.mark()
			saw := o.spy(t, ind)
			o.by(who, func() {
				x, y := focusClientMiddle(o.before.h)
				o.pressAt(t, x, y, o.before.h)
				mx, my := marginOf(ind)
				o.cursorTo(t, mx, my)
				time.Sleep(100 * time.Millisecond)
				o.release(t)
			})
			says(mark, who.String()+" press, released over the indicator", "button")
			_, up := o.before.waitLine(mark, "up", 3*time.Second)
			if trace := saw(); !up {
				t.Errorf("DEFECT: %s release over the indicator: the program that got the press gets no \"up\"\n"+
					"it said %q\nleft button down now: %v\nmessages of our thread:\n%s",
					who, said(o.before, mark), keyIsDown(win.VK_LBUTTON), trace)
			}
			o.wantRefused(t, who.String()+" release over the indicator", map[string]int{})
		}
	})

	o.ownPart(t, "a consent request stops remote input", func(t *testing.T) {
		p, ind := o.connect(t)
		o.front(t, o.before)

		// the hooks' report reaches the service
		ax, ay := middle(rectOfWindow(o.promptButton(t, ind, Current().IndicatorAbortBtn)))
		mark := p.mark()
		p.input(t, true, inMove(ax, ay), inDown, inUp)
		p.wantReport(t, mark, link.RefusedWindowIndicator, "viewer", 1)

		// while the prompt is up nothing is sent, and what was not is reported
		mark = p.mark()
		p.send(t, joinPrompt())
		h := o.shownPrompt(t)
		cursor := cursorNow()
		p.input(t, false, inMove(int(cursor.X)+40, int(cursor.Y)+40), inDown, inUp, InputEvent{K: "wheel", Dy: 40},
			inKey("KeyA", true), inKey("KeyA", false), InputEvent{K: "text", S: "ab"})
		cursorStays(t, cursor, "input during a prompt")
		p.wantReport(t, mark, link.RefusedWindowPrompt, "agent", 5)
		x, y := middle(rectOfWindow(o.promptButton(t, h, Current().ConsentAllowLabel)))
		dx, dy := middle(rectOfWindow(o.promptButton(t, h, Current().ConsentDenyLabel)))
		o.click(t, dx, dy, h)
		if got := p.await(t, mark, "consent_result", 5*time.Second)["result"]; got != "denied" {
			t.Fatalf("DEFECT: the person's Deny gives %v", got)
		}
		o.promptGone(t)

		// a prompt in the middle of a flood, with Shift and the left button held
		o.front(t, o.before)
		bx, by := focusClientMiddle(o.before.h)
		p.input(t, false, inMove(bx, by), inKey("ShiftLeft", true), inDown)
		if !waitFor(3*time.Second, func() bool { return keyIsDown(win.VK_SHIFT) && keyIsDown(win.VK_LBUTTON) }) {
			t.Fatal("PRECONDITION: Shift and the left button are not held by remote input")
		}
		var flood []InputEvent
		for range 50 {
			flood = append(flood, inMove(x, y), inUp, inDown, inMove(x+2, y))
		}
		mark = p.mark()
		for i := range 50 {
			if i == 20 {
				p.send(t, joinPrompt())
			}
			p.input(t, false, flood...)
		}
		h = o.shownPrompt(t)
		if !waitFor(2*time.Second, func() bool { return !keyIsDown(win.VK_SHIFT) && !keyIsDown(win.VK_LBUTTON) }) {
			t.Errorf("DEFECT: with the prompt up Shift is down: %v, the left button: %v",
				keyIsDown(win.VK_SHIFT), keyIsDown(win.VK_LBUTTON))
		}
		rest := cursorNow()
		cursorStays(t, rest, "after a flood")
		rest = cursorNow()
		p.input(t, true, inMove(int(rest.X)+40, int(rest.Y)+40), inMove(x, y), inDown, inUp)
		cursorStays(t, rest, "a viewer during a prompt")
		if got := focusRootAt(x, y); got != h {
			t.Fatalf("PRECONDITION: at the place of Allow, where the flood went, is %s", o.describe(got))
		}
		time.Sleep(time.Second)
		p.mu.Lock()
		for _, m := range p.got[mark:] {
			if m["t"] == "consent_result" {
				t.Errorf("DEFECT: the flood answered the prompt: %v", m["result"])
			}
		}
		p.mu.Unlock()
		ax, ay = middle(rectOfWindow(o.promptButton(t, h, Current().ConsentAllowLabel)))
		o.click(t, ax, ay, h)
		if got := p.await(t, mark, "consent_result", 5*time.Second)["result"]; got != "granted" {
			t.Errorf("DEFECT: the person's Allow gives %v", got)
		}
		o.promptGone(t)

		// input works again
		said := o.before.mark()
		bx, by = focusClientMiddle(o.before.h)
		p.input(t, false, inMove(bx, by), inDown, inUp)
		if _, ok := o.before.waitLine(said, "button", 3*time.Second); !ok {
			t.Error("DEFECT: no remote input after the prompt")
		}
	})

	o.ownPart(t, "a viewer's drag when a consent request comes", func(t *testing.T) {
		p, ind := o.connect(t)
		o.front(t, o.before)
		start := rectOfWindow(ind)
		x, y := hitPointOf(t, ind, win.HTCAPTION)
		stop := o.trail(t)

		// without the viewer mark, as from a relay that does not send it, there is no drag
		mark := p.mark()
		p.input(t, false, inMove(x, y), inDown, inMove(x-60, y-40), inUp)
		p.wantReport(t, mark, link.RefusedWindowIndicator, "agent", 1)
		if got := rectOfWindow(ind); got != start || !notHeld() {
			t.Errorf("DEFECT: unmarked input dragged the window from %v to %v (held %#x)", start, got, drag.held.Load())
		}
		ms, _, _ := procGetDoubleClickTime.Call()
		time.Sleep(time.Duration(ms+100) * time.Millisecond) // a second press would be a double click

		p.input(t, true, inMove(x, y), inDown)
		for i := 1; i <= 8; i++ {
			p.input(t, true, inMove(x-10*i, y-6*i))
			time.Sleep(30 * time.Millisecond)
		}
		if !waitFor(3*time.Second, func() bool { return drag.held.Load() == uintptr(ind) && rectOfWindow(ind) != start }) {
			t.Fatalf("DEFECT: a viewer's drag does not move the window (held %#x, at %v)", drag.held.Load(), rectOfWindow(ind))
		}
		mark = p.mark()
		asked := time.Now()
		p.send(t, joinPrompt())
		up := waitFor(3*time.Second, o.promptOpen)
		if took := time.Since(asked); !up || took > time.Second || !notHeld() {
			t.Errorf("DEFECT: the prompt during a viewer's drag: up %v after %v, held %#x", up, took, drag.held.Load())
		}
		if keyIsDown(win.VK_LBUTTON) {
			t.Error("DEFECT: the viewer's left button is still down")
		}
		h := o.shownPrompt(t)
		o.untouched(t, "a viewer's drag and a prompt", stop())
		dx, dy := middle(rectOfWindow(o.promptButton(t, h, Current().ConsentDenyLabel)))
		o.click(t, dx, dy, h)
		if got := p.await(t, mark, "consent_result", 5*time.Second)["result"]; got != "denied" {
			t.Errorf("DEFECT: the person's Deny gives %v", got)
		}
		o.promptGone(t)
	})

	o.ownPart(t, "the quick window", func(t *testing.T) {
		w, h := o.quickWindow(t)

		// before a session it is an ordinary window
		if got := styleBits(h); got != 0 {
			t.Errorf("DEFECT: before a session: ex style bits %#x", got)
		}
		t.Logf("PROBE the first show of the quick window: in front %s", o.inFront())
		o.front(t, o.before)
		o.minimizes(t, h, "before a session")
		o.restores(t, h, "before a session")
		o.front(t, o.before)
		o.minimizes(t, h, "before a session, again")

		o.front(t, o.before)
		stop := o.trail(t)
		if err := w.ShowIndicator(o.one); err != nil {
			t.Fatalf("DEFECT: ShowIndicator of a minimized window: %v", err)
		}
		o.untouched(t, "the session began", stop())
		if win.IsIconic(h) {
			t.Error("DEFECT: the window is still minimized in the session")
		}
		wantSessionStyles(t, "in a session", h)
		if owner := win.GetWindow(h, win.GW_OWNER); win.IsWindowVisible(owner) {
			t.Errorf("DEFECT: the window has a visible owner %#x: no taskbar button", owner)
		}

		abort := o.promptButton(t, h, Current().IndicatorAbortBtn)
		for _, who := range remoteSenders {
			ax, ay := middle(rectOfWindow(abort))
			cx, cy := captionButton(t, h, win.HTCLOSE)
			mx, my := o.minimizeBox(t, h)
			stop := o.trail(t)
			o.by(who, func() {
				o.click(t, ax, ay, h)
				o.click(t, cx, cy, h)
				o.click(t, mx, my, h)
			})
			o.wantRefused(t, who.String()+" clicks on the quick window", map[string]int{"indicator " + who.String(): 3})
			o.untouched(t, who.String()+" clicks on the quick window", stop())
			noAbort(t, w, who.String())
			if win.IsIconic(h) {
				t.Errorf("DEFECT: %s minimized the quick window", who)
			}
		}

		// a second label must not take the window over again
		if err := w.ShowIndicator(o.three); err != nil {
			t.Fatalf("DEFECT: ShowIndicator again: %v", err)
		}
		wantSessionStyles(t, "after a relabel", h)

		at := rectOfWindow(h)
		o.by(senderAgent, func() {
			x, y := o.grabTitle(t, h)
			o.slide(t, h, x-100, y-60)
			o.release(t)
		})
		o.wantRefused(t, "an agent's drag of the quick window", map[string]int{"indicator agent": 1})
		if got := rectOfWindow(h); got != at {
			t.Errorf("DEFECT: an agent's drag moved the quick window from %v to %v", at, got)
		}
		stop = o.trail(t)
		o.by(senderViewer, func() {
			x, y := o.grabTitle(t, h)
			if !waitFor(3*time.Second, func() bool { return drag.held.Load() == uintptr(h) }) {
				t.Fatal("DEFECT: a viewer's press on the title bar of the quick window begins no drag")
			}
			o.slide(t, h, x-100, y-60)
			c := cursorNow()
			o.release(t)
			if !waitFor(3*time.Second, notHeld) {
				t.Fatal("DEFECT: the viewer's release does not end the drag of the quick window")
			}
			want := pxRect{at.L + int(c.X) - x, at.T + int(c.Y) - y, at.R + int(c.X) - x, at.B + int(c.Y) - y}
			if got := rectOfWindow(h); !closeTo(got, want, 8) {
				t.Errorf("DEFECT: a viewer's drag: the quick window is at %v, want %v", got, want)
			}
		})
		o.untouched(t, "a viewer's drag of the quick window", stop())
		o.wantRefused(t, "a viewer's drag of the quick window", map[string]int{})

		// the person's click brings it to the front
		for _, spot := range []struct {
			name string
			at   func() (int, int)
		}{
			{"the margin", func() (int, int) { return marginOf(h) }},
			{"the title bar", func() (int, int) { return hitPointOf(t, h, win.HTCAPTION) }},
			{"Abort", func() (int, int) { return middle(rectOfWindow(abort)) }},
		} {
			o.front(t, o.before)
			x, y := spot.at()
			o.click(t, x, y, h)
			if !holdsFront(h, 2*time.Second) {
				t.Errorf("DEFECT: the person's click on %s leaves in front %s", spot.name, o.inFront())
			}
			if spot.name == "Abort" {
				wantAbort(t, w, "the person's click")
			} else {
				noAbort(t, w, "a press on "+spot.name)
			}
		}
		o.front(t, o.before)
		x, y := o.minimizeBox(t, h)
		stop = o.trail(t)
		saw := o.spy(t, h)
		o.click(t, x, y, h)
		time.Sleep(time.Second) // the click minimizes it first
		if trace := saw(); !strings.Contains(trace, "pos changed, iconic true") {
			t.Errorf("DEFECT: the person's click on the minimize box in a session does not minimize:\n%s", trace)
		}
		if !waitFor(5*time.Second, func() bool { return !win.IsIconic(h) && win.IsWindowVisible(h) }) {
			t.Error("DEFECT: a window minimized in a session does not come back")
		}
		if seen := stop(); !slices.Contains(seen, h) {
			t.Error("DEFECT: the person's click on the minimize box does not bring the quick window to the front")
		}
		wantSessionStyles(t, "after it came back", h)

		o.front(t, o.before)
		x, y = marginOf(h)
		o.click(t, x, y, h)
		if !holdsFront(h, 2*time.Second) {
			t.Fatalf("DEFECT: the person's click does not bring the quick window to the front, but %s", o.inFront())
		}
		o.remoteKeys(t, h, link.RefusedWindowIndicator, func(what string) { noAbort(t, w, what) })
		o.key(t, h, win.VK_TAB)
		if !waitFor(2*time.Second, func() bool { return focusOf(t, h).focus == abort }) {
			t.Fatalf("DEFECT: the person's Tab does not move to Abort (focus %#x)", focusOf(t, h).focus)
		}
		o.key(t, h, win.VK_SPACE)
		wantAbort(t, w, "the person's Tab and Space")

		// the person's drag has the limit of the indicator
		pressed := time.Now()
		o.grabTitle(t, h)
		if !waitFor(3*time.Second, func() bool { return drag.held.Load() == uintptr(h) }) {
			t.Fatal("DEFECT: the person cannot drag the quick window")
		}
		ended := waitFor(13*time.Second, notHeld)
		if took := time.Since(pressed); !ended || took < 9*time.Second {
			t.Errorf("DEFECT: the person's drag: ended %v after %v, want after 10 s", ended, took)
		}
		o.release(t)

		o.hideSession(t, w, h)
		o.front(t, o.before)
		o.minimizes(t, h, "after a session")
		o.restores(t, h, "after a session")
		o.front(t, o.before)
		x, y = middle(rectOfWindow(o.promptButton(t, h, Current().QuickCloseBtn)))
		o.click(t, x, y, h)
		wantClosed(t, w, "Close after a session")
		select {
		case err := <-w.IndicatorLost():
			t.Errorf("UNEXPECTED: the quick window was reported lost: %v", err)
		default:
		}
	})

	o.ownPart(t, "the quick window, X after a session", func(t *testing.T) {
		w, h := o.quickWindow(t)
		if err := w.ShowIndicator(o.one); err != nil {
			t.Fatalf("DEFECT: ShowIndicator: %v", err)
		}
		o.hideSession(t, w, h)
		o.front(t, o.before)
		x, y := captionButton(t, h, win.HTCLOSE)
		o.click(t, x, y, h)
		wantClosed(t, w, "[X] after a session")
	})

	o.ownPart(t, "the quick prompt", func(t *testing.T) {
		qb, ok := newQuickBackend().(*windowsBackend)
		if !ok || qb.uiErr != nil {
			t.Fatalf("PRECONDITION: no window thread: %v", qb.uiErr)
		}
		closeQuick := func() {
			t.Helper()
			select {
			case <-qb.CloseConsentDialog():
			case <-time.After(5 * time.Second):
				t.Error("PRECONDITION: the quick prompt does not go")
			}
		}
		t.Cleanup(func() {
			o.letGo(t)
			closeQuick()
			qb.Close()
		})
		open := func() (*ConsentCountdown, win.HWND) {
			t.Helper()
			countdown := NewConsentCountdown()
			go qb.ShowConsentDialog(focusRequest(), countdown)
			var h win.HWND
			var last pxRect
			var since time.Time
			if !waitFor(10*time.Second, func() bool {
				qb.consent.mu.Lock()
				mw := qb.consent.mw
				qb.consent.mu.Unlock()
				if mw == nil || !win.IsWindowVisible(mw.Handle()) {
					return false
				}
				h = mw.Handle()
				if r := rectOfWindow(h); r != last {
					last, since = r, time.Now()
				}
				return time.Since(since) >= 300*time.Millisecond
			}) {
				t.Fatal("PRECONDITION: no quick prompt on screen")
			}
			o.names[h] = "quick prompt"
			t.Logf("PROBE the first show of the quick prompt: in front %s", o.inFront())
			o.onUI(t, func() {})
			wantSessionStyles(t, "the quick prompt", h)
			o.moveAside(t, h)
			o.front(t, o.before)
			return countdown, h
		}
		clickOn := func(h win.HWND, label string) {
			t.Helper()
			x, y := middle(rectOfWindow(o.promptButton(t, h, label)))
			o.click(t, x, y, h)
		}

		countdown, h := open()
		o.refusedOnPrompt(t, h, countdown)
		clickOn(h, Current().ConsentAllowLabel)
		wantAnswer(t, countdown, ConsentGranted, "the person's click on Allow")
		closeQuick()

		countdown, h = open()
		clickOn(h, Current().ConsentDenyLabel)
		wantAnswer(t, countdown, ConsentDenied, "the person's click on Deny")
		closeQuick()

		for _, c := range []struct {
			name string
			keys []uint16
			want ConsentResult
		}{
			{"the person's Esc", []uint16{win.VK_ESCAPE}, ConsentDenied},
			{"the person's Tab and Space", []uint16{win.VK_TAB, win.VK_SPACE}, ConsentGranted},
		} {
			countdown, h = open()
			x, y := marginOf(h)
			o.click(t, x, y, h)
			if !holdsFront(h, 2*time.Second) {
				t.Fatalf("DEFECT: the person's click does not bring the quick prompt to the front, but %s", o.inFront())
			}
			for _, vk := range c.keys {
				o.key(t, h, vk)
				time.Sleep(200 * time.Millisecond)
			}
			wantAnswer(t, countdown, c.want, c.name)
			closeQuick()
		}
	})

	// Last: what Windows does by itself with remote keys. Observations, never a failure.
	o.ownPart(t, "probe: Alt+Tab and Win+arrows", func(t *testing.T) {
		look := func(t *testing.T, name string, h win.HWND) {
			t.Helper()
			o.front(t, o.before)
			if !o.handOver(t, h) {
				t.Logf("PROBE P8: %s cannot be made active", name)
				return
			}
			o.by(senderAgent, func() { o.chord(t, win.VK_MENU, win.VK_TAB) })
			time.Sleep(700 * time.Millisecond)
			t.Logf("PROBE P8: remote Alt+Tab with the %s in front: in front %s", name, o.inFront())
			o.front(t, o.before)
			if !o.handOver(t, h) {
				t.Logf("PROBE P9: %s cannot be made active again", name)
				return
			}
			for _, c := range []struct {
				name string
				vk   uint16
			}{{"Left", win.VK_LEFT}, {"Right", win.VK_RIGHT}, {"Up", win.VK_UP}, {"Down", win.VK_DOWN}} {
				o.by(senderAgent, func() { o.chord(t, win.VK_LWIN, c.vk) })
				time.Sleep(700 * time.Millisecond)
				t.Logf("PROBE P9: remote Win+%s: the %s is at %v", c.name, name, rectOfWindow(h))
			}
			o.chord(t, win.VK_ESCAPE) // the person ends what Windows may offer after a snap
		}
		look(t, "indicator", o.indicator(t))
		select {
		case err := <-b.IndicatorLost():
			t.Logf("PROBE P9: the indicator was reported lost: %v", err)
		default:
		}
		o.unshow(t)
		w, h := o.quickWindow(t)
		if err := w.ShowIndicator(o.one); err != nil {
			t.Fatalf("PRECONDITION: ShowIndicator: %v", err)
		}
		look(t, "quick window", h)
	})
}
