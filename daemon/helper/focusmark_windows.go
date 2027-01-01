// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"unsafe"

	"github.com/lxn/walk"
	"github.com/lxn/win"
)

// What tells the person which button of a helper window has the focus: a frame inside it, while the person moves by
// Tab, and for a screen reader the description of a button. noFocusOnShow (look_windows.go) sets a window up.

var (
	procCreateSolidBrush = modGdi32.NewProc("CreateSolidBrush")
	procFillRect         = modUser32.NewProc("FillRect")
)

// propFullDescription is the UI Automation property FullDescription. Narrator reads it; UI Automation has nothing
// for the description of MSAA.
var propFullDescription = win.MSAAPROPID{Data1: 0x0d4450ff, Data2: 0x6aef, Data3: 0x4f33,
	Data4: [8]byte{0x95, 0xdd, 0x7b, 0xef, 0xa7, 0x2a, 0x43, 0x91}}

// focusMark is the focus mark of one window. UI thread only.
type focusMark struct {
	byKey     bool // the frame is shown: set by Tab, cleared when the window is left
	buttons   []*walk.PushButton
	described []win.HWND // the buttons with an annotation
}

// focusMarks are the marks of the windows that are not retired. UI thread only.
var focusMarks = map[win.HWND]*focusMark{}

// show shows or takes away the frame, and repaints the buttons.
func (m *focusMark) show(byKey bool) {
	m.byKey = byKey
	for _, b := range m.buttons {
		win.InvalidateRect(b.Handle(), nil, true)
	}
}

// newFocusMark makes the buttons of mw draw the frame.
func newFocusMark(mw *walk.MainWindow, buttons []*walk.PushButton) *focusMark {
	m := &focusMark{buttons: buttons}
	for _, b := range buttons {
		_ = walk.InitWrapperWindow(&focusButton{b, m})
	}
	focusMarks[mw.Handle()] = m
	// It does not come back by itself: the next Tab shows it again.
	mw.Deactivating().Attach(func() { m.show(false) })
	return m
}

// focusButton is a button that draws the frame of its window's mark.
type focusButton struct {
	*walk.PushButton
	mark *focusMark
}

func (b *focusButton) WndProc(hwnd win.HWND, msg uint32, wParam, lParam uintptr) uintptr {
	// NM_CUSTOMDRAW of the button comes through its parent, and hwnd is then the parent.
	if msg == win.WM_NOTIFY {
		// (The direct conversion of lParam does not pass go vet.)
		nm := *(**win.NMCUSTOMDRAW)(unsafe.Pointer(&lParam))
		if nm.Hdr.Code == win.NM_CUSTOMDRAW && nm.Hdr.HwndFrom == b.Handle() {
			switch nm.DwDrawStage {
			case win.CDDS_PREPAINT:
				return win.CDRF_NOTIFYPOSTPAINT
			case win.CDDS_POSTPAINT:
				if b.mark.byKey && win.GetFocus() == b.Handle() {
					drawFocusFrame(b.Handle(), nm.Hdc)
				}
			}
			return win.CDRF_DODEFAULT
		}
	}
	result := b.PushButton.WndProc(hwnd, msg, wParam, lParam)
	switch msg {
	case win.WM_SETFOCUS, win.WM_KILLFOCUS, win.WM_SETTEXT:
		win.InvalidateRect(b.Handle(), nil, true) // a button may paint itself at once, without custom draw
	}
	return result
}

// drawFocusFrame draws the frame into the button h. Colour, high contrast and DPI are read at every paint.
func drawFocusFrame(h win.HWND, hdc win.HDC) {
	var r win.RECT
	if !win.GetClientRect(h, &r) {
		return
	}
	colors := colorsFor(highContrast())
	color := win.RGB(colors.FocusFrame.R, colors.FocusFrame.G, colors.FocusFrame.B)
	if colors.System {
		color = win.COLORREF(win.GetSysColor(win.COLOR_BTNTEXT))
	}
	brush, _, _ := procCreateSolidBrush.Call(uintptr(color))
	if brush == 0 {
		return
	}
	defer win.DeleteObject(win.HGDIOBJ(brush))
	for _, bar := range focusFrame(int(r.Right), int(r.Bottom), int(win.GetDpiForWindow(h))) {
		rect := win.RECT{Left: int32(bar.Min.X), Top: int32(bar.Min.Y), Right: int32(bar.Max.X), Bottom: int32(bar.Max.Y)}
		procFillRect.Call(uintptr(hdc), uintptr(unsafe.Pointer(&rect)), brush)
	}
}

// accProps annotates windows for UI Automation. Made once per process and never released. UI thread only; walk has
// initialized COM there.
var accProps *win.IAccPropServices

func accPropServices() *win.IAccPropServices {
	if accProps == nil {
		var p unsafe.Pointer
		if win.SUCCEEDED(win.CoCreateInstance(&win.CLSID_AccPropServices, nil, win.CLSCTX_ALL, &win.IID_IAccPropServices, &p)) {
			accProps = (*win.IAccPropServices)(p)
		}
	}
	return accProps
}

// describeButton gives the button b of mw a description that is not on the screen, for a screen reader. Call it
// after noFocusOnShow; retire takes it away. A failure leaves the button without one: it must never stop a window.
func describeButton(mw *walk.MainWindow, b *walk.PushButton, text string) {
	m, acc := focusMarks[mw.Handle()], accPropServices()
	if m == nil || acc == nil {
		return
	}
	if win.SUCCEEDED(acc.SetHwndPropStr(b.Handle(), win.OBJID_CLIENT, win.CHILDID_SELF, &propFullDescription, text)) {
		m.described = append(m.described, b.Handle())
	}
}

// forgetFocusMark ends the mark of the window h and takes its descriptions away: a retired window is never
// destroyed, and a description holds an operator's name.
func forgetFocusMark(h win.HWND) {
	m := focusMarks[h]
	if m == nil {
		return
	}
	delete(focusMarks, h)
	for _, b := range m.described {
		// made by describeButton, so there is one
		accPropServices().ClearHwndProps(b, win.OBJID_CLIENT, win.CHILDID_SELF, []win.MSAAPROPID{propFullDescription})
	}
}
