// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"image"
	"image/png"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
	"unsafe"

	"github.com/lxn/walk"
	"github.com/lxn/win"
	"golang.org/x/sys/windows"
)

// A person without a mouse or with a screen reader can tell which button has the focus: Close or Abort on the
// indicator and on the quick-support window, Allow or Deny on the consent prompts. Real windows, injected Tab and
// Shift+Tab, pictures of the screen, and a UI Automation client in a process of its own. Like
// TestHelperWindowsLeaveTheKeyboard, whose rig it uses, it needs the common controls v6 manifest (docs/ci.md).
// Neither Space nor Enter is ever pressed on a button. No scene may be skipped: a scene that cannot be set fails.
//
// DEFECT is a failure of the program, PRECONDITION one of the test's own scene.
//
// It is a guard against regressions, not a proof of what a screen reader says.

const (
	focusShotsEnv  = "IT_SUPPORT_TEST_SHOTS" // the directory the pictures are written to
	focusUIAScript = "../../tools/ci/focus-uia.ps1"
	focusUIAWait   = 20 * time.Second

	focusUIAButton = 50000 // UIA_ButtonControlTypeId
)

// testFrameColor is the colour of the frame of the focused button outside high contrast. A literal: the test
// states what has to be on the screen.
var testFrameColor = rgb{10, 61, 145}

// testFullDescription is the UI Automation property FullDescription.
var testFullDescription = win.MSAAPROPID{Data1: 0x0d4450ff, Data2: 0x6aef, Data3: 0x4f33,
	Data4: [8]byte{0x95, 0xdd, 0x7b, 0xef, 0xa7, 0x2a, 0x43, 0x91}}

// ---- what a UI Automation client reads ----

type focusSeen struct {
	Name      string `json:"name"`
	Type      int    `json:"type"`
	Focusable bool   `json:"focusable"`
	Focused   bool   `json:"focused"`
	Full      string `json:"full"`
	Error     string `json:"error"`
}

// focusUIA is what a client of its own process reads of the window h.
func focusUIA(t *testing.T, h win.HWND) (seen focusSeen) {
	t.Helper()
	script, err := filepath.Abs(focusUIAScript)
	if err != nil {
		t.Fatalf("PRECONDITION: %v", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), focusUIAWait)
	defer cancel()
	cmd := exec.CommandContext(ctx, "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
		"-File", script, strconv.FormatUint(uint64(h), 10))
	cmd.SysProcAttr = &syscall.SysProcAttr{CreationFlags: windows.CREATE_NO_WINDOW} // no window of its own
	cmd.WaitDelay = 2 * time.Second
	var said bytes.Buffer
	cmd.Stderr = &said
	out, err := cmd.Output()
	if err == nil {
		err = json.Unmarshal(bytes.TrimSpace(out), &seen)
	}
	if err == nil && seen.Error != "" {
		err = errors.New(seen.Error)
	}
	if err != nil {
		t.Fatalf("PRECONDITION: the UI Automation client gives no answer in %v: %v (%v): %q %q", focusUIAWait, err,
			ctx.Err(), out, said.String())
	}
	t.Logf("UI Automation of %#x: %+v", h, seen)
	return seen
}

// clearDescription takes the description of the window h away, on the window thread.
func clearDescription(t *testing.T, r *focusRig, h win.HWND) {
	t.Helper()
	var hr win.HRESULT
	r.onUI(t, func() {
		// balanced here: the window thread need not have COM already
		if init := win.CoInitializeEx(nil, win.COINIT_APARTMENTTHREADED); win.SUCCEEDED(init) {
			defer win.CoUninitialize()
		}
		var p unsafe.Pointer
		if hr = win.CoCreateInstance(&win.CLSID_AccPropServices, nil, win.CLSCTX_ALL, &win.IID_IAccPropServices, &p); win.FAILED(hr) {
			return
		}
		acc := (*win.IAccPropServices)(p)
		defer acc.Release()
		hr = acc.ClearHwndProps(h, win.OBJID_CLIENT, win.CHILDID_SELF, []win.MSAAPROPID{testFullDescription})
	})
	if win.FAILED(hr) {
		t.Fatalf("PRECONDITION: the description of %#x cannot be cleared: %#x", h, uint32(hr))
	}
}

