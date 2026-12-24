// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"syscall"
	"time"
	"unsafe"

	"github.com/lxn/walk"
	"github.com/lxn/win"
)

// highContrast reports whether Windows high contrast is on; its colours then win over ours.
func highContrast() bool {
	var hc win.HIGHCONTRAST
	hc.CbSize = uint32(unsafe.Sizeof(hc))
	if !win.SystemParametersInfo(win.SPI_GETHIGHCONTRAST, hc.CbSize, unsafe.Pointer(&hc), 0) {
		return false
	}
	return hc.DwFlags&win.HCF_HIGHCONTRASTON != 0
}

// viewState is what the look of a helper window depends on: when it changes, the window is fitted again.
type viewState struct {
	dpi     int
	hc      bool
	btnText uint32 // another high contrast theme changes the colour of the marks
}

func viewStateOf(mw *walk.MainWindow) viewState {
	return viewState{dpi: mw.DPI(), hc: highContrast(), btnText: win.GetSysColor(win.COLOR_BTNTEXT)}
}

func toColor(c rgb) walk.Color { return walk.RGB(c.R, c.G, c.B) }

// helperBrush is a new solid brush of c, or the system colour brush sys when system colours are asked for.
// walk deletes a brush when its last window lets go of it, so a brush is never shared between windows.
func helperBrush(c rgb, sys walk.SystemColor, system bool) (walk.Brush, error) {
	if system {
		return walk.NewSystemColorBrush(sys)
	}
	return walk.NewSolidColorBrush(toColor(c))
}

// The icons are made once per process and never disposed: walk caches what it derives from an icon by its
// pointer for ever, so an icon per window would leak. UI thread only.
var (
	badgeWindowIcon *walk.Icon
	badgeViewIcon   *walk.Icon
	markIcons       = map[markKey]*walk.Icon{}
)

type markKey struct {
	check bool
	dpi   int
	c     rgb
}

// badgeIcon is the window icon: the tray's blue badge.
func badgeIcon() (*walk.Icon, error) {
	if badgeWindowIcon == nil {
		ic, err := walk.NewIconFromImageForDPI(drawIcon(false), 96)
		if err != nil {
			return nil, err
		}
		badgeWindowIcon = ic
	}
	return badgeWindowIcon, nil
}

// badgeInWindow is the same badge for drawing inside a window: tagged so that it is indicatorIconSize wide.
func badgeInWindow() (*walk.Icon, error) {
	if badgeViewIcon == nil {
		img := drawIcon(false)
		ic, err := walk.NewIconFromImageForDPI(img, img.Bounds().Dx()*96/indicatorIconSize)
		if err != nil {
			return nil, err
		}
		badgeViewIcon = ic
	}
	return badgeViewIcon, nil
}

// markIcon is the green check of Allow or the red cross of Deny at dpi; in high contrast it has the system's
// button text colour.
func markIcon(check bool, dpi int, hc bool) (*walk.Icon, error) {
	colors := colorsFor(hc)
	c := colors.Deny
	if check {
		c = colors.Allow
	}
	if colors.System {
		v := win.GetSysColor(win.COLOR_BTNTEXT) // 0x00BBGGRR
		c = rgb{uint8(v), uint8(v >> 8), uint8(v >> 16)}
	}
	key := markKey{check, dpi, c}
	if ic, ok := markIcons[key]; ok {
		return ic, nil
	}
	ic, err := walk.NewIconFromImageForDPI(markImage(walk.IntFrom96DPI(markSize, dpi), check, c), dpi)
	if err != nil {
		return nil, err
	}
	markIcons[key] = ic
	return ic, nil
}

// labelMeasurer measures the width of one line in the font of l, as walk does. done releases the DC.
func labelMeasurer(l *walk.Label) (measure func(string) int, done func()) {
	h := win.GetWindow(l.Handle(), win.GW_CHILD) // walk's label wraps a static control that has the font
	hdc := win.GetDC(h)
	if hdc == 0 {
		return func(string) int { return 0 }, func() {} // no wrapping: walk then widens the window, nothing is cut
	}
	old := win.SelectObject(hdc, win.HGDIOBJ(win.SendMessage(h, win.WM_GETFONT, 0, 0)))
	measure = func(s string) int {
		u, err := syscall.UTF16FromString(s)
		if err != nil || len(u) < 2 {
			return 0
		}
		var size win.SIZE
		if !win.GetTextExtentPoint32(hdc, &u[0], int32(len(u)-1), &size) {
			return 0
		}
		return int(size.CX)
	}
	return measure, func() {
		win.SelectObject(hdc, old)
		win.ReleaseDC(h, hdc)
	}
}

// dropFrameButtons removes style bits of the title bar (minimize, maximize, system menu).
func dropFrameButtons(h win.HWND, bits int32) {
	win.SetWindowLong(h, win.GWL_STYLE, win.GetWindowLong(h, win.GWL_STYLE)&^bits)
	win.SetWindowPos(h, 0, 0, 0, 0, 0, win.SWP_NOMOVE|win.SWP_NOSIZE|win.SWP_NOZORDER|win.SWP_NOACTIVATE|win.SWP_FRAMECHANGED)
}

// guardEvery is how often a guarded window is checked: when something minimized or hid it (Win+D, "show
// desktop", another program), it is shown again, on top, without taking the focus.
const guardEvery = 500 * time.Millisecond

// keepVisible guards mw until stop is closed. A tick does nothing while active (nil = always) says no. after
// runs on the UI thread on every guarded tick; restored means the window had to be shown again.
func keepVisible(mw *walk.MainWindow, stop <-chan struct{}, active func() bool, after func(restored bool)) {
	t := time.NewTicker(guardEvery)
	defer t.Stop()
	for {
		select {
		case <-stop:
			return
		case <-t.C:
			mw.Synchronize(func() {
				select {
				case <-stop:
					return
				default:
				}
				if mw.IsDisposed() || (active != nil && !active()) {
					return
				}
				h := mw.Handle()
				restored := win.IsIconic(h) || !win.IsWindowVisible(h)
				if restored {
					win.ShowWindow(h, win.SW_SHOWNOACTIVATE)
				}
				if uint32(win.GetWindowLong(h, win.GWL_EXSTYLE))&win.WS_EX_TOPMOST == 0 {
					win.SetWindowPos(h, win.HWND_TOPMOST, 0, 0, 0, 0, win.SWP_NOMOVE|win.SWP_NOSIZE|win.SWP_NOACTIVATE)
				}
				after(restored)
			})
		}
	}
}
