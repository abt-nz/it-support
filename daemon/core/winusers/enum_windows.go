// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package winusers

import (
	"errors"
	"fmt"
	"unsafe"

	"golang.org/x/sys/windows"
)

var (
	modWtsapi32              = windows.NewLazySystemDLL("wtsapi32.dll")
	procWTSQuerySessionInfoW = modWtsapi32.NewProc("WTSQuerySessionInformationW")
)

// WTS_INFO_CLASS values used here.
const (
	wtsUserName      = 5
	wtsDomainName    = 7
	wtsSessionInfoEx = 25
)

// wtsInfoExHead is the head of WTSINFOEXW (Level, then WTSINFOEX_LEVEL1_W: SessionId, SessionState, SessionFlags):
// all that is read of it.
type wtsInfoExHead struct {
	Level        uint32
	SessionID    uint32
	SessionState int32
	SessionFlags int32
}

// WTSINFOEX_LEVEL1 SessionFlags.
const (
	wtsSessionStateLock   = 0x0
	wtsSessionStateUnlock = 0x1
)

// buildInvertsLock: Windows 7 / Server 2008 R2 (build below 9200) report the lock flag inverted (documented quirk
// of WTSSessionInfoEx).
func buildInvertsLock() bool {
	return windows.RtlGetVersion().BuildNumber < 9200
}

// SessionLocked reports whether Windows session wts shows the lock screen (WTSSessionInfoEx; false when it cannot
// be told).
func SessionLocked(wts uint32) bool {
	var buf *byte
	var n uint32
	r, _, _ := procWTSQuerySessionInfoW.Call(0, uintptr(wts), wtsSessionInfoEx, uintptr(unsafe.Pointer(&buf)), uintptr(unsafe.Pointer(&n)))
	if r == 0 || buf == nil {
		return false
	}
	defer windows.WTSFreeMemory(uintptr(unsafe.Pointer(buf)))
	if n < uint32(unsafe.Sizeof(wtsInfoExHead{})) {
		return false
	}
	head := (*wtsInfoExHead)(unsafe.Pointer(buf))
	if head.Level != 1 {
		return false
	}
	flags := head.SessionFlags
	if buildInvertsLock() {
		switch flags {
		case wtsSessionStateLock:
			flags = wtsSessionStateUnlock
		case wtsSessionStateUnlock:
			flags = wtsSessionStateLock
		}
	}
	return flags == wtsSessionStateLock
}

// List enumerates the Windows sessions that have a user: every session id other than 0 in state WTSActive or
// WTSDisconnected whose WTSQueryUserToken succeeds (others, WTSConnected among them, are skipped). Sorted by
// session id.
func List() []User {
	var infos *windows.WTS_SESSION_INFO
	var n uint32
	if err := windows.WTSEnumerateSessions(0, 0, 1, &infos, &n); err != nil {
		return nil
	}
	defer windows.WTSFreeMemory(uintptr(unsafe.Pointer(infos)))
	console := windows.WTSGetActiveConsoleSessionId()
	var out []User
	for _, s := range unsafe.Slice(infos, n) {
		if s.SessionID == 0 || s.SessionID == 0xFFFFFFFF {
			continue
		}
		var state string
		switch s.State {
		case windows.WTSActive:
			state = StateActive
		case windows.WTSDisconnected:
			state = StateDisconnected
		default:
			continue
		}
		sid, login, err := Identity(s.SessionID)
		if err != nil {
			continue
		}
		out = append(out, User{WinSession: s.SessionID, SID: sid, Login: login, State: state, Console: s.SessionID == console,
			Locked: state == StateActive && SessionLocked(s.SessionID)})
	}
	return Canonical(out)
}

// Identity resolves the SID (WTSQueryUserToken + token user) and DOMAIN\user (WTSQuerySessionInformation) of
// the session's user; the login is a bare name when there is no domain, capped at MaxLoginRunes.
func Identity(wts uint32) (sid, login string, err error) {
	var tok windows.Token
	if err := windows.WTSQueryUserToken(wts, &tok); err != nil {
		return "", "", fmt.Errorf("WTSQueryUserToken(%d): %w", wts, err)
	}
	defer tok.Close()
	tu, err := tok.GetTokenUser()
	if err != nil {
		return "", "", err
	}
	sid = tu.User.Sid.String()
	if !ValidSID(sid) {
		return "", "", fmt.Errorf("unexpected SID %q", sid)
	}
	user := wtsString(wts, wtsUserName)
	domain := wtsString(wts, wtsDomainName)
	if user == "" {
		if acct, dom, _, err := tu.User.Sid.LookupAccount(""); err == nil {
			user, domain = acct, dom
		}
	}
	login = user
	if domain != "" {
		login = domain + `\` + user
	}
	if runes := []rune(login); len(runes) > MaxLoginRunes {
		login = string(runes[:MaxLoginRunes])
	}
	return sid, login, nil
}

// TokenSID is the user SID of a token (a WTSQueryUserToken result).
func TokenSID(tok windows.Token) (string, error) {
	tu, err := tok.GetTokenUser()
	if err != nil {
		return "", err
	}
	return tu.User.Sid.String(), nil
}

// SessionSID is the SID of the user logged on to Windows session wts; "" with no error when nobody is
// (ERROR_NO_TOKEN). Any other failure is an error: the caller fails closed.
func SessionSID(wts uint32) (string, error) {
	var tok windows.Token
	if err := windows.WTSQueryUserToken(wts, &tok); err != nil {
		if errors.Is(err, windows.ERROR_NO_TOKEN) {
			return "", nil
		}
		return "", fmt.Errorf("WTSQueryUserToken(%d): %w", wts, err)
	}
	defer tok.Close()
	return TokenSID(tok)
}

func wtsString(wts uint32, class uint32) string {
	var buf *uint16
	var n uint32
	r, _, _ := procWTSQuerySessionInfoW.Call(0, uintptr(wts), uintptr(class), uintptr(unsafe.Pointer(&buf)), uintptr(unsafe.Pointer(&n)))
	if r == 0 || buf == nil {
		return ""
	}
	defer windows.WTSFreeMemory(uintptr(unsafe.Pointer(buf)))
	return windows.UTF16PtrToString(buf)
}
