// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ipc_test

// Contract tests of the tray host pipe, written from PROTOCOL.md "Service <-> tray host pipe" (and §E "Tray
// host"): a fresh 128-bit random name per launch, the SID in the ACL is validated, only the launched PID is
// accepted, and a frame above 64 KiB closes the pipe.

import (
	"context"
	"errors"
	"net"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/ipc"
)

const trayTestSID = "S-1-5-21-1111-2222-3333-1001"

var trayLeafRe = regexp.MustCompile(`tray-(\d+)-([0-9a-f]{32})(?:\.sock)?$`)

func trayLeaf(t *testing.T, name string) (wts string, suffix string) {
	t.Helper()
	// on Windows the name is \\.\pipe\<Product>-tray-<wts>-<hex>; off Windows a unix socket path
	m := trayLeafRe.FindStringSubmatch(filepath.ToSlash(name))
	if m == nil {
		m = trayLeafRe.FindStringSubmatch(name)
	}
	if m == nil {
		t.Fatalf("pipe name %q does not match tray-<wts>-<32 hex>", name)
	}
	return m[1], m[2]
}

func TestTrayPipeNamesAreDistinctAndRandom(t *testing.T) {
	seen := map[string]bool{}
	var names []string
	for i := 0; i < 40; i++ {
		srv, err := ipc.ListenTray(5, trayTestSID)
		if err != nil {
			t.Fatal(err)
		}
		defer srv.Close()
		name := srv.Name()
		wts, suffix := trayLeaf(t, name)
		if wts != "5" {
			t.Fatalf("%q: session %s", name, wts)
		}
		if strings.ToLower(suffix) != suffix || len(suffix) != 32 {
			t.Fatalf("suffix %q", suffix)
		}
		if seen[name] || seen[suffix] {
			t.Fatalf("name or suffix repeated: %q", name)
		}
		seen[name], seen[suffix] = true, true
		names = append(names, name)
	}
	// a different session id is in the name, the suffix is still fresh
	srv, err := ipc.ListenTray(12, trayTestSID)
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	if wts, suffix := trayLeaf(t, srv.Name()); wts != "12" || seen[suffix] {
		t.Fatalf("%q", srv.Name())
	}
	// the suffix is not a counter or a timestamp: no two share a long prefix
	for i := 1; i < len(names); i++ {
		_, a := trayLeaf(t, names[i-1])
		_, b := trayLeaf(t, names[i])
		if a[:16] == b[:16] {
			t.Fatalf("suffixes look sequential: %s %s", a, b)
		}
	}
}

func TestTrayPipeNameIsNotTheHelperPipeName(t *testing.T) {
	h, err := ipc.Listen("s_r2contract")
	if err != nil {
		t.Fatal(err)
	}
	defer h.Close()
	tr, err := ipc.ListenTray(1, trayTestSID)
	if err != nil {
		t.Fatal(err)
	}
	defer tr.Close()
	if tr.Name() == h.Name() || strings.Contains(h.Name(), "tray-") {
		t.Fatalf("%q vs %q", tr.Name(), h.Name())
	}
}

func TestTrayPipeRejectsAnInvalidSID(t *testing.T) {
	for _, sid := range []string{"", "S-1-", "S-1-5", "S-1-5-21-1)(A;;GA;;;WD", "S-1-5-21-1-2-3-1001)(A;;GA;;;WD)", "s-1-5-21-1-2-3",
		"S-1-5-21-1-2-3-1001 ", "D:P(A;;GA;;;WD)", "S-1-5-21-\x00-1", "S-2-5-21-1-2-3", "S-1-5-21-" + strings.Repeat("1", 200),
		"S-1-5-21-1-2-3\n", "S-1-5-21-a-b-c"} {
		srv, err := ipc.ListenTray(1, sid)
		if err == nil {
			srv.Close()
			t.Fatalf("SID %q accepted", sid)
		}
		if srv != nil {
			t.Fatalf("SID %q: a server came back with the error", sid)
		}
	}
	srv, err := ipc.ListenTray(1, trayTestSID)
	if err != nil {
		t.Fatalf("a valid SID refused: %v", err)
	}
	srv.Close()
}

