// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/google/uuid"
)

// An upload and a command end with their session: the context given to Begin, StartJob and Exec is the
// session's, and Manager.end cancels it before it calls CancelOwner.

const (
	endedText = "session_ended: the support session ended"

	stepWriteMiddle = "write of a middle chunk"
	stepWriteLast   = "write of the last chunk"
	stepSync        = "sync"
	stepRename      = "before the rename"
)

var (
	dataA = []byte("data-of-session-a")
	dataB = []byte("data-of-session-b")
)

func beginIn(t *testing.T, u *Uploads, ctx context.Context, owner, path string, data []byte, overwrite bool) (uuid.UUID, chan upRes) {
	t.Helper()
	tid := uuid.New()
	done := make(chan upRes, 4)
	err := u.Begin(ctx, PutRequest{TransferID: tid.String(), Path: path, Size: int64(len(data)), SHA256: sum(data),
		Overwrite: overwrite, Owner: owner}, func(p string, err error) { done <- upRes{p, err} })
	if err != nil {
		t.Fatal(err)
	}
	return tid, done
}

func chunkOf(t *testing.T, tid uuid.UUID, off uint64, data []byte, last bool) []byte {
	t.Helper()
	c, err := link.EncodeChunk([16]byte(tid), off, data, last)
	if err != nil {
		t.Fatal(err)
	}
	return c
}

// oneAnswer takes the answer that is already there and requires that there is no second one.
func oneAnswer(t *testing.T, done chan upRes) upRes {
	t.Helper()
	if n := len(done); n != 1 {
		t.Fatalf("%d answers, want 1", n)
	}
	return <-done
}

func endedAnswer(t *testing.T, done chan upRes) {
	t.Helper()
	r := oneAnswer(t, done)
	if Code(r.err) != "session_ended" || r.err.Error() != endedText || r.path != "" {
		t.Fatalf("answer = %+v, want %q", r, endedText)
	}
}

// dirHolds requires that dir holds exactly these files with this content: no temporary file.
func dirHolds(t *testing.T, dir string, want map[string]string) {
	t.Helper()
	ents, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	if len(ents) != len(want) {
		t.Fatalf("directory holds %v, want %v", ents, want)
	}
	for _, e := range ents {
		content, ok := want[e.Name()]
		if !ok {
			t.Fatalf("unexpected file %s", e.Name())
		}
		if b, err := os.ReadFile(filepath.Join(dir, e.Name())); err != nil || string(b) != content {
			t.Fatalf("%s: %q %v, want %q", e.Name(), b, err, content)
		}
	}
}

// oldDest prepares the destination directory: with overwrite there is already a file under the name.
func oldDest(t *testing.T, overwrite bool) (dir, dest string, left map[string]string) {
	t.Helper()
	dir = t.TempDir()
	dest = filepath.Join(dir, "f")
	left = map[string]string{}
	if overwrite {
		if err := os.WriteFile(dest, []byte("old"), 0o600); err != nil {
			t.Fatal(err)
		}
		left["f"] = "old"
	}
	return dir, dest, left
}

// finishOther completes the half-fed upload of the other session and checks its file.
func finishOther(t *testing.T, u *Uploads, tid uuid.UUID, done chan upRes, dir string) {
	t.Helper()
	if n := len(done); n != 0 {
		t.Fatalf("the other session's upload was answered: %+v", <-done)
	}
	feed(t, u, tid, 5, dataB[5:], true)
	if r := oneAnswer(t, done); r.err != nil || r.path != filepath.Join(dir, "f") {
		t.Fatalf("the other session's upload = %+v", r)
	}
	dirHolds(t, dir, map[string]string{"f": string(dataB)})
}

func await(t *testing.T, ch <-chan struct{}, what string) {
	t.Helper()
	select {
	case <-ch:
	case <-time.After(10 * time.Second):
		t.Fatalf("timed out: %s", what)
	}
}

