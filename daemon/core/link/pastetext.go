// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"strings"
	"unicode"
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

	PasteRetryPending = "pending" // "clipboard_retry" beside PasteNotRestored: the PC goes on trying to put the old text back

	// The later result of such a restore (helper -> service -> daemon.log), beside PasteRestored and PasteChangedByOther.
	PasteRestoreReplaced = "replaced" // support_clipboard_set
	PasteRestoreExpired  = "expired"  // the time for it is over
)

var (
	PasteErrors = []string{
		PasteSecureDesktop, PastePromptOpen, PasteOwnWindow, PasteNoFocus, PasteModifierHeld, PasteClipboardBusy,
		PasteClipboardNotText, PasteClipboardFailed, PasteKeysFailed, PasteNotRead, PasteBusy,
	}
	PasteClipboard = []string{PasteRestored, PasteChangedByOther, PasteNotRestored}
	PasteReaders   = []string{PasteReaderUnverified}
	PasteRetries   = []string{PasteRetryPending}

	PasteRestoreResults = []string{PasteRestored, PasteChangedByOther, PasteRestoreReplaced, PasteRestoreExpired}
)

// PasteReaderUnverified is the "reader" of a paste that succeeded although the PC could not tell which program read
// the text: it was handed over, and may not be in the field.
const PasteReaderUnverified = "unverified"

// ClipNotDone is the word of a clip_set or clip_get that the helper did not carry out: nothing was done.
const ClipNotDone = "not_done"

// PasteMaxChars is the longest text of a paste in characters, the limit of typing.
const PasteMaxChars = 4096

// PasteTextOK reports whether s can be entered by paste: not empty, no line break and no control character (category
// Cc, the tab too; a NUL would cut the text on the clipboard). A pasted one may send a form, run a command line or act
// as a key in a console. U+2028 and U+2029 break lines without being of that category.
func PasteTextOK(s string) bool {
	return s != "" && strings.IndexFunc(s, func(r rune) bool { return unicode.IsControl(r) || r == 0x2028 || r == 0x2029 }) < 0
}
