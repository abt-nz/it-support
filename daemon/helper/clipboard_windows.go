// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"errors"
	"unicode/utf16"
	"unsafe"

	"github.com/lxn/win"
)

// clipboardGetText reads CF_UNICODETEXT off the system clipboard (§E
// `clip_get`/§A `clip_get`: text only).
func clipboardGetText() (string, error) {
	if !pasteOpen(0) {
		return "", errClipboardNotOpen
	}
	defer win.CloseClipboard()

	h := win.GetClipboardData(win.CF_UNICODETEXT)
	if h == 0 {
		return "", nil // no text on the clipboard right now
	}
	var text string
	if !pasteLocked(win.HGLOBAL(h), func(b []byte) { // all of the block, as Windows gives its size
		text = clipText(unsafe.Slice((*uint16)(unsafe.Pointer(&b[0])), len(b)/2))
	}) {
		return "", errors.New("helper: the clipboard text could not be read")
	}
	return text, nil
}

// clipboardSetText replaces the clipboard with text, capped at 1 MiB per
// §A/§E `clip_set`.
func clipboardSetText(text string) error {
	if len(text) > MaxClipBytes {
		return errors.New("helper: clipboard text exceeds 1 MiB")
	}
	// made before the open: the clipboard is not emptied without it
	mem := pasteUnicode(utf16.Encode([]rune(text)))
	if mem == 0 {
		return errors.New("helper: no memory for the clipboard text")
	}
	if !pasteOpen(0) {
		pasteFree(mem)
		return errClipboardNotOpen
	}
	defer win.CloseClipboard()
	if !win.EmptyClipboard() {
		pasteFree(mem)
		return errors.New("helper: EmptyClipboard failed")
	}
	// On success the clipboard owns mem; otherwise pasteSet frees it.
	if !pasteSet(pasteCFUnicodeText, mem) {
		return errors.New("helper: SetClipboardData failed")
	}
	return nil
}
