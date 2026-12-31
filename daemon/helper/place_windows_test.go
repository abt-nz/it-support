// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"errors"
	"fmt"
	"slices"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"
	"unsafe"

	"github.com/lxn/walk"
	"github.com/lxn/win"
)

// The place of the indicator (PROTOCOL.md "Place of the session indicator") in real windows with real input: a drag is
// the move loop of Windows, which nothing else stands in for. Like TestActionRowsKeepTheGuard it needs the common
// controls v6 manifest, so CI runs it in the same step (docs/ci.md). The runner has one monitor at one DPI and no lock
// screen: a second monitor, another DPI and Win+L are checked by hand. No part of it may be skipped with t.Skip: the
// CI step fails on any skip.

var (
	procGetDoubleClickTime = modUser32.NewProc("GetDoubleClickTime")
	procGetGUIThreadInfo   = modUser32.NewProc("GetGUIThreadInfo")
)

const (
	spiSetWorkArea        = 0x002F
	spiGetWorkArea        = 0x0030
	spiSetDragFullWindows = 0x0025
	spiGetDragFullWindows = 0x0026
	spifSendChange        = 0x0002
	// holdReleaseMsg makes the spy call ReleaseCapture on the window thread; only to say in a failing log what would
	// have ended a move loop that WM_CANCELMODE did not end.
	holdReleaseMsg = win.WM_APP + 77
)

// holdMsg is one message of a modal loop, as it reached the window.
type holdMsg struct {
	at      time.Duration
	msg     uint32
	wp      uintptr
	in, out pxRect // WM_MOVING: what Windows proposed and what the window wrote over it
	window  pxRect // the window when the message came
}

var holdNames = map[uint32]string{
	win.WM_ENTERSIZEMOVE: "WM_ENTERSIZEMOVE", win.WM_MOVING: "WM_MOVING", win.WM_SIZING: "WM_SIZING",
	win.WM_EXITSIZEMOVE: "WM_EXITSIZEMOVE", win.WM_SYSCOMMAND: "WM_SYSCOMMAND", win.WM_CANCELMODE: "WM_CANCELMODE",
	win.WM_NCLBUTTONDOWN: "WM_NCLBUTTONDOWN", win.WM_NCLBUTTONUP: "WM_NCLBUTTONUP", win.WM_LBUTTONUP: "WM_LBUTTONUP",
	win.WM_CAPTURECHANGED: "WM_CAPTURECHANGED", win.WM_ACTIVATE: "WM_ACTIVATE", win.WM_KEYDOWN: "WM_KEYDOWN",
	win.WM_WINDOWPOSCHANGED: "WM_WINDOWPOSCHANGED", win.WM_ENTERMENULOOP: "WM_ENTERMENULOOP",
	win.WM_EXITMENULOOP: "WM_EXITMENULOOP", win.WM_NCRBUTTONDOWN: "WM_NCRBUTTONDOWN",
	win.WM_NCRBUTTONUP: "WM_NCRBUTTONUP", win.WM_CONTEXTMENU: "WM_CONTEXTMENU", win.WM_MOUSEACTIVATE: "WM_MOUSEACTIVATE",
}

func (m holdMsg) String() string {
	s := fmt.Sprintf("%8d ms %s wp=%#x window=%v", m.at.Milliseconds(), holdNames[m.msg], m.wp, m.window)
	if m.msg == win.WM_MOVING {
		s += fmt.Sprintf(" proposed=%v written=%v", m.in, m.out)
	}
	return s
}

// holdSpy records what reaches the windows it was put on, above the program's own window procedure.
var holdSpy struct {
	sync.Mutex
	old   map[win.HWND]uintptr
	log   []holdMsg
	start time.Time
}

var holdSpyProc = syscall.NewCallback(func(h, msg, wp, lp uintptr) uintptr {
	holdSpy.Lock()
	old := holdSpy.old[win.HWND(h)]
	i := -1
	if _, ok := holdNames[uint32(msg)]; ok {
		m := holdMsg{at: time.Since(holdSpy.start), msg: uint32(msg), wp: wp, window: rectOfWindow(win.HWND(h))}
		i = len(holdSpy.log)
		holdSpy.log = append(holdSpy.log, m)
	}
	holdSpy.Unlock()
	if uint32(msg) == holdReleaseMsg {
		win.ReleaseCapture()
		return 0
	}
	var rc *win.RECT
	var in pxRect
	if uint32(msg) == win.WM_MOVING {
		rc = *(**win.RECT)(unsafe.Pointer(&lp))
		in = pxRect{int(rc.Left), int(rc.Top), int(rc.Right), int(rc.Bottom)}
	}
	out := win.CallWindowProc(old, win.HWND(h), uint32(msg), wp, lp)
	if rc != nil && i >= 0 {
		holdSpy.Lock()
		holdSpy.log[i].in = in
		holdSpy.log[i].out = pxRect{int(rc.Left), int(rc.Top), int(rc.Right), int(rc.Bottom)}
		holdSpy.Unlock()
	}
	return out
})

// spyOn puts holdSpy on top of a window's procedure, spyOff takes it off. UI thread only.
func spyOn(h win.HWND) {
	holdSpy.Lock()
	defer holdSpy.Unlock()
	holdSpy.old[h] = win.SetWindowLongPtr(h, win.GWLP_WNDPROC, holdSpyProc)
}

func spyOff(h win.HWND) {
	holdSpy.Lock()
	old := holdSpy.old[h]
	holdSpy.Unlock()
	win.SetWindowLongPtr(h, win.GWLP_WNDPROC, old)
}

// holdClock is the time that holdSpy stamps the messages with.
func holdClock() int64 {
	holdSpy.Lock()
	defer holdSpy.Unlock()
	return time.Since(holdSpy.start).Milliseconds()
}

func holdMark() int {
	holdSpy.Lock()
	defer holdSpy.Unlock()
	return len(holdSpy.log)
}

func holdSince(mark int) []holdMsg {
	holdSpy.Lock()
	defer holdSpy.Unlock()
	return slices.Clone(holdSpy.log[mark:])
}

func holdFind(mark int, msg uint32) []holdMsg {
	return slices.DeleteFunc(holdSince(mark), func(m holdMsg) bool { return m.msg != msg })
}

// holdDump logs the messages since mark; of a long run of moves only both ends.
func holdDump(t *testing.T, mark int) {
	t.Helper()
	log := holdSince(mark)
	moving := func(m uint32) bool { return m == win.WM_MOVING || m == win.WM_WINDOWPOSCHANGED || m == win.WM_SIZING }
	for i := 0; i < len(log); {
		j := i + 1
		for moving(log[i].msg) && j < len(log) && moving(log[j].msg) {
			j++
		}
		for k := i; k < j; k++ {
			if j-i > 6 && k == i+3 {
				t.Logf("    ... %d more", j-i-6)
				k = j - 3
			}
			t.Log(log[k])
		}
		i = j
	}
}

// waitFor polls cond until it holds or d has passed.
func waitFor(d time.Duration, cond func() bool) bool {
	for end := time.Now().Add(d); time.Now().Before(end); time.Sleep(10 * time.Millisecond) {
		if cond() {
			return true
		}
	}
	return cond()
}

func notHeld() bool { return drag.held.Load() == 0 }

// cornerWant is where a corner is, worked out apart from the code under test.
func cornerWant(work pxRect, corner string, w, h, dpi int) pxRect {
	gap := 8 * dpi / 96
	x, y := work.L+gap, work.T+gap
	if strings.HasSuffix(corner, "right") {
		x = work.R - w - gap
	}
	if strings.HasPrefix(corner, "bottom") {
		y = work.B - h - gap
	}
	return pxRect{x, y, x + w, y + h}
}

// edgeGaps are the distances of r to the chosen vertical and horizontal edge of work.
func edgeGaps(work, r pxRect, right, bottom bool) (dx, dy int) {
	dx, dy = r.L-work.L, r.T-work.T
	if right {
		dx = work.R - r.R
	}
	if bottom {
		dy = work.B - r.B
	}
	return dx, dy
}

func closeTo(a, b pxRect, tol int) bool {
	near := func(x, y int) bool { return x-y <= tol && y-x <= tol }
	return near(a.L, b.L) && near(a.T, b.T) && near(a.R, b.R) && near(a.B, b.B)
}

func middle(r pxRect) (int, int) { return (r.L + r.R) / 2, (r.T + r.B) / 2 }

