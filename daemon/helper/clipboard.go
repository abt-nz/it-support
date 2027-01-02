// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"errors"
	"slices"
	"unicode/utf16"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// clip_get and clip_set (§E). Each is answered exactly once, with its req. The text is in no error and no log.

// errClipboardNotOpen: the clipboard could not be opened, its content is as before.
var errClipboardNotOpen = errors.New("helper: the clipboard could not be opened")

// clipError is the word for what became of a clipboard call, "" for a success.
func clipError(err error) string {
	switch {
	case err == nil:
		return ""
	case errors.Is(err, errClipboardNotOpen):
		return link.PasteClipboardBusy
	case errors.Is(err, errDeskStopped), errors.Is(err, errRunOver):
		return link.ClipNotDone
	}
	return link.PasteClipboardFailed
}

// clipText is the text of a CF_UNICODETEXT block: up to its first NUL, or all of it. No more than MaxClipBytes+1 units
// are looked at: so many are over MaxClipBytes in UTF-8 too, so a longer text stays too_large.
func clipText(u []uint16) string {
	u = u[:min(len(u), MaxClipBytes+1)]
	if n := slices.Index(u, 0); n >= 0 {
		u = u[:n]
	}
	return string(utf16.Decode(u))
}

// handleClipSet puts the text on the clipboard and answers. A restore that waits ends only with a text that was taken,
// and its paste_restore goes before the answer.
func (r *runner) handleClipSet(msg ClipSetMsg) {
	var err error
	if !r.deskDo(func() {
		if r.over.Load() {
			err = errRunOver
			return
		}
		if err = r.backend.SetClipboardText(msg.Text); err == nil {
			r.settleRestore(link.PasteRestoreReplaced)
		}
	}) {
		err = errDeskStopped
	}
	r.clipSetResult(msg.Req, clipError(err))
}

func (r *runner) clipSetResult(req, word string) {
	_ = r.conn.WriteJSON(ClipSetResultMsg{T: "clip_set_result", Req: req, Error: word})
}

func (r *runner) handleClipGet(req string) {
	var text string
	var err error
	busy := false
	// Looked at in the job: a paste that came first has set the flag by now, and what is on the clipboard is its own.
	if !r.deskDo(func() {
		if r.over.Load() {
			err = errRunOver
			return
		}
		waited := r.waiting != nil
		if busy = r.pasting.Load() || !r.tryRestore(); !busy {
			text, err = r.backend.GetClipboardText()
			// Programs that watch the clipboard look at it right after our restore: not read is not "empty" then.
			busy = waited && err != nil
		}
	}) {
		err = errDeskStopped
	}
	word := clipError(err) // never an empty text for a clipboard that was not read
	switch {
	case busy:
		word = link.PasteBusy
	case word == "" && len(text) > MaxClipBytes:
		word = "too_large"
	}
	if word != "" {
		text = ""
	}
	_ = r.conn.WriteJSON(ClipMsg{T: "clip", Req: req, Text: text, Error: word})
}
