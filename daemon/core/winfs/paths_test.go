// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package winfs

import (
	"slices"
	"testing"
)

func TestPlain(t *testing.T) {
	for _, c := range []struct {
		in, want string
		ok       bool
	}{
		{`C:\a\b`, `C:\a\b`, true},
		{`C:/a/b`, `C:\a\b`, true},
		{`\\?\C:\a`, `C:\a`, true},
		{`\\?\C:\`, `C:\`, true},
		{`//?/C:/a`, `C:\a`, true},
		{`\\srv\share\a`, `\\srv\share\a`, true},
		{`\\?\UNC\srv\share\a`, `\\srv\share\a`, true},
		{`\\?\unc\srv\share`, `\\srv\share`, true},
		{`\\.\C:\a`, "", false},
		{`\\.\pipe\x`, "", false},
		{`//./PhysicalDrive0`, "", false},
		{`\\?\GLOBALROOT\Device\HarddiskVolume1\a`, "", false},
		{`\\?\Volume{01234567-89ab-cdef-0123-456789abcdef}\a`, "", false},
		{`\??\C:\a`, "", false},
	} {
		got, ok := Plain(c.in)
		if ok != c.ok || (ok && got != c.want) {
			t.Errorf("Plain(%q) = %q, %v; want %q, %v", c.in, got, ok, c.want, c.ok)
		}
	}
}

func TestSplit(t *testing.T) {
	for _, c := range []struct {
		in, root string
		parts    []string
		ok       bool
	}{
		{`C:\`, `C:\`, nil, true},
		{`C:\file.txt`, `C:\`, []string{"file.txt"}, true},
		{`C:\a\b`, `C:\`, []string{"a", "b"}, true},
		{`C:\a\\b\`, `C:\`, []string{"a", "b"}, true},
		{`\\srv\share`, `\\srv\share\`, nil, true},
		{`\\srv\share\`, `\\srv\share\`, nil, true},
		{`\\srv\share\a\b`, `\\srv\share\`, []string{"a", "b"}, true},
		{`\\srv`, "", nil, false},
		{`\\srv\`, "", nil, false},
		{`C:`, "", nil, false},
		{`C:a`, "", nil, false},
		{`a\b`, "", nil, false},
		{`\a`, "", nil, false},
		{``, "", nil, false},
	} {
		root, parts, ok := Split(c.in)
		if ok != c.ok || (ok && (root != c.root || !slices.Equal(parts, c.parts))) {
			t.Errorf("Split(%q) = %q, %q, %v; want %q, %q, %v", c.in, root, parts, ok, c.root, c.parts, c.ok)
		}
	}
}

func TestWithin(t *testing.T) {
	for _, c := range []struct {
		path, root string
		want       bool
	}{
		{`C:\Users\ann`, `C:\Users\ann`, true},
		{`C:\Users\ann\Desktop\x`, `C:\Users\ann`, true},
		{`c:\USERS\Ann\x`, `C:\Users\ann`, true},
		{`C:\Users\ann\x`, `C:\Users\ann\`, true},
		{`C:\a`, `C:\`, true},
		{`\\srv\share\home\ann\x`, `\\SRV\Share\home\ann`, true},
		{`C:\Users\anna`, `C:\Users\ann`, false},
		{`C:\Users\anna\x`, `C:\Users\ann`, false},
		{`C:\Users`, `C:\Users\ann`, false},
		{`D:\Users\ann\x`, `C:\Users\ann`, false},
		{`\\srv\other\home\ann`, `\\srv\share\home\ann`, false},
		{`C:\Users\ann`, ``, false},
		{``, `C:\Users\ann`, false},
		{`Users\ann`, `C:\`, false},
	} {
		if got := Within(c.path, c.root); got != c.want {
			t.Errorf("Within(%q, %q) = %v, want %v", c.path, c.root, got, c.want)
		}
	}
}

func TestValidLeaf(t *testing.T) {
	for _, name := range []string{"a", "report 1.txt", ".profile", "a..b", "Отчёт.docx", "x.part-0123"} {
		if !ValidLeaf(name) {
			t.Errorf("ValidLeaf(%q) = false", name)
		}
	}
	for _, name := range []string{"", ".", "..", "a.", "a ", `a\b`, "a/b", "a:b", "a:$DATA", "a*", "a?", `a"`, "a<", "a>", "a|",
		"a\x00", "a\nb", "a\x1f"} {
		if ValidLeaf(name) {
			t.Errorf("ValidLeaf(%q) = true", name)
		}
	}
}
