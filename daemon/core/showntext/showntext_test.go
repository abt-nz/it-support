// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package showntext

import (
	"encoding/json"
	"os"
	"strings"
	"testing"
	"unicode"
	"unicode/utf8"
)

// The vectors the relay's it_support/ai_actions.py is tested with: the two must agree (PROTOCOL.md "AI actions").
type vectors struct {
	Notes []struct {
		In, Out, Reason string
	} `json:"notes"`
	Files []struct {
		In, Out string
	} `json:"files"`
	Middle []struct {
		In  string
		Max int
		Out string
	} `json:"middle"`
}

func load(t *testing.T) vectors {
	t.Helper()
	b, err := os.ReadFile("../../../server/tests/vectors/shown_text_v1.json")
	if err != nil {
		t.Fatal(err)
	}
	// encoding/json reads a lone surrogate as U+FFFD, which is dropped like the surrogate itself
	var v vectors
	if err := json.Unmarshal(b, &v); err != nil {
		t.Fatal(err)
	}
	if len(v.Notes) == 0 || len(v.Files) == 0 || len(v.Middle) == 0 {
		t.Fatalf("vectors missing: %d notes, %d files, %d middle", len(v.Notes), len(v.Files), len(v.Middle))
	}
	return v
}

func TestNoteVectors(t *testing.T) {
	for _, c := range load(t).Notes {
		if got := Clean(c.In); got != c.Out {
			t.Errorf("Clean(%+q) = %+q, want %+q", c.In, got, c.Out)
		}
		if out, reason := Note(c.In); out != c.Out || reason != c.Reason {
			t.Errorf("Note(%+q) = %+q %q, want %+q %q", c.In, out, reason, c.Out, c.Reason)
		}
	}
}

func TestFileVectors(t *testing.T) {
	v := load(t)
	for _, c := range v.Files {
		if got := FileName(c.In, MaxFile); got != c.Out {
			t.Errorf("FileName(%+q) = %+q, want %+q", c.In, got, c.Out)
		}
	}
	for _, c := range v.Middle {
		if got := Middle(c.In, c.Max); got != c.Out {
			t.Errorf("Middle(%+q, %d) = %+q, want %+q", c.In, c.Max, got, c.Out)
		}
	}
}

func TestLimits(t *testing.T) {
	if MaxNote != 80 || MaxFile != 40 || MaxDigits != 6 {
		t.Fatalf("limits = %d %d %d", MaxNote, MaxFile, MaxDigits)
	}
}

// Over every code point: cleaning is idempotent and only letters, marks, numbers, punctuation, symbols and the plain
// space come out.
func TestCleanOverEveryCodePoint(t *testing.T) {
	for start := 0; start <= unicode.MaxRune; start += 0x400 {
		var b strings.Builder
		for r := start; r < start+0x400; r++ {
			b.WriteRune(rune(r))
		}
		out := Clean(b.String())
		if again := Clean(out); again != out {
			t.Fatalf("U+%04X: not idempotent: %+q -> %+q", start, out, again)
		}
		if out != strings.Trim(out, " ") || strings.Contains(out, "  ") || !utf8.ValidString(out) {
			t.Fatalf("U+%04X: spaces or encoding: %+q", start, out)
		}
		for _, r := range out {
			if r != ' ' && !unicode.In(r, unicode.L, unicode.M, unicode.N, unicode.P, unicode.S) {
				t.Fatalf("U+%04X came out", r)
			}
			if unicode.Is(unicode.So, r) && r != 0x00B0 && r != 0x2116 {
				t.Fatalf("a symbol came out: U+%04X", r)
			}
			if r == '"' || r == 0x201C || r == 0x201D || r == 0x00AB || r == 0x00BB || r == 0x3164 || r == 0xFE0F {
				t.Fatalf("U+%04X came out", r)
			}
		}
	}
}

func TestFileNameIsShortAndIdempotent(t *testing.T) {
	for _, in := range []string{"", `C:\`, strings.Repeat("я", 200) + ".xlsx", strings.Repeat("a ", 60), "a." + strings.Repeat("b", 60),
		`C:\dir\` + strings.Repeat("x\u200b \u00ab", 30) + ".txt", "bad\xff\xfe.txt"} {
		out := FileName(in, MaxFile)
		if utf8.RuneCountInString(out) > MaxFile || !utf8.ValidString(out) || FileName(out, MaxFile) != out {
			t.Errorf("FileName(%+q) = %+q", in, out)
		}
	}
}