// ---- what is on the screen ----

// framePixels counts the pixels of the frame's colour in at.
func framePixels(img *image.RGBA, at image.Rectangle) (n int) {
	at = at.Intersect(img.Bounds())
	for y := at.Min.Y; y < at.Max.Y; y++ {
		for x := at.Min.X; x < at.Max.X; x++ {
			if c := img.RGBAAt(x, y); c.R == testFrameColor.R && c.G == testFrameColor.G && c.B == testFrameColor.B {
				n++
			}
		}
	}
	return n
}

// frameShown is why img does not show the frame inside button and nowhere else in client; an empty button: why it
// shows one at all. A frame has four bars, each at least 2 px thick at 96 dpi, inside the button and near its edge.
func frameShown(img *image.RGBA, client, button image.Rectangle, dpi int) error {
	all, on := framePixels(img, client), framePixels(img, button)
	if button.Empty() {
		if all != 0 {
			return fmt.Errorf("%d pixels of the frame colour are in the window, want none", all)
		}
		return nil
	}
	if on == 0 {
		return fmt.Errorf("no frame: the button %v has no pixel of the frame colour", button)
	}
	if all != on {
		return fmt.Errorf("%d pixels of the frame colour are outside the button %v", all-on, button)
	}
	var box image.Rectangle
	for y := button.Min.Y; y < button.Max.Y; y++ {
		for x := button.Min.X; x < button.Max.X; x++ {
			if p := image.Rect(x, y, x+1, y+1); framePixels(img, p) == 1 {
				box = box.Union(p)
			}
		}
	}
	far := walk.IntFrom96DPI(6, dpi)
	for _, gap := range []int{box.Min.X - button.Min.X, box.Min.Y - button.Min.Y, button.Max.X - box.Max.X,
		button.Max.Y - box.Max.Y} {
		if gap < 1 || gap > far {
			return fmt.Errorf("the frame %v is not inside the button %v, 1..%d px from each edge", box, button, far)
		}
	}
	thick := walk.IntFrom96DPI(2, dpi)
	for i := range thick {
		for _, bar := range []struct {
			side string
			at   image.Rectangle
		}{
			{"top", image.Rect(box.Min.X, box.Min.Y+i, box.Max.X, box.Min.Y+i+1)},
			{"bottom", image.Rect(box.Min.X, box.Max.Y-i-1, box.Max.X, box.Max.Y-i)},
			{"left", image.Rect(box.Min.X+i, box.Min.Y, box.Min.X+i+1, box.Max.Y)},
			{"right", image.Rect(box.Max.X-i-1, box.Min.Y, box.Max.X-i, box.Max.Y)},
		} {
			if n, size := framePixels(img, bar.at), bar.at.Dx()*bar.at.Dy(); n*10 < size*9 {
				return fmt.Errorf("the %s side of the frame %v in the button %v is not whole: %d of %d px in line %d of %d",
					bar.side, box, button, n, size, i+1, thick)
			}
		}
	}
	return nil
}

// oneColour reports whether at is a single colour: then the picture shows no button at all.
func oneColour(img *image.RGBA, at image.Rectangle) bool {
	at = at.Intersect(img.Bounds())
	for y := at.Min.Y; y < at.Max.Y; y++ {
		for x := at.Min.X; x < at.Max.X; x++ {
			if img.RGBAAt(x, y) != img.RGBAAt(at.Min.X, at.Min.Y) {
				return false
			}
		}
	}
	return true
}

// ---- a scene: one window ----

type focusScene struct {
	o           *ownRig
	name        string // of the scene, and in the names of its pictures
	h           win.HWND
	labels      []string // of its buttons, in the order of Tab
	buttons     []win.HWND
	description string // of the first button; empty: no button has one
	size        pxSize // of the window in the first picture
	shots       int
}

