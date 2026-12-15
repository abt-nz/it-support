// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ipc

import (
	"bytes"
	"context"
	"errors"
	"net"
	"os"
	"regexp"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/brand"
	"github.com/abt-nz/it-support/daemon/helper"
)

func TestFrameRoundTripWithHelperCodec(t *testing.T) {
	var buf bytes.Buffer
	// the helper's own writer must be readable by the service's reader
	if err := helper.WriteJSON(&buf, map[string]any{"t": "indicator_state", "shown": true}); err != nil {
		t.Fatal(err)
	}
	tile := make([]byte, 24)
	tile[0] = KindTile
	if err := helper.WriteBinary(&buf, tile); err != nil {
		t.Fatal(err)
	}
	f, err := ReadFrame(&buf)
	if err != nil || f.Kind != KindJSON || string(f.Payload) != `{"shown":true,"t":"indicator_state"}` {
		t.Fatalf("json frame %q %v", f.Payload, err)
	}
	f, err = ReadFrame(&buf)
	if err != nil || f.Kind != KindTile || len(f.Payload) != 24 {
		t.Fatalf("tile frame %v %v", f, err)
	}
	// and the other way
	buf.Reset()
	if err := WriteJSON(&buf, map[string]any{"t": "stream_stop"}); err != nil {
		t.Fatal(err)
	}
	kind, payload, err := helper.ReadFrame(&buf)
	if err != nil || kind != 0 || string(payload) != `{"t":"stream_stop"}` {
		t.Fatalf("helper read %d %q %v", kind, payload, err)
	}
}

func TestReadFrameRejectsGarbage(t *testing.T) {
	for _, raw := range [][]byte{{0, 0, 0, 0}, {0xff, 0, 0, 0, 1}, {0, 0, 0, 1, 0x07}} {
		if _, err := ReadFrame(bytes.NewReader(raw)); err == nil {
			t.Fatalf("accepted %x", raw)
		}
	}
	if err := WriteBinary(&bytes.Buffer{}, []byte{0x05}); err == nil {
		t.Fatal("WriteBinary accepted a non-§B frame")
	}
}

func TestValidSessionID(t *testing.T) {
	for _, ok := range []string{"s_0123456789abcdef0123", "abc-DEF_9"} {
		if !ValidSessionID(ok) {
			t.Fatalf("refused %q", ok)
		}
	}
	for _, bad := range []string{"", "a/b", `a\b`, "..", "a b", string(make([]byte, 65))} {
		if ValidSessionID(bad) {
			t.Fatalf("accepted %q", bad)
		}
	}
}

func TestAcceptOnlyLaunchedPID(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("SO_PEERCRED path")
	}
	srv, err := Listen("s_test")
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	// The peer is THIS process; waiting for any other pid must refuse it.
	c1, err := net.Dial("unix", srv.Name())
	if err != nil {
		t.Fatal(err)
	}
	defer c1.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 300*time.Millisecond)
	defer cancel()
	if _, err := srv.Accept(ctx, os.Getpid()+100000); err == nil {
		t.Fatal("accepted a peer with the wrong pid")
	}
	if srv.Rejected != 1 {
		t.Fatalf("rejected = %d", srv.Rejected)
	}

	srv2, err := Listen("s_test2")
	if err != nil {
		t.Fatal(err)
	}
	defer srv2.Close()
	go func() {
		c, err := net.Dial("unix", srv2.Name())
		if err == nil {
			_ = WriteJSON(c, map[string]any{"t": "hello"})
			time.Sleep(200 * time.Millisecond)
			c.Close()
		}
	}()
	ctx2, cancel2 := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel2()
	conn, err := srv2.Accept(ctx2, os.Getpid())
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	f, err := conn.Recv()
	if err != nil || string(f.Payload) != `{"t":"hello"}` {
		t.Fatalf("recv %q %v", f.Payload, err)
	}
	if st, err := os.Stat(srv2.Name()); err == nil && st.Mode()&os.ModeSocket == 0 {
		t.Fatal("not a socket")
	}
}

