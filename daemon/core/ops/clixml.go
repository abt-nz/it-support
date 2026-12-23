// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"bytes"
	"html"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"unicode/utf16"
)

const (
	clixmlNamespace = "http://schemas.microsoft.com/powershell/2004/04"
	// clixmlMaxHeld is how much of an unfinished element is kept for the next
	// piece; a longer one is passed on as it is. An <Obj> record is not held:
	// it is dropped as it arrives, however long.
	clixmlMaxHeld = 64 << 10
	// clixmlMaxTail is how much is kept of what follows the last tag of such a
	// record: it may be the start of another writer's line.
	clixmlMaxTail = 16 << 10
	// clixmlStartTag is the start tag of a block, as PowerShell writes it.
	clixmlStartTag = `<Objs Version="1.1.0.1" xmlns="` + clixmlNamespace + `">`
)

// clixmlTopLevel starts what is never inside a record: only the elements of a
// stream itself have the S attribute.
var clixmlTopLevel = []string{`<S S="`, `<Obj S="`, "<Objs ", "</Objs>", "#< CLIXML"}

// clixmlTag is a whole tag as PowerShell writes one: the names are those of its
// serializer (MS-PSRP). Another writer's '>' after a tag cut short (an arrow in
// an error message) does not make one, nor does its <init> or <html>.
var clixmlTag = regexp.MustCompile(`^</?(?:Objs|Obj|Ref|TN|TNRef|T|ToString|Props|MS|LST|IE|QUE|STK|DCT|En|` +
	`S|C|B|DT|TS|By|SB|U16|I16|U32|I32|U64|I64|Sg|Db|D|BA|G|URI|Nil|Version|XD|SBK|SS|` +
	`PR|AV|AI|PI|PC|SR|SD)( [A-Za-z]+="[^"<>\r\n]*")*( ?/)?>$`)

// clixmlText turns the CLIXML that PowerShell writes on a redirected stderr
// into plain text, piece by piece. What is not CLIXML passes unchanged, also
// between the elements (a native program writes to the same handle).
//
// An object of a stream (progress, information) is dropped: what the user is
// meant to see of it, Write-Host's text included, is on stdout.
//
// PowerShell writes the XML in slabs cut anywhere, and what others write to the
// handle lands between them, inside an element too. Its strings escape CR and
// LF, so a line that ends inside an element is another writer's: it goes out,
// and the element goes on.
type clixmlText struct {
	depth  int    // open <Objs> elements
	record bool   // inside an <Obj> record that is being dropped
	objs   int    // open <Obj> elements of that record; 0 in its start tag
	torn   bool   // a line landed in the record: its tags cannot be counted
	seen   int    // bytes of held that are scanned, in a record
	open   int    // where in held the record's unfinished tag starts, or -1
	held   []byte // an unfinished token
}

