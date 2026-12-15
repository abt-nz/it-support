// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

// codeToVK maps a DOM KeyboardEvent.code (what §A/§E `key` events carry) to a
// Windows virtual-key code, for KEYBDINPUT.wVk in SendInput. Values are the
// standard Win32 VK_* constants; see
// https://learn.microsoft.com/windows/win32/inputdev/virtual-key-codes.
//
// This table is pure data so it is unit-tested without a Windows host.
var codeToVK = map[string]uint16{
	"Backspace":   0x08,
	"Tab":         0x09,
	"Enter":       0x0D,
	"NumpadEnter": 0x0D,
	"Pause":       0x13,
	"CapsLock":    0x14,
	"Escape":      0x1B,
	"Space":       0x20,
	"PageUp":      0x21,
	"PageDown":    0x22,
	"End":         0x23,
	"Home":        0x24,
	"ArrowLeft":   0x25,
	"ArrowUp":     0x26,
	"ArrowRight":  0x27,
	"ArrowDown":   0x28,
	"PrintScreen": 0x2C,
	"Insert":      0x2D,
	"Delete":      0x2E,

	"Digit0": 0x30, "Digit1": 0x31, "Digit2": 0x32, "Digit3": 0x33, "Digit4": 0x34,
	"Digit5": 0x35, "Digit6": 0x36, "Digit7": 0x37, "Digit8": 0x38, "Digit9": 0x39,

	"KeyA": 0x41, "KeyB": 0x42, "KeyC": 0x43, "KeyD": 0x44, "KeyE": 0x45,
	"KeyF": 0x46, "KeyG": 0x47, "KeyH": 0x48, "KeyI": 0x49, "KeyJ": 0x4A,
	"KeyK": 0x4B, "KeyL": 0x4C, "KeyM": 0x4D, "KeyN": 0x4E, "KeyO": 0x4F,
	"KeyP": 0x50, "KeyQ": 0x51, "KeyR": 0x52, "KeyS": 0x53, "KeyT": 0x54,
	"KeyU": 0x55, "KeyV": 0x56, "KeyW": 0x57, "KeyX": 0x58, "KeyY": 0x59,
	"KeyZ": 0x5A,

	"MetaLeft": 0x5B, "MetaRight": 0x5C, "ContextMenu": 0x5D,

	"Numpad0": 0x60, "Numpad1": 0x61, "Numpad2": 0x62, "Numpad3": 0x63, "Numpad4": 0x64,
	"Numpad5": 0x65, "Numpad6": 0x66, "Numpad7": 0x67, "Numpad8": 0x68, "Numpad9": 0x69,
	"NumpadMultiply": 0x6A, "NumpadAdd": 0x6B, "NumpadSubtract": 0x6D,
	"NumpadDecimal": 0x6E, "NumpadDivide": 0x6F,

	"F1": 0x70, "F2": 0x71, "F3": 0x72, "F4": 0x73, "F5": 0x74, "F6": 0x75,
	"F7": 0x76, "F8": 0x77, "F9": 0x78, "F10": 0x79, "F11": 0x7A, "F12": 0x7B,

	"NumLock": 0x90, "ScrollLock": 0x91,

	"ShiftLeft": 0xA0, "ShiftRight": 0xA1,
	"ControlLeft": 0xA2, "ControlRight": 0xA3,
	"AltLeft": 0xA4, "AltRight": 0xA5,

	"Semicolon": 0xBA, "Equal": 0xBB, "Comma": 0xBC, "Minus": 0xBD,
	"Period": 0xBE, "Slash": 0xBF, "Backquote": 0xC0,
	"BracketLeft": 0xDB, "Backslash": 0xDC, "BracketRight": 0xDD, "Quote": 0xDE,
}

// CodeToVK translates a DOM KeyboardEvent.code into a Windows virtual-key
// code. ok is false for a code this table does not know, which the caller
// should treat as a no-op rather than guessing.
func CodeToVK(code string) (vk uint16, ok bool) {
	vk, ok = codeToVK[code]
	return vk, ok
}