func TestUploadSessionEndBeforeRegistration(t *testing.T) {
	for name, cancelOwner := range map[string]bool{"context done": false, "context done and owner cancelled": true} {
		for _, overwrite := range []bool{false, true} {
			t.Run(name+map[bool]string{true: ", overwrite"}[overwrite], func(t *testing.T) {
				u := NewUploads()
				dir, dest, left := oldDest(t, overwrite)
				dirB := t.TempDir()
				tidB, doneB := beginIn(t, u, context.Background(), "s_b", filepath.Join(dirB, "f"), dataB, false)
				feed(t, u, tidB, 0, dataB[:5], false)

				ctx, cancel := context.WithCancel(context.Background())
				defer cancel()
				reached := false
				u.beforeRegister = func() {
					reached = true
					cancel()
					if cancelOwner {
						u.CancelOwner("s_a")
					}
				}
				tid := uuid.New()
				done := make(chan upRes, 4)
				err := u.Begin(ctx, PutRequest{TransferID: tid.String(), Path: dest, Size: int64(len(dataA)), SHA256: sum(dataA),
					Overwrite: overwrite, Owner: "s_a"}, func(p string, err error) { done <- upRes{p, err} })
				if !reached {
					t.Fatalf("the registration step was not reached: %v", err)
				}
				if Code(err) != "session_ended" || err.Error() != endedText {
					t.Fatalf("Begin = %v, want %q", err, endedText)
				}
				// Begin's error is the one answer
				if len(done) != 0 {
					t.Fatalf("done called as well: %+v", <-done)
				}
				if u.Pending() != 1 {
					t.Fatalf("pending %d, want the other session's upload only", u.Pending())
				}
				if u.Feed(chunkOf(t, tid, 0, dataA, true)) {
					t.Fatal("a chunk of the refused upload was accepted")
				}
				dirHolds(t, dir, left)
				u.beforeRegister = func() {}
				finishOther(t, u, tidB, doneB, dirB)
			})
		}
	}
}

func TestUploadSessionEndDuringAStep(t *testing.T) {
	for _, step := range []string{stepWriteMiddle, stepWriteLast, stepSync, stepRename} {
		for _, cancelOwner := range []bool{false, true} {
			for _, overwrite := range []bool{false, true} {
				name := step + map[bool]string{false: ", context done", true: ", owner cancelled"}[cancelOwner] +
					map[bool]string{true: ", overwrite"}[overwrite]
				t.Run(name, func(t *testing.T) {
					u := NewUploads()
					dir, dest, left := oldDest(t, overwrite)
					dirB := t.TempDir()
					tidB, doneB := beginIn(t, u, context.Background(), "s_b", filepath.Join(dirB, "f"), dataB, false)
					feed(t, u, tidB, 0, dataB[:5], false)

					ctx, cancel := context.WithCancel(context.Background())
					defer cancel()
					tid, done := beginIn(t, u, ctx, "s_a", dest, dataA, overwrite)

					armed, ended := true, false
					var writes, syncs, renames int // the steps of s_a that began
					end := func(at string) {
						if !armed || at != step && !(at == "write" && (step == stepWriteMiddle || step == stepWriteLast)) {
							return
						}
						armed, ended = false, true
						cancel()
						if cancelOwner {
							u.CancelOwner("s_a")
						}
						// a running write or sync answers when it returns; before the rename nothing is running
						want := 0
						if cancelOwner && at == stepRename {
							want = 1
							dirHolds(t, dir, left)
						}
						if len(done) != want {
							t.Errorf("%d answers inside the step, want %d", len(done), want)
						}
					}
					write, syncFile := u.write, u.sync
					u.write = func(f uploadFile, b []byte) (int, error) {
						writes++
						end("write")
						return write(f, b)
					}
					u.sync = func(f uploadFile) error {
						syncs++
						end(stepSync)
						return syncFile(f)
					}
					u.beforeRename = func() {
						renames++
						end(stepRename)
					}

					if step == stepWriteMiddle {
						feed(t, u, tid, 0, dataA[:5], false)
					} else {
						feed(t, u, tid, 0, dataA, true)
					}
					if !ended {
						t.Fatal("the step was not reached")
					}
					endedAnswer(t, done)
					wantSyncs, wantRenames := 0, 0
					if step == stepSync || step == stepRename {
						wantSyncs = 1
					}
					if step == stepRename {
						wantRenames = 1
					}
					if writes != 1 || syncs != wantSyncs || renames != wantRenames {
						t.Fatalf("writes %d, syncs %d, renames %d: a step began after the end", writes, syncs, renames)
					}
					dirHolds(t, dir, left)
					if u.Pending() != 1 {
						t.Fatalf("pending %d, want the other session's upload only", u.Pending())
					}
					if u.Feed(chunkOf(t, tid, 5, dataA[5:], true)) {
						t.Fatal("a chunk of the ended upload was accepted")
					}
					u.CancelOwner("s_a")
					if len(done) != 0 {
						t.Fatalf("a second answer: %+v", <-done)
					}
					finishOther(t, u, tidB, doneB, dirB)
				})
			}
		}
	}
}