func lparam(x, y int) uintptr {
	return uintptr(uint32(uint16(int16(x))) | uint32(uint16(int16(y)))<<16)
}

func setWorkArea(r pxRect, flags uint32) error {
	rc := win.RECT{Left: int32(r.L), Top: int32(r.T), Right: int32(r.R), Bottom: int32(r.B)}
	if !win.SystemParametersInfo(spiSetWorkArea, 0, unsafe.Pointer(&rc), flags) {
		return fmt.Errorf("SPI_SETWORKAREA %v flags %d: error %d", r, flags, win.GetLastError())
	}
	return nil
}

// changeWorkArea sets the work area and reads it for 3 s, as the shell may take a change back, and not at once; true:
// the product reads r at the end. The log has every reading, so that a failure explains itself.
func changeWorkArea(t *testing.T, r pxRect, flags uint32) bool {
	t.Helper()
	if err := setWorkArea(r, flags); err != nil {
		t.Log(err)
		return false
	}
	t.Logf("SPI_SETWORKAREA %v flags %d", r, flags)
	var work, mon pxRect
	for i := 1; i <= 6; i++ {
		time.Sleep(500 * time.Millisecond)
		var spi win.RECT
		ok := win.SystemParametersInfo(spiGetWorkArea, 0, unsafe.Pointer(&spi), 0)
		work, mon = trayWorkArea()
		t.Logf("  after %d ms: SPI_GETWORKAREA %v %+v; GetMonitorInfo of the taskbar's monitor: work %v of %v; work at 0,0: %v",
			i*500, ok, spi, work, mon, workAreaNear(pxRect{0, 0, 1, 1}))
	}
	return work == r
}

// fullDrag reports whether a drag moves the window itself; otherwise only its outline, and the window at the drop.
func fullDrag() (bool, error) {
	var on int32
	if !win.SystemParametersInfo(spiGetDragFullWindows, 0, unsafe.Pointer(&on), 0) {
		return false, fmt.Errorf("SPI_GETDRAGFULLWINDOWS: error %d", win.GetLastError())
	}
	return on != 0, nil
}

// setFullDrag sets that, without SPIF_SENDCHANGE: nothing is stored, and the shell is not told.
func setFullDrag(on bool) error {
	var v uint32
	if on {
		v = 1
	}
	if !win.SystemParametersInfo(spiSetDragFullWindows, v, nil, 0) {
		return fmt.Errorf("SPI_SETDRAGFULLWINDOWS %v: error %d", on, win.GetLastError())
	}
	if got, err := fullDrag(); err != nil || got != on {
		return fmt.Errorf("SPI_SETDRAGFULLWINDOWS %v: reads %v, %v", on, got, err)
	}
	return nil
}

// sender is who the input of a rig is from: the person at the PC, or what the program sends for a viewer or an agent.
type sender int

const (
	senderPerson sender = iota // no mark
	senderViewer
	senderAgent
)

func (s sender) String() string { return [...]string{"person", "viewer", "agent"}[s] }

// emit sends one event as p.as: the person's without a mark, a viewer's or an agent's the way the program sends it.
func (p *placeRig) emit(ev ResolvedInputEvent) error {
	if p.as != senderPerson {
		ev.Viewer = p.as == senderViewer
		return p.b.SendInputEvents([]ResolvedInputEvent{ev})
	}
	switch ev.Kind {
	case "move":
		return sendMouseMove(ev.AbsX, ev.AbsY, 0)
	case "down", "up":
		return sendMouseButton(ev.Button, ev.Kind == "down", 0)
	case "key":
		return sendKey(ev.VK, ev.KeyDown, 0)
	}
	return fmt.Errorf("the person of a rig sends no %q", ev.Kind)
}

func (p *placeRig) mouseButton(button string, down bool) error {
	kind := "up"
	if down {
		kind = "down"
	}
	return p.emit(ResolvedInputEvent{Kind: kind, Button: button})
}

func (p *placeRig) vkey(vk uint16, down bool) error {
	return p.emit(ResolvedInputEvent{Kind: "key", VK: vk, KeyDown: down})
}

// by runs f with the input of the rig sent as who.
func (p *placeRig) by(who sender, f func()) {
	defer func(was sender) { p.as = was }(p.as)
	p.as = who
	f()
}

// placeRig drives the service backend's windows from off their thread.
type placeRig struct {
	b    *windowsBackend
	mw   *walk.MainWindow
	look *indicatorLook
	h    win.HWND // the indicator; 0: none
	dpi  int

	as       sender
	posted   bool // the runner takes no injected input: posted mouse messages instead
	down     bool // the left button is held by the test
	released time.Time

	one, three []IndicatorOperator
}

func (p *placeRig) tryUI(f func(), d time.Duration) bool {
	done := make(chan struct{})
	p.mw.Synchronize(func() { f(); close(done) })
	select {
	case <-done:
		return true
	case <-time.After(d):
		return false
	}
}

func (p *placeRig) onUI(t *testing.T, f func()) {
	t.Helper()
	if !p.tryUI(f, 5*time.Second) {
		t.Fatalf("the window thread does not answer (held %#x, window %v)", drag.held.Load(), rectOfWindow(p.h))
	}
}

// reach waits for a state of the window: walk applies a layout by a later message, the guard runs twice a second.
func (p *placeRig) reach(t *testing.T, what string, check func() error) {
	t.Helper()
	err := errors.New("not checked")
	for end := time.Now().Add(5 * time.Second); err != nil && time.Now().Before(end); time.Sleep(20 * time.Millisecond) {
		p.onUI(t, func() { err = check() })
	}
	if err != nil {
		work, mon := trayWorkArea()
		t.Fatalf("%s: %v (work %v, monitor %v)", what, err, work, mon)
	}
}

func (p *placeRig) reachRect(t *testing.T, what string, want func() pxRect) {
	t.Helper()
	p.reach(t, what, func() error {
		if r, w := p.rect(), want(); r != w {
			return fmt.Errorf("the window is at %v, want %v", r, w)
		}
		return nil
	})
}

func (p *placeRig) rect() pxRect { return rectOfWindow(p.h) }

func (p *placeRig) size() pxSize {
	r := p.rect()
	return pxSize{r.R - r.L, r.B - r.T}
}

func (p *placeRig) corner(corner string) pxRect {
	work, _ := trayWorkArea()
	s := p.size()
	return cornerWant(work, corner, s.W, s.H, p.dpi)
}

// usual is the corner by the clock: what the windows did before there were places.
func (p *placeRig) usual() pxRect {
	work, mon := trayWorkArea()
	s := p.size()
	x, y := anchorPoint(work, mon, s.W, s.H, p.dpi)
	return pxRect{x, y, x + s.W, y + s.H}
}

func (p *placeRig) place(t *testing.T) (got placement) {
	t.Helper()
	p.onUI(t, func() { got = helperWins.place })
	return got
}

func (p *placeRig) show(t *testing.T, ops []IndicatorOperator) {
	t.Helper()
	if err := p.b.ShowIndicator(ops); err != nil {
		t.Fatalf("ShowIndicator: %v", err)
	}
	p.b.indicator.mu.Lock()
	look := p.b.indicator.look
	p.b.indicator.mu.Unlock()
	p.look, p.mw = look, look.mw
	if h := look.mw.Handle(); h != p.h {
		p.h = h
		p.onUI(t, func() {
			spyOn(h)
			p.dpi = look.mw.DPI()
		})
	}
}

// hide takes the spy off and ends the window.
func (p *placeRig) hide(t *testing.T) {
	t.Helper()
	if p.h == 0 {
		return
	}
	h := p.h
	p.onUI(t, func() { spyOff(h) })
	p.b.HideIndicator()
	p.h = 0
}

// fresh is a new window at the usual corner, with the cursor away from it.
func (p *placeRig) fresh(t *testing.T) {
	t.Helper()
	if !notHeld() {
		t.Fatal("a hold of an earlier part has not ended")
	}
	if p.h != 0 {
		p.closePrompt(t)
		p.hide(t)
	}
	p.cursorHome()
	p.b.ReserveActions(false)
	p.show(t, p.one)
	p.reachRect(t, "a new window at the usual corner", p.usual)
	t.Logf("fresh window %#x at %v, dpi %d, cursor %v", p.h, p.rect(), p.dpi, cursorNow())
}

