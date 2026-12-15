// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"fmt"
	"unicode/utf16"

	"github.com/lxn/win"
)

// clipboardGetText reads CF_UNICODETEXT off the system clipboard (§E
// `clip_get`/§A `clip_get`: text only).
func clipboardGetText() (string, error) {
	if !win.OpenClipboard(0) {
		return "", fmt.Errorf("helper: OpenClipboard failed")
	}
	defer win.CloseClipboard()

	h := win.GetClipboardData(win.CF_UNICODETEXT)
	if h == 0 {
		return "", nil // no text on the clipboard right now
	}
	p := win.GlobalLock(win.HGLOBAL(h))
	if p == nil {
		return "", fmt.Errorf("helper: GlobalLock failed")
	}
	defer win.GlobalUnlock(win.HGLOBAL(h))

	u16 := (*[1 << 20]uint16)(p)[:]
	n := 0
	for n < len(u16) && u16[n] != 0 {
		n++
	}
	return string(utf16.Decode(u16[:n])), nil
}

// clipboardSetText replaces the clipboard with text, capped at 1 MiB per
// §A/§E `clip_set`.
func clipboardSetText(text string) error {
	if len(text) > 1<<20 {
		return fmt.Errorf("helper: clipboard text exceeds 1 MiB")
	}
	u16 := utf16.Encode([]rune(text))
	u16 = append(u16, 0) // NUL terminator CF_UNICODETEXT consumers expect
	size := uintptr(len(u16) * 2)

	h := win.GlobalAlloc(win.GMEM_MOVEABLE, size)
	if h == 0 {
		return fmt.Errorf("helper: GlobalAlloc failed")
	}
	p := win.GlobalLock(h)
	if p == nil {
		win.GlobalFree(h)
		return fmt.Errorf("helper: GlobalLock failed")
	}
	dst := (*[1 << 20]uint16)(p)[:len(u16):len(u16)]
	copy(dst, u16)
	win.GlobalUnlock(h)

	if !win.OpenClipboard(0) {
		win.GlobalFree(h)
		return fmt.Errorf("helper: OpenClipboard failed")
	}
	defer win.CloseClipboard()
	win.EmptyClipboard()
	if win.SetClipboardData(win.CF_UNICODETEXT, win.HANDLE(h)) == 0 {
		win.GlobalFree(h)
		return fmt.Errorf("helper: SetClipboardData failed")
	}
	// On success the clipboard owns h now; it must not be freed here.
	return nil
}
