// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package winfs

import "strings"

// LocalPath reports whether p, by its text alone, names something under a drive letter: an ASCII letter, ':', '\' or '/', and no
// component that is a reserved device name. The same rule as the relay's (server/src/it_support/localpath.py). What kind of drive
// the letter is, is the caller's to ask.
func LocalPath(p string) bool {
	if len(p) < 3 || !(p[0] >= 'a' && p[0] <= 'z' || p[0] >= 'A' && p[0] <= 'Z') || p[1] != ':' || (p[2] != '\\' && p[2] != '/') {
		return false
	}
	for _, c := range strings.Split(strings.ReplaceAll(p[3:], "/", `\`), `\`) {
		if reservedName(c) {
			return false
		}
	}
	return true
}

// reservedName reports whether the component c is a reserved device name: the text before the first dot or colon, trailing
// spaces and dots trimmed, compared without case.
func reservedName(c string) bool {
	if i := strings.IndexAny(c, ".:"); i >= 0 {
		c = c[:i]
	}
	c = strings.Map(func(r rune) rune {
		if r >= 'a' && r <= 'z' {
			return r - 'a' + 'A'
		}
		return r
	}, strings.TrimRight(c, " ."))
	switch c {
	case "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$":
		return true
	}
	if !strings.HasPrefix(c, "COM") && !strings.HasPrefix(c, "LPT") {
		return false
	}
	switch c[3:] {
	case "1", "2", "3", "4", "5", "6", "7", "8", "9", "¹", "²", "³":
		return true
	}
	return false
}
