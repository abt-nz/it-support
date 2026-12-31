// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"fmt"
	"unicode/utf16"
	"unsafe"

	"github.com/lxn/win"
)

// sendInputEventsWindows applies a resolved input batch via SendInput. One
// SendInput call per event keeps each call's INPUT array homogeneous
// (MOUSE_INPUT vs KEYBD_INPUT are distinct Go types in github.com/lxn/win,
// even though both are the same 32-byte union size on amd64) — simpler than
// building a raw mixed-type buffer, and a support session's input rate does
// not need the batching SendInput's multi-INPUT form exists for.
func sendInputEventsWindows(evs []ResolvedInputEvent) error {
	for _, ev := range evs {
		mark := uintptr(markRemote) // every event says that the helper sent it (inputguard.go)
		if ev.Viewer {
			mark = markViewer
		}
		var err error
		switch ev.Kind {
		case "move":
			err = sendMouseMove(ev.AbsX, ev.AbsY, mark)
		case "down":
			err = sendMouseButton(ev.Button, true, mark)
		case "up":
			err = sendMouseButton(ev.Button, false, mark)
		case "wheel":
			err = sendMouseWheel(ev.Wheel, mark)
		case "key":
			err = sendKey(ev.VK, ev.KeyDown, mark)
		case "text":
			err = sendUnicodeText(ev.Text, mark)
		}
		if err != nil {
			return err
		}
	}
	return nil
}

func sendMouseMove(nx, ny uint16, mark uintptr) error {
	in := win.MOUSE_INPUT{
		Type: win.INPUT_MOUSE,
		Mi: win.MOUSEINPUT{
			Dx:          int32(nx),
			Dy:          int32(ny),
			DwFlags:     win.MOUSEEVENTF_MOVE | win.MOUSEEVENTF_ABSOLUTE | win.MOUSEEVENTF_VIRTUALDESK,
			DwExtraInfo: mark,
		},
	}
	return sendOneInput(unsafe.Pointer(&in), unsafe.Sizeof(in), "move")
}

func sendMouseButton(button string, down bool, mark uintptr) error {
	var flag uint32
	switch button {
	case "left":
		if down {
			flag = win.MOUSEEVENTF_LEFTDOWN
		} else {
			flag = win.MOUSEEVENTF_LEFTUP
		}
	case "right":
		if down {
			flag = win.MOUSEEVENTF_RIGHTDOWN
		} else {
			flag = win.MOUSEEVENTF_RIGHTUP
		}
	case "middle":
		if down {
			flag = win.MOUSEEVENTF_MIDDLEDOWN
		} else {
			flag = win.MOUSEEVENTF_MIDDLEUP
		}
	default:
		return fmt.Errorf("helper: unknown mouse button %q", button)
	}
	in := win.MOUSE_INPUT{Type: win.INPUT_MOUSE, Mi: win.MOUSEINPUT{DwFlags: flag, DwExtraInfo: mark}}
	return sendOneInput(unsafe.Pointer(&in), unsafe.Sizeof(in), "button")
}

func sendMouseWheel(delta int16, mark uintptr) error {
	in := win.MOUSE_INPUT{
		Type: win.INPUT_MOUSE,
		Mi:   win.MOUSEINPUT{MouseData: uint32(int32(delta)), DwFlags: win.MOUSEEVENTF_WHEEL, DwExtraInfo: mark},
	}
	return sendOneInput(unsafe.Pointer(&in), unsafe.Sizeof(in), "wheel")
}

func sendKey(vk uint16, down bool, mark uintptr) error {
	var flags uint32
	if !down {
		flags = win.KEYEVENTF_KEYUP
	}
	in := win.KEYBD_INPUT{Type: win.INPUT_KEYBOARD, Ki: win.KEYBDINPUT{WVk: vk, DwFlags: flags, DwExtraInfo: mark}}
	return sendOneInput(unsafe.Pointer(&in), unsafe.Sizeof(in), "key")
}

// sendUnicodeText types a literal string via KEYEVENTF_UNICODE, one UTF-16
// code unit (surrogate pairs included) at a time with an immediate key-up —
// the standard way to inject text SendInput cannot express as a VK code.
func sendUnicodeText(s string, mark uintptr) error {
	for _, u := range utf16.Encode([]rune(s)) {
		down := win.KEYBD_INPUT{Type: win.INPUT_KEYBOARD, Ki: win.KEYBDINPUT{WScan: u, DwFlags: win.KEYEVENTF_UNICODE, DwExtraInfo: mark}}
		if err := sendOneInput(unsafe.Pointer(&down), unsafe.Sizeof(down), "text-down"); err != nil {
			return err
		}
		up := win.KEYBD_INPUT{Type: win.INPUT_KEYBOARD, Ki: win.KEYBDINPUT{WScan: u, DwFlags: win.KEYEVENTF_UNICODE | win.KEYEVENTF_KEYUP, DwExtraInfo: mark}}
		if err := sendOneInput(unsafe.Pointer(&up), unsafe.Sizeof(up), "text-up"); err != nil {
			return err
		}
	}
	return nil
}

func sendOneInput(p unsafe.Pointer, size uintptr, what string) error {
	if n, _, err := procSendInput.Call(1, uintptr(p), size); uint32(n) != 1 {
		return fmt.Errorf("helper: SendInput(%s): %w", what, err) // callErrno reads the number from it
	}
	return nil
}

func getCursorPos() (x, y int, err error) {
	var pt win.POINT
	if !win.GetCursorPos(&pt) {
		return 0, 0, fmt.Errorf("helper: GetCursorPos failed")
	}
	return int(pt.X), int(pt.Y), nil
}
