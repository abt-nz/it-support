// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"encoding/json"
	"os"
	"runtime"
	"slices"
	"testing"
)

// Entering text by paste (PROTOCOL.md "Entering text by paste"): the feature, the words shared with the relay and
// which texts may be pasted.

// Only a Windows build has a clipboard to paste through. The name starts with TestWindows so that the Windows CI job,
// which runs only such tests here, sees the other half.
func TestWindowsAdvertisesPasteTextAndNoOtherBuildDoes(t *testing.T) {
	if FeaturePasteText != "paste_text" {
		t.Errorf("feature = %q", FeaturePasteText)
	}
	if got, want := slices.Contains(DefaultFeatures, FeaturePasteText), runtime.GOOS == "windows"; got != want {
		t.Errorf("hello of a %s build lists %q: %v, want %v (%v)", runtime.GOOS, FeaturePasteText, got, want, DefaultFeatures)
	}
}

func TestPasteWordsMatchTheVectors(t *testing.T) {
	b, err := os.ReadFile("../../../server/tests/vectors/paste_text_v1.json")
	if err != nil {
		t.Fatal(err)
	}
	var v struct {
		Feature           string
		Errors, Clipboard []string
		Reader            []string
		MaxChars          int `json:"max_chars"`
		Refused           [][2]rune
	}
	if err := json.Unmarshal(b, &v); err != nil {
		t.Fatal(err)
	}
	if v.Feature != FeaturePasteText {
		t.Errorf("feature = %q, the vectors have %q", FeaturePasteText, v.Feature)
	}
	if !slices.Equal(PasteErrors, v.Errors) {
		t.Errorf("errors = %v, the vectors have %v", PasteErrors, v.Errors)
	}
	if !slices.Equal(PasteClipboard, v.Clipboard) {
		t.Errorf("clipboard = %v, the vectors have %v", PasteClipboard, v.Clipboard)
	}
	if !slices.Equal(PasteReaders, v.Reader) || !slices.Equal(PasteReaders, []string{"unverified"}) {
		t.Errorf("readers = %v, the vectors have %v, want unverified only", PasteReaders, v.Reader)
	}
	if PasteReaderUnverified != "unverified" {
		t.Errorf("PasteReaderUnverified = %q", PasteReaderUnverified)
	}
	if v.MaxChars != PasteMaxChars {
		t.Errorf("max_chars = %d, the vectors have %d", PasteMaxChars, v.MaxChars)
	}
	refused := func(r rune) bool {
		return slices.ContainsFunc(v.Refused, func(p [2]rune) bool { return p[0] <= r && r <= p[1] })
	}
	for r := rune(0); r < 0x3000; r++ {
		for _, s := range []string{string(r), "a" + string(r) + "b", "ab" + string(r)} {
			if PasteTextOK(s) == refused(r) {
				t.Errorf("PasteTextOK(%+q) = %v, the vectors refuse it: %v", s, !refused(r), refused(r))
			}
		}
	}
}

func TestPasteTextOK(t *testing.T) {
	for _, s := range []string{"a", "typed-marker-42", " ", "a\u00a0b", "\u043f\u0430\u0440\u043e\u043b\u044c \U0001D11E"} {
		if !PasteTextOK(s) {
			t.Errorf("PasteTextOK(%+q) = false", s)
		}
	}
	// a NUL would cut the text short on the clipboard
	for _, s := range []string{"", "\x00", "ab\x00cd", "a\r\nb", "a\tb", "a\x1bb", "a\x0fb", "a\x7fb", "a\u009bb"} {
		if PasteTextOK(s) {
			t.Errorf("PasteTextOK(%+q) = true", s)
		}
	}
}
