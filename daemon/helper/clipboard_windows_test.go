// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"encoding/binary"
	"errors"
	"runtime"
	"strings"
	"testing"
	"time"
	"unicode/utf16"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// support_clipboard_set and support_clipboard_get on a real clipboard: the real runner over a pipe (ptRestoreRun, no
// paste is made) and the program `other` of paste_windows_test.go. No input is injected and no window of walk is made.

// ptClipAsk sends one clip_set or clip_get and returns its answer.
func ptClipAsk(t *testing.T, s *ptScene, msg any, req, answer string) map[string]any {
	t.Helper()
	mark := s.pipe.mark()
	s.pipe.send(t, msg)
	m := s.pipe.await(t, mark, answer, 10*time.Second)
	if m["req"] != req {
		t.Fatalf("DEFECT: %s with req %v, want %s", answer, m["req"], req)
	}
	return m
}

// ptNotBusy repeats fn while a program that watches the clipboard has it open for a moment.
func ptNotBusy(fn func() error) (err error) {
	waitFor(5*time.Second, func() bool { err = fn(); return !errors.Is(err, errClipboardNotOpen) })
	return err
}

func ptClipGet(t *testing.T) (text string) {
	t.Helper()
	if err := ptNotBusy(func() (err error) { text, err = clipboardGetText(); return err }); err != nil {
		t.Fatalf("DEFECT: clipboardGetText: %v", err)
	}
	return text
}

func TestWindowsClipboardHeldByAnotherProgram(t *testing.T) {
	const next = "invented replacement \u0442\u0435\u043a\u0441\u0442 \U0001D11E"
	other := startPasteProgram(t, "other")
	s, _ := ptRestoreRun(t, other, nil, 0)
	s.setText(t, "set", ptOld)
	lock := s.tell(t, s.other, "lock")
	s.want(t, s.other, lock, "locked ")

	set := ptClipAsk(t, s, ClipSetMsg{T: "clip_set", Req: "set-held", Text: next}, "set-held", "clip_set_result")
	if set["error"] != link.PasteClipboardBusy {
		t.Errorf("DEFECT: clip_set while the clipboard is held: %v, want clipboard_busy", set)
	}
	get := ptClipAsk(t, s, ClipGetMsg{T: "clip_get", Req: "get-held"}, "get-held", "clip")
	if get["error"] != link.PasteClipboardBusy || get["text"] != "" {
		t.Errorf("DEFECT: clip_get while the clipboard is held: %v, want clipboard_busy without a text", get)
	}

	s.tell(t, s.other, "unlock")
	wantClipboard(t, "after the refused set", ptOld, false)
	// a watcher of the clipboard may have it open right after the release
	if !waitFor(5*time.Second, func() bool {
		set = ptClipAsk(t, s, ClipSetMsg{T: "clip_set", Req: "set-free", Text: next}, "set-free", "clip_set_result")
		return set["error"] != link.PasteClipboardBusy
	}) || set["error"] != nil {
		t.Fatalf("DEFECT: clip_set after the release: %v", set)
	}
	if !waitFor(5*time.Second, func() bool {
		get = ptClipAsk(t, s, ClipGetMsg{T: "clip_get", Req: "get-free"}, "get-free", "clip")
		return get["error"] != link.PasteClipboardBusy
	}) || get["error"] != nil || get["text"] != next {
		t.Errorf("DEFECT: clip_get after the release: %v, want the new text", get)
	}
	wantClipboard(t, "after the release", next, false)
}

func TestWindowsClipboardExactlyOneMiB(t *testing.T) {
	runtime.LockOSThread() // the clipboard is opened and closed by one thread
	defer runtime.UnlockOSThread()
	defer ptClipboard(t, 0)
	for name, text := range map[string]string{
		"one byte each":  strings.Repeat("x", MaxClipBytes),
		"two bytes each": strings.Repeat("\u00e9", MaxClipBytes/2),
	} {
		if err := ptNotBusy(func() error { return clipboardSetText(text) }); err != nil {
			t.Fatalf("DEFECT: %s: clipboardSetText: %v", name, err)
		}
		if got := ptClipGet(t); got != text {
			t.Errorf("DEFECT: %s: %d bytes come back, want %d", name, len(got), len(text))
		}
	}
}

func TestWindowsClipboardOverOneMiB(t *testing.T) {
	other := startPasteProgram(t, "other")
	s, _ := ptRestoreRun(t, other, nil, 0)
	s.setText(t, "set", ptOld)
	runtime.LockOSThread() // the clipboard is opened and closed by one thread
	defer runtime.UnlockOSThread()
	long := strings.Repeat("x", MaxClipBytes+1)
	if err := clipboardSetText(long); err == nil {
		t.Errorf("DEFECT: a text over 1 MiB is set")
	}
	wantClipboard(t, "after the refused set", ptOld, false)

	// as another program puts it there
	ptClipboard(t, pasteUnicode(utf16.Encode([]rune(long))))
	defer ptClipboard(t, 0)
	var get map[string]any
	if !waitFor(5*time.Second, func() bool {
		get = ptClipAsk(t, s, ClipGetMsg{T: "clip_get", Req: "get-long"}, "get-long", "clip")
		return get["error"] != link.PasteClipboardBusy
	}) || get["error"] != "too_large" || get["text"] != "" {
		text, _ := get["text"].(string)
		t.Errorf("DEFECT: clip_get of a longer text: error %v, %d bytes, want too_large", get["error"], len(text))
	}
}

func TestWindowsClipboardTextWithoutANul(t *testing.T) {
	runtime.LockOSThread() // the clipboard is opened and closed by one thread
	defer runtime.UnlockOSThread()
	text := strings.Repeat("0123456789abcdef", 4) // a block of 128 bytes, which the heap does not round up
	data := make([]byte, 0, 2*len(text))
	for _, u := range utf16.Encode([]rune(text)) {
		data = binary.LittleEndian.AppendUint16(data, u)
	}
	ptClipboard(t, pasteBytes(data))
	defer ptClipboard(t, 0)
	// Windows itself may put a NUL over the last character
	if got := ptClipGet(t); got != text && got != text[:len(text)-1] {
		t.Errorf("DEFECT: the clipboard gives %+q, want only its own characters", got)
	}
}
