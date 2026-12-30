// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

// Package showntext holds the rules for text that the PC user reads on screen but that did not come from the
// operator's own program: an AI's note and the names of files. The relay applies the same rules in Python, so
// both sides show the same text.
package showntext

import (
	"strings"
	"unicode"
	"unicode/utf8"
)

// Limits: a note is at most MaxNote code points and holds at most MaxDigits digits; a file name is shown in at
// most MaxFile code points.
const (
	MaxNote   = 80
	MaxFile   = 40
	MaxDigits = 6
)

// The reasons Note gives for a text that is not shown.
const (
	ReasonEmpty   = "empty"
	ReasonTooLong = "too_long"
	ReasonEmail   = "email"
	ReasonLink    = "link"
	ReasonDigits  = "digits"
)

// Clean returns text as the PC user reads it. Full-width ASCII becomes ASCII; tabs, line breaks and all spaces
// become one space; quote marks become an apostrophe, so a quoted text cannot close its own quotes; invisible,
// control, private-use and emoji-modifier characters and most symbols are dropped. Runs of spaces collapse and
// the ends are trimmed.
func Clean(text string) string {
	var b strings.Builder
	pending := false // a space is due before the next kept character
	for _, r := range text {
		c, keep := cleanRune(r)
		if !keep {
			continue
		}
		if c == ' ' {
			pending = b.Len() > 0
			continue
		}
		if pending {
			b.WriteByte(' ')
			pending = false
		}
		b.WriteRune(c)
	}
	return b.String()
}

// cleanRune applies the per-character rules of Clean; keep is false when the character is dropped.
func cleanRune(r rune) (rune, bool) {
	if r >= 0xFF01 && r <= 0xFF5E { // full-width ASCII
		r -= 0xFEE0
	}
	if (r >= 0x09 && r <= 0x0D) || r == 0x85 || unicode.In(r, unicode.Zs, unicode.Zl, unicode.Zp) {
		r = ' '
	}
	if isQuote(r) {
		r = '\''
	}
	switch {
	case isDroppedMark(r):
		return 0, false
	case r == ' ', r == 0xB0, r == 0x2116: // the space, the degree sign and the numero sign are kept
		return r, true
	case unicode.Is(unicode.So, r):
		return 0, false
	}
	return r, unicode.In(r, unicode.L, unicode.M, unicode.N, unicode.P, unicode.S)
}

// isQuote reports the quote marks that become an apostrophe.
func isQuote(r rune) bool {
	switch r {
	case '"', 0x201C, 0x201D, 0x201E, 0x201F, 0x00AB, 0x00BB, 0x2033, 0xFF02, 0x301D, 0x301E, 0x301F, 0x2039, 0x203A:
		return true
	}
	return false
}

// isDroppedMark reports the marks and modifiers that are dropped even where their category is kept.
func isDroppedMark(r rune) bool {
	switch {
	case r == 0x034F, r == 0x115F, r == 0x1160, r == 0x17B4, r == 0x17B5, r == 0x3164, r == 0xFFA0, r == 0x20E3:
		return true
	case r >= 0x180B && r <= 0x180D, r == 0x180F:
		return true
	case r >= 0xFE00 && r <= 0xFE0F, r >= 0xE0100 && r <= 0xE01EF, r >= 0x1F3FB && r <= 0x1F3FF:
		return true
	}
	return false
}

// Note returns the cleaned text and the reason it is not shown ("" when it is shown). The first rule that holds
// gives the reason; the cleaned text comes back in every case.
func Note(text string) (string, string) {
	c := Clean(text)
	switch {
	case c == "":
		return c, ReasonEmpty
	case utf8.RuneCountInString(c) > MaxNote:
		return c, ReasonTooLong
	case strings.Contains(c, "@"):
		return c, ReasonEmail
	case isLink(c):
		return c, ReasonLink
	case countDigits(c) > MaxDigits:
		return c, ReasonDigits
	}
	return c, ""
}

// isLink reports text that could be an address: a scheme or a path separator pair, "www.", a dotted quad, or a
// dot between a letter or digit and a letter that is followed by a word which is not a known file extension.
func isLink(s string) bool {
	if strings.Contains(s, "//") || strings.Contains(s, `\\`) || strings.Contains(asciiLower(s), "www.") {
		return true
	}
	return hasDottedQuad(s) || hasDomainDot([]rune(s))
}

