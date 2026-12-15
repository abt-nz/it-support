// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package svchost

import (
	"os"
	"os/user"
	"runtime"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// helloInfo for the headless build.
func helloInfo() link.HelloInfo {
	h := link.HelloInfo{OS: link.OSInfo{Name: runtime.GOOS, Build: "headless"}}
	h.Hostname, _ = os.Hostname()
	if u, err := user.Current(); err == nil {
		h.User = &link.User{Name: u.Username}
	}
	return h
}

// quickHelloInfo is the hello of a quick-support exe (headless build): the process's own user, and
// elevated when it runs as root.
func quickHelloInfo() link.HelloInfo {
	h := helloInfo()
	elevated := os.Geteuid() == 0
	h.Elevated = &elevated
	return h
}
