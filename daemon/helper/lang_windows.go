// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import "golang.org/x/sys/windows"

// langRussian is the primary language identifier of Russian (LANG_RUSSIAN); the low 10 bits of a LANGID.
const langRussian = 0x19

var procGetUserDefaultUILanguage = windows.NewLazySystemDLL("kernel32.dll").NewProc("GetUserDefaultUILanguage")

// systemUILanguage is the Windows UI language of the account this process runs as ("ru-RU" for any Russian
// sublanguage, "en" for everything else). In quick mode that is the PC user. A service-launched helper runs
// under a duplicate of the service's SYSTEM token, so there it is the SYSTEM account's language (usually the
// Windows install language), NOT the user's: the service resolves the console user's language itself
// (core/svchost) and hands it over with SetUILanguage, which takes precedence over this lookup.
func systemUILanguage() string {
	id, _, _ := procGetUserDefaultUILanguage.Call()
	if id&0x3ff == langRussian {
		return "ru-RU"
	}
	return "en"
}