// hasDottedQuad reports an IPv4 address: a run of digits and dots that is four groups of one to three digits. The
// full stop that ends a sentence does not hide it; a fifth group of digits makes it none.
func hasDottedQuad(s string) bool {
	runs := strings.FieldsFunc(s, func(r rune) bool { return !(r >= '0' && r <= '9') && r != '.' })
	for _, run := range runs {
		parts := strings.Split(run, ".")
		if len(parts) < 4 || (len(parts) > 4 && parts[4] != "") {
			continue
		}
		ok := true
		for _, p := range parts[:4] {
			ok = ok && len(p) >= 1 && len(p) <= 3
		}
		if ok {
			return true
		}
	}
	return false
}

// hasDomainDot reports a dot between a letter or digit (left) and a letter (right), followed by at least two
// letters, digits or dashes that are not a known file extension, such as "example.com" or "ASP.NET", or that are one
// with a path after it ("example.md/page").
func hasDomainDot(rs []rune) bool {
	for i := 1; i+1 < len(rs); i++ {
		if rs[i] != '.' || !isLetterOrNumber(rs[i-1]) || !unicode.In(rs[i+1], unicode.L) {
			continue
		}
		j := i + 1
		for j < len(rs) && (isLetterOrNumber(rs[j]) || rs[j] == '-') {
			j++
		}
		if j-(i+1) < 2 {
			continue
		}
		if (j < len(rs) && rs[j] == '/') || !isKnownExt(asciiLower(string(rs[i+1:j]))) {
			return true
		}
	}
	return false
}

// isKnownExt reports the file extensions that a dotted word may be: "setup.exe" is a file, not a domain. zip, cab
// and com are left out on purpose, as they are also domains.
func isKnownExt(s string) bool {
	switch s {
	case "exe", "msi", "msix", "bat", "cmd", "ps1", "psm1", "vbs", "js", "dll", "sys", "inf", "cat", "log",
		"txt", "ini", "cfg", "conf", "xml", "json", "yaml", "yml", "csv", "md", "rtf", "doc", "docx", "xls",
		"xlsx", "ppt", "pptx", "odt", "pdf", "htm", "html", "bmp", "png", "jpg", "jpeg", "gif", "tif", "tiff",
		"ico", "tmp", "bak", "old", "dat", "db", "sql", "reg", "lnk", "iso", "vhd", "vhdx", "pst", "ost", "evtx",
		"dmp", "ttf":
		return true
	}
	return false
}

// isLetterOrNumber reports a letter or a number (categories L and N).
func isLetterOrNumber(r rune) bool {
	return unicode.In(r, unicode.L, unicode.N)
}

// countDigits counts the decimal digits (category Nd) of s.
func countDigits(s string) int {
	n := 0
	for _, r := range s {
		if unicode.Is(unicode.Nd, r) {
			n++
		}
	}
	return n
}

// asciiLower lower-cases the ASCII letters of s and nothing else.
func asciiLower(s string) string {
	b := []byte(s)
	for i, c := range b {
		if c >= 'A' && c <= 'Z' {
			b[i] = c + ('a' - 'A')
		}
	}
	return string(b)
}

// FileName returns the name the PC user reads for a path: the part after the last \ or /, cleaned, and shortened
// with Middle to limit code points. It is "" when nothing is left, and then no file name is shown.
func FileName(path string, limit int) string {
	if i := strings.LastIndexAny(path, `\/`); i >= 0 {
		path = path[i+1:]
	}
	name := Clean(path)
	if name == "" {
		return ""
	}
	return Middle(name, limit)
}

// Middle shortens s to at most limit code points by cutting its middle with "…". The extension (from the last dot,
// when that dot is not the first character and the extension is at most 10 code points with the dot) is kept whole.
func Middle(s string, limit int) string {
	rs := []rune(s)
	if len(rs) <= limit || len(rs) == 0 {
		return s
	}
	stem := rs
	var ext []rune
	if i := lastDot(rs); i > 0 && len(rs)-i <= 10 {
		stem, ext = rs[:i], rs[i:]
	}
	room := limit - 1 - len(ext)
	if room < 1 {
		room = 1
	}
	tail := room / 3
	head := room - tail
	return string(stem[:head]) + "…" + string(stem[len(stem)-tail:]) + string(ext)
}

// lastDot returns the index of the last dot of rs, or -1.
func lastDot(rs []rune) int {
	for i := len(rs) - 1; i >= 0; i-- {
		if rs[i] == '.' {
			return i
		}
	}
	return -1
}
