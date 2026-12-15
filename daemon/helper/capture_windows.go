// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"fmt"
	"image"
	"unsafe"

	"github.com/lxn/win"
)

const cursorShowing = 0x00000001 // CURSOR_SHOWING

var procGetCursorInfo = modUser32.NewProc("GetCursorInfo")

// cursorInfo mirrors CURSORINFO.
type cursorInfo struct {
	CbSize      uint32
	Flags       uint32
	HCursor     win.HCURSOR
	PtScreenPos win.POINT
}

// drawCursor paints the current mouse cursor into memDC (the captured
// monitor bitmap). Best effort: any failure or an off-monitor cursor is
// skipped silently, capture must never fail because of the cursor.
func drawCursor(memDC win.HDC, m Monitor) {
	ci := cursorInfo{CbSize: uint32(unsafe.Sizeof(cursorInfo{}))}
	if r, _, _ := procGetCursorInfo.Call(uintptr(unsafe.Pointer(&ci))); r == 0 {
		return
	}
	if ci.Flags&cursorShowing == 0 || ci.HCursor == 0 {
		return
	}
	var ii win.ICONINFO
	if !win.GetIconInfo(win.HICON(ci.HCursor), &ii) {
		return
	}
	if ii.HbmMask != 0 {
		defer win.DeleteObject(win.HGDIOBJ(ii.HbmMask))
	}
	if ii.HbmColor != 0 {
		defer win.DeleteObject(win.HGDIOBJ(ii.HbmColor))
	}
	x, y, ok := cursorDrawPos(int(ci.PtScreenPos.X), int(ci.PtScreenPos.Y),
		int(ii.XHotspot), int(ii.YHotspot), m.X, m.Y, m.W, m.H)
	if !ok {
		return
	}
	win.DrawIconEx(memDC, int32(x), int32(y), win.HICON(ci.HCursor), 0, 0, 0, 0, win.DI_NORMAL)
}

// captureMonitor grabs one full-frame RGBA snapshot of monitor m via GDI
// BitBlt + GetDIBits. It must run on the runner's desktop worker thread (deskworker.go), which has attached
// itself to the current input desktop just before; it does not attach on its own, so a call from any other
// goroutine would capture whatever desktop that thread happens to be on. If BitBlt on a secure desktop
// legitimately returns a black frame, that is reported to the viewer through the `desktop` message, not treated
// as a capture error here.
func captureMonitor(m Monitor) (*image.RGBA, error) {
	screenDC := win.GetDC(0)
	if screenDC == 0 {
		return nil, fmt.Errorf("helper: GetDC(0) failed")
	}
	defer win.ReleaseDC(0, screenDC)

	memDC := win.CreateCompatibleDC(screenDC)
	if memDC == 0 {
		return nil, fmt.Errorf("helper: CreateCompatibleDC failed")
	}
	defer win.DeleteDC(memDC)

	bmp := win.CreateCompatibleBitmap(screenDC, int32(m.W), int32(m.H))
	if bmp == 0 {
		return nil, fmt.Errorf("helper: CreateCompatibleBitmap failed")
	}
	defer win.DeleteObject(win.HGDIOBJ(bmp))

	old := win.SelectObject(memDC, win.HGDIOBJ(bmp))
	defer win.SelectObject(memDC, old)

	// Plain SRCCOPY: CAPTUREBLT makes Windows hide the mouse cursor during
	// every grab (visible flicker on the PC). The cost is that layered
	// windows (e.g. our own indicator) are not in the frame — acceptable
	// (operator decision). The cursor is drawn by hand below.
	if !win.BitBlt(memDC, 0, 0, int32(m.W), int32(m.H), screenDC, int32(m.X), int32(m.Y), win.SRCCOPY) {
		return nil, fmt.Errorf("helper: BitBlt failed")
	}
	drawCursor(memDC, m)

	bi := win.BITMAPINFO{
		BmiHeader: win.BITMAPINFOHEADER{
			BiSize:        uint32(unsafe.Sizeof(win.BITMAPINFOHEADER{})),
			BiWidth:       int32(m.W),
			BiHeight:      -int32(m.H), // negative: top-down DIB, row 0 first
			BiPlanes:      1,
			BiBitCount:    32,
			BiCompression: win.BI_RGB,
		},
	}
	buf := make([]byte, m.W*m.H*4)
	if m.W > 0 && m.H > 0 {
		if win.GetDIBits(memDC, bmp, 0, uint32(m.H), &buf[0], &bi, win.DIB_RGB_COLORS) == 0 {
			return nil, fmt.Errorf("helper: GetDIBits failed")
		}
	}

	img := image.NewRGBA(image.Rect(0, 0, m.W, m.H))
	// BI_RGB 32bpp is BGRA/BGRX in memory; image.RGBA wants R,G,B,A order.
	for i := 0; i+3 < len(buf); i += 4 {
		img.Pix[i+0] = buf[i+2]
		img.Pix[i+1] = buf[i+1]
		img.Pix[i+2] = buf[i+0]
		img.Pix[i+3] = 255 // the desktop has no alpha channel of its own
	}
	return img, nil
}
