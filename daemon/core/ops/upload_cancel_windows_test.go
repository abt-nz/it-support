// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package ops

import (
	"context"
	"os"
	"strings"
	"testing"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/google/uuid"
)

// An upload whose session ends while the file is being written or synced: the canceller does not wait, the running
// operation removes the partial file through its open handle, and nothing keeps the folder open.
func TestWindowsUploadCancelledDuringAStep(t *testing.T) {
	for _, step := range []string{stepWriteMiddle, stepWriteLast, stepSync, stepRename} {
		for _, overwrite := range []bool{false, true} {
			for _, desktop := range []bool{true, false} { // the user's rights, the process's own
				name := step + map[bool]string{true: ", overwrite"}[overwrite] + map[bool]string{true: ", user", false: ", process"}[desktop]
				t.Run(name, func(t *testing.T) {
					p := newWinPC(t)
					dir, req := p.outside, PutRequest{Path: p.outside + `\a.txt`}
					if desktop {
						dir, req = p.desktop, PutRequest{Name: "a.txt"}
					}
					var left []string
					if overwrite {
						p.mustPut(req, "old")
						left = []string{"a.txt"}
					}
					entered, release := make(chan struct{}), make(chan struct{})
					hold := func() { close(entered); <-release }
					write, syncFile := p.u.write, p.u.sync
					switch step {
					case stepSync:
						p.u.sync = func(f uploadFile) error { hold(); return syncFile(f) }
					case stepRename:
						p.u.beforeRename = hold
					default:
						p.u.write = func(f uploadFile, b []byte) (int, error) { hold(); return write(f, b) }
					}
					data := []byte("data")
					tid, done := uuid.New(), make(chan upRes, 2)
					ctx, cancel := context.WithCancel(context.Background())
					defer cancel()
					req.TransferID, req.Size, req.SHA256, req.Overwrite, req.Owner = tid.String(), int64(len(data)), sum(data), overwrite, "s_a"
					if err := p.u.Begin(ctx, req, func(path string, err error) { done <- upRes{path, err} }); err != nil {
						t.Fatal(err)
					}
					last := step != stepWriteMiddle
					if !last {
						data = data[:2]
					}
					c, err := link.EncodeChunk([16]byte(tid), 0, data, last)
					if err != nil {
						t.Fatal(err)
					}
					fed := make(chan struct{})
					go func() { defer close(fed); p.u.Feed(c) }()
					await(t, entered, "the step did not start")

					cancel()
					cancelled := make(chan struct{})
					go func() { defer close(cancelled); p.u.CancelOwner("s_a") }()
					await(t, cancelled, "the cancel waits for the running step")
					if step == stepRename { // nothing runs: the canceller has removed the file and answered
						winNames(t, dir, left...)
						if len(done) != 1 {
							t.Fatalf("%d answers", len(done))
						}
					} else if len(done) != 0 {
						t.Fatalf("answered while the step was running: %+v", <-done)
					}
					close(release)
					await(t, fed, "Feed did not return")
					endedAnswer(t, done)
					winNames(t, dir, left...)
					if overwrite {
						winHolds(t, dir+`\a.txt`, "old")
					}
					if p.u.Pending() != 0 {
						t.Fatalf("pending %d", p.u.Pending())
					}
					// No handle to the folder or to the file is left.
					if err := os.Rename(dir, dir+"-free"); err != nil {
						t.Fatalf("the folder is still open: %v", err)
					}
					if s, err := winThreadUser(); s != "" || err != nil {
						t.Fatalf("this thread keeps a token: %q, %v", s, err)
					}
				})
			}
		}
	}
}

func TestWindowsUploadSessionEndsBeforeRegistration(t *testing.T) {
	p := newWinPC(t)
	for _, c := range []struct {
		dir string
		req PutRequest
	}{{p.desktop, PutRequest{Name: "a.txt"}}, {p.outside, PutRequest{Path: p.outside + `\a.txt`}}} {
		ctx, cancel := context.WithCancel(context.Background())
		p.u.beforeRegister = func() {
			ents, err := os.ReadDir(c.dir)
			if err != nil || len(ents) != 1 || !strings.Contains(ents[0].Name(), ".part-") {
				t.Errorf("before the registration %s holds %v, %v", c.dir, ents, err)
			}
			cancel()
		}
		req := c.req
		req.TransferID, req.Size, req.SHA256 = uuid.NewString(), 4, sum([]byte("data"))
		err := p.u.Begin(ctx, req, func(string, error) { t.Error("done called for an upload that never began") })
		if Code(err) != "session_ended" || p.u.Pending() != 0 {
			t.Fatalf("%v, pending %d", err, p.u.Pending())
		}
		winNames(t, c.dir)
	}
}
