// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"context"
	"errors"
	"net"
	"runtime"
	"sync"
	"testing"
	"time"

	"github.com/google/uuid"
)

// memUpload is an uploadFile that records how it was ended.
type memUpload struct {
	mu              sync.Mutex
	data            []byte
	commits, aborts int
	writeErr        error
	syncErr         error
	final           string
	commitErr       error
}

func (f *memUpload) Write(p []byte) (int, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.writeErr != nil {
		return 0, f.writeErr
	}
	f.data = append(f.data, p...)
	return len(p), nil
}

func (f *memUpload) Sync() error { return f.syncErr }

func (f *memUpload) Commit() (string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.commits++
	return f.final, f.commitErr
}

func (f *memUpload) Abort() {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.aborts++
}

func (f *memUpload) ended() (commits, aborts int) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.commits, f.aborts
}

// fakeUploads is a registry whose files are memUploads; every request and file is kept.
type fakeUploads struct {
	*Uploads
	reqs  []PutRequest
	files []*memUpload
}

func newFakeUploads() *fakeUploads {
	f := &fakeUploads{Uploads: NewUploads()}
	f.open = func(req PutRequest) (uploadFile, error) {
		m := &memUpload{final: "/final"}
		f.reqs, f.files = append(f.reqs, req), append(f.files, m)
		return m, nil
	}
	return f
}

func (f *fakeUploads) begin(t *testing.T, owner string, data []byte) (uuid.UUID, chan upRes) {
	t.Helper()
	tid := uuid.New()
	done := make(chan upRes, 4)
	req := PutRequest{TransferID: tid.String(), Name: "a.txt", Size: int64(len(data)), SHA256: sum(data), Owner: owner}
	if err := f.Begin(context.Background(), req, func(p string, err error) { done <- upRes{p, err} }); err != nil {
		t.Fatal(err)
	}
	return tid, done
}

func result(t *testing.T, done chan upRes) upRes {
	t.Helper()
	select {
	case r := <-done:
		return r
	case <-time.After(5 * time.Second):
		t.Fatal("done was not called")
		return upRes{}
	}
}

// endedOnce checks that the file was aborted exactly once, never committed, and done called no second time.
func endedOnce(t *testing.T, f *memUpload, done chan upRes) {
	t.Helper()
	if c, a := f.ended(); c != 0 || a != 1 {
		t.Fatalf("commits %d, aborts %d; want 0, 1", c, a)
	}
	if len(done) != 0 {
		t.Fatalf("done called again: %v", <-done)
	}
}

func TestUploadWithoutPathNeedsAName(t *testing.T) {
	f := newFakeUploads()
	req := PutRequest{TransferID: uuid.NewString(), Size: 1, SHA256: sum([]byte("x"))}
	if err := f.Begin(context.Background(), req, func(string, error) {}); Code(err) != "bad_request" {
		t.Fatalf("no path, no name: %v", err)
	}
	if len(f.reqs) != 0 {
		t.Fatalf("a file was opened: %+v", f.reqs)
	}
	req.Name = "a.txt"
	if err := f.Begin(context.Background(), req, func(string, error) {}); err != nil {
		t.Fatal(err)
	}
	if len(f.reqs) != 1 || f.reqs[0].Path != "" || f.reqs[0].Name != "a.txt" {
		t.Fatalf("opened with %+v", f.reqs)
	}
	f.CancelAll()
}

func TestUploadWithoutPathUnsupportedHere(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Windows has a Desktop")
	}
	u := NewUploads()
	err := u.Begin(context.Background(), PutRequest{TransferID: uuid.NewString(), Name: "a.txt", Size: 1, SHA256: sum([]byte("x"))}, func(string, error) {
		t.Error("done called for an upload that never began")
	})
	if Code(err) != "unsupported" || u.Pending() != 0 {
		t.Fatalf("%v, pending %d", err, u.Pending())
	}
}