// convert returns the text of p and what was held before; with final no text
// stays held. A record that is cut off gives none, and stays open for a later
// piece or up to the next element of a stream (a child PowerShell was killed).
func (c *clixmlText) convert(p []byte, final bool) []byte {
	b := append(c.held, p...)
	c.held = nil
	var out []byte
	for len(b) > 0 {
		if c.record {
			n := c.dropRecord(b, &out)
			if c.record { // what follows the last tag is left
				from := max(n, len(b)-clixmlMaxTail)
				// Not copied: appending to it then costs no more than what is added.
				c.held, c.seen, c.open = b[from:], c.seen-from, max(-1, c.open-from)
				c.seen = max(0, c.seen)
				break
			}
			b = b[n:]
			continue
		}
		i := bytes.IndexAny(b, "<#")
		if i < 0 {
			return append(out, b...)
		}
		out, b = append(out, b[:i]...), b[i:]
		n := c.token(b, &out)
		if n == 0 { // unfinished
			// The start of a record's tag at the very end: no text either.
			if final && c.depth > 0 && cutOff(b, `<Obj S="`) && hasPrefix(b, "<Obj ") {
				c.held = append([]byte(nil), b...)
				break
			}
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
		if n := clixmlBrokenStart(b, out); n >= 0 {
			if n > 0 {
				c.depth++
			}
			return n
		}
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
		return clixmlString(b, out)
	case hasPrefix(b, obj):
		c.record, c.objs, c.torn, c.seen, c.open = true, 0, false, 0, 0
		return len(obj)
	case cutOff(b, end), cutOff(b, str), cutOff(b, obj):
		return 0
	}
	*out = append(*out, b[0])
	return 1
}

// clixmlBrokenStart handles another writer's line inside the start tag of a
// block: it emits the line, and the tag around it counts as whole. It returns
// the bytes used, 0 while that cannot be told, or -1 when b is not such a tag.
func clixmlBrokenStart(b []byte, out *[]byte) int {
	if hasPrefix(b, clixmlStartTag) || cutOff(b, clixmlStartTag) {
		return -1
	}
	p := 0 // how much of b reads as the tag does
	for p < len(b) && b[p] == clixmlStartTag[p] {
		p++
	}
	if bytes.IndexByte(b[p:], '\n') < 0 {
		return 0
	}
	last, wait := b[bytes.LastIndexByte(b, '\n')+1:], false
	// The line may begin as the tag goes on: try the earlier cuts too.
	for q := p; q >= len("<Objs "); q-- {
		rest := clixmlStartTag[q:]
		if k := bytes.Index(b[q:], []byte("\n"+rest)); k >= 0 {
			*out = append(*out, b[q:q+k+1]...)
			return q + k + 1 + len(rest)
		}
		wait = wait || cutOff(last, rest)
	}
	if wait {
		return 0
	}
	return -1
}

// clixmlString handles <S S="stream">text</S>. Of another writer's line inside
// it, it emits the line and moves what precedes the line up to what follows.
func clixmlString(b []byte, out *[]byte) int {
	const name, end = len(`<S S="`), "</S>"
	gt := bytes.IndexByte(b, '>')
	// whole: the first '>' ends the start tag, and no other writer's text
	whole := gt >= 0 && clixmlTag.Match(b[:gt+1])
	closed := whole && b[gt-1] == '/'
	endAt := bytes.Index(b, []byte(end))
	limit := endAt
	if limit < 0 {
		limit = len(b)
	}
	if closed {
		limit = min(limit, gt)
	}
	if nl := bytes.IndexByte(b[:limit], '\n'); nl >= 0 {
		from := name // after the start tag, or what is known of it
		if whole && gt < nl {
			from = gt + 1
		}
		*out = append(*out, b[from:nl+1]...)
		n := nl + 1 - from
		copy(b[n:], b[:from])
		return n
	}
	// A start tag that is not whole has a line in it that has not ended yet.
	if gt < 0 || !whole && endAt < 0 {
		return 0
	}
	stream, _, _ := strings.Cut(string(b[name:gt]), `"`)
	text, n := "", gt+1
	if !closed {
		// The text has no '<': what starts there is the end tag, or what
		// follows an end tag that a line has broken.
		i := bytes.IndexByte(b[n:], '<')
		// Without an end tag, anything else is in a line not ended yet.
		if i < 0 || cutOff(b[n+i:], end) || endAt < 0 && !startsTopLevel(b[n+i:]) {
			return 0
		}
		text, n = unescapeCLIXML(string(b[n:n+i])), n+i
		if hasPrefix(b[n:], end) {
			n += len(end)
		}
	}
	switch s := strings.ToUpper(stream); s {
	case "WARNING", "VERBOSE", "DEBUG":
		text = s + ": " + text + "\n"
	}
	*out = append(*out, text...)
	return n
}

// dropRecord consumes the <Obj> record being dropped, the nested elements
// included, from after `<Obj S="` or from where the last piece ended, appends to
// out the lines of other writers found there and returns the bytes used: up to
// the end of the record or to the next element of a stream, or else up to the
// last tag or line.
func (c *clixmlText) dropRecord(b []byte, out *[]byte) int {
	used, open := 0, c.open // the last tag or line ends; the tag after it starts
	for i := c.seen; i < len(b); i++ {
		switch b[i] {
		case '\n':
			*out = append(*out, b[used:i+1]...)
			used, open = i+1, -1
			c.torn, c.objs = true, max(c.objs, 1)
		case '<', '#':
			for _, s := range clixmlTopLevel {
				if hasPrefix(b[i:], s) {
					c.record = false
					return i
				}
				if cutOff(b[i:], s) {
					c.seen, c.open = i, open
					return used
				}
			}
			if b[i] == '<' {
				open = i
			}
		case '>':
			if open < 0 {
				continue // no tag: another writer's text
			}
			tag, closed := string(b[open:i+1]), i > 0 && b[i-1] == '/'
			if c.objs == 0 {
				tag = `<Obj S="` + tag // consumed by token
			}
			if !clixmlTag.MatchString(tag) {
				open = -1 // a tag has one '>', at its end
				continue
			}
			used, open = i+1, -1
			switch {
			case c.torn: // the record ends at the next element of a stream
			case c.objs == 0: // its start tag
				if closed {
					c.record = false
					return used
				}
				c.objs = 1
			case tag == "</Obj>":
				if c.objs--; c.objs == 0 {
					c.record = false
					return used
				}
			case (strings.HasPrefix(tag, "<Obj ") || tag == "<Obj>") && !closed:
				c.objs++
			}
		}
	}
	c.seen, c.open = len(b), open
	return used
}

// startsTopLevel: b starts with what is never inside a record or a string.
func startsTopLevel(b []byte) bool {
	return slices.ContainsFunc(clixmlTopLevel, func(s string) bool { return hasPrefix(b, s) })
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