// Once the session's context is done no write or sync starts, also before CancelOwner has run.
func TestUploadChunkAfterSessionContextDone(t *testing.T) {
	for name, last := range map[string]bool{"middle chunk": false, "last chunk": true} {
		t.Run(name, func(t *testing.T) {
			u := NewUploads()
			dir := t.TempDir()
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			tid, done := beginIn(t, u, ctx, "s_a", filepath.Join(dir, "f"), dataA, false)
			write, syncFile := u.write, u.sync
			u.write = func(f uploadFile, b []byte) (int, error) {
				t.Error("a write started")
				return write(f, b)
			}
			u.sync = func(f uploadFile) error {
				t.Error("a sync started")
				return syncFile(f)
			}
			cancel()
			data := dataA
			if !last {
				data = dataA[:5]
			}
			u.Feed(chunkOf(t, tid, 0, data, last))
			endedAnswer(t, done)
			dirHolds(t, dir, map[string]string{})
			u.CancelOwner("s_a")
			if len(done) != 0 || u.Pending() != 0 {
				t.Fatalf("%d more answers, pending %d", len(done), u.Pending())
			}
		})
	}
}

// The canceller does not wait for a running write or sync; the temporary file goes when that returns.
func TestUploadCancelDoesNotWaitForARunningStep(t *testing.T) {
	for _, step := range []string{stepWriteMiddle, stepWriteLast, stepSync} {
		for _, all := range []bool{false, true} {
			t.Run(step+map[bool]string{false: ", CancelOwner", true: ", CancelAll"}[all], func(t *testing.T) {
				u := NewUploads()
				dirA, dirB := t.TempDir(), t.TempDir()
				entered, release, fed := make(chan struct{}), make(chan struct{}), make(chan struct{})
				var once sync.Once
				unblock := func() { once.Do(func() { close(release) }) }
				defer unblock()
				var held uploadFile // the file of s_a
				hold := func(f uploadFile) {
					if f == held {
						close(entered)
						<-release
					}
				}
				write, syncFile := u.write, u.sync
				if step == stepSync {
					u.sync = func(f uploadFile) error {
						hold(f)
						return syncFile(f)
					}
				} else {
					u.write = func(f uploadFile, b []byte) (int, error) {
						hold(f)
						return write(f, b)
					}
				}

				ctx, cancel := context.WithCancel(context.Background())
				defer cancel()
				tidA, doneA := beginIn(t, u, ctx, "s_a", filepath.Join(dirA, "f"), dataA, false)
				held = u.byID[[16]byte(tidA)].f
				tidB, doneB := beginIn(t, u, context.Background(), "s_b", filepath.Join(dirB, "f"), dataB, false)
				feed(t, u, tidB, 0, dataB[:5], false)
				c := chunkOf(t, tidA, 0, dataA, true)
				if step == stepWriteMiddle {
					c = chunkOf(t, tidA, 0, dataA[:5], false)
				}
				go func() {
					defer close(fed)
					u.Feed(c)
				}()
				await(t, entered, "the step of s_a did not start")

				cancel()
				cancelled := make(chan struct{})
				go func() {
					defer close(cancelled)
					if all {
						u.CancelAll()
					} else {
						u.CancelOwner("s_a")
					}
				}()
				await(t, cancelled, "the cancel waits for the running step")
				if len(doneA) != 0 {
					t.Fatalf("answered while the step was running: %+v", <-doneA)
				}
				// the other session is served while s_a's step is still running
				if all {
					endedAnswer(t, doneB)
					dirHolds(t, dirB, map[string]string{})
				} else {
					finishOther(t, u, tidB, doneB, dirB)
				}

				unblock()
				await(t, fed, "Feed did not return")
				endedAnswer(t, doneA)
				dirHolds(t, dirA, map[string]string{})
				if u.Pending() != 0 {
					t.Fatalf("pending %d", u.Pending())
				}
			})
		}
	}
}