func cursorNow() (c win.POINT) {
	win.GetCursorPos(&c)
	return c
}

func (p *placeRig) cursorHome() {
	win.SetCursorPos(win.GetSystemMetrics(win.SM_CXSCREEN)/2, win.GetSystemMetrics(win.SM_CYSCREEN)/2)
}

func (p *placeRig) client(x, y int) uintptr {
	var origin win.POINT
	win.ClientToScreen(p.h, &origin)
	return lparam(x-int(origin.X), y-int(origin.Y))
}

// cursorTo moves the mouse: as injected input, the way the program's own remote input does, or by the fall-back.
func (p *placeRig) cursorTo(t *testing.T, x, y int) {
	t.Helper()
	if p.posted {
		win.SetCursorPos(int32(x), int32(y))
		if p.down {
			win.PostMessage(p.h, win.WM_MOUSEMOVE, win.MK_LBUTTON, p.client(x, y))
		}
		return
	}
	vx, vy := int(win.GetSystemMetrics(win.SM_XVIRTUALSCREEN)), int(win.GetSystemMetrics(win.SM_YVIRTUALSCREEN))
	vw, vh := int(win.GetSystemMetrics(win.SM_CXVIRTUALSCREEN)), int(win.GetSystemMetrics(win.SM_CYVIRTUALSCREEN))
	norm := func(v, size int) uint16 { return uint16(min(65535, max(0, (v*65536+size-1)/size))) }
	if err := p.emit(ResolvedInputEvent{Kind: "move", AbsX: norm(x-vx, vw), AbsY: norm(y-vy, vh)}); err != nil {
		t.Logf("injected move to %d,%d: %v (error %d)", x, y, err, win.GetLastError())
	}
}

// press puts the button down at x,y, where the window answers hit.
func (p *placeRig) press(t *testing.T, x, y int, hit uintptr) {
	t.Helper()
	// a second press inside the double click time would be a double click
	ms, _, _ := procGetDoubleClickTime.Call()
	time.Sleep(time.Until(p.released.Add(time.Duration(ms+100) * time.Millisecond)))
	p.cursorTo(t, x, y)
	time.Sleep(50 * time.Millisecond)
	under := win.GetAncestor(win.WindowFromPoint(win.POINT{X: int32(x), Y: int32(y)}), win.GA_ROOT)
	t.Logf("press at %d,%d (hit %d), cursor %v, window there %#x, ours %#x", x, y, hit, cursorNow(), under, p.h)
	p.down = true
	if p.posted {
		win.PostMessage(p.h, win.WM_NCLBUTTONDOWN, hit, lparam(x, y))
		return
	}
	if err := p.mouseButton("left", true); err != nil {
		t.Logf("injected press: %v (error %d)", err, win.GetLastError())
	}
}

func (p *placeRig) release(t *testing.T) {
	t.Helper()
	if !p.down {
		return
	}
	p.down, p.released = false, time.Now()
	if p.posted {
		c := cursorNow()
		win.PostMessage(p.h, win.WM_LBUTTONUP, 0, p.client(int(c.X), int(c.Y)))
		return
	}
	if err := p.mouseButton("left", false); err != nil {
		t.Logf("injected release: %v (error %d)", err, win.GetLastError())
	}
}

// letGo leaves neither a button down nor a move loop running, whatever a part did.
func (p *placeRig) letGo(t *testing.T) {
	t.Helper()
	p.release(t)
	if !waitFor(3*time.Second, notHeld) {
		endHold()
		if !waitFor(2*time.Second, notHeld) {
			t.Errorf("a move loop cannot be ended")
		}
	}
}

// hitPoint is a point of the window where Windows answers hit to WM_NCHITTEST.
func (p *placeRig) hitPoint(t *testing.T, hit uintptr) (int, int) {
	t.Helper()
	return hitPointOf(t, p.h, hit)
}

func hitPointOf(t *testing.T, h win.HWND, hit uintptr) (int, int) {
	t.Helper()
	r := rectOfWindow(h)
	var found [][2]int
	var said []uintptr
	for i := 0; i < 60; i++ {
		x, y := r.L+(r.R-r.L)/3, r.T+i
		if hit == win.HTLEFT {
			x, y = r.L+i, (r.T+r.B)/2
		}
		got := win.SendMessage(h, win.WM_NCHITTEST, 0, lparam(x, y))
		said = append(said, got)
		if got == hit {
			found = append(found, [2]int{x, y})
		}
	}
	if len(found) == 0 {
		t.Fatalf("no point of %v answers hit %d: %v", r, hit, said)
	}
	at := found[len(found)/2]
	return at[0], at[1]
}

// grabbed is where the title bar was taken and where the window was then.
type grabbed struct {
	x, y  int
	start pxRect
}

// grab presses on the title bar and moves past the drag threshold; true once the move loop runs and the program's
// hook holds the window.
func (p *placeRig) grab(t *testing.T) (grabbed, bool) {
	t.Helper()
	x, y := p.hitPoint(t, win.HTCAPTION)
	g := grabbed{x, y, p.rect()}
	mark := holdMark()
	p.press(t, x, y, win.HTCAPTION)
	for i := 1; i <= 4; i++ {
		p.cursorTo(t, x-3*i, y)
		time.Sleep(30 * time.Millisecond)
	}
	ok := waitFor(3*time.Second, func() bool { return !notHeld() && len(holdFind(mark, win.WM_ENTERSIZEMOVE)) > 0 })
	t.Logf("grab of %v: held %#x, cursor %v, window now %v", g.start, drag.held.Load(), cursorNow(), p.rect())
	return g, ok
}

func (p *placeRig) mustGrab(t *testing.T) grabbed {
	t.Helper()
	mark := holdMark()
	g, ok := p.grab(t)
	if !ok {
		holdDump(t, mark)
		t.Fatalf("no move loop began (posted=%v)", p.posted)
	}
	return g
}

// mustHold waits for a hold of h.
func (p *placeRig) mustHold(t *testing.T, mark int, h win.HWND) {
	t.Helper()
	if !waitFor(3*time.Second, func() bool { return drag.held.Load() == uintptr(h) }) {
		holdDump(t, mark)
		t.Fatalf("no hold of %#x began (held %#x, posted=%v)", h, drag.held.Load(), p.posted)
	}
	t.Logf("%d ms: held %#x", holdClock(), h)
}

// mustEnd wants the hold that was just ended to be over soon; where it is not, the log says what would end it, so
// that one run is enough to choose.
func (p *placeRig) mustEnd(t *testing.T, mark int) {
	t.Helper()
	if waitFor(dragStop+500*time.Millisecond, notHeld) {
		return
	}
	c := cursorNow()
	win.PostMessage(p.h, win.WM_LBUTTONUP, 0, p.client(int(c.X), int(c.Y)))
	t.Logf("a posted WM_LBUTTONUP ends it: %v", waitFor(time.Second, notHeld))
	if !notHeld() {
		win.PostMessage(p.h, holdReleaseMsg, 0, 0)
		t.Logf("ReleaseCapture on the window thread ends it: %v", waitFor(time.Second, notHeld))
	}
	holdDump(t, mark)
	t.Fatal("WM_CANCELMODE does not end the hold")
}

// relabel shows three operators, off the test's goroutine as the window thread may be held.
func (p *placeRig) relabel(t *testing.T) (shown <-chan error, start time.Time) {
	t.Helper()
	done := make(chan error, 1)
	t.Logf("%d ms: ShowIndicator, held %#x", holdClock(), drag.held.Load())
	start = time.Now()
	go func() { done <- p.b.ShowIndicator(p.three) }()
	return done, start
}

// relabelled wants that relabel to succeed in under 8 s, with no hold left and the window complete.
func (p *placeRig) relabelled(t *testing.T, mark int, shown <-chan error, start time.Time) (took time.Duration) {
	t.Helper()
	select {
	case err := <-shown:
		took = time.Since(start)
		t.Logf("%d ms: show returned %v after %v, held %#x", holdClock(), err, took, drag.held.Load())
		if err != nil || took >= 8*time.Second {
			t.Errorf("show during a hold: %v after %v", err, took)
		}
	case <-time.After(15 * time.Second):
		holdDump(t, mark)
		t.Fatal("show does not return")
	}
	if !notHeld() {
		t.Errorf("still held %#x after show", drag.held.Load())
	}
	var err error
	p.onUI(t, func() { err = p.look.check(false) })
	if err != nil {
		t.Errorf("the guard's check: %v", err)
	}
	return took
}