var trayNameRe = regexp.MustCompile(`tray-7-[0-9a-f]{32}(\.sock)?$`)

func TestTrayPipeNameIsRandomPerLaunch(t *testing.T) {
	// PROTOCOL.md: \\.\pipe\<ProductName>-tray-<wts_session_id>-<32 lowercase hex, fresh per launch>
	const sid = "S-1-5-21-1-2-3-1001"
	seen := map[string]bool{}
	for i := 0; i < 5; i++ {
		srv, err := ListenTray(7, sid)
		if err != nil {
			t.Fatal(err)
		}
		n := srv.Name()
		srv.Close()
		if !strings.Contains(n, brand.PipePrefix()+"tray-7-") || !trayNameRe.MatchString(n) {
			t.Fatalf("pipe name %q", n)
		}
		leaf := n[strings.LastIndex(n, "tray-7-"):]
		if seen[leaf] {
			t.Fatalf("name %q repeated", leaf)
		}
		seen[leaf] = true
	}
}

func TestListenTrayRefusesABadSID(t *testing.T) {
	for _, bad := range []string{"", "S-1-", "S-2-5-18", "S-1-5-x", "S-1-5-18)(A;;GA;;;WD", "S-1-5-18 ", "S-1-" + strings.Repeat("1", 181)} {
		if srv, err := ListenTray(1, bad); err == nil {
			srv.Close()
			t.Fatalf("SID %q went into the ACL", bad)
		}
	}
	for _, good := range []string{"S-1-5-18", "S-1-5-21-111-222-333-1001"} {
		srv, err := ListenTray(1, good)
		if err != nil {
			t.Fatalf("%s: %v", good, err)
		}
		srv.Close()
	}
}

func TestAcceptSessionRejectsAWrongPID(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("SO_PEERCRED path")
	}
	srv, err := ListenTray(3, "S-1-5-21-1-2-3-1001")
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	c1, err := net.Dial("unix", srv.Name())
	if err != nil {
		t.Fatal(err)
	}
	defer c1.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 300*time.Millisecond)
	defer cancel()
	if _, err := srv.AcceptSession(ctx, os.Getpid()+100000, 3); err == nil {
		t.Fatal("accepted a peer with the wrong pid")
	}
	if srv.Rejected != 1 {
		t.Fatalf("rejected = %d", srv.Rejected)
	}
	// the right pid (this process) is accepted
	srv2, err := ListenTray(3, "S-1-5-21-1-2-3-1001")
	if err != nil {
		t.Fatal(err)
	}
	defer srv2.Close()
	go func() {
		if c, err := net.Dial("unix", srv2.Name()); err == nil {
			time.Sleep(200 * time.Millisecond)
			c.Close()
		}
	}()
	ctx2, cancel2 := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel2()
	conn, err := srv2.AcceptSession(ctx2, os.Getpid(), 3)
	if err != nil {
		t.Fatal(err)
	}
	conn.Close()
}

func TestTrayMaxFrame(t *testing.T) {
	if TrayMaxFrame != 64<<10 {
		t.Fatalf("TrayMaxFrame = %d", TrayMaxFrame)
	}
	a, b := net.Pipe()
	defer a.Close()
	defer b.Close()
	c := NewConn(a, 1)
	c.SetMaxFrame(TrayMaxFrame)
	go func() {
		_ = WriteJSON(b, map[string]any{"t": "ok"})
		_ = WriteJSON(b, map[string]any{"t": "big", "x": strings.Repeat("y", TrayMaxFrame)})
	}()
	if f, err := c.Recv(); err != nil || f.Kind != KindJSON {
		t.Fatalf("small frame: %v", err)
	}
	if _, err := c.Recv(); !errors.Is(err, ErrFrameTooLarge) {
		t.Fatalf("a frame above the limit gave %v", err)
	}
	// the helper pipe keeps its own, larger limit
	var buf bytes.Buffer
	_ = WriteJSON(&buf, map[string]any{"x": strings.Repeat("y", TrayMaxFrame)})
	if _, err := ReadFrame(&buf); err != nil {
		t.Fatalf("the default limit changed: %v", err)
	}
}
