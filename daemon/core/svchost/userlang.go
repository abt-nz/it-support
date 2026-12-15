// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package svchost

import "strings"

// firstLanguage is the first non-empty entry of a registry multi-string of language tags ("ru-RU", "en-US", ...),
// or "" when there is none. A tag that does not look like one (control characters, spaces, more than 35 bytes) is
// skipped: the value ends up on the helper's command line.
func firstLanguage(entries []string) string {
	for _, e := range entries {
		e = strings.TrimSpace(e)
		if e != "" && validLanguageTag(e) {
			return e
		}
	}
	return ""
}

func validLanguageTag(s string) bool {
	if len(s) > 35 {
		return false
	}
	for _, r := range s {
		switch {
		case r >= 'a' && r <= 'z', r >= 'A' && r <= 'Z', r >= '0' && r <= '9', r == '-', r == '_':
		default:
			return false
		}
	}
	return true
}