func (s *focusScene) what(h win.HWND) string {
	if h == s.h {
		return "the window itself"
	}
	for i, b := range s.buttons {
		if b == h {
			return s.labels[i]
		}
	}
	return s.o.describe(h)
}

// wantFocus wants the focus of the window's thread on want.
func (s *focusScene) wantFocus(t *testing.T, step string, want win.HWND) {
	t.Helper()
	var got win.HWND
	if !waitFor(2*time.Second, func() bool { got = focusOf(t, s.h).focus; return got == want }) {
		t.Errorf("DEFECT: %s: %s: the focus is on %s, want %s", s.name, step, s.what(got), s.what(want))
	}
}

// picture is the window as it is on the screen, and its client area in the picture's coordinates.
func (s *focusScene) picture(t *testing.T) (img *image.RGBA, window pxRect, client image.Rectangle) {
	t.Helper()
	window = rectOfWindow(s.h)
	var area win.RECT
	var origin win.POINT
	win.GetClientRect(s.h, &area)
	win.ClientToScreen(s.h, &origin)
	client = image.Rect(0, 0, int(area.Right), int(area.Bottom)).
		Add(image.Pt(int(origin.X)-window.L, int(origin.Y)-window.T))
	img, err := captureMonitor(Monitor{X: window.L, Y: window.T, W: window.R - window.L, H: window.B - window.T})
	if err != nil {
		t.Fatalf("PRECONDITION: no picture of the screen: %v", err)
	}
	return img, window, client
}

// shot takes the picture of a step and wants the frame on the button on, and nowhere else; on 0: no frame. The
// window has the same size in every picture of a scene.
func (s *focusScene) shot(t *testing.T, step string, on win.HWND) {
	t.Helper()
	// away from the window: no button is drawn as hovered
	work, _ := trayWorkArea()
	win.SetCursorPos(int32(work.R-3), int32(work.T+3))
	for i, b := range s.buttons {
		x, y := middle(rectOfWindow(b))
		if at := focusRootAt(x, y); at != s.h {
			t.Fatalf("PRECONDITION: %s: %s: %s is covered by %s", s.name, step, s.labels[i], s.o.describe(at))
		}
	}
	var img *image.RGBA
	var window pxRect
	var wrong error
	look := func() bool {
		var client, button image.Rectangle
		img, window, client = s.picture(t)
		if on != 0 {
			r := rectOfWindow(on)
			button = image.Rect(r.L, r.T, r.R, r.B).Sub(image.Pt(window.L, window.T))
		}
		wrong = frameShown(img, client, button, int(win.GetDpiForWindow(s.h)))
		return wrong == nil
	}
	if on == 0 {
		time.Sleep(600 * time.Millisecond) // a frame that is still to be painted is there by now
		look()
	} else {
		waitFor(3*time.Second, look)
	}
	s.shots++
	s.save(t, fmt.Sprintf("%s-%d-%s.png", s.name, s.shots, step), img)
	first := rectOfWindow(s.buttons[0])
	if at := image.Rect(first.L, first.T, first.R, first.B).Sub(image.Pt(window.L, window.T)); oneColour(img, at) {
		t.Fatalf("PRECONDITION: %s: %s: the picture shows nothing where %s is (%v)", s.name, step, s.labels[0], at)
	}
	if wrong != nil {
		t.Errorf("DEFECT: %s: %s: %v", s.name, step, wrong)
	}
	size := pxSize{window.R - window.L, window.B - window.T}
	if s.shots == 1 {
		s.size = size
	} else if size != s.size {
		t.Errorf("DEFECT: %s: %s: the window is %v, and was %v", s.name, step, size, s.size)
	}
}

func (s *focusScene) save(t *testing.T, name string, img *image.RGBA) {
	t.Helper()
	dir := os.Getenv(focusShotsEnv)
	if dir == "" {
		t.Logf("the picture %s is not kept: %s is not set", name, focusShotsEnv)
		return
	}
	var buf bytes.Buffer
	err := png.Encode(&buf, img)
	if err == nil {
		err = os.MkdirAll(dir, 0o755)
	}
	if err == nil {
		err = os.WriteFile(filepath.Join(dir, strings.ReplaceAll(name, " ", "-")), buf.Bytes(), 0o644)
	}
	if err != nil {
		t.Fatalf("PRECONDITION: the picture %s: %v", name, err)
	}
}

