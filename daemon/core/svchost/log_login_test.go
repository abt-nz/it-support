// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package svchost

import (
	"context"
	"fmt"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/requests"
)

// loginPlatform is fakePlatform with a user whose login cannot occur by accident in any other text.
type loginPlatform struct{ *fakePlatform }

const (
	trayLogName  = "zq7vkxlogin"
	trayLogLogin = `QZDOM\` + trayLogName
)

func (p loginPlatform) Identity(wts uint32) (requests.Identity, error) {
	id, err := p.fakePlatform.Identity(wts)
	id.Login = trayLogLogin
	return id, err
}

// The service log names the Windows session of a tray host, never the login of its user.
func TestLogOfATrayHostStartHasTheWindowsSessionNotTheLogin(t *testing.T) {
	var mu sync.Mutex
	var lines []string
	logged := func() []string {
		mu.Lock()
		defer mu.Unlock()
		return slices.Clone(lines)
	}
	// registered first, so it runs last: it sees the lines of the shutdown too
	t.Cleanup(func() {
		// the bare name also catches DOMAIN\name, plain or escaped by %q
		for _, s := range logged() {
			if strings.Contains(strings.ToLower(s), trayLogName) {
				t.Errorf("a log line holds the user's login: %q", s)
			}
		}
	})

	pf := &fakePlatform{sessions: []uint32{7}, active: 7}
	rt := requests.New(requests.Config{Up: nopUp{}, PCName: "PC"})
	m := newTrayMgr(loginPlatform{pf}, rt, func(format string, args ...any) {
		mu.Lock()
		defer mu.Unlock()
		lines = append(lines, fmt.Sprintf(format, args...))
	})
	m.tm = trayTimes{hello: 2 * time.Second, minBackoff: 30 * time.Millisecond, maxBackoff: 120 * time.Millisecond,
		healthy: time.Hour, maxPerHour: 4}
	ctx, cancel := context.WithCancel(context.Background())
	m.Start(ctx)
	t.Cleanup(func() { cancel(); m.Stop() })

	waitFor(t, "tray host is up line", func() bool {
		return slices.ContainsFunc(logged(), func(s string) bool {
			return strings.Contains(s, "tray host pid ") && strings.HasSuffix(s, " of session 7 is up")
		})
	})
	// the service did know the login: it is what the tray host is told
	select {
	case f := <-pf.spawned()[0].frames:
		if f["t"] != "tray_config" || f["login"] != trayLogLogin {
			t.Fatalf("first frame %v", f)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("no tray_config")
	}
}
