// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package winprobe

import (
	"context"
	"errors"
	"image"
	"image/color"
	"slices"
	"unsafe"
)

type bitmapInfoHeader struct {
	Size          uint32
	Width         int32
	Height        int32
	Planes        uint16
	BitCount      uint16
	Compression   uint32
	SizeImage     uint32
	XPelsPerMeter int32
	YPelsPerMeter int32
	ClrUsed       uint32
	ClrImportant  uint32
}

func onCaptureWin(hwnd, token uintptr) uintptr {
	w := lookup(token)
	if w == nil || w.ctx.Err() != nil || len(w.wins) >= MaxWindows {
		return enumStop
	}
	var pid uint32
	_, _, _ = procGetWindowThreadProcessID.Call(hwnd, uintptr(unsafe.Pointer(&pid)))
	if !w.want(int(pid)) || !topVisible(w, hwnd) {
		return enumContinue
	}
	r := rectOf(hwnd)
	if r[2] > 0 && r[3] > 0 {
		w.wins = append(w.wins, capWin{hwnd: hwnd, rect: r})
	}
	return enumContinue
}

// Capture composes a picture of the visible top-level windows of pids, one per desktop of this window station that has any
// (at most two). A desktop of a non-interactive window station is never rendered to a screen, so a BitBlt of it is black;
// PrintWindow asks each window to paint itself into a bitmap instead (PW_RENDERFULLCONTENT first, then flags 0). A window
// that paints nothing is left out; when no window gives a picture the error says so. That is the normal outcome in session 0
// (Windows 11: PrintWindow succeeds there and paints nothing), so a caller must do without the picture.
//
// Capture returns when ctx ends, even while PrintWindow blocks on a window that stopped answering. The one capture in
// flight is then left to finish on its own; until it does, later calls fail when their ctx ends (see bounded).
func Capture(ctx context.Context, pids []int) ([]ShotImage, error) {
	pids = slices.Clone(pids) // an abandoned capture must not read the caller's slice
	return bounded(ctx, captureSlot, func() ([]ShotImage, error) { return capture(ctx, pids) })
}

var captureSlot = make(chan struct{}, 1)

func capture(ctx context.Context, pids []int) ([]ShotImage, error) {
	if len(pids) == 0 {
		return nil, errors.New("no processes")
	}
	set := map[int]bool{}
	for _, p := range pids {
		set[p] = true
	}
	hwinsta, station, err := stationName()
	if err != nil {
		return nil, err
	}
	names, err := desktopsOf(hwinsta)
	if err != nil {
		return nil, err
	}
	var out []ShotImage
	var lastErr error
	for _, name := range names {
		if ctx.Err() != nil || len(out) >= 2 {
			break
		}
		w := &walk{ctx: ctx, station: station, desktop: name, want: func(pid int) bool { return set[pid] }}
		token := register(w)
		var img *image.RGBA
		err := onDesktop(name, func() {
			w.deskVisible = desktopWindowVisible()
			_, _, _ = procEnumWindows.Call(enumCaptureCB, token)
			if len(w.wins) > 0 {
				img = compose(ctx, w.wins)
			}
		})
		walks.Delete(token)
		if err != nil {
			lastErr = err
			continue
		}
		if len(w.wins) == 0 {
			continue
		}
		if Blank(img) {
			lastErr = errors.New("PrintWindow gave a blank picture on " + name)
			continue
		}
		out = append(out, ShotImage{Station: station, Desktop: name, Img: img})
	}
	if len(out) == 0 {
		if lastErr == nil {
			lastErr = errors.New("no visible window to draw")
		}
		return nil, lastErr
	}
	return out, nil
}

// compose paints each window into its own DIB with PrintWindow and copies it onto one canvas at its screen position.
func compose(ctx context.Context, wins []capWin) *image.RGBA {
	rects := make([][4]int, len(wins))
	for i, w := range wins {
		rects[i] = w.rect
	}
	ox, oy, cw, ch, ok := Union(rects)
	if !ok {
		return nil
	}
	canvas := image.NewRGBA(image.Rect(0, 0, cw, ch))
	for i := 0; i < len(canvas.Pix); i += 4 { // a neutral backdrop where no window paints
		canvas.Pix[i], canvas.Pix[i+1], canvas.Pix[i+2], canvas.Pix[i+3] = 32, 32, 32, 255
	}
	memDC, _, _ := procCreateCompatibleDC.Call(0)
	if memDC == 0 {
		return nil
	}
	defer procDeleteDC.Call(memDC)
	for _, w := range wins {
		if ctx.Err() != nil {
			break
		}
		ww, wh := min(w.rect[2], MaxShotSide), min(w.rect[3], MaxShotSide)
		if !answers(w.hwnd) { // PrintWindow has no timeout of its own
			continue
		}
		pix := printWindow(memDC, w.hwnd, ww, wh)
		if pix == nil {
			continue
		}
		dx, dy := w.rect[0]-ox, w.rect[1]-oy
		for y := 0; y < wh; y++ {
			cy := dy + y
			if cy < 0 || cy >= ch {
				continue
			}
			for x := 0; x < ww; x++ {
				cx := dx + x
				if cx < 0 || cx >= cw {
					continue
				}
				s := (y*ww + x) * 4
				canvas.SetRGBA(cx, cy, color.RGBA{R: pix[s+2], G: pix[s+1], B: pix[s], A: 255}) // DIB is BGRA
			}
		}
	}
	return canvas
}

// printWindow returns the BGRA pixels of one window, or nil when it painted nothing.
func printWindow(memDC, hwnd uintptr, w, h int) []byte {
	bi := bitmapInfoHeader{Size: uint32(unsafe.Sizeof(bitmapInfoHeader{})), Width: int32(w), Height: -int32(h), Planes: 1, BitCount: 32, Compression: biRGB}
	var bits unsafe.Pointer
	bmp, _, _ := procCreateDIBSection.Call(memDC, uintptr(unsafe.Pointer(&bi)), dibRGBColors, uintptr(unsafe.Pointer(&bits)), 0, 0)
	if bmp == 0 || bits == nil {
		return nil
	}
	defer procDeleteObject.Call(bmp)
	old, _, _ := procSelectObject.Call(memDC, bmp)
	defer procSelectObject.Call(memDC, old)
	n := w * h * 4
	for _, flags := range []uintptr{pwRenderFull, 0} {
		view := unsafe.Slice((*byte)(bits), n)
		clear(view)
		if r, _, _ := procPrintWindow.Call(hwnd, memDC, flags); r == 0 {
			continue
		}
		out := make([]byte, n)
		copy(out, view)
		if !allSame(out) {
			return out
		}
	}
	return nil
}

func allSame(b []byte) bool {
	for i := 4; i+2 < len(b); i += 4 {
		if b[i] != b[0] || b[i+1] != b[1] || b[i+2] != b[2] {
			return false
		}
	}
	return true
}