// settle waits until the window has not moved for 200 ms.
func (p *placeRig) settle() pxRect {
	last, since := p.rect(), time.Now()
	waitFor(3*time.Second, func() bool {
		if r := p.rect(); r != last {
			last, since = r, time.Now()
		}
		return time.Since(since) >= 200*time.Millisecond
	})
	return last
}

// travel moves the mouse to x,y in steps and gives where the cursor got to.
func (p *placeRig) travel(t *testing.T, x, y int) (int, int) {
	t.Helper()
	from := cursorNow()
	const steps = 10
	for i := 1; i <= steps; i++ {
		p.cursorTo(t, int(from.X)+(x-int(from.X))*i/steps, int(from.Y)+(y-int(from.Y))*i/steps)
		time.Sleep(20 * time.Millisecond)
	}
	r := p.settle()
	c := cursorNow()
	t.Logf("travel %v -> %d,%d: cursor %v, window %v", from, x, y, c, r)
	return int(c.X), int(c.Y)
}

// drop releases the button and waits until the drop and the fit it asked for are done.
func (p *placeRig) drop(t *testing.T) {
	t.Helper()
	p.release(t)
	if !waitFor(3*time.Second, notHeld) {
		t.Fatalf("the hold did not end with the button up (posted=%v, window %v)", p.posted, p.rect())
	}
	p.onUI(t, func() {})
	p.onUI(t, func() {})
}

// dragBy drags the window by dx,dy and gives where it should be then.
func (p *placeRig) dragBy(t *testing.T, dx, dy int) pxRect {
	t.Helper()
	g := p.mustGrab(t)
	x, y := p.travel(t, g.x+dx, g.y+dy)
	p.drop(t)
	want := pxRect{g.start.L + x - g.x, g.start.T + y - g.y, g.start.R + x - g.x, g.start.B + y - g.y}
	t.Logf("dragged %v by %d,%d: now %v, expected %v", g.start, x-g.x, y-g.y, p.rect(), want)
	return want
}

// sample watches the window while a test moves it; stop gives every rectangle it was seen in.
func (p *placeRig) sample() (stop func() []pxRect) {
	done, out, h := make(chan struct{}), make(chan []pxRect), p.h
	go func() {
		seen := []pxRect{rectOfWindow(h)}
		tick := time.NewTicker(2 * time.Millisecond)
		defer tick.Stop()
		for {
			select {
			case <-done:
				out <- seen
				return
			case <-tick.C:
			}
			if r := rectOfWindow(h); r != seen[len(seen)-1] {
				seen = append(seen, r)
			}
		}
	}()
	return func() []pxRect { close(done); return <-out }
}

// ask is one request for a corner, as the runner makes it: "moved", "refused/person_placed", ...
func (p *placeRig) ask(t *testing.T, corner string, waitS int) string {
	t.Helper()
	start := time.Now()
	result, reason := p.b.PlaceIndicator(corner, waitS, time.Now().Add(2500*time.Millisecond))
	got := result
	if reason != "" {
		got += "/" + reason
	}
	t.Logf("ask %s wait_s=%d: %s in %v, window %v, cursor %v", corner, waitS, got, time.Since(start), p.rect(), cursorNow())
	return got
}

func (p *placeRig) wantAsk(t *testing.T, corner string, waitS int, want string) {
	t.Helper()
	if got := p.ask(t, corner, waitS); got != want {
		t.Fatalf("ask %s wait_s=%d: %q, want %q (desktop %q, place %+v)", corner, waitS, got, want, currentDesktopName(), p.place(t))
	}
}

// stays wants the window to remain at r for longer than three runs of the guard.
func (p *placeRig) stays(t *testing.T, r pxRect) {
	t.Helper()
	for end := time.Now().Add(1700 * time.Millisecond); time.Now().Before(end); time.Sleep(20 * time.Millisecond) {
		if now := p.rect(); now != r {
			t.Fatalf("the window moved from %v to %v", r, now)
		}
	}
}

type promptNow struct {
	open bool
	r    pxRect
	dpi  int
}

func (p *placeRig) prompt(d time.Duration) (promptNow, bool) {
	var got promptNow
	ok := p.tryUI(func() {
		if mw := helperWins.consent; mw != nil && win.IsWindowVisible(mw.Handle()) {
			got = promptNow{true, rectOfWindow(mw.Handle()), mw.DPI()}
		}
	}, d)
	if !ok {
		return promptNow{}, false
	}
	return got, true
}

func joinPrompt() ConsentRequestMsg {
	return ConsentRequestMsg{T: "consent_request", Operator: "Dana", Mode: "ask", Kind: "ai", Purpose: "Check the disks",
		TimeoutS: 60, Join: true, Connected: []string{"Alice Admin"}}
}

// askPrompt asks for the join prompt and waits until it is on screen and no longer moves.
func (p *placeRig) askPrompt(t *testing.T) promptNow {
	t.Helper()
	go p.b.ShowConsentDialog(joinPrompt(), NewConsentCountdown())
	var last promptNow
	var since time.Time
	if !waitFor(10*time.Second, func() bool {
		now, ok := p.prompt(time.Second)
		if !ok || !now.open || now != last {
			last, since = now, time.Now()
			return false
		}
		return time.Since(since) >= 300*time.Millisecond
	}) {
		t.Fatalf("no join prompt on screen (last %+v, held %#x)", last, drag.held.Load())
	}
	t.Logf("prompt at %v, indicator at %v", last.r, p.rect())
	return last
}

func (p *placeRig) closePrompt(t *testing.T) {
	t.Helper()
	p.b.CloseConsentDialog()
	p.reach(t, "the prompt is closed", func() error {
		if mw := helperWins.consent; mw != nil && win.IsWindowVisible(mw.Handle()) {
			return errors.New("still visible")
		}
		return nil
	})
}

type guiThreadInfo struct {
	size, flags                                        uint32
	active, focus, capture, menuOwner, moveSize, caret win.HWND
	caretRect                                          win.RECT
}

// captured is the window of the window thread that has the mouse capture.
func (p *placeRig) captured(t *testing.T) win.HWND {
	t.Helper()
	info := guiThreadInfo{size: uint32(unsafe.Sizeof(guiThreadInfo{}))}
	tid := win.GetWindowThreadProcessId(p.h, nil)
	if ok, _, err := procGetGUIThreadInfo.Call(uintptr(tid), uintptr(unsafe.Pointer(&info))); ok == 0 {
		t.Fatalf("GetGUIThreadInfo: %v", err)
	}
	t.Logf("window thread: flags %#x, capture %#x, move/size %#x", info.flags, info.capture, info.moveSize)
	return info.capture
}