func TestUploadFileIsAbortedOnce(t *testing.T) {
	data := []byte("abcdef")

	t.Run("finished", func(t *testing.T) {
		f := newFakeUploads()
		tid, done := f.begin(t, "s", data)
		feed(t, f.Uploads, tid, 0, data, true)
		if r := result(t, done); r.err != nil || r.path != "/final" {
			t.Fatalf("%+v", r)
		}
		f.CancelAll()
		if c, a := f.files[0].ended(); c != 1 || a != 0 || string(f.files[0].data) != "abcdef" {
			t.Fatalf("commits %d, aborts %d, data %q", c, a, f.files[0].data)
		}
	})
	t.Run("commit fails", func(t *testing.T) {
		f := newFakeUploads()
		tid, done := f.begin(t, "s", data)
		f.files[0].commitErr = errf("exists", "file exists")
		feed(t, f.Uploads, tid, 0, data, true)
		if r := result(t, done); Code(r.err) != "exists" {
			t.Fatalf("%+v", r)
		}
		f.CancelAll()
		if c, a := f.files[0].ended(); c != 1 || a != 0 {
			t.Fatalf("after Commit nothing more is done with the file: commits %d, aborts %d", c, a)
		}
	})
	t.Run("timer", func(t *testing.T) {
		f := newFakeUploads()
		f.IdleTimeout = 20 * time.Millisecond
		_, done := f.begin(t, "s", data)
		if r := result(t, done); r.err == nil {
			t.Fatalf("%+v", r)
		}
		f.CancelAll()
		endedOnce(t, f.files[0], done)
	})
	t.Run("cancel", func(t *testing.T) {
		f := newFakeUploads()
		_, done := f.begin(t, "s", data)
		f.CancelOwner("s")
		if r := result(t, done); Code(r.err) != "session_ended" {
			t.Fatalf("%+v", r)
		}
		f.CancelOwner("s")
		f.CancelAll()
		endedOnce(t, f.files[0], done)
	})
	t.Run("bad hash", func(t *testing.T) {
		f := newFakeUploads()
		tid, done := f.begin(t, "s", data)
		feed(t, f.Uploads, tid, 0, []byte("abcdeX"), true)
		if r := result(t, done); Code(r.err) != "sha256_mismatch" {
			t.Fatalf("%+v", r)
		}
		f.CancelAll()
		endedOnce(t, f.files[0], done)
	})
	t.Run("write error", func(t *testing.T) {
		f := newFakeUploads()
		tid, done := f.begin(t, "s", data)
		f.files[0].writeErr = errors.New("disk full")
		feed(t, f.Uploads, tid, 0, data, true)
		if r := result(t, done); Code(r.err) != "io_error" {
			t.Fatalf("%+v", r)
		}
		f.CancelAll()
		endedOnce(t, f.files[0], done)
	})
	t.Run("sync error", func(t *testing.T) {
		f := newFakeUploads()
		tid, done := f.begin(t, "s", data)
		f.files[0].syncErr = errors.New("disk full")
		feed(t, f.Uploads, tid, 0, data, true)
		if r := result(t, done); Code(r.err) != "io_error" {
			t.Fatalf("%+v", r)
		}
		f.CancelAll()
		endedOnce(t, f.files[0], done)
	})
	for name, arm := range map[string]func(f *fakeUploads, end func()){
		"cancelled during a write": func(f *fakeUploads, end func()) {
			write := f.write
			f.write = func(u uploadFile, b []byte) (int, error) { end(); return write(u, b) }
		},
		"cancelled during the sync": func(f *fakeUploads, end func()) {
			f.sync = func(u uploadFile) error { end(); return u.Sync() }
		},
		"cancelled before the rename": func(f *fakeUploads, end func()) { f.beforeRename = end },
	} {
		t.Run(name, func(t *testing.T) {
			f := newFakeUploads()
			tid, done := f.begin(t, "s", data)
			arm(f, func() { f.CancelOwner("s") })
			feed(t, f.Uploads, tid, 0, data, true)
			if r := result(t, done); Code(r.err) != "session_ended" {
				t.Fatalf("%+v", r)
			}
			f.CancelAll()
			endedOnce(t, f.files[0], done)
		})
	}
	t.Run("duplicate id", func(t *testing.T) {
		f := newFakeUploads()
		tid, done := f.begin(t, "s", data)
		err := f.Begin(context.Background(), PutRequest{TransferID: tid.String(), Name: "b.txt", Size: 1, SHA256: sum([]byte("x"))}, func(string, error) {
			t.Error("done of the refused upload was called")
		})
		if Code(err) != "bad_request" || len(f.files) != 2 {
			t.Fatalf("%v, %d files", err, len(f.files))
		}
		if c, a := f.files[1].ended(); c != 0 || a != 1 {
			t.Fatalf("refused file: commits %d, aborts %d", c, a)
		}
		if c, a := f.files[0].ended(); c != 0 || a != 0 || f.Pending() != 1 {
			t.Fatalf("first file touched: commits %d, aborts %d, pending %d", c, a, f.Pending())
		}
		feed(t, f.Uploads, tid, 0, data, true)
		if r := result(t, done); r.err != nil {
			t.Fatalf("%+v", r)
		}
	})
}

