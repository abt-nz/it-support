// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package ipc_test

// A long $TMPDIR must not break the unix socket stub: the socket path has to fit sun_path (107 usable bytes
// on linux, 103 on darwin/BSD), falling back to /tmp when it would not.

import (
	"net"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/abt-nz/it-support/daemon/core/ipc"
)

func sockPathLimit() int {
	if runtime.GOOS == "linux" {
		return 107
	}
	return 103
}

// longTmpdir creates an existing directory of at least 60 characters and points TMPDIR at it.
func longTmpdir(t *testing.T) string {
	t.Helper()
	base, err := os.MkdirTemp("/tmp", "ipclong")
	if err != nil {
		t.Skipf("no /tmp: %v", err)
	}
	t.Cleanup(func() { _ = os.RemoveAll(base) })
	dir := filepath.Join(base, strings.Repeat("d", 40), "tmp")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	if len(dir) < 60 {
		t.Fatalf("test dir too short: %d", len(dir))
	}
	t.Setenv("TMPDIR", dir)
	return dir
}

func checkReachable(t *testing.T, srv *ipc.Server, tmpdir string) {
	t.Helper()
	name := srv.Name()
	if n := len(name); n > sockPathLimit() {
		t.Fatalf("socket path %d bytes exceeds %d: %q", n, sockPathLimit(), name)
	}
	if st, err := os.Stat(filepath.Dir(name)); err != nil || st.Mode().Perm() != 0o700 {
		t.Fatalf("socket dir %q: %v %v", filepath.Dir(name), st, err)
	}
	c, err := net.Dial("unix", name)
	if err != nil {
		t.Fatalf("dial %q: %v", name, err)
	}
	_ = c.Close()
}

func TestListenWithLongTmpdir(t *testing.T) {
	tmp := longTmpdir(t)
	srv, err := ipc.Listen("s_0123456789abcdef0123456789abcdef0123456789abcdef")
	if err != nil {
		t.Fatalf("Listen with a %d-char TMPDIR: %v", len(tmp), err)
	}
	defer srv.Close()
	checkReachable(t, srv, tmp)
}

func TestListenTrayWithLongTmpdir(t *testing.T) {
	tmp := longTmpdir(t)
	srv, err := ipc.ListenTray(5, trayTestSID)
	if err != nil {
		t.Fatalf("ListenTray with a %d-char TMPDIR: %v", len(tmp), err)
	}
	defer srv.Close()
	checkReachable(t, srv, tmp)
}

func TestListenTrayLongTmpdirNamesDistinct(t *testing.T) {
	longTmpdir(t)
	seen := map[string]bool{}
	for i := 0; i < 40; i++ {
		srv, err := ipc.ListenTray(5, trayTestSID)
		if err != nil {
			t.Fatalf("iteration %d: %v", i, err)
		}
		defer srv.Close()
		name := srv.Name()
		if seen[name] {
			t.Fatalf("name repeated: %q", name)
		}
		seen[name] = true
		if len(name) > sockPathLimit() {
			t.Fatalf("socket path %d bytes exceeds %d", len(name), sockPathLimit())
		}
	}
}

func TestCloseRemovesSocketDirWithLongTmpdir(t *testing.T) {
	longTmpdir(t)
	srv, err := ipc.ListenTray(5, trayTestSID)
	if err != nil {
		t.Fatal(err)
	}
	name := srv.Name()
	dir := filepath.Dir(name)
	if _, err := os.Stat(dir); err != nil {
		t.Fatal(err)
	}
	if err := srv.Close(); err != nil {
		t.Logf("close: %v", err)
	}
	if _, err := os.Stat(dir); !os.IsNotExist(err) {
		t.Fatalf("directory %q still exists after Close (err=%v)", dir, err)
	}
	if _, err := os.Stat(name); !os.IsNotExist(err) {
		t.Fatalf("socket %q still exists after Close", name)
	}
}
