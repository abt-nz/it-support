// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"bytes"
	"html"
	"strconv"
	"strings"
	"unicode/utf16"
)

const (
	clixmlNamespace = "http://schemas.microsoft.com/powershell/2004/04"
	// clixmlMaxHeld is how much of an unfinished element is kept for the next
	// piece; a longer one is passed on as it is.
	clixmlMaxHeld = 64 << 10
)

// clixmlText turns the CLIXML that PowerShell writes on a redirected stderr
// into plain text, piece by piece. What is not CLIXML passes unchanged, also
// between the elements (a native program writes to the same handle).
type clixmlText struct {
	depth int    // open <Objs> elements
	held  []byte // an unfinished token
}

// convert returns the text of p and what was held before; with final nothing
// stays held.
func (c *clixmlText) convert(p []byte, final bool) []byte {
	b := append(c.held, p...)
	c.held = nil
	var out []byte
	for len(b) > 0 {
		i := bytes.IndexAny(b, "<#")
		if i < 0 {
			return append(out, b...)
		}
		out, b = append(out, b[:i]...), b[i:]
		n := c.token(b, &out)
		if n == 0 { // unfinished
			if final || len(b) > clixmlMaxHeld {
				return append(out, b...)
			}
			c.held = append([]byte(nil), b...)
			break
		}
		b = b[n:]
	}
	return out
}

// token handles what starts at b[0] ('<' or '#'): it appends its text to out
// and returns the bytes used, or 0 when b ends before that can be told.
func (c *clixmlText) token(b []byte, out *[]byte) int {
	for _, line := range []string{"#< CLIXML\r\n", "#< CLIXML\n"} {
		if hasPrefix(b, line) {
			return len(line)
		}
		if cutOff(b, line) {
			return 0
		}
	}
	const objs, str, obj, end = "<Objs ", `<S S="`, `<Obj S="`, "</Objs>"
	switch {
	case hasPrefix(b, objs):
		gt := bytes.IndexByte(b, '>')
		if gt < 0 {
			if bytes.IndexByte(b, '\n') < 0 { // the host writes the start tag on one line
				return 0
			}
		} else if bytes.Contains(b[:gt], []byte(clixmlNamespace)) {
			c.depth++
			return gt + 1
		}
	case cutOff(b, objs):
		return 0
	case c.depth == 0:
	case hasPrefix(b, end):
		c.depth--
		return len(end)
	case hasPrefix(b, str):
		return clixmlString(b, len(str), out)
	// An object of a stream (progress, information) is dropped: what the user
	// is meant to see of it, Write-Host's text included, is on stdout.
	case hasPrefix(b, obj):
		return clixmlElementEnd(b)
	case cutOff(b, end), cutOff(b, str), cutOff(b, obj):
		return 0
	}
	*out = append(*out, b[0])
	return 1
}

// clixmlString handles <S S="stream">text</S>; name is the offset of the
// stream's name.
func clixmlString(b []byte, name int, out *[]byte) int {
	gt := bytes.IndexByte(b, '>')
	if gt < 0 {
		return 0
	}
	stream, _, _ := strings.Cut(string(b[name:gt]), `"`)
	text, n := "", gt+1
	if b[gt-1] != '/' {
		i := bytes.Index(b[n:], []byte("</S>"))
		if i < 0 {
			return 0
		}
		text, n = unescapeCLIXML(string(b[n:n+i])), n+i+len("</S>")
	}
	switch s := strings.ToUpper(stream); s {
	case "WARNING", "VERBOSE", "DEBUG":
		text = s + ": " + text + "\n"
	}
	*out = append(*out, text...)
	return n
}

// clixmlElementEnd is the length of the <Obj> element at the start of b, the
// nested ones included, or 0 when b ends inside it.
func clixmlElementEnd(b []byte) int {
	depth := 0
	for i := 0; ; {
		j := bytes.IndexByte(b[i:], '<')
		if j < 0 {
			return 0
		}
		i += j
		switch {
		case hasPrefix(b[i:], "</Obj>"):
			i += len("</Obj>")
			if depth--; depth == 0 {
				return i
			}
		case hasPrefix(b[i:], "<Obj ") || hasPrefix(b[i:], "<Obj>"):
			gt := bytes.IndexByte(b[i:], '>')
			if gt < 0 {
				return 0
			}
			if b[i+gt-1] != '/' {
				depth++
			} else if depth == 0 {
				return i + gt + 1
			}
			i += gt + 1
		default:
			i++
		}
	}
}

func hasPrefix(b []byte, s string) bool { return len(b) >= len(s) && string(b[:len(s)]) == s }

// cutOff: b is the start of s and no more.
func cutOff(b []byte, s string) bool { return len(b) < len(s) && s[:len(b)] == string(b) }

// unescapeCLIXML resolves the XML entities and then PowerShell's _xHHHH_
// escapes (UTF-16 units; _x005F_ is the underscore itself).
func unescapeCLIXML(s string) string {
	s = html.UnescapeString(s)
	var sb strings.Builder
	for {
		i := strings.Index(s, "_x")
		if i < 0 {
			sb.WriteString(s)
			return sb.String()
		}
		sb.WriteString(s[:i])
		s = s[i:]
		r, ok := clixmlUnit(s)
		if !ok {
			sb.WriteByte('_')
			s = s[1:]
			continue
		}
		s = s[len("_xHHHH_"):]
		if utf16.IsSurrogate(r) {
			if low, ok := clixmlUnit(s); ok {
				if pair := utf16.DecodeRune(r, low); pair != '\uFFFD' {
					r, s = pair, s[len("_xHHHH_"):]
				}
			}
		}
		sb.WriteRune(r) // a lone surrogate becomes U+FFFD
	}
}

// clixmlUnit reads one _xHHHH_ at the start of s.
func clixmlUnit(s string) (rune, bool) {
	if len(s) < len("_xHHHH_") || s[:2] != "_x" || s[6] != '_' {
		return 0, false
	}
	v, err := strconv.ParseUint(s[2:6], 16, 16)
	return rune(v), err == nil
}
