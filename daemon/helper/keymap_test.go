// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import "testing"

func TestCodeToVK_KnownKeys(t *testing.T) {
	cases := map[string]uint16{
		"KeyA":         0x41,
		"KeyZ":         0x5A,
		"Digit0":       0x30,
		"Digit9":       0x39,
		"Enter":        0x0D,
		"NumpadEnter":  0x0D,
		"ArrowLeft":    0x25,
		"ArrowRight":   0x27,
		"ShiftLeft":    0xA0,
		"ShiftRight":   0xA1,
		"ControlLeft":  0xA2,
		"ControlRight": 0xA3,
		"AltLeft":      0xA4,
		"AltRight":     0xA5,
		"F1":           0x70,
		"F12":          0x7B,
		"Space":        0x20,
		"Backspace":    0x08,
		"Slash":        0xBF,
		"BracketLeft":  0xDB,
	}
	for code, want := range cases {
		got, ok := CodeToVK(code)
		if !ok {
			t.Errorf("CodeToVK(%q): not found", code)
			continue
		}
		if got != want {
			t.Errorf("CodeToVK(%q) = 0x%02X, want 0x%02X", code, got, want)
		}
	}
}

func TestCodeToVK_Unknown(t *testing.T) {
	if _, ok := CodeToVK("NotARealCode"); ok {
		t.Fatalf("expected ok=false for an unknown code")
	}
}
