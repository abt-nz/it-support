// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package svchost

import (
	"encoding/json"
	"net"
	"os"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/ipc"
)

// dialManually connects to the pipe of a silent fake process and returns the conn.
func dialManually(t *testing.T, p *ctProc) net.Conn {
	t.Helper()
	var c net.Conn
	var err error
	for i := 0; i < 100; i++ {
		if c, err = net.Dial("unix", p.pipe); err == nil {
			p.mu.Lock()
			p.conn = c
			p.mu.Unlock()
			return c
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatal(err)
	return nil
}

func readConfig(t *testing.T, c net.Conn) map[string]any {
	t.Helper()
	_ = c.SetReadDeadline(time.Now().Add(3 * time.Second))
	fr, err := ipc.ReadFrame(c)
	if err != nil {
		t.Fatal(err)
	}
	m := map[string]any{}
	if err := json.Unmarshal(fr.Payload, &m); err != nil || m["t"] != "tray_config" {
		t.Fatalf("frame %q %v", fr.Payload, err)
	}
	return m
}

func TestHelloNameIsValidatedByTheServiceAndReportedInTheConfig(t *testing.T) {
	for name, tc := range map[string]struct {
		hello string
		want  any
	}{
		"valid":   {`"  Ann Lee "`, "Ann Lee"},
		"null":    {`null`, nil},
		"control": {`"A\u0007B"`, nil},
		"long":    {`"` + strings.Repeat("x", 500) + `"`, nil},
	} {
		t.Run(name, func(t *testing.T) {
			pf := newCtPlatform(1, 1)
			pf.silent = true
			ctMgr(t, pf, ctFast, true)
			ctEventually(t, "spawn", func() bool { return len(pf.all()) >= 1 })
			p := pf.all()[0]
			c := dialManually(t, p)
			defer c.Close()
			raw := []byte(`{"t":"tray_hello","pid":` + strconv.Itoa(os.Getpid()) + `,"wts_session":1,"full_name":` + tc.hello + `}`)
			if err := ipc.WriteJSON(c, rawJSON(raw)); err != nil {
				t.Fatal(err)
			}
			if got := readConfig(t, c)["full_name"]; got != tc.want {
				t.Fatalf("full_name %v, want %v", got, tc.want)
			}
		})
	}
}

func TestOversizedTrayFrameTerminatesTheHostAndItIsRespawned(t *testing.T) {
	pf := newCtPlatform(1, 1)
	pf.silent = true
	m, rt := ctMgr(t, pf, ctFast, true)
	ctEventually(t, "spawn", func() bool { return len(pf.all()) >= 1 })
	p := pf.all()[0]
	c := dialManually(t, p)
	defer c.Close()
	if err := ipc.WriteJSON(c, rawJSON([]byte(`{"t":"tray_hello","pid":`+strconv.Itoa(os.Getpid())+`,"wts_session":1,"full_name":null}`))); err != nil {
		t.Fatal(err)
	}
	readConfig(t, c)
	id, _ := pf.Identity(1)
	ctEventually(t, "registered", func() bool { return rt.Hosts(id.SID) == 1 })
	// 70 KiB in one frame: the service closes the pipe, kills the process and respawns it with backoff
	big := `{"t":"chat_send","cmid":"x","text":"` + strings.Repeat("a", ipc.TrayMaxFrame+10) + `"}`
	go func() { _ = ipc.WriteJSON(c, rawJSON([]byte(big))) }()
	ctEventually(t, "host killed", p.isKilled)
	ctEventually(t, "unregistered", func() bool { return rt.Hosts(id.SID) == 0 && m.hostFor(1) == nil })
	ctEventually(t, "respawn", func() bool { return len(pf.all()) >= 2 })
}

type rawJSON []byte

func (r rawJSON) MarshalJSON() ([]byte, error) { return r, nil }
