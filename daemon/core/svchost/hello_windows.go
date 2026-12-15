// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package svchost

import (
	"fmt"
	"os"
	"os/user"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/ops"
	"golang.org/x/sys/windows"
)

// helloInfo describes the PC for the §A hello: hostname, Windows version and
// the user logged on to the active session (nil when nobody is). Monitors
// are reported by the helper during a session.
func helloInfo() link.HelloInfo {
	h := hostOSInfo()
	if sid, ok := ops.ActiveSessionID(); ok {
		var tok windows.Token
		if windows.WTSQueryUserToken(sid, &tok) == nil {
			if tu, err := tok.GetTokenUser(); err == nil {
				if acct, _, _, err := tu.User.Sid.LookupAccount(""); err == nil && acct != "" {
					h.User = &link.User{Name: acct}
				}
			}
			_ = tok.Close()
		}
	}
	return h
}

func hostOSInfo() link.HelloInfo {
	h := link.HelloInfo{}
	h.Hostname, _ = os.Hostname()
	v := windows.RtlGetVersion()
	h.OS = link.OSInfo{Name: "windows", Build: fmt.Sprintf("%d.%d.%d", v.MajorVersion, v.MinorVersion, v.BuildNumber)}
	return h
}

// quickHelloInfo is the hello of a quick-support exe: there is no service and no WTS session to query, the
// exe runs in the user's own session, so the user is the process's own account (os/user), and hello.elevated
// says whether the user started it with an administrator token (reported to the operator, never blocked).
func quickHelloInfo() link.HelloInfo {
	h := hostOSInfo()
	if u, err := user.Current(); err == nil && u.Username != "" {
		h.User = &link.User{Name: u.Username}
	}
	elevated := windows.GetCurrentProcessToken().IsElevated()
	h.Elevated = &elevated
	return h
}
