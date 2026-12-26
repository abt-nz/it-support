// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"errors"
	"os"
	"path/filepath"
	"testing"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/google/uuid"
)

// An upload and a command end with their session.

const sessionEndedText = "session_ended: the support session ended"

func liveSess(t *testing.T, m *Manager, sid string) *sess {
	t.Helper()
	m.mu.Lock()
	defer m.mu.Unlock()
	s := m.lookupLocked(sid)
	if s == nil {
		t.Fatalf("no session %s", sid)
	}
	return s
}

func (u *fakeUp) resCount(id string) int {
	u.mu.Lock()
	defer u.mu.Unlock()
	n := 0
	for _, m := range u.msgs {
		if m["t"] == "res" && m["id"] == id {
			n++
		}
	}
	return n
}

func sendChunk(t *testing.T, m *Manager, tid uuid.UUID, off uint64, data []byte, last bool) {
	t.Helper()
	f, err := link.EncodeChunk([16]byte(tid), off, data, last)
	if err != nil {
		t.Fatal(err)
	}
	m.OnBinary(f)
}

// wantEndedPut requires the one session_ended answer to id and an empty destination directory.
func wantEndedPut(t *testing.T, up *fakeUp, id, dir string) {
	t.Helper()
	r := up.waitRes(t, id)
	if r["ok"] != false || r["error"] != sessionEndedText {
		t.Fatalf("%s = %v, want %q", id, r, sessionEndedText)
	}
	if n := up.resCount(id); n != 1 {
		t.Fatalf("%d answers to %s", n, id)
	}
	if ents, err := os.ReadDir(dir); err != nil || len(ents) != 0 {
		t.Fatalf("left in the destination directory: %v %v", ents, err)
	}
}

func TestFilePutOfASessionEndedBeforeTheUploadBegins(t *testing.T) {
	ends := map[string]func(t *testing.T, m *Manager, s *sess){
		"abort on the PC": func(_ *testing.T, m *Manager, s *sess) { m.end(s, "client_abort", true) },
		"session_stop": func(t *testing.T, m *Manager, s *sess) {
			m.OnMessage(msg(t, map[string]any{"t": "session_stop", "session_id": s.id, "reason": "operator_close"}))
		},
		"tunnel lost":  func(_ *testing.T, m *Manager, _ *sess) { m.OnDisconnected(nil) },
		"service stop": func(_ *testing.T, m *Manager, _ *sess) { m.Shutdown("service_stop") },
	}
	for name, end := range ends {
		t.Run(name, func(t *testing.T) {
			m, up, l := newTest(t, granted)
			activate(t, m, up, l, "s_1")
			s := liveSess(t, m, "s_1")
			reached := false
			m.beforeUpload = func() {
				reached = true
				end(t, m, s)
			}
			dir := t.TempDir()
			data := []byte("0123456789")
			tid := putMsg(t, m, "put", "s_1", filepath.Join(dir, "f"), data)
			if !reached {
				t.Fatal("the upload step was not reached")
			}
			wantEndedPut(t, up, "put", dir)
			sendChunk(t, m, tid, 0, data, true)
			wantEndedPut(t, up, "put", dir)
		})
	}
}

func TestFilePutOfAnotherSessionCompletesWhenOneEndsBeforeItsUploadBegins(t *testing.T) {
	m, up, _, _, _ := two(t)
	s1 := liveSess(t, m, "s_1")
	dir1, dir2 := t.TempDir(), t.TempDir()
	d1, d2 := []byte("data-of-session-1"), []byte("data-of-session-2")
	dest2 := filepath.Join(dir2, "f2")
	tid2 := putMsg(t, m, "put2", "s_2", dest2, d2)
	sendChunk(t, m, tid2, 0, d2[:5], false)

	m.beforeUpload = func() { m.end(s1, "client_abort", true) }
	putMsg(t, m, "put1", "s_1", filepath.Join(dir1, "f1"), d1)
	wantEndedPut(t, up, "put1", dir1)

	sendChunk(t, m, tid2, 5, d2[5:], true)
	if r := up.waitRes(t, "put2"); r["ok"] != true || r["path"] != dest2 {
		t.Fatalf("put2 = %v", r)
	}
	if b, err := os.ReadFile(dest2); err != nil || string(b) != string(d2) {
		t.Fatalf("file of s_2: %q %v", b, err)
	}
	if ents, err := os.ReadDir(dir2); err != nil || len(ents) != 1 {
		t.Fatalf("directory of s_2: %v %v", ents, err)
	}
}

// The request has passed the gate and the session's context is done by the time the process would start.
func TestExecAfterSessionContextDoneStartsNothing(t *testing.T) {
	m, up, l := newTest(t, granted)
	activate(t, m, up, l, "s_1")
	marker := filepath.Join(t.TempDir(), "ran")
	liveSess(t, m, "s_1").cancel()
	m.OnMessage(msg(t, map[string]any{"t": "exec", "id": "e1", "session_id": "s_1", "command": "echo ran > '" + marker + "'", "timeout_s": 30}))
	if r := up.waitRes(t, "e1"); r["ok"] != false || r["error"] != sessionEndedText {
		t.Fatalf("exec = %v, want %q", r, sessionEndedText)
	}
	if _, err := os.Stat(marker); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("the command ran: %v", err)
	}
}

func TestJobStartAfterSessionContextDoneLeavesNoRecord(t *testing.T) {
	m, up, l := newTest(t, granted)
	activeMulti(t, m, up, l, "s_1")
	marker := filepath.Join(t.TempDir(), "ran")
	s := liveSess(t, m, "s_1")
	s.cancel()
	jobStartMsg(t, m, "a", "s_1", j1, "p1", "echo ran > '"+marker+"'", 30)
	if r := up.waitRes(t, "a"); r["ok"] != false || r["error"] != sessionEndedText {
		t.Fatalf("job_start = %v, want %q", r, sessionEndedText)
	}
	s.jobs.mu.Lock()
	records, started, running := len(s.jobs.m), s.jobs.n, s.jobs.runningLocked()
	s.jobs.mu.Unlock()
	if records != 0 || started != 0 || running != 0 {
		t.Fatalf("job table: %d records, %d started, %d running", records, started, running)
	}
	if _, err := os.Stat(marker); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("the command ran: %v", err)
	}
}
