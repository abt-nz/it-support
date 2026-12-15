// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package helper

import (
	"os"
	"strings"
)

// systemUILanguage is the UI language of the headless (non-Windows) build: the first of LC_ALL, LC_MESSAGES
// and LANG that is set, e.g. "ru_RU.UTF-8". The C and POSIX locales mean no preference.
func systemUILanguage() string {
	for _, name := range []string{"LC_ALL", "LC_MESSAGES", "LANG"} {
		if v := strings.TrimSpace(os.Getenv(name)); v != "" {
			if v == "C" || v == "POSIX" {
				return ""
			}
			return v
		}
	}
	return ""
}
