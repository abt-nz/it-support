// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package svchost

import (
	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/registry"
)

// userUILanguage is the Windows UI language of the user logged on to the console session winSession ("ru-RU"),
// or "" when it cannot be told (nobody logged on, no per-user preference stored). It is resolved here, in the
// service, because the helper runs under a duplicate of the SERVICE's SYSTEM token and would see SYSTEM's
// language. The user token (WTSQueryUserToken, allowed for a service running as SYSTEM) gives the user's SID;
// the user's hive is loaded under HKEY_USERS\<sid> while they are logged on. Order: the display language the
// user chose (Control Panel\Desktop\PreferredUILanguages), then the one Windows cached for the user
// (Control Panel\Desktop\MuiCached\MachinePreferredUILanguages). "" falls back to the helper's own lookup, which is
// the machine default for a user who never changed it.
func userUILanguage(winSession uint32) string {
	var tok windows.Token
	if err := windows.WTSQueryUserToken(winSession, &tok); err != nil {
		return ""
	}
	defer tok.Close()
	u, err := tok.GetTokenUser()
	if err != nil {
		return ""
	}
	sid := u.User.Sid.String()
	if lang := readLanguages(sid+`\Control Panel\Desktop`, "PreferredUILanguages"); lang != "" {
		return lang
	}
	return readLanguages(sid+`\Control Panel\Desktop\MuiCached`, "MachinePreferredUILanguages")
}

func readLanguages(path, name string) string {
	k, err := registry.OpenKey(registry.USERS, path, registry.QUERY_VALUE)
	if err != nil {
		return ""
	}
	defer k.Close()
	vals, _, err := k.GetStringsValue(name)
	if err != nil {
		return ""
	}
	return firstLanguage(vals)
}
