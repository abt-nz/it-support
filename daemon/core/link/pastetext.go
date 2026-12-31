// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"slices"
	"strings"
)

// FeaturePasteText is the hello feature of "the PC enters a text by paste" (PROTOCOL.md "Entering text by paste").
// Every Windows build lists it, the quick EXE included; the welcome does not echo it.
const FeaturePasteText = "paste_text"

// The codes of a paste that did not succeed, and what became of the user's clipboard. They are the relay's table
// (server/tests/vectors/paste_text_v1.json holds the shared copy).
const (
	PasteSecureDesktop    = "secure_desktop"
	PastePromptOpen       = "prompt_open"
	PasteOwnWindow        = "own_window"
	PasteNoFocus          = "no_focus"
	PasteModifierHeld     = "modifier_held"
	PasteClipboardBusy    = "clipboard_busy"
	PasteClipboardNotText = "clipboard_not_text"
	PasteClipboardFailed  = "clipboard_failed"
	PasteKeysFailed       = "keys_failed"
	PasteNotRead          = "not_read"
	PasteBusy             = "busy"

	PasteRestored       = "restored"
	PasteChangedByOther = "changed_by_other"
	PasteNotRestored    = "not_restored"
)

var (
	PasteErrors = []string{
		PasteSecureDesktop, PastePromptOpen, PasteOwnWindow, PasteNoFocus, PasteModifierHeld, PasteClipboardBusy,
		PasteClipboardNotText, PasteClipboardFailed, PasteKeysFailed, PasteNotRead, PasteBusy,
	}
	PasteClipboard = []string{PasteRestored, PasteChangedByOther, PasteNotRestored}
)

// PasteMaxChars is the longest text of a paste in characters, the limit of typing.
const PasteMaxChars = 4096

// pasteLineBreaks: a pasted line break may send a form or run a command line, so none of them is taken.
var pasteLineBreaks = []rune{'\n', '\v', '\f', '\r', 0x85, 0x2028, 0x2029}

// PasteTextOK reports whether s can be entered by paste: not empty, no NUL (the clipboard would cut it there) and
// no line break.
func PasteTextOK(s string) bool {
	return s != "" && strings.IndexFunc(s, func(r rune) bool { return r == 0 || slices.Contains(pasteLineBreaks, r) }) < 0
}