func TestUploadOneAnswerAndNoTemporaryFile(t *testing.T) {
	cases := []struct {
		name string
		data []byte // announced content
		send []byte // the one last chunk; nil = no chunk at all (idle timeout)
		off  uint64
		set  func(u *Uploads)
		code string // "" = success; "*" = any error
	}{
		{name: "normal", data: dataA, send: dataA},
		{name: "empty file", data: []byte{}, send: []byte{}},
		{name: "sha256 mismatch", data: []byte("abc"), send: []byte("abd"), code: "sha256_mismatch"},
		{name: "wrong offset", data: dataA, send: dataA, off: 3, code: "*"},
		{name: "idle timeout", data: dataA, set: func(u *Uploads) { u.IdleTimeout = 20 * time.Millisecond }, code: "*"},
		{name: "write error", data: dataA, send: dataA, code: "*", set: func(u *Uploads) {
			u.write = func(uploadFile, []byte) (int, error) { return 0, errors.New("write failed") }
		}},
		{name: "sync error", data: dataA, send: dataA, code: "*", set: func(u *Uploads) {
			u.sync = func(uploadFile) error { return errors.New("sync failed") }
		}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			u := NewUploads()
			if tc.set != nil {
				tc.set(u)
			}
			dir := t.TempDir()
			dest := filepath.Join(dir, "f")
			tid, done := beginIn(t, u, context.Background(), "s_a", dest, tc.data, false)
			if tc.send != nil {
				u.Feed(chunkOf(t, tid, tc.off, tc.send, true))
			}
			var r upRes
			select {
			case r = <-done:
			case <-time.After(10 * time.Second):
				t.Fatal("no answer")
			}
			left := map[string]string{}
			switch tc.code {
			case "":
				if r.err != nil || r.path != dest {
					t.Fatalf("answer = %+v", r)
				}
				left["f"] = string(tc.data)
			case "*":
				if r.err == nil || Code(r.err) == "session_ended" || r.path != "" {
					t.Fatalf("answer = %+v, want an error of its own", r)
				}
			default:
				if Code(r.err) != tc.code || r.path != "" {
					t.Fatalf("answer = %+v, want %s", r, tc.code)
				}
			}
			dirHolds(t, dir, left)
			u.CancelOwner("s_a")
			u.CancelAll()
			u.Feed(chunkOf(t, tid, 0, tc.data, true))
			if len(done) != 0 || u.Pending() != 0 {
				t.Fatalf("%d more answers, pending %d", len(done), u.Pending())
			}
		})
	}
}

// A command whose context is already done is not started.
func TestCommandOfAnEndedSessionIsNotStarted(t *testing.T) {
	marker := filepath.Join(t.TempDir(), "ran")
	req := ExecRequest{Command: "echo ran > '" + marker + "'", TimeoutS: 30, Self: true}

	// the command does create the marker when its session is alive
	if _, err := Exec(context.Background(), req); err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(marker); err != nil {
		t.Fatalf("the command did not create its marker: %v", err)
	}

	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := Exec(ctx, req); Code(err) != "session_ended" || err.Error() != endedText {
		t.Fatalf("Exec = %v, want %q", err, endedText)
	}
	j, err := StartJob(ctx, req)
	if err == nil {
		<-j.Done()
		t.Fatal("StartJob started a command of an ended session")
	}
	if j != nil || Code(err) != "session_ended" || err.Error() != endedText {
		t.Fatalf("StartJob = %v %v, want %q", j, err, endedText)
	}
	if _, err := os.Stat(marker); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("the command ran: %v", err)
	}
}