func TestTrayPipeAcceptSessionRejectsAWrongPIDAndKeepsWaiting(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("the peer pid is read with SO_PEERCRED here")
	}
	srv, err := ipc.ListenTray(1, trayTestSID)
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	// the connecting peer is THIS process; the service waits for another pid: refused, and it keeps waiting
	var conns []net.Conn
	for i := 0; i < 3; i++ {
		c, err := net.Dial("unix", srv.Name())
		if err != nil {
			t.Fatal(err)
		}
		conns = append(conns, c)
	}
	defer func() {
		for _, c := range conns {
			c.Close()
		}
	}()
	ctx, cancel := context.WithTimeout(context.Background(), 400*time.Millisecond)
	defer cancel()
	conn, err := srv.AcceptSession(ctx, os.Getpid()+123457, 1)
	if err == nil {
		conn.Close()
		t.Fatal("accepted a peer that is not the launched PID")
	}
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("it must keep waiting until the deadline, got %v", err)
	}
	if srv.Rejected < 1 {
		t.Fatalf("Rejected = %d", srv.Rejected)
	}
	// a rejected peer is closed by the service
	_ = conns[0].SetReadDeadline(time.Now().Add(time.Second))
	buf := make([]byte, 1)
	if _, err := conns[0].Read(buf); err == nil {
		t.Fatal("the rejected connection was left open")
	}
}

func TestTrayPipeAcceptSessionAcceptsTheLaunchedPIDAndClosesTheListener(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("the peer pid is read with SO_PEERCRED here")
	}
	srv2, err := ipc.ListenTray(2, trayTestSID)
	if err != nil {
		t.Fatal(err)
	}
	defer srv2.Close()
	go func() {
		c, err := net.Dial("unix", srv2.Name())
		if err != nil {
			return
		}
		_ = ipc.WriteJSON(c, map[string]any{"t": "tray_hello", "pid": os.Getpid(), "wts_session": 2})
		time.Sleep(300 * time.Millisecond)
		c.Close()
	}()
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	conn, err := srv2.AcceptSession(ctx, os.Getpid(), 2)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	if conn.PID() != os.Getpid() {
		t.Fatalf("pid %d", conn.PID())
	}
	f, err := conn.Recv()
	if err != nil || !strings.Contains(string(f.Payload), `"tray_hello"`) {
		t.Fatalf("%q %v", f.Payload, err)
	}
	// the listener is closed after the accepted client: nobody else can connect to it
	late, err := net.DialTimeout("unix", srv2.Name(), 300*time.Millisecond)
	if err == nil {
		late.Close()
		t.Fatal("the pipe still accepts connections after the client was accepted")
	}
}

func TestTrayPipeAcceptSessionRefusesAnInvalidPID(t *testing.T) {
	srv, err := ipc.ListenTray(1, trayTestSID)
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	for _, pid := range []int{0, -1} {
		if c, err := srv.AcceptSession(ctx, pid, 1); err == nil {
			c.Close()
			t.Fatalf("pid %d accepted", pid)
		}
	}
}

func TestTrayPipeAcceptSessionHonoursCancellation(t *testing.T) {
	srv, err := ipc.ListenTray(1, trayTestSID)
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { _, err := srv.AcceptSession(ctx, os.Getpid(), 1); done <- err }()
	time.Sleep(50 * time.Millisecond)
	cancel()
	select {
	case err := <-done:
		if err == nil {
			t.Fatal("no error after cancel")
		}
	case <-time.After(2 * time.Second):
		t.Fatal("AcceptSession ignored the cancellation")
	}
}

