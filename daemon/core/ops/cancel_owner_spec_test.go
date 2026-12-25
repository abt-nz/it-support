// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"context"
	"os"
	"path/filepath"
	"testing"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/google/uuid"
)

// Uploads.CancelOwner (parallel support sessions): a session ending aborts only the uploads it began;
// PutRequest.Owner is the support session id.

type upRes struct {
	path string
	err  error
}

func beginOwned(t *testing.T, u *Uploads, owner, path string, data []byte) (uuid.UUID, chan upRes) {
	t.Helper()
	tid := uuid.New()
	done := make(chan upRes, 2)
	err := u.Begin(context.Background(), PutRequest{TransferID: tid.String(), Path: path, Size: int64(len(data)), SHA256: sum(data), Owner: owner},
		func(p string, err error) { done <- upRes{p, err} })
	if err != nil {
		t.Fatal(err)
	}
	return tid, done
}

func feed(t *testing.T, u *Uploads, tid uuid.UUID, off uint64, data []byte, last bool) {
	t.Helper()
	c, err := link.EncodeChunk([16]byte(tid), off, data, last)
	if err != nil {
		t.Fatal(err)
	}
	if !u.Feed(c) {
		t.Fatal("chunk not accepted for a known upload")
	}
}

func TestCancelOwnerAbortsOnlyThatOwnersUploads(t *testing.T) {
	u := NewUploads()
	dA, dB := t.TempDir(), t.TempDir()
	dataA1, dataA2, dataB := []byte("aaaaaaaaaa"), []byte("AAAAAAAAAA"), []byte("bbbbbbbbbb")
	tA1, doneA1 := beginOwned(t, u, "s_a", filepath.Join(dA, "one"), dataA1)
	_, doneA2 := beginOwned(t, u, "s_a", filepath.Join(dA, "two"), dataA2)
	tB, doneB := beginOwned(t, u, "s_b", filepath.Join(dB, "f"), dataB)
	feed(t, u, tA1, 0, dataA1[:4], false)
	feed(t, u, tB, 0, dataB[:4], false)
	if u.Pending() != 3 {
		t.Fatalf("pending %d", u.Pending())
	}

	u.CancelOwner("s_a")

	for i, d := range []chan upRes{doneA1, doneA2} {
		select {
		case r := <-d:
			if r.err == nil || Code(r.err) != "session_ended" || r.path != "" {
				t.Fatalf("owner A upload %d done = %+v", i, r)
			}
		default:
			t.Fatalf("owner A upload %d: done not called", i)
		}
	}
	if ents, _ := os.ReadDir(dA); len(ents) != 0 {
		t.Fatalf("temp files left for the cancelled owner: %v", ents)
	}
	if u.Pending() != 1 {
		t.Fatalf("pending %d, want 1 (owner B's)", u.Pending())
	}
	select {
	case r := <-doneB:
		t.Fatalf("owner B's upload was completed or aborted: %+v", r)
	default:
	}
	// the chunks of A's cancelled upload are no longer for a known upload; B keeps receiving
	c, _ := link.EncodeChunk([16]byte(tA1), 4, dataA1[4:], true)
	if u.Feed(c) {
		t.Fatal("a chunk of a cancelled upload was accepted")
	}
	feed(t, u, tB, 4, dataB[4:], true)
	r := <-doneB
	if r.err != nil || r.path != filepath.Join(dB, "f") {
		t.Fatalf("owner B's upload = %+v", r)
	}
	if b, err := os.ReadFile(r.path); err != nil || string(b) != string(dataB) {
		t.Fatalf("file B: %q %v", b, err)
	}
}

func TestCancelOwnerOfNobodyAndCancelAllCompat(t *testing.T) {
	u := NewUploads()
	dir := t.TempDir()
	_, done := beginOwned(t, u, "s_a", filepath.Join(dir, "f"), []byte("0123456789"))
	_, doneNo := beginOwned(t, u, "", filepath.Join(dir, "g"), []byte("0123456789"))
	u.CancelOwner("s_nobody")
	if u.Pending() != 2 {
		t.Fatalf("pending %d after cancelling an owner with no uploads", u.Pending())
	}
	select {
	case r := <-done:
		t.Fatalf("done %+v", r)
	case r := <-doneNo:
		t.Fatalf("done %+v", r)
	default:
	}
	u.CancelAll() // CancelAll still cancels everything
	if u.Pending() != 0 {
		t.Fatalf("pending %d after CancelAll", u.Pending())
	}
	if r := <-done; Code(r.err) != "session_ended" {
		t.Fatalf("%+v", r)
	}
}