func TestIndicatorPlaceOnWindows(t *testing.T) {
	useLocale(t, LocaleEN)
	b, ok := newBackend().(*windowsBackend)
	if !ok || b.uiErr != nil {
		t.Fatalf("no window thread: %v", b.uiErr)
	}
	if _, ok := Backend(b).(IndicatorMover); !ok {
		t.Fatal("the service backend cannot move its indicator")
	}
	holdSpy.Lock()
	holdSpy.old, holdSpy.log, holdSpy.start = map[win.HWND]uintptr{}, nil, time.Now()
	holdSpy.Unlock()

	var wa win.RECT
	if !win.SystemParametersInfo(spiGetWorkArea, 0, unsafe.Pointer(&wa), 0) {
		t.Fatalf("SPI_GETWORKAREA: error %d", win.GetLastError())
	}
	w0 := pxRect{int(wa.Left), int(wa.Top), int(wa.Right), int(wa.Bottom)}
	work, mon := trayWorkArea()
	cursor := cursorNow()
	dbl, _, _ := procGetDoubleClickTime.Call()
	screenW, screenH := int(win.GetSystemMetrics(win.SM_CXSCREEN)), int(win.GetSystemMetrics(win.SM_CYSCREEN))
	t.Logf("screen %dx%d, virtual %dx%d, primary work %v, clock's work %v of %v, desktop %q, drag threshold %d, double click %d ms, cursor %v",
		screenW, screenH, win.GetSystemMetrics(win.SM_CXVIRTUALSCREEN), win.GetSystemMetrics(win.SM_CYVIRTUALSCREEN),
		w0, work, mon, currentDesktopName(), win.GetSystemMetrics(win.SM_CXDRAG), dbl, cursor)

	// The parts read the window during a hold, so it has to move then; the runner drags only an outline.
	wasFull, err := fullDrag()
	if err != nil {
		t.Fatal(err)
	}
	t.Logf("SPI_GETDRAGFULLWINDOWS %v; true for this test", wasFull)
	t.Cleanup(func() {
		if err := setFullDrag(wasFull); err != nil {
			t.Error(err)
		}
	})
	if err := setFullDrag(true); err != nil {
		t.Fatal(err)
	}

	p := &placeRig{b: b,
		one:   []IndicatorOperator{{Name: "Alice Admin", Kind: "ai"}},
		three: []IndicatorOperator{{Name: "Alice Admin", Kind: "ai"}, {Name: "Борис", Kind: "manual"}, {Name: "Carol", Kind: "ai"}},
	}
	// restored in the reverse order: the windows go, then the cursor and the work area come back
	t.Cleanup(func() {
		if err := setWorkArea(w0, 0); err != nil {
			t.Error(err)
		}
	})
	t.Cleanup(func() { win.SetCursorPos(cursor.X, cursor.Y) })
	t.Cleanup(func() {
		p.letGo(t)
		if p.h != 0 {
			p.hide(t)
		}
		b.Close()
	})

	// part runs one thing to prove on a new window, and keeps the guard's promise for all of them.
	part := func(name string, f func(t *testing.T)) {
		t.Run(name, func(t *testing.T) {
			mark := holdMark()
			t.Cleanup(func() {
				p.letGo(t)
				holdDump(t, mark)
				select {
				case err := <-b.IndicatorLost():
					t.Errorf("the indicator was lost: %v", err)
				default:
				}
				select {
				case <-b.AbortChan():
					t.Error("Abort was pressed")
				default:
				}
			})
			p.fresh(t)
			f(t)
		})
	}
	restore := func(t *testing.T) {
		t.Helper()
		if !changeWorkArea(t, w0, 0) {
			t.Fatalf("the work area did not come back to %v", w0)
		}
	}
	// shrink gives the desktop a smaller work area until the part ends.
	shrink := func(t *testing.T, r pxRect) {
		t.Helper()
		t.Cleanup(func() { restore(t) })
		// The order seen to work on the runner: there the shell takes a work area set with SPIF_SENDCHANGE back, one
		// set without it stays.
		for _, flags := range []uint32{spifSendChange, 0} {
			if changeWorkArea(t, r, flags) {
				return
			}
		}
		got, _ := trayWorkArea()
		t.Fatalf("the work area is %v, set %v", got, r)
	}

	part("a request puts the window in each corner of the work area and takes no focus", func(t *testing.T) {
		foreground := win.GetForegroundWindow()
		for _, corner := range []string{"top_left", "top_right", "bottom_left", "bottom_right"} {
			p.wantAsk(t, corner, 0, "moved")
			p.reachRect(t, corner, func() pxRect { return p.corner(corner) })
			if work, _ := trayWorkArea(); !p.rect().within(work) {
				t.Errorf("%s: %v is off the work area %v", corner, p.rect(), work)
			}
			if got := p.place(t); got.kind != placeAgent || got.corner != corner {
				t.Errorf("%s: the place is %+v", corner, got)
			}
			p.wantAsk(t, corner, 0, "unchanged")
		}
		var err error
		p.onUI(t, func() { err = p.look.check(false) })
		if err != nil {
			t.Errorf("the guard's check: %v", err)
		}
		if now := win.GetForegroundWindow(); now != foreground {
			t.Errorf("the foreground window changed: %#x -> %#x", foreground, now)
		}
	})

	part("the same corner is unchanged also inside the limit and another one is too_soon", func(t *testing.T) {
		p.wantAsk(t, "top_left", 0, "moved")
		at := p.corner("top_left")
		p.reachRect(t, "moved", func() pxRect { return at })
		p.wantAsk(t, "top_left", 20, "unchanged")
		p.wantAsk(t, "top_right", 20, "refused/too_soon")
		p.stays(t, at)
		if got := p.place(t); got.kind != placeAgent || got.corner != "top_left" {
			t.Errorf("the place is %+v", got)
		}
	})

	part("an expired request moves nothing, neither at once nor later", func(t *testing.T) {
		at := p.rect()
		if result, _ := b.PlaceIndicator("top_left", 0, time.Now().Add(-time.Second)); result != "busy" {
			t.Errorf("expired: %q", result)
		}
		// the window thread is busy past the request's end
		free := make(chan struct{})
		p.mw.Synchronize(func() {
			select {
			case <-free:
			case <-time.After(5 * time.Second):
			}
		})
		start := time.Now()
		result, reason := b.PlaceIndicator("top_left", 0, start.Add(500*time.Millisecond))
		took := time.Since(start)
		close(free)
		if result != "busy" || reason != "" || took > 1500*time.Millisecond {
			t.Errorf("a busy window thread: %q %q after %v", result, reason, took)
		}
		p.onUI(t, func() {})
		p.stays(t, at)
		if got := p.place(t); got != (placement{}) {
			t.Errorf("the place is %+v", got)
		}
	})

	part("a relabel and the action rows keep the corner and leave focus and objects alone", func(t *testing.T) {
		full := actionsFromJSON(t, `{"t":"indicator_actions","running":{"count":1,"shell":"powershell","run_as":"system","note":"Checks the disks"},
			"past":[{"code":"click","at":1767000000,"count":1},{"code":"move_indicator","at":1767000000,"count":1}]}`)
		foreground := win.GetForegroundWindow()
		var gdi, user int
		for i, corner := range []string{"top_right", "bottom_left", "bottom_right", "top_left"} {
			p.wantAsk(t, corner, 0, "moved")
			p.reachRect(t, corner, func() pxRect { return p.corner(corner) })
			low := p.size().H
			b.ReserveActions(true)
			p.show(t, p.three)
			b.ShowActions(full)
			p.reach(t, corner+", rows on", func() error { return rowsDrawn(p.look) })
			p.reachRect(t, corner+", rows on", func() pxRect { return p.corner(corner) })
			if p.size().H <= low {
				t.Fatalf("the window did not grow: %d -> %d", low, p.size().H)
			}
			b.ReserveActions(false)
			p.show(t, p.one)
			p.reach(t, corner+", rows off", func() error { return rowsHidden(p.look) })
			p.reachRect(t, corner+", rows off", func() pxRect { return p.corner(corner) })
			if got := p.place(t); got.kind != placeAgent || got.corner != corner {
				t.Errorf("%s: the place is %+v", corner, got)
			}
			if i == 0 {
				gdi, user = guiObjects()
			}
		}
		if g, u := guiObjects(); g > gdi+10 || u > user+10 {
			t.Errorf("objects grow: GDI %d -> %d, USER %d -> %d", gdi, g, user, u)
		}
		var focused bool
		p.onUI(t, func() { focused = win.GetFocus() == p.look.abort.Handle() })
		if focused {
			t.Error("Abort has the focus")
		}
		if now := win.GetForegroundWindow(); now != foreground {
			t.Errorf("the foreground window changed: %#x -> %#x", foreground, now)
		}
	})

	part("the guard puts back a window another program moved, and that is no drag", func(t *testing.T) {
		foreign := func() {
			t.Helper()
			if !win.SetWindowPos(p.h, 0, 200, 150, 0, 0, win.SWP_NOSIZE|win.SWP_NOZORDER|win.SWP_NOACTIVATE) {
				t.Fatalf("SetWindowPos: error %d", win.GetLastError())
			}
			t.Logf("moved by another to %v", p.rect())
		}
		foreign()
		p.reachRect(t, "back at the usual corner", p.usual)
		p.wantAsk(t, "top_left", 0, "moved")
		p.reachRect(t, "moved", func() pxRect { return p.corner("top_left") })
		foreign()
		p.reachRect(t, "back at the agent's corner", func() pxRect { return p.corner("top_left") })
		if got := p.place(t); got.kind != placeAgent {
			t.Errorf("the place is %+v", got)
		}
		p.wantAsk(t, "top_right", 0, "moved")
	})

	part("the corner stays on a smaller work area and returns with the old one", func(t *testing.T) {
		p.wantAsk(t, "top_right", 0, "moved")
		p.reachRect(t, "moved", func() pxRect { return p.corner("top_right") })
		old := p.rect()
		shrink(t, pxRect{w0.L + 40, w0.T + 30, w0.R - 200, w0.B - 150})
		p.reachRect(t, "on the smaller work area", func() pxRect { return p.corner("top_right") })
		t.Logf("%v -> %v", old, p.rect())
		restore(t)
		p.reachRect(t, "with the old work area", func() pxRect { return old })
		if got := p.place(t); got.kind != placeAgent || got.corner != "top_right" {
			t.Errorf("the place is %+v", got)
		}
	})

	part("the pointer on or close to the window or its target refuses a move", func(t *testing.T) {
		p.wantAsk(t, "top_left", 0, "moved")
		p.reachRect(t, "moved", func() pxRect { return p.corner("top_left") })
		px := func(v int) int { return v * p.dpi / 96 }
		// A place of the pointer is worked out from the window where it is (cur) and where it is asked to go (to).
		// The margin is 24 logical px.
		for _, c := range []struct {
			name  string
			point func(cur, to pxRect) (int, int)
			near  bool
		}{
			{"on the window", func(cur, _ pxRect) (int, int) { return middle(cur) }, true},
			{"20 px right of it", func(cur, _ pxRect) (int, int) { _, y := middle(cur); return cur.R + px(20), y }, true},
			{"20 px below it", func(cur, _ pxRect) (int, int) { x, _ := middle(cur); return x, cur.B + px(20) }, true},
			{"30 px right of it", func(cur, _ pxRect) (int, int) { _, y := middle(cur); return cur.R + px(30), y }, false},
			{"30 px below it", func(cur, _ pxRect) (int, int) { x, _ := middle(cur); return x, cur.B + px(30) }, false},
			{"on the target", func(_, to pxRect) (int, int) { return middle(to) }, true},
			{"20 px left of the target", func(_, to pxRect) (int, int) { _, y := middle(to); return to.L - px(20), y }, true},
			{"20 px above the target", func(_, to pxRect) (int, int) { x, _ := middle(to); return x, to.T - px(20) }, true},
			{"30 px left of the target", func(_, to pxRect) (int, int) { _, y := middle(to); return to.L - px(30), y }, false},
			{"30 px above the target", func(_, to pxRect) (int, int) { x, _ := middle(to); return x, to.T - px(30) }, false},
		} {
			p.cursorHome()
			if got := p.ask(t, "top_left", 0); got != "moved" && got != "unchanged" {
				t.Fatalf("%s: back to top_left: %q", c.name, got)
			}
			p.reachRect(t, "back", func() pxRect { return p.corner("top_left") })
			cur, to := p.rect(), p.corner("bottom_right")
			x, y := c.point(cur, to)
			win.SetCursorPos(int32(x), int32(y))
			if at := cursorNow(); int(at.X) != x || int(at.Y) != y {
				t.Fatalf("%s: the cursor is at %v, not %d,%d", c.name, at, x, y)
			}
			t.Logf("%s: pointer %d,%d, window %v, target %v", c.name, x, y, cur, to)
			p.wantAsk(t, "top_left", 0, "unchanged")
			if !c.near {
				p.wantAsk(t, "bottom_right", 0, "moved")
				p.reachRect(t, c.name, func() pxRect { return to })
				continue
			}
			p.wantAsk(t, "bottom_right", 0, "refused/pointer_near")
			if p.rect() != cur {
				t.Errorf("%s: a refused request moved the window: %v -> %v", c.name, cur, p.rect())
			}
		}
	})

	part("a prompt at its usual place leaves a moved window and a move is refused with prompt_open", func(t *testing.T) {
		p.wantAsk(t, "top_left", 0, "moved")
		p.reachRect(t, "moved", func() pxRect { return p.corner("top_left") })
		at := p.rect()
		q := p.askPrompt(t)
		work, mon := trayWorkArea()
		x, y := anchorPoint(work, mon, q.r.R-q.r.L, q.r.B-q.r.T, q.dpi)
		if q.r.L != x || q.r.T != y || q.r.overlaps(p.rect()) || p.rect() != at {
			t.Errorf("prompt %v (usual place %d,%d), indicator %v, was %v", q.r, x, y, p.rect(), at)
		}
		p.wantAsk(t, "top_right", 0, "refused/prompt_open")
		p.wantAsk(t, "top_left", 0, "unchanged")
		p.closePrompt(t)
		p.wantAsk(t, "top_right", 0, "moved")
	})

	part("a prompt goes beside a window at the usual corner", func(t *testing.T) {
		at := p.rect()
		q := p.askPrompt(t)
		if work, _ := trayWorkArea(); q.r.overlaps(p.rect()) || !q.r.within(work) || p.rect() != at {
			t.Errorf("prompt %v, indicator %v (was %v), work %v", q.r, p.rect(), at, work)
		}
		p.closePrompt(t)
		p.reachRect(t, "after the prompt", func() pxRect { return at })
	})

	part("without room for both the window goes home while the prompt is up and then returns", func(t *testing.T) {
		p.wantAsk(t, "top_left", 0, "moved")
		p.reachRect(t, "moved", func() pxRect { return p.corner("top_left") })
		ind := p.size()
		// too narrow for a prompt beside the window at top_left, too low for one under it, however wide the prompt
		// makes itself: no prompt is lower than 100 px
		small := pxRect{w0.L, w0.T, w0.L + ind.W*3/2, w0.T + ind.H + 100*p.dpi/96}
		t.Logf("indicator %v: work area %v", ind, small)
		shrink(t, small)
		p.reachRect(t, "top_left of the small work area", func() pxRect { return p.corner("top_left") })
		q := p.askPrompt(t)
		p.reachRect(t, "home while the prompt is up", p.usual)
		t.Logf("indicator home at %v, prompt %v", p.rect(), q.r)
		if q.r.B-q.r.T < 100*p.dpi/96 {
			t.Errorf("the prompt is %v: the work area was made for a higher one", q.r)
		}
		if got := p.place(t); got.kind != placeAgent || got.corner != "top_left" {
			t.Errorf("the place was not kept: %+v", got)
		}
		// the stored corner is not where the window is drawn now
		p.wantAsk(t, "top_left", 0, "refused/prompt_open")
		p.closePrompt(t)
		p.reachRect(t, "back after the prompt", func() pxRect { return p.corner("top_left") })
	})

	// The two ways to drive the mouse: the first that drives the move loop is used from here on.
	t.Run("input drives the move loop and its messages reach the hook", func(t *testing.T) {
		t.Cleanup(func() { p.letGo(t) })
		for _, posted := range []bool{false, true} {
			p.posted = posted
			p.fresh(t)
			mark := holdMark()
			g, held := p.grab(t)
			if held {
				p.travel(t, g.x-120, g.y-80)
				p.drop(t)
			} else {
				p.letGo(t)
			}
			holdDump(t, mark)
			n := func(msg uint32) int { return len(holdFind(mark, msg)) }
			t.Logf("posted=%v: held %v, %d enter, %d moving, %d exit, %v -> %v, place %+v", posted, held,
				n(win.WM_ENTERSIZEMOVE), n(win.WM_MOVING), n(win.WM_EXITSIZEMOVE), g.start, p.rect(), p.place(t))
			if held && n(win.WM_ENTERSIZEMOVE) == 1 && n(win.WM_MOVING) > 0 && n(win.WM_EXITSIZEMOVE) == 1 &&
				p.rect() != g.start && p.place(t).kind == placePerson {
				t.Logf("input used: %s", map[bool]string{false: "SendInput", true: "SetCursorPos and posted messages"}[posted])
				return
			}
		}
		p.posted = false
		t.Fatal("neither SendInput nor posted messages drag the window")
	})

	part("a click on the title bar is no drag", func(t *testing.T) {
		at := p.rect()
		x, y := p.hitPoint(t, win.HTCAPTION)
		p.press(t, x, y, win.HTCAPTION)
		time.Sleep(200 * time.Millisecond)
		p.drop(t)
		p.cursorHome()
		p.stays(t, at)
		if got := p.place(t); got != (placement{}) {
			t.Errorf("the place is %+v", got)
		}
		p.wantAsk(t, "top_left", 0, "moved")
	})

	part("a dragged window stays where it was dropped and a request is refused with person_placed", func(t *testing.T) {
		mark := holdMark()
		want := p.dragBy(t, -250, -180)
		p.cursorHome()
		if !closeTo(p.rect(), want, 8) {
			t.Errorf("dropped at %v, want %v", p.rect(), want)
		}
		if e, m, x := len(holdFind(mark, win.WM_ENTERSIZEMOVE)), len(holdFind(mark, win.WM_MOVING)), len(holdFind(mark, win.WM_EXITSIZEMOVE)); e != 1 || m == 0 || x != 1 {
			t.Errorf("%d enter, %d moving, %d exit", e, m, x)
		}
		at := p.rect()
		if got := p.place(t); got.kind != placePerson || got.at != at {
			t.Errorf("the place is %+v, the window %v", got, at)
		}
		p.stays(t, at)
		p.wantAsk(t, "top_left", 0, "refused/person_placed")
		p.wantAsk(t, "bottom_right", 30, "refused/person_placed")
		if p.rect() != at {
			t.Errorf("a refused request moved the window: %v -> %v", at, p.rect())
		}
		var err error
		p.onUI(t, func() { err = p.look.check(false) })
		if err != nil {
			t.Errorf("the guard's check: %v", err)
		}
	})

	part("the person's place keeps its nearest edges over relabels and action rows", func(t *testing.T) {
		keeps := func() {
			t.Helper()
			p.cursorHome()
			work, _ := trayWorkArea()
			// the edges that are nearer at the drop; the choice holds, however high the window grows
			at := p.rect()
			right, bottom := work.R-at.R < at.L-work.L, work.B-at.B < at.T-work.T
			dx, dy := edgeGaps(work, at, right, bottom)
			low := p.size().H
			same := func() error {
				if x, y := edgeGaps(work, p.rect(), right, bottom); x != dx || y != dy {
					return fmt.Errorf("at %v: %d and %d from the edges (right %v, bottom %v), %d and %d at the drop",
						p.rect(), x, y, right, bottom, dx, dy)
				}
				return nil
			}
			t.Logf("dropped at %v: right %v %d, bottom %v %d", p.rect(), right, dx, bottom, dy)
			b.ReserveActions(true)
			p.show(t, p.three)
			b.ShowActions(actionsFromJSON(t, `{"past":[{"code":"click","at":1767000000,"count":1}]}`))
			p.reach(t, "rows on", func() error { return rowsDrawn(p.look) })
			p.reach(t, "rows on", same)
			if p.size().H <= low || !p.rect().within(work) {
				t.Errorf("rows on: %v, %d high before", p.rect(), low)
			}
			b.ReserveActions(false)
			p.show(t, p.one)
			p.reach(t, "rows off", func() error { return rowsHidden(p.look) })
			p.reach(t, "rows off", same)
			if got := p.place(t); got.kind != placePerson {
				t.Errorf("the place is %+v", got)
			}
		}
		work, _ := trayWorkArea()
		p.dragBy(t, work.R-40-p.rect().R, -200) // near the right edge, in the lower half
		keeps()
		p.dragBy(t, work.L+50-p.rect().L, work.T+60-p.rect().T) // near the top left
		keeps()
	})

	part("what is written into WM_MOVING keeps the window whole on the work area at every sample", func(t *testing.T) {
		work, _ := trayWorkArea()
		mark := holdMark()
		stop := p.sample()
		p.mustGrab(t)
		p.travel(t, screenW-1, screenH-1)
		if r := p.rect(); r.R != work.R || r.B != work.B {
			t.Errorf("pushed to the bottom right: %v, work %v", r, work)
		}
		p.travel(t, 0, 0)
		if r := p.rect(); r.L != work.L || r.T != work.T {
			t.Errorf("pushed to the top left: %v, work %v", r, work)
		}
		p.drop(t)
		seen := stop()
		for _, r := range seen {
			if !r.within(work) {
				t.Errorf("sampled off the work area: %v", r)
				break
			}
		}
		for _, m := range holdFind(mark, win.WM_WINDOWPOSCHANGED) {
			if !m.window.within(work) {
				t.Errorf("a position off the work area: %v", m)
				break
			}
		}
		moves := holdFind(mark, win.WM_MOVING)
		outside := 0
		for _, m := range moves {
			if !m.in.within(work) {
				outside++
			}
			if !m.out.within(work) {
				t.Errorf("written off the work area: %v", m)
				break
			}
		}
		t.Logf("%d samples, %d moves, %d proposed off the work area", len(seen), len(moves), outside)
		if outside == 0 {
			t.Fatal("Windows proposed no rectangle off the work area: nothing was clamped")
		}
		if last := moves[len(moves)-1].out; p.rect() != last {
			t.Errorf("the window is at %v, last written %v", p.rect(), last)
		}
		if got := p.place(t); got.kind != placePerson || got.right || got.bottom || got.dx != 0 || got.dy != 0 {
			t.Errorf("the place is %+v", got)
		}
	})

	// A PC can have full-window drag off.
	part("with only an outline dragged the drop lands at the last rectangle written into WM_MOVING", func(t *testing.T) {
		t.Cleanup(func() {
			if err := setFullDrag(true); err != nil {
				t.Error(err)
			}
		})
		if err := setFullDrag(false); err != nil {
			t.Fatal(err)
		}
		work, _ := trayWorkArea()
		mark := holdMark()
		g := p.mustGrab(t)
		p.travel(t, screenW-1, screenH-1)
		p.drop(t)
		p.cursorHome()
		moves := holdFind(mark, win.WM_MOVING)
		if len(moves) == 0 {
			t.Fatal("no WM_MOVING")
		}
		last := moves[len(moves)-1].out
		if !last.within(work) || last.R != work.R || last.B != work.B {
			t.Fatalf("pushed to the bottom right from %v: last written %v, work %v", g.start, last, work)
		}
		p.reachRect(t, "where the outline was", func() pxRect { return last })
		p.stays(t, last)
		if got := p.place(t); got.kind != placePerson || got.at != last {
			t.Errorf("the place is %+v, dropped at %v", got, last)
		}
	})

	part("a request during a hold is refused with being_dragged at once", func(t *testing.T) {
		g := p.mustGrab(t)
		p.travel(t, g.x-100, g.y-80)
		for _, corner := range []string{"top_left", "bottom_right"} {
			start := time.Now()
			p.wantAsk(t, corner, 0, "refused/being_dragged")
			if took := time.Since(start); took > time.Second {
				t.Errorf("%s: answered after %v", corner, took)
			}
		}
		p.drop(t)
		p.cursorHome()
		p.wantAsk(t, "top_left", 0, "refused/person_placed")
	})

	part("WM_CANCELMODE ends a hold, the thread answers again and the next drag works", func(t *testing.T) {
		g := p.mustGrab(t)
		p.travel(t, g.x-150, g.y-100)
		at, mark, start := p.rect(), holdMark(), time.Now()
		endHold() // posts WM_CANCELMODE, the button still down
		p.mustEnd(t, mark)
		t.Logf("ended after %v", time.Since(start))
		if !waitFor(time.Second, func() bool { return len(holdFind(mark, win.WM_EXITSIZEMOVE)) > 0 }) {
			t.Error("no WM_EXITSIZEMOVE after WM_CANCELMODE")
		}
		p.onUI(t, func() {})
		for _, m := range holdFind(mark, win.WM_EXITSIZEMOVE) {
			t.Logf("when the loop ended the window was at %v; it was at %v during the hold, %v before", m.window, at, g.start)
		}
		p.release(t)
		p.cursorHome()
		p.reachRect(t, "where it was held", func() pxRect { return at })
		if got := p.place(t); got.kind != placePerson || got.at != at {
			t.Errorf("the place is %+v, held at %v", got, at)
		}
		want := p.dragBy(t, 50, 40)
		if !closeTo(p.rect(), want, 8) {
			t.Errorf("the next drag: %v, want %v", p.rect(), want)
		}
	})

	part("the program ends a hold after 10 seconds", func(t *testing.T) {
		mark := holdMark()
		g := p.mustGrab(t)
		p.travel(t, g.x-100, g.y-60)
		at := p.rect()
		if !waitFor(12*time.Second, notHeld) {
			t.Fatal("still held after 12 s")
		}
		p.onUI(t, func() {})
		enter, exit := holdFind(mark, win.WM_ENTERSIZEMOVE), holdFind(mark, win.WM_EXITSIZEMOVE)
		if len(enter) != 1 || len(exit) != 1 {
			t.Fatalf("%d enter, %d exit", len(enter), len(exit))
		}
		held := exit[0].at - enter[0].at
		t.Logf("held for %v", held)
		if held < 9500*time.Millisecond || held > 11500*time.Millisecond {
			t.Errorf("held for %v, want about %v", held, dragMax)
		}
		p.release(t)
		p.reachRect(t, "where it was held", func() pxRect { return at })
	})

	part("show during a hold ends it and returns nil in under 8 seconds", func(t *testing.T) {
		mark := holdMark()
		g := p.mustGrab(t)
		p.travel(t, g.x-150, g.y-80)
		shown, start := p.relabel(t)
		if took := p.relabelled(t, mark, shown, start); took < 1500*time.Millisecond {
			t.Errorf("show returned after %v: the hold was to get %v more", took, dragYield)
		}
		if n := len(holdFind(mark, win.WM_CANCELMODE)); n == 0 {
			t.Error("the hold was not ended by WM_CANCELMODE")
		}
		p.release(t)
	})

	// Windows says WM_ENTERSIZEMOVE when the mouse moves, or about 0.5 s after the press; the hold is there from the press on.
	part("a relabel gets through a press on the title bar that moves only later", func(t *testing.T) {
		mark := holdMark()
		x, y := p.hitPoint(t, win.HTCAPTION)
		p.press(t, x, y, win.HTCAPTION)
		p.mustHold(t, mark, p.h)
		t.Logf("%d WM_ENTERSIZEMOVE before the relabel", len(holdFind(mark, win.WM_ENTERSIZEMOVE)))
		shown, start := p.relabel(t)
		if !waitFor(time.Second, func() bool { return drag.refuse.Load() > 0 }) {
			t.Fatal("show has not asked for the window thread")
		}
		p.travel(t, x-100, y-80) // the button still down
		p.relabelled(t, mark, shown, start)
		p.release(t)
	})

	part("a WM_CANCELMODE posted during a press on the title bar ends it", func(t *testing.T) {
		at, mark := p.rect(), holdMark()
		x, y := p.hitPoint(t, win.HTCAPTION)
		p.press(t, x, y, win.HTCAPTION)
		p.mustHold(t, mark, p.h)
		if n := len(holdFind(mark, win.WM_ENTERSIZEMOVE)); n != 0 {
			holdDump(t, mark)
			t.Fatalf("%d WM_ENTERSIZEMOVE with no move: the part proves nothing", n)
		}
		posted, start := holdClock(), time.Now()
		endHold() // the button still down, the mouse at rest
		p.mustEnd(t, mark)
		t.Logf("WM_CANCELMODE posted at %d ms ended the press after %v; %d WM_ENTERSIZEMOVE",
			posted, time.Since(start), len(holdFind(mark, win.WM_ENTERSIZEMOVE)))
		if h := p.captured(t); h != 0 {
			t.Errorf("%#x has the capture", h)
		}
		p.travel(t, x-80, y)
		p.release(t)
		p.onUI(t, func() {})
		p.cursorHome()
		p.stays(t, at)
		if got := p.place(t); got != (placement{}) {
			t.Errorf("the place is %+v", got)
		}
	})

	part("an open system menu of the prompt does not hold a relabel", func(t *testing.T) {
		p.askPrompt(t)
		var h win.HWND
		p.onUI(t, func() {
			h = helperWins.consent.Handle()
			spyOn(h)
		})
		// off before the prompt is retired, or the program's procedure stays on it
		off := sync.OnceFunc(func() { p.onUI(t, func() { spyOff(h) }) })
		t.Cleanup(func() {
			p.letGo(t)
			off()
		})
		mark := holdMark()
		if p.posted {
			win.PostMessage(h, win.WM_SYSCOMMAND, win.SC_KEYMENU, ' ')
		} else {
			x, y := hitPointOf(t, h, win.HTCAPTION)
			p.cursorTo(t, x, y)
			time.Sleep(50 * time.Millisecond)
			for _, down := range []bool{true, false} {
				if err := p.mouseButton("right", down); err != nil {
					t.Logf("injected right button down=%v: %v (error %d)", down, err, win.GetLastError())
				}
				time.Sleep(50 * time.Millisecond)
			}
		}
		p.mustHold(t, mark, h)
		t.Logf("a queued call runs while the menu is open: %v", p.tryUI(func() {}, 500*time.Millisecond))
		shown, start := p.relabel(t)
		p.relabelled(t, mark, shown, start)
		enter, exit := len(holdFind(mark, win.WM_ENTERMENULOOP)), len(holdFind(mark, win.WM_EXITMENULOOP))
		if enter != 1 || exit != 1 {
			t.Errorf("%d WM_ENTERMENULOOP, %d WM_EXITMENULOOP", enter, exit)
		}
		if now, ok := p.prompt(time.Second); !ok || !now.open {
			t.Errorf("the prompt is gone: %+v, answered %v", now, ok)
		}
		off()
		p.closePrompt(t)
	})

	part("a held window delays a join prompt by a few seconds at most", func(t *testing.T) {
		g := p.mustGrab(t)
		p.travel(t, g.x-150, g.y-80)
		start := time.Now()
		p.askPrompt(t)
		took := time.Since(start) // with the 300 ms the prompt has to stand still
		t.Logf("prompt on screen after %v, held %#x", took, drag.held.Load())
		if took > 5*time.Second || !notHeld() {
			t.Errorf("the prompt waited %v, held %#x", took, drag.held.Load())
		}
		p.release(t)
		p.closePrompt(t)
	})

	part("no hold begins while the thread is needed and no mouse capture is left", func(t *testing.T) {
		resume := yieldHold() // nothing is held: it returns at once
		defer resume()
		for _, c := range []struct {
			name string
			hit  uintptr
			cmd  uintptr
		}{{"a move", win.HTCAPTION, win.SC_MOVE}, {"a resize", win.HTLEFT, win.SC_SIZE}} {
			at, mark := p.rect(), holdMark()
			x, y := p.hitPoint(t, c.hit)
			p.press(t, x, y, c.hit)
			p.travel(t, x-80, y)
			asked := slices.ContainsFunc(holdFind(mark, win.WM_SYSCOMMAND), func(m holdMsg) bool { return m.wp&0xFFF0 == c.cmd })
			if !asked {
				holdDump(t, mark)
				t.Fatalf("%s: Windows asked for no %#x: the part proves nothing", c.name, c.cmd)
			}
			if n := len(holdFind(mark, win.WM_ENTERSIZEMOVE)); n != 0 || !notHeld() || p.rect() != at {
				t.Errorf("%s began: %d enter, held %#x, %v -> %v", c.name, n, drag.held.Load(), at, p.rect())
			}
			if h := p.captured(t); h != 0 {
				t.Errorf("%s, button down: %#x has the capture", c.name, h)
			}
			p.release(t)
			p.onUI(t, func() {})
			if h := p.captured(t); h != 0 {
				t.Errorf("%s, button up: %#x has the capture", c.name, h)
			}
		}
		resume()
		p.cursorHome()
		want := p.dragBy(t, -60, -40)
		if !closeTo(p.rect(), want, 8) {
			t.Errorf("a drag after resume: %v, want %v", p.rect(), want)
		}
	})

	part("a resize by the frame is no drag", func(t *testing.T) {
		at, mark := p.rect(), holdMark()
		x, y := p.hitPoint(t, win.HTLEFT)
		p.press(t, x, y, win.HTLEFT)
		p.travel(t, x-60, y)
		p.drop(t)
		p.cursorHome()
		if n := len(holdFind(mark, win.WM_ENTERSIZEMOVE)); n != 1 {
			t.Fatalf("%d enter: the frame was not taken", n)
		}
		p.reachRect(t, "fitted again", func() pxRect { return at })
		if got := p.place(t); got != (placement{}) {
			t.Errorf("the place is %+v", got)
		}
	})

	part("a window made again starts at the usual corner", func(t *testing.T) {
		p.dragBy(t, -200, -150)
		if got := p.place(t); got.kind != placePerson {
			t.Fatalf("the place is %+v", got)
		}
		p.hide(t)
		if result, _ := b.PlaceIndicator("top_left", 0, time.Now().Add(2*time.Second)); result != "busy" {
			t.Errorf("without a window: %q", result)
		}
		p.cursorHome()
		p.show(t, p.one)
		p.reachRect(t, "the usual corner", p.usual)
		if got := p.place(t); got != (placement{}) {
			t.Errorf("the place is %+v", got)
		}
		p.wantAsk(t, "top_left", 0, "moved")
	})
}