func TestTrayPipeFrameAboveTheLimitIsErrFrameTooLarge(t *testing.T) {
	if ipc.TrayMaxFrame != 64*1024 {
		t.Fatalf("TrayMaxFrame = %d, want 64 KiB", ipc.TrayMaxFrame)
	}
	for _, size := range []int{ipc.TrayMaxFrame, ipc.TrayMaxFrame + 1, 5 * ipc.TrayMaxFrame, 3 << 20} {
		a, b := net.Pipe()
		c := ipc.NewConn(a, 1)
		c.SetMaxFrame(ipc.TrayMaxFrame)
		go func() {
			defer b.Close()
			_ = ipc.WriteJSON(b, map[string]any{"t": "small"})
			_ = ipc.WriteJSON(b, map[string]any{"t": "big", "x": strings.Repeat("y", size)})
		}()
		if f, err := c.Recv(); err != nil || f.Kind != ipc.KindJSON {
			t.Fatalf("size %d: small frame: %v", size, err)
		}
		_, err := c.Recv()
		// a JSON body of `size` bytes plus its envelope is always above the limit
		if !errors.Is(err, ipc.ErrFrameTooLarge) {
			t.Fatalf("size %d: got %v, want ErrFrameTooLarge", size, err)
		}
		a.Close()
	}
}

func TestTrayPipeFrameJustUnderTheLimitPasses(t *testing.T) {
	a, b := net.Pipe()
	defer a.Close()
	c := ipc.NewConn(a, 1)
	c.SetMaxFrame(ipc.TrayMaxFrame)
	body := strings.Repeat("z", ipc.TrayMaxFrame-100)
	go func() {
		defer b.Close()
		_ = ipc.WriteJSON(b, map[string]any{"x": body})
	}()
	f, err := c.Recv()
	if err != nil || f.Kind != ipc.KindJSON || !strings.Contains(string(f.Payload), body) {
		t.Fatalf("a frame under the limit was refused: %v", err)
	}
}

func TestTrayPipeLimitDoesNotApplyBeforeSetMaxFrame(t *testing.T) {
	// the helper pipe keeps its own much larger limit: the 64 KiB rule is the tray host's, set per connection
	a, b := net.Pipe()
	defer a.Close()
	c := ipc.NewConn(a, 1)
	go func() {
		defer b.Close()
		_ = ipc.WriteJSON(b, map[string]any{"x": strings.Repeat("y", 200<<10)})
	}()
	if _, err := c.Recv(); err != nil {
		t.Fatalf("the default limit changed: %v", err)
	}
}

func TestTrayPipeZeroLengthAndGarbageFramesAreFramingErrors(t *testing.T) {
	a, b := net.Pipe()
	defer a.Close()
	c := ipc.NewConn(a, 1)
	c.SetMaxFrame(ipc.TrayMaxFrame)
	go func() {
		defer b.Close()
		_, _ = b.Write([]byte{0, 0, 0, 0})
	}()
	if _, err := c.Recv(); !errors.Is(err, ipc.ErrFrame) {
		t.Fatalf("zero-length frame: %v", err)
	}
	a2, b2 := net.Pipe()
	defer a2.Close()
	c2 := ipc.NewConn(a2, 1)
	c2.SetMaxFrame(ipc.TrayMaxFrame)
	go func() {
		defer b2.Close()
		_, _ = b2.Write([]byte{0xff, 0xff, 0xff, 0xff})
	}()
	if _, err := c2.Recv(); !errors.Is(err, ipc.ErrFrameTooLarge) {
		t.Fatalf("a 4 GiB length: %v", err)
	}
}

func TestTrayPipeSocketIsPrivateOffWindows(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Windows pipes carry an ACL, not file modes")
	}
	srv, err := ipc.ListenTray(9, trayTestSID)
	if err != nil {
		t.Fatal(err)
	}
	name := srv.Name()
	st, err := os.Stat(filepath.Dir(name))
	if err != nil {
		t.Fatal(err)
	}
	if st.Mode().Perm()&0o077 != 0 {
		t.Fatalf("the socket directory is %v: other users can reach the pipe", st.Mode().Perm())
	}
	srv.Close()
	if _, err := os.Stat(name); err == nil {
		t.Fatalf("socket %s left behind after Close", name)
	}
}