// read wants a UI Automation client to see the i-th button, which has the focus, as what it is. With a
// description on the first button, no other button has one.
func (s *focusScene) read(t *testing.T, i int) {
	t.Helper()
	b, label := s.buttons[i], s.labels[i]
	seen := focusUIA(t, b)
	if seen.Name != label || seen.Type != focusUIAButton || !seen.Focusable || !seen.Focused {
		t.Errorf("DEFECT: %s: UI Automation reads %s as name %q, type %d, focusable %v, focused %v; want %q, %d, true, true",
			s.name, label, seen.Name, seen.Type, seen.Focusable, seen.Focused, label, focusUIAButton)
	}
	want := ""
	if i == 0 {
		want = s.description
	}
	if seen.Full != want {
		t.Errorf("DEFECT: %s: the description of %s is %q, want %q", s.name, label, seen.Full, want)
		return
	}
	if want == "" {
		return
	}
	// The control: without the annotation the client has to read no description, or the check above proves nothing.
	clearDescription(t, s.o.focusRig, b)
	if again := focusUIA(t, b); again.Full != want {
		t.Logf("REPRODUCED: %s: without its annotation %s has the description %q", s.name, label, again.Full)
	} else {
		t.Logf("NOT REPRODUCED HERE: %s: %s keeps its description without the annotation", s.name, label)
	}
}

// tab sends the person's Tab, or Shift+Tab, and wants the focus and the frame on the i-th button.
func (s *focusScene) tab(t *testing.T, back bool, i int) {
	t.Helper()
	step := "Tab"
	if back {
		step = "Shift+Tab"
		if win.GetForegroundWindow() != s.h {
			t.Fatalf("PRECONDITION: no key is sent: in front is %s", s.o.inFront())
		}
		s.o.chord(t, win.VK_SHIFT, win.VK_TAB)
	} else {
		s.o.key(t, s.h, win.VK_TAB)
	}
	s.wantFocus(t, step, s.buttons[i])
	s.shot(t, step+" to "+s.labels[i], s.buttons[i])
}

// activate gives the window the keyboard through the program before, the way a person switches to it.
func (s *focusScene) activate(t *testing.T) {
	t.Helper()
	s.o.front(t, s.o.before)
	if !s.o.handOver(t, s.h) {
		t.Fatalf("PRECONDITION: %s: the window cannot be made active; in front: %s", s.name, s.o.inFront())
	}
}

// run is one window with these buttons from the moment before the first Tab.
func (s *focusScene) run(t *testing.T) {
	t.Helper()
	s.o.names[s.h] = s.name
	s.activate(t)
	for _, label := range s.labels {
		s.buttons = append(s.buttons, s.o.promptButton(t, s.h, label))
	}
	s.wantFocus(t, "active, before any key", s.h)
	s.shot(t, "before Tab", 0)

	s.tab(t, false, 0)
	s.read(t, 0)
	if last := len(s.buttons) - 1; last > 0 {
		// The person's press on the title bar leaves the focus on the button, so the frame stays on it.
		x, y := hitPointOf(t, s.h, win.HTCAPTION)
		s.o.click(t, x, y, s.h)
		time.Sleep(600 * time.Millisecond) // a repaint that takes the frame away is over by now
		s.wantFocus(t, "a press on the title bar", s.buttons[0])
		s.shot(t, "title bar pressed", s.buttons[0])
		s.tab(t, false, last)
		s.read(t, last)
		s.tab(t, false, 0) // wraps
		// A viewer's and an agent's Shift+Tab does nothing in our window.
		for _, who := range remoteSenders {
			s.o.by(who, func() { s.o.chord(t, win.VK_SHIFT, win.VK_TAB) })
			time.Sleep(300 * time.Millisecond)
			s.wantFocus(t, who.String()+"'s Shift+Tab", s.buttons[0])
		}
		s.tab(t, true, last) // wraps
		s.tab(t, true, 0)
	} else {
		s.tab(t, false, 0) // one button: Tab stays on it
	}

	// Another program is in front, and the window comes back: no frame until the next key.
	s.activate(t)
	s.wantFocus(t, "active again", s.h)
	s.shot(t, "active again", 0)
	// From the window itself Shift+Tab goes to the last button.
	s.tab(t, true, len(s.buttons)-1)
}