func TestIsThisHost(t *testing.T) {
	const me = "PC-17"
	for _, h := range []string{"localhost", "LocalHost", "localhost.", "127.0.0.1", "127.9.9.9", "PC-17", "pc-17", "pc-17.corp.example", "PC-17."} {
		if !isThisHost(h, me) {
			t.Errorf("isThisHost(%q) = false", h)
		}
	}
	for _, h := range []string{"srv", "pc-170", "pc-1", "files.example", "10.0.0.5", "192.168.127.1"} {
		if isThisHost(h, me) {
			t.Errorf("isThisHost(%q) = true", h)
		}
	}
}

func TestIsLocalAddress(t *testing.T) {
	local := []net.Addr{
		&net.IPNet{IP: net.ParseIP("10.0.0.5"), Mask: net.CIDRMask(24, 32)},
		&net.IPNet{IP: net.ParseIP("2001:db8::7"), Mask: net.CIDRMask(64, 128)},
		&net.IPAddr{IP: net.ParseIP("fe80::1")},
	}
	for _, h := range []string{
		"10.0.0.5", "10.0.0.5.", "10.0.0.5@SSL", "10.0.0.5@8080",
		"2001:db8::7", "2001-db8--7.ipv6-literal.net", "2001-DB8--7.IPV6-LITERAL.NET", "2001-db8-0-0-0-0-0-7.ipv6-literal.net",
		"fe80::1", "fe80--1.ipv6-literal.net", "fe80--1s4.ipv6-literal.net",
		"127.0.0.1", "127.9.9.9", "::1", "--1.ipv6-literal.net", "0--1.ipv6-literal.net", "0-0-0-0-0-0-0-1.ipv6-literal.net",
	} {
		if !isLocalAddress(h, local) {
			t.Errorf("isLocalAddress(%q) = false", h)
		}
	}
	for _, h := range []string{
		"", "files.example", "server@SSL", "10.0.0.6", "10.0.0.50", "192.0.2.1", "2001:db8::8",
		"2001-db8--8.ipv6-literal.net", "fe80--2s4.ipv6-literal.net", "server.ipv6-literal.net",
	} {
		if isLocalAddress(h, local) {
			t.Errorf("isLocalAddress(%q) = true", h)
		}
	}
	// Without a list of the interfaces the loopback addresses are still known.
	if !isLocalAddress("127.0.0.1", nil) || !isLocalAddress("--1.ipv6-literal.net", nil) || isLocalAddress("10.0.0.5", nil) {
		t.Error("with no interface list: want loopback only")
	}
}
