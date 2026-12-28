//go:build !windows

// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"

	"github.com/abt-nz/it-support/daemon/core/ops"
	"github.com/google/uuid"
)

// The service log gives a failed file_get stream as a code and an error number, never the path of the file.

// A folder name that cannot occur by accident in any other text.
const pathMarker = "zq7vkxfolder"

// hookUp is a fakeUp that acts when the reply to one request goes out, and can fail every CHUNK.
type hookUp struct {
	*fakeUp
	id      string
	onRes   func() // runs on the goroutine of the reply, so before the stream starts
	sendErr error
}

func (u *hookUp) Send(v any) error {
	if m, ok := v.(map[string]any); ok && u.onRes != nil && m["t"] == "res" && m["id"] == u.id {
		u.onRes()
	}
	return u.fakeUp.Send(v)
}

func (u *hookUp) SendBinary(f []byte) error {
	if u.sendErr != nil {
		return u.sendErr
	}
	return u.fakeUp.SendBinary(f)
}

// markedFile makes a small file inside a folder named by pathMarker.
func markedFile(t *testing.T) string {
	t.Helper()
	dir := filepath.Join(t.TempDir(), pathMarker)
	if err := os.Mkdir(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	p := filepath.Join(dir, "report.bin")
	if err := os.WriteFile(p, []byte("hello"), 0o600); err != nil {
		t.Fatal(err)
	}
	return p
}

// selfLink replaces p with a symlink to itself: opening it fails with ELOOP.
func selfLink(p string) error {
	if err := os.Remove(p); err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	return os.Symlink(p, p)
}

// pathFreeSession is an active session s_1 on up. The test fails if any log line, up to the end of the
// manager's Close, holds pathMarker.
func pathFreeSession(t *testing.T, up *hookUp) (*Manager, *logLines) {
	t.Helper()
	log := newLogLines(t)
	t.Cleanup(func() {
		for _, s := range log.all() {
			if strings.Contains(strings.ToLower(s), pathMarker) {
				t.Errorf("a log line holds the path of the file: %q", s)
			}
		}
	})
	l := &fakeLauncher{scripts: []script{granted}}
	m := New(up, l, testTimeouts, log.logf)
	t.Cleanup(m.Close)
	activate(t, m, up.fakeUp, l, "s_1")
	return m, log
}

func fileGetT(t *testing.T, m *Manager, id, path string) {
	t.Helper()
	m.OnMessage(msg(t, map[string]any{"t": "file_get", "id": id, "session_id": "s_1",
		"transfer_id": uuid.New().String(), "path": path, "max_bytes": 104857600}))
}

const streamLine = "session s_1: file_get stream: "

func TestLogOfAFailedStreamHasTheCodeAndErrnoNotThePath(t *testing.T) {
	cases := []struct {
		name string
		swap func(string) error
		want string
	}{
		{"unclassified", selfLink, fmt.Sprintf("io_error errno=%d", int(syscall.ELOOP))},
		{"removed", os.Remove, fmt.Sprintf("not_found errno=%d", int(syscall.ENOENT))},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			p := markedFile(t)
			swapped := make(chan error, 1)
			up := &hookUp{fakeUp: newFakeUp(), id: "g1", onRes: func() { swapped <- tc.swap(p) }}
			m, log := pathFreeSession(t, up)

			fileGetT(t, m, "g1", p)
			res := up.waitRes(t, "g1")
			if err := <-swapped; err != nil {
				t.Fatal(err)
			}
			// the file opened for the first answer
			if res["ok"] != true || res["size"] != float64(5) || res["sha256"] != sha256Hex([]byte("hello")) {
				t.Fatalf("file_get = %v", res)
			}
			if line := log.waitWith(t, streamLine, 1); line != streamLine+tc.want {
				t.Fatalf("log line = %q, want %q", line, streamLine+tc.want)
			}
			if n := up.binCount(); n != 0 {
				t.Fatalf("%d chunks sent", n)
			}
		})
	}
}

func TestLogOfAFailedSendKeepsItsText(t *testing.T) {
	const text = "tunnel closed: write: broken pipe"
	up := &hookUp{fakeUp: newFakeUp(), sendErr: errors.New(text)}
	m, log := pathFreeSession(t, up)

	fileGetT(t, m, "g1", markedFile(t))
	if res := up.waitRes(t, "g1"); res["ok"] != true {
		t.Fatalf("file_get = %v", res)
	}
	if line := log.waitWith(t, streamLine, 1); !strings.Contains(line, text) {
		t.Fatalf("log line lost the send error: %q", line)
	}
}

func TestLogTextOfAnOpsErrorHasNoFreeText(t *testing.T) {
	free := "open /home/" + pathMarker + "/f: sharing violation"
	coded := &ops.Error{Code: "io_error", Msg: free, RealPath: "/srv/" + pathMarker, Errno: syscall.Errno(32)}
	unnumbered := &ops.Error{Code: "io_error", Msg: free}
	cases := []struct {
		err  error
		want string
	}{
		{coded, "io_error errno=32"},
		{unnumbered, "io_error"},
		{fmt.Errorf("stream %s: %w", pathMarker, coded), "io_error errno=32"},
		{errors.New("tunnel closed"), "tunnel closed"},
	}
	for _, tc := range cases {
		if got := logText(tc.err); got != tc.want {
			t.Errorf("logText(%q) = %q, want %q", tc.err, got, tc.want)
		}
	}
}

// What the relay is told keeps the operating system's text, path and all, with no error number added.
func TestReplyOfAnUnclassifiedErrorIsTheCodeAndTheOSText(t *testing.T) {
	up := &hookUp{fakeUp: newFakeUp()}
	m, _ := pathFreeSession(t, up)
	p := markedFile(t)
	if err := selfLink(p); err != nil {
		t.Fatal(err)
	}
	_, openErr := os.Open(p)
	_, dirErr := os.ReadDir(p)
	if openErr == nil || dirErr == nil {
		t.Fatal("a symlink to itself opened")
	}

	fileGetT(t, m, "g1", p)
	if res, want := up.waitRes(t, "g1"), "io_error: "+openErr.Error(); res["ok"] != false || res["error"] != want {
		t.Fatalf("file_get = %v, want error %q", res, want)
	}
	m.OnMessage(msg(t, map[string]any{"t": "file_list", "id": "l1", "session_id": "s_1", "path": p}))
	if res, want := up.waitRes(t, "l1"), "io_error: "+dirErr.Error(); res["ok"] != false || res["error"] != want {
		t.Fatalf("file_list = %v, want error %q", res, want)
	}
}