// unanswered wants no answer to the prompt: the keys of a scene move the focus, nothing more.
func unanswered(t *testing.T, c *ConsentCountdown, what string) {
	t.Helper()
	if v, ok := answered(c); ok {
		t.Errorf("DEFECT: %s was answered %q, and neither Space nor Enter was pressed", what, v)
	}
}

func TestFocusIsSeenAndRead(t *testing.T) {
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
	o := &ownRig{focusRig: &focusRig{
		placeRig: placeRig{b: b, mw: b.ui.root, one: []IndicatorOperator{{Name: "Alice Admin", Kind: "ai"}}},
		started:  time.Now(), beforeAt: at(40, 60), activeAt: at(360, 60),
		names: map[win.HWND]string{}, evidence: map[string][]string{},
	}}
	cursor := cursorNow()
	t.Cleanup(func() { win.SetCursorPos(cursor.X, cursor.Y) })
	t.Cleanup(func() { o.restoreDesk(t) })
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
	if highContrast() {
		t.Fatal("PRECONDITION: high contrast is on, the frame then has a system colour")
	}
	o.clearDesk(t)

	// a prompt that does not run out while the client is asked
	request := focusRequest()
	request.TimeoutS = 600

	o.part(t, "the service's indicator", func(t *testing.T) {
		s := &focusScene{o: o, name: "indicator", h: o.indicator(t), labels: []string{Current().IndicatorAbortBtn}}
		s.run(t)
	})

	o.part(t, "the service's prompt", func(t *testing.T) {
		countdown, h := o.openPrompt(t, request)
		s := &focusScene{o: o, name: "prompt", h: h, description: consentHeadline(request),
			labels: []string{Current().ConsentAllowLabel, Current().ConsentDenyLabel}}
		s.run(t)
		unanswered(t, countdown, "the prompt")
	})

	o.part(t, "the quick window", func(t *testing.T) {
		w, h := o.quickWindow(t)
		t.Run("before a session", func(t *testing.T) {
			s := &focusScene{o: o, name: "quick window", h: h, labels: []string{Current().QuickCloseBtn}}
			s.run(t)
		})
		t.Run("in a session", func(t *testing.T) {
			o.front(t, o.before)
			if err := w.ShowIndicator(o.one); err != nil {
				t.Fatalf("PRECONDITION: ShowIndicator: %v", err)
			}
			s := &focusScene{o: o, name: "quick window in a session", h: h,
				labels: []string{Current().IndicatorAbortBtn}}
			s.run(t)
			noAbort(t, w, "Tab and Shift+Tab on the quick window")
		})
	})

	o.part(t, "the quick prompt", func(t *testing.T) {
		qb, ok := newQuickBackend().(*windowsBackend)
		if !ok || qb.uiErr != nil {
			t.Fatalf("PRECONDITION: no window thread: %v", qb.uiErr)
		}
		t.Cleanup(func() {
			select {
			case <-qb.CloseConsentDialog():
			case <-time.After(5 * time.Second):
				t.Error("PRECONDITION: the quick prompt does not go")
			}
			qb.Close()
		})
		countdown := NewConsentCountdown()
		go qb.ShowConsentDialog(request, countdown)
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
		o.onUI(t, func() {}) // its first show is over
		o.moveAside(t, h)
		s := &focusScene{o: o, name: "quick prompt", h: h, description: consentHeadline(request),
			labels: []string{Current().ConsentAllowLabel, Current().ConsentDenyLabel}}
		s.run(t)
		unanswered(t, countdown, "the quick prompt")
	})
}
